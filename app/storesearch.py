"""Other stores' own search pages, found by themselves (mahdy 2026-12-13: read more stores' search pages, like we do
B.TECH's, but go easy on the free server).

Why: the web search finds a small shop's page only now and then, so the stores whose prices we already confirmed in
earlier searches (and the price list's own smaller stores) were missing from most answers, even when cheaper (live
2026-12-11: kaza, wazen, store-eg, El Boghdady showed up only when the web happened to list them). A store's own
search page lists every product it sells that fits, in one light page, read with no LLM call.

How a store's search address is found, once, in the background (the server's clock, `discover_due`): its home page
is read (robots.txt first, our honest crawler name), and the address comes from what the page says about itself:
  - schema.org SearchAction (`"urlTemplate": ".../?s={search_term_string}"`), the standard way a site names it;
  - a Shopify shop: its public /search/suggest.json (products as data);
  - WooCommerce: /?s=...&post_type=product; Magento: /catalogsearch/result/?q=...;
  - else the page's own search form (an <input type="search"> or one named q / s / search / keyword).
Each address is tried with a word from the store's own product titles and kept only if its answer lists that store's
products with prices. Nothing per store is written by hand.

Searches use it lightly: at most PER_SEARCH stores a search (the ones that sold this kind of product before), one
page each, side by side with the big stores' own search (agent._store_search). Every offer is still checked on its
own page before it's shown. Background discovery waits while a shopper searches (llm.shopper_first).
"""
import asyncio
import json
import logging
import re
import time
from collections import Counter
from urllib.parse import quote_plus, urlparse

import httpx

from . import db, fetchers, llm, market, netguard, trust
from .catalog import BOT_HEADERS, read_listing
from .stores import shopify
from .utils import join_url

log = logging.getLogger("uvicorn.error")

KEY = "__storesearch__:"   # `searches` rows, one per store: {"template", "lang", "kinds", "trust", "ok"}
PER_SEARCH = 3             # stores' search pages read in one shopper search (one page each)
DISCOVER_PER_RUN = 8       # stores looked at in one background run
MIN_OFFERS = 2             # products of a store in our index before its search page is looked for
RECHECK_DAYS = 14          # a found address is checked again after this (sites change)
RETRY_DAYS = 7             # a store with no usable search page is looked at again after this
FOUND_DAYS = 45            # offers a search confirmed this recently count
PAUSE = 3.0                # seconds between two requests to the same store
TIMEOUT = 15
CACHE_SECONDS = 1800       # searches read the saved addresses from memory, the database at most this often
# stores we never look for: their own search is read already (agent.STORE_SEARCHES), or they refuse crawlers' searches
BIG = ("amazon.", "jumia.", "noon.", "btech.com")

_SEARCH_ACTION = re.compile(r'"urlTemplate"\s*:\s*"([^"]+)"')
_PLACEHOLDER = re.compile(r"\{[^{}]*\}")
_FORM = re.compile(r"<form\b([^>]*)>(.*?)</form>", re.S | re.I)
_INPUT = re.compile(r"<input\b([^>]*)>", re.I)
_ATTR = lambda name: re.compile(name + r'\s*=\s*["\']([^"\']*)["\']', re.I)  # noqa: E731
COMMON = ("/search?q={q}", "/?s={q}&post_type=product", "/catalogsearch/result/?q={q}")
_QUERY_NAMES = ("q", "s", "search", "keyword", "keywords", "query", "k", "term", "search_query", "filter_name")
_ARABIC = re.compile(r"[؀-ۿ]")
_WORD = re.compile(r"[؀-ۿ]{3,}|[A-Za-z]{3,}")
_TITLE_NOISE = {"with", "for", "and", "the", "new", "black", "white", "silver", "gray", "grey", "blue", "red", "gold",
                "مع", "من", "اسود", "ابيض", "فضي", "سيلفر", "استانلس", "لون", "جديد"}
_CACHE: dict = {"at": 0.0, "rows": {}}
RUN_KEY = "__storesearch_run__"


def last_run() -> float | None:
    """When the background job last ran (the server's clock runs it once a day)."""
    return (db.cached_search(RUN_KEY, 365 * 86400) or {}).get("at")


def _key(domain: str) -> str:
    return KEY + domain


def _big(domain: str) -> bool:
    return any(b in domain for b in BIG)


