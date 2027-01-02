"""The request ideas under the search box ("هدية لأمي في حدود ٥٠٠"...), on the site and in the app: made fresh twice
a day from the product kinds and brands that several different people searched on the site lately (counts only,
never a shopper's own words: see db.search_topics), what the country is searching on Google right now
(Google Trends' daily list), what the web says sells most this month, and the occasions coming up (Black Friday,
Ramadan, back to school...). One web search + one Trends read + two LLM calls per refresh, kept in the database.
The owner can hide an idea, reword it or add their own on /admin (kept in the settings table, see overrides())."""
import asyncio
import json
import logging
import re
import time
import xml.etree.ElementTree as ET

import httpx

from . import catalog, db, llm, market, shelf, websearch

log = logging.getLogger("uvicorn.error")
REFRESH = 12 * 3600   # new ideas twice a day
SHOWN = 6
MADE = 10             # ideas kept per refresh: the ones the owner hides leave room for the next
PER_KIND = 2          # never a row of phones only (live 2026-12-22: 3 of 6 were phone models)
MAX_LEN = 45          # a chip, not a sentence
TRENDS_URL = "https://trends.google.com/trending/rss?geo={geo}"  # free, no key: the country's top Google searches
_memory: dict[str, dict] = {}  # market -> {"ar", "en", "at"}: no database read on every page load
_running: dict[str, asyncio.Task] = {}
_tried: dict[str, float] = {}  # market -> when ideas were last asked for: a failed try isn't repeated on every visit
RETRY = 1800

# ideas made by an older recipe are not shown again (v1 copied web titles: "فيب نكهات مبيعًا في مصر"; v2 read our own
# checks' searches as shoppers' and showed "موبايل Nubia Z70 Ultra سعر"; v3 sent shoppers' own words to the LLM and
# could echo one person's search; v4 put a bare made-up price after a model: "آيفون ١٥ برو ٣٠٠٠", live 2027-01-02)
VERSION = 5

PROMPT = """You pick the {n} example requests shown under the search box of a price-comparison site (and its phone
app) for shoppers in {country}. Today is {today}. A shopper taps one and the site searches the online stores for the
cheapest price, so each one must be a physical product those stores sell, in one of these kinds (the "kind" key):
{kinds}
They must be what people in {country} are looking for RIGHT NOW, so a shopper feels "yes, that's what everyone wants":
- the product kinds and brands most searched on our site lately (how many different people; most first):
{recent}
- what {country} is searching on Google today (Google Trends, with searches; most are news, football or TV: use
  only the ones that are about a product people buy, like a new phone launch, a sale season or a gadget):
{trends}
- what the web says is trending / best-selling in {country} this month (themes only, never copy these titles):
{web}
- occasions coming up soon in {country} (sales seasons like White/Black Friday, Ramadan, Eid, back to school,
  Mother's Day, Valentine's, summer, winter...), only if they are within about a month of today.
Rules: each one is a short natural request in correct Egyptian Arabic, written the way a shopper would type it in a
search box (e.g. "هدية لأمي في حدود ٥٠٠", "سخان كهربا ٥٠ لتر رخيص", "ايفون ١٧ برو ماكس ٢٥٦", "دفاية للشتا"),
at most 40 characters. A budget only on a general request (a gift, a kind of product), always with its words ("في
حدود ٥٠٠"), never on a brand or a model and never as a bare number ("آيفون ١٥ برو ٣٠٠٠" is wrong): prices here are
real and a shopper laughs at an impossible one. Never filler or headline words ("سعر", "أسعار", "عرض",
"عروض", "سعر خاص", "سعر مخفض", "الأكثر مبيعًا", "مميزة", "في مصر", "أونلاين") and never a kind word in front of a
model name ("موبايل Infinix ..." -> "انفينكس نوت ٥٠"): the site already finds the best price. Never services,
courses, subscriptions, vapes or tobacco, medicines, or anything not sold as a product in those stores.
Mix different kinds of products: at most {per_kind} of the same kind, and a model name only when it is truly popular.
Never suggest these (the site owner removed them): {hidden}
Reply JSON: {{"ideas": [{{"ar": "...", "en": "the same request in short English", "kind": "one of the kinds"}}]}}"""

REVIEW = """These are example searches shown as chips under the search box of a price-comparison site in {country}
(a shopper taps one and the site looks for the cheapest price of that product in the online stores):
{ideas}
Check each one like a careful Egyptian shopper and editor:
- it must be a physical product the online stores in {country} sell, in one of these kinds: {kinds}.
  Drop services, courses, subscriptions, vapes or tobacco, medicines, and anything odd or unclear.
- it must read as correct, natural Egyptian Arabic that a shopper would type: fix spelling and wording, remove
  filler, marketing and headline words ("سعر", "عرض", "سعر خاص", "سعر مخفض", "الأكثر مبيعًا", "مميزة", "في مصر",
  a kind word before a model name like "موبايل Infinix ...") and words that don't belong. Product and model names stay as people write them (ايفون ١٦ برو ماكس، سامسونج، لينوفو i5).
- at most 40 characters; the English twin says the same thing.
Keep the order. Reply JSON: {{"ideas": [{{"ar": "...", "en": "...", "kind": "..."}}]}} with only the good ones."""