def guesses(html: str, base: str) -> list[str]:
    """Search addresses a store's home page names for itself, best first ({q} = the words)."""
    out: list[str] = []
    host = trust.domain(base)

    def add(u: str) -> None:
        u = join_url(base, u.replace("&amp;", "&"))
        if trust.domain(u) == host and "{q}" in u and u not in out:
            out.append(u)
    for m in _SEARCH_ACTION.finditer(html):
        t = m.group(1).replace("\\/", "/")
        if _PLACEHOLDER.search(t):
            add(_PLACEHOLDER.sub("{q}", t, count=1))
    low = html.lower()
    if "cdn.shopify.com" in low or "shopify.theme" in low or ".myshopify.com" in low:
        add(shopify.SUGGEST)
    if "woocommerce" in low:
        add("/?s={q}&post_type=product")
    if "magento" in low or "mage/cookies" in low:
        add("/catalogsearch/result/?q={q}")
    for attrs, inner in _FORM.findall(html):
        method = (_ATTR("method").search(attrs) or [None, "get"])[1].lower()
        if method != "get":
            continue
        action = (_ATTR("action").search(attrs) or [None, ""])[1] or "/"
        for inp in _INPUT.findall(inner):
            name = (_ATTR("name").search(inp) or [None, ""])[1]
            kind = (_ATTR("type").search(inp) or [None, "text"])[1].lower()
            if name and (kind == "search" or name.lower() in _QUERY_NAMES):
                add(action + ("&" if "?" in action else "?") + f"{name}={{q}}")
                break
    return out


def test_word(titles: list[str]) -> str:
    """A word to try a store's search with: the most common first word of its own product titles (what the product
    is, "غسالة", or its brand): the commonest word anywhere was a unit ("بوصة") its search found nothing for."""
    first = Counter(ws[0].lower() for t in titles if (ws := [w for w in _WORD.findall(t) if w.lower() not in _TITLE_NOISE]))
    if first and first.most_common(1)[0][1] >= 2:
        return first.most_common(1)[0][0]
    words = Counter(w.lower() for t in titles for w in set(_WORD.findall(t)) if w.lower() not in _TITLE_NOISE)
    return words.most_common(1)[0][0] if words else ""


def read_answer(text: str, url: str) -> list:
    """The store's products in its search answer (Shopify data, or the page's product data / cards), in stock."""
    store = trust.store_name(url)
    got = shopify.parse_suggest(text, url, store) or read_listing(text, url)
    return [p for p in got if p.in_stock is not False and trust.domain(p.url) == trust.domain(url)]


async def _get(client: httpx.AsyncClient, url: str) -> str | None:
    if not await fetchers.robots_allows(client, url):
        return None
    r = await client.get(url, headers=BOT_HEADERS, timeout=TIMEOUT, follow_redirects=True)
    return r.text if r.status_code == 200 else None


async def discover(client: httpx.AsyncClient, domain: str, titles: list[str]) -> dict:
    """Finds and checks one store's search address. {"template": url with {q} or "", "lang", "checked_at"}."""
    found = {"template": "", "lang": "ar" if sum(bool(_ARABIC.search(t)) for t in titles) * 2 >= len(titles) else "en",
             "checked_at": time.time()}
    word = test_word(titles)
    try:
        home = await _get(client, f"https://{domain}/")
    except httpx.HTTPError as e:
        found["why"] = f"home page: {type(e).__name__}"
        return found
    if not home or not word:
        found["why"] = "home page not open to us" if not home else "no word to try"
        return found
    tried = []
    named = await asyncio.to_thread(guesses, home, f"https://{domain}/")  # a whole home page read: off the event loop
    # a home page that names no search (its search box built by script): the addresses most shop platforms answer
    common = [f"https://{domain}{c}" for c in COMMON if f"https://{domain}{c}" not in named]
    for template in (named + common)[:5]:
        await asyncio.sleep(PAUSE)
        await llm.shopper_first()
        url = template.replace("{q}", quote_plus(word))
        try:
            text = await _get(client, url)
        except httpx.HTTPError as e:
            tried.append(f"{template}: {type(e).__name__}")
            continue
        n = len(await asyncio.to_thread(read_answer, text, url)) if text else 0
        tried.append(f"{template}: {'closed to us' if text is None else f'{n} products'}")
        if n >= 2:
            found["template"] = template
            break
    if not found["template"]:  # (what was tried, for the run's answer: a store's layout no reader knows yet)
        found["why"] = f"no search page that lists its products (word {word!r}; tried: {'; '.join(tried) or 'nothing'})"
    return found