def _ok(x) -> bool:
    return isinstance(x, str) and 2 <= len(x.strip()) <= MAX_LEN


# a bare round number at the end ("... ٣٠٠٠"): a price nobody labelled, and "256", "5060" (storage, a model) aren't
_BARE_PRICE = re.compile(r"(?<=\S)\s+(?!(?:2000|3000)\s*(?:w|watt|وات))(?:[3-9]00|[1-9]\d{1,3}00|[1-9]\d{0,2},\d00)\s*"
                         r"(?:egp|le|l\.e\.?|جنيه|جنيها|ج\.?م?)?\s*$", re.I)
_SAID_BUDGET = re.compile(r"\s*(?:في\s*حدود|فى\s*حدود|تحت|لحد|أقل\s*من|اقل\s*من|حوالي|بحوالي|ميزانية|بميزانية|under|below|up\s*to|around|"
                          r"about|for\s*under|within|less\s*than)\s*[\d,.]+\s*(?:k|الف|ألف|آلاف|الاف|egp|le|جنيه|ج\.?م?)*\s*"
                          r"(?:egp|جنيه|ج\.م)?\s*$", re.I)
_EASTERN = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def _real_price(idea: dict) -> dict:
    """An idea without a price the shopper would laugh at: a bare number at its end goes, and so does a budget under the
    cheapest one of that product in the stores' lists we keep (app/shelf.py), or one on a brand or a model those
    lists can't confirm."""
    from . import agent, query  # (agent is heavy and imports much of the app)
    ar, en = idea["ar"], idea.get("en") or ""
    plain = ar.translate(_EASTERN)
    if m := _BARE_PRICE.search(plain):
        if not _SAID_BUDGET.search(plain):
            en_plain = _BARE_PRICE.search(en)
            return {**idea, "ar": ar[:m.start()].strip(), "en": (en[:en_plain.start()] if en_plain else en).strip() or None}
    m = _SAID_BUDGET.search(plain)
    top = agent.budget_in(plain)[1] if m else None
    if not m or not top:
        return idea
    text = agent._shelf_text(en) or agent._shelf_text(plain[:m.start()])
    words = shelf.words(text)
    named = bool(shelf.model_words(words)) or any(w in query.BRANDS for w in words)
    found = shelf.find(text) if words else []
    if (found[0].price > top) if found else named:
        cut = _SAID_BUDGET.search(en) or _BARE_PRICE.search(en)
        return {**idea, "ar": ar[:m.start()].strip(), "en": (en[:cut.start()] if cut else en).strip() or None}
    return idea


def _kinds() -> dict[str, str]:
    return {k: c.get("ar", k) for k, c in catalog.CATEGORIES.items() if k != "flash"}


def _ideas(data) -> list[dict]:
    """The LLM's ideas that fit on a chip and are a kind of product the site prices, without repeats."""
    kinds, out = _kinds(), []
    items = data.get("ideas") if isinstance(data, dict) else None
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or it.get("kind") not in kinds or not _ok(it.get("ar")):
            continue
        ar = it["ar"].strip()
        if not re.search(r"[\u0600-\u06FF]", ar) or any(o["ar"] == ar for o in out):
            continue
        out.append({"ar": ar, "en": it["en"].strip() if _ok(it.get("en")) else None, "kind": it["kind"]})
    return out


def _mixed(ideas: list[dict]) -> list[dict]:
    """At most PER_KIND ideas of one kind (the owner's own are always kept)."""
    seen: dict[str, int] = {}
    out = []
    for i in ideas:
        k = i.get("kind") or ""
        if not i.get("owner") and k:
            if seen.get(k, 0) >= PER_KIND:
                continue
            seen[k] = seen.get(k, 0) + 1
        out.append(i)
    return out


def _pairs(ideas: list[dict]) -> tuple[list[str], list[str]]:
    """Arabic ideas with their English twins (same position); [] English if any is missing."""
    ideas = ideas[:SHOWN]
    ar, en = [i["ar"] for i in ideas], [i.get("en") for i in ideas]
    return ar, en if all(en) else []