def _stores_to_learn(now: float) -> dict[str, dict]:
    """The stores in our index with MIN_OFFERS+ products ({domain: {"titles", "kinds", "trust"}}): the price list's
    smaller stores and the shops whose prices searches confirmed."""
    rows = db._rows("SELECT url, title, attrs, trust FROM catalog WHERE market = ? AND seen_at > ?",
                    (market.current().code, now - FOUND_DAYS * 86400), "url title attrs trust")
    out: dict[str, dict] = {}
    for r in rows:
        d = trust.domain(r["url"])
        if not d or _big(d):
            continue
        s = out.setdefault(d, {"titles": [], "kinds": Counter(), "trust": 0})
        if len(s["titles"]) < 60:
            s["titles"].append(r["title"] or "")
        try:
            a = json.loads(r["attrs"] or "{}")
        except ValueError:
            a = {}
        for k in (a.get("kind"), a.get("kind_ar")):
            if isinstance(k, str) and k.strip():
                s["kinds"][k.strip().lower()] += 1
        s["trust"] = max(s["trust"], 100 if r["trust"] is None else int(r["trust"] or 0))
    return {d: s for d, s in out.items() if len(s["titles"]) >= MIN_OFFERS}


async def discover_due(most: int = DISCOVER_PER_RUN, only: list[str] | None = None) -> dict:
    """Background job: stores whose search address is unknown or old, looked at one after another. `only`: these
    stores, now (a run by hand)."""
    now = time.time()
    stores = await asyncio.to_thread(_stores_to_learn, now)
    in_index = {d: len(s["titles"]) for d, s in stores.items()}
    if only:
        stores = {d: s for d, s in stores.items() if d in only}
    due = []
    for d, s in sorted(stores.items(), key=lambda kv: -len(kv[1]["titles"])):
        saved = await asyncio.to_thread(db.cached_search, _key(d), 365 * 86400)
        saved = (saved or {}).get("found") if saved else None
        wait = RECHECK_DAYS if (saved or {}).get("template") else RETRY_DAYS
        if only or not saved or now - saved.get("checked_at", 0) > wait * 86400:
            due.append((d, s))
    report = {}
    async with netguard.guarded_client() as client:
        for d, s in due[:most]:
            await llm.shopper_first()
            got = await discover(client, d, s["titles"])
            got.update(kinds=[k for k, _ in s["kinds"].most_common(12)], trust=s["trust"])
            await asyncio.to_thread(db.save_search, _key(d), market.current().code, {"found": got})
            report[d] = got.get("template") or got.get("why")
            log.info("store search: %s -> %s", d, report[d])
            await asyncio.sleep(PAUSE)
    _CACHE["at"] = 0.0
    await asyncio.to_thread(db.save_search, RUN_KEY, market.current().code, {"at": now})
    return {"looked_at": len(report), "due": len(due), "in_index": in_index,
            "stores": report}


def _known() -> dict[str, dict]:
    """{domain: saved row} of the stores with a working search address (from memory, the database every half hour)."""
    if time.time() - _CACHE["at"] < CACHE_SECONDS:
        return _CACHE["rows"]
    prefix = KEY
    rows = {}
    for key, payload in db.searches_like(prefix):
        got = (payload or {}).get("found") or {}
        if got.get("template"):
            rows[key[len(prefix):]] = got
    _CACHE.update(at=time.time(), rows=rows)
    return rows


def _fits(kinds: list[str], want_kind: str, text: str) -> int:
    """How well a store's kinds of product fit the request (0 = not at all)."""
    want = set(want_kind.lower().split())
    score = 0
    for i, k in enumerate(kinds):
        words = k.split()
        if not words:
            continue
        if (want and words[-1] in want) or (_ARABIC.search(k) and words[0] in text):
            score = max(score, len(kinds) - i)
    return score


def pick(plan: dict, raw: str, skip: set[str], short: list[str]) -> list[str]:
    """Search pages of the PER_SEARCH stores that sold this kind of product before (best fit first), for this request.
    `short`: [a few Arabic words of the request, the English brand + kind] (stores' searches want every word)."""
    want = plan.get("product") if isinstance(plan.get("product"), dict) else {}
    kind = str(want.get("kind") or "")
    text = " ".join([plan.get("request") or "", raw or ""]).lower()
    try:
        known = _known()
    except Exception as e:  # never costs the search
        log.warning("store search: saved addresses unreadable: %s", e)
        return []
    ranked = sorted(((_fits(r.get("kinds") or [], kind, text), d, r) for d, r in known.items()
                     if d not in skip), key=lambda x: -x[0])
    ar = next((q for q in short if _ARABIC.search(q)), "")
    en = next((q for q in short if not _ARABIC.search(q)), "")
    out = []
    for score, d, r in ranked[:PER_SEARCH]:
        if score <= 0:
            break
        words = (ar or en) if r.get("lang") == "ar" else (en or ar)
        if words:
            out.append(r["template"].replace("{q}", quote_plus(words)))
    return out


def trust_of(domain: str) -> int | None:
    r = _CACHE["rows"].get(domain)
    return r.get("trust") if r else None