def _parse_trends(xml: str, limit: int = 25) -> list[str]:
    """Google Trends' daily RSS: "title (searches) | first news headline" for each trending search."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    ns = {"ht": "https://trends.google.com/trending/rss"}
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        traffic = (item.findtext("ht:approx_traffic", namespaces=ns) or "").strip()
        news = (item.findtext("ht:news_item/ht:news_item_title", namespaces=ns) or "").strip()
        out.append(f"{title[:60]} ({traffic or '?'})" + (f" | {news[:120]}" if news else ""))
        if len(out) >= limit:
            break
    return out


async def _google_trends(client: httpx.AsyncClient, geo: str) -> list[str]:
    try:
        r = await client.get(TRENDS_URL.format(geo=geo), timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        return _parse_trends(r.text) if r.status_code == 200 else []
    except httpx.HTTPError as e:
        log.info("trending: Google Trends failed: %s", e)
        return []


async def _make(mk: str) -> dict | None:
    m = market.MARKETS[mk]
    recent = await asyncio.to_thread(db.search_topics)
    hidden = [h for h in (await asyncio.to_thread(overrides, mk))["hidden"]]
    web, trends = [], []
    async with httpx.AsyncClient() as client:
        trends = await _google_trends(client, mk)
        if websearch.available():
            month = time.strftime("%B %Y")
            try:
                web = await websearch.search(client, f"الأكثر مبيعا والأكثر طلبا أونلاين في {m.country_ar} {month}",
                                             max_results=8)
            except (websearch.SearchError, httpx.HTTPError) as e:
                log.info("trending: web search failed: %s", e)
    kinds = _kinds()
    prompt = PROMPT.format(
        n=MADE + 2, country=m.country_en, today=time.strftime("%A %d %B %Y"), per_kind=PER_KIND,
        kinds="\n".join(f"  {k}: {ar}" for k, ar in kinds.items()),
        recent="\n".join(f"  {r} ({n})" for r, n in recent) or "  (none yet)",
        trends="\n".join(f"  {t}" for t in trends) or "  (none)",
        web="\n".join(f"  {h.get('title', '')[:100]} | {h.get('snippet', '')[:160]}" for h in web) or "  (none)",
        hidden="، ".join(hidden[-40:]) or "(none)")
    ideas = _ideas(await llm.ask_json(prompt, timeout=15, budget=25, prefer="strong", step="trending"))
    if len(ideas) < 3:
        return None
    # a second look before anything is shown: wording fixed, anything that isn't a product the stores sell dropped
    review = REVIEW.format(country=m.country_en, kinds=", ".join(kinds),
                           ideas=json.dumps(ideas, ensure_ascii=False))
    ideas = _ideas(await llm.ask_json(review, timeout=15, budget=25, prefer="strong", step="trending"))
    ideas = await asyncio.to_thread(lambda: [_real_price(i) for i in ideas])
    ideas = [i for i in ideas if _ok(i["ar"]) and i["ar"] not in hidden][:MADE]
    if len(ideas) < 3:
        return None
    ar, en = _pairs(_mixed(ideas))
    return {"ideas": ideas, "ar": ar, "en": en, "at": time.time(), "v": VERSION}


async def _refresh(mk: str) -> dict | None:
    try:
        fresh = await _make(mk)
    except Exception as e:  # LLM busy / no key / database down: keep the ideas we have
        log.info("trending: refresh failed: %s", e)
        return None
    if fresh:
        _memory[mk] = fresh
        try:
            await asyncio.to_thread(db.save_search, db.cache_key(db.TRENDING_KEY, mk), mk, fresh)
        except Exception:
            log.exception("trending: saving failed")
        log.info("trending: %s", fresh["ar"])
    return fresh


async def suggestions(wait: float = 20) -> dict:
    """{"ar": [...], "en": [...]} or {} (the page then keeps its built-in examples). Old ideas are returned at once
    while new ones are made in the background; with none at all, waits up to `wait` seconds for them."""
    mk = market.current().code
    have = _memory.get(mk) if mk in _memory else await asyncio.to_thread(_load, mk)
    if have and have.get("v") != VERSION:  # made by an older recipe: the page keeps its own examples until new ones
        have = None
    rules = await asyncio.to_thread(overrides, mk)
    if not llm.available():
        return _shown(have, rules)
    if ((not have or time.time() - have.get("at", 0) > REFRESH) and mk not in _running
            and time.time() - _tried.get(mk, 0) > RETRY):
        _tried[mk] = time.time()
        task = asyncio.ensure_future(_refresh(mk))
        _running[mk] = task
        task.add_done_callback(lambda _: _running.pop(mk, None))
    if not have and mk in _running:
        await asyncio.wait({_running[mk]}, timeout=wait)
        have = _memory.get(mk)
        have = have if have and have.get("v") == VERSION else None
    return _shown(have, rules)


async def to_english(ar: str) -> str:
    """The English twin of an idea the owner wrote on /admin without one (mahdy 2026-12-22: "يترجم لوحده"), so the
    English page keeps showing the ideas. '' when no model answers: the English page then keeps its own examples."""
    if not llm.available():
        return ""
    try:
        d = await llm.ask_json(
            "Translate this Egyptian Arabic search request from a shopping site's search box into the short English a "
            "shopper would type (keep brand and model names, numbers and sizes; at most 40 characters). "
            f'Reply JSON: {{"en": "..."}}\n{ar}', timeout=10, prefer="bulk", step="trending")
    except Exception as e:
        log.info("trending: translation failed: %s", e)
        return ""
    en = d.get("en") if isinstance(d, dict) else None
    return " ".join(en.split()) if _ok(en) and not re.search(r"[\u0600-\u06FF]", en) else ""


def refresh_now(mk: str) -> bool:
    """/admin's "make new ideas now": starts a refresh unless one is running (2 LLM calls + 1 web search)."""
    if mk in _running:
        return False
    _tried[mk] = time.time()
    task = asyncio.ensure_future(_refresh(mk))
    _running[mk] = task
    task.add_done_callback(lambda _: _running.pop(mk, None))
    return True


# ---- the owner's say (/admin): hide an idea, reword it, or add their own ----
def _rules_key(mk: str) -> str:
    return f"search_ideas:{mk}"


_rules: dict[str, dict] = {}  # market -> overrides, read once (written only from /admin, through save_overrides)


def overrides(mk: str) -> dict:
    """{"hidden": [Arabic idea...], "edits": {original Arabic: {"ar", "en"}}, "added": [{"ar", "en"}]}."""
    if mk not in _rules:
        try:
            got = db.get_setting(_rules_key(mk)) or {}
        except Exception:
            return {"hidden": [], "edits": {}, "added": []}
        _rules[mk] = {"hidden": list(got.get("hidden") or []), "edits": dict(got.get("edits") or {}),
                      "added": list(got.get("added") or [])}
    return _rules[mk]


def save_overrides(mk: str, rules: dict) -> None:
    db.set_setting(_rules_key(mk), rules)
    _rules[mk] = rules


def all_ideas(mk: str) -> list[dict]:
    """Every idea with what the owner did to it, for /admin: owner's first, then the made ones in order."""
    rules, have = overrides(mk), _stored(mk)
    out = [{"ar": a["ar"], "en": a.get("en") or "", "kind": "", "state": "added"} for a in rules["added"]]
    for i in (have or {}).get("ideas") or [{"ar": a, "en": "", "kind": ""} for a in (have or {}).get("ar") or []]:
        e = rules["edits"].get(i["ar"])
        out.append({"ar": i["ar"], "en": i.get("en") or "", "kind": i.get("kind") or "",
                    "state": "hidden" if i["ar"] in rules["hidden"] else "edited" if e else "made",
                    "new_ar": e and e.get("ar"), "new_en": e and e.get("en")})
    shown = set(_shown(have, rules).get("ar") or [])
    for o in out:
        o["shown"] = (o.get("new_ar") or o["ar"]) in shown and o["state"] != "hidden"
    return out


def _load(mk: str) -> dict | None:
    """The ideas kept in memory, else in the database (after a restart)."""
    have = _memory.get(mk)
    if have is None:
        try:
            have = db.cached_search(db.cache_key(db.TRENDING_KEY, mk), 30 * 24 * 3600)
        except Exception:
            have = None
        if have:
            _memory[mk] = have
    return have


def _stored(mk: str) -> dict | None:
    have = _load(mk)
    return have if have and have.get("v") == VERSION else None


def _shown(d: dict | None, rules: dict | None = None) -> dict:
    """What the page shows: the owner's own ideas first, then the made ones minus the hidden, reworded where the owner
    reworded them, a mix of kinds, SHOWN at most. English only when every one has its twin."""
    rules = rules or {"hidden": [], "edits": {}, "added": []}
    made = (d or {}).get("ideas") or [{"ar": a, "en": e, "kind": ""} for a, e in
                                      zip((d or {}).get("ar") or [], ((d or {}).get("en") or []) + [None] * 99)]
    items = [{"ar": a["ar"], "en": a.get("en"), "owner": True} for a in rules["added"]]
    for i in made:
        if i["ar"] in rules["hidden"]:
            continue
        e = rules["edits"].get(i["ar"])
        items.append({"ar": e["ar"], "en": e.get("en") or None, "kind": i.get("kind"), "owner": True} if e else i)
    out, seen = [], set()
    for i in _mixed(items):
        if i["ar"] not in seen:
            seen.add(i["ar"])
            out.append(i)
    if not out:
        return {}
    ar, en = _pairs(out)
    return {"ar": ar, "en": en}
