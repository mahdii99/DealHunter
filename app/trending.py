"""The request ideas under the search box ("هدية لأمي في حدود ٥٠٠"...): made fresh twice a day from what people
search on the site lately, what's trending in the market's stores this week, and the occasions coming up
(Black Friday, Ramadan, back to school...). One web search + one LLM call per refresh, kept in the database."""
import asyncio
import json
import logging
import re
import time

import httpx

from . import catalog, db, llm, market, websearch

log = logging.getLogger("uvicorn.error")
REFRESH = 12 * 3600   # new ideas twice a day
SHOWN = 6
MAX_LEN = 45          # a chip, not a sentence
_memory: dict[str, dict] = {}  # market -> {"ar", "en", "at"}: no database read on every page load
_running: dict[str, asyncio.Task] = {}
_tried: dict[str, float] = {}  # market -> when ideas were last asked for: a failed try isn't repeated on every visit
RETRY = 1800

VERSION = 2  # ideas made by an older recipe are not shown again (v1 copied web titles: "فيب نكهات مبيعًا في مصر")

PROMPT = """You pick the {n} example requests shown under the search box of a price-comparison site for shoppers
in {country}. Today is {today}. A shopper taps one and the site searches the online stores for the cheapest price,
so each one must be a physical product those stores sell, in one of these kinds (the "kind" key):
{kinds}
Make them what people want to buy RIGHT NOW:
- what shoppers searched on the site lately (most repeated themes first):
{recent}
- what the web says is trending / best-selling in {country} this week (themes only, never copy these titles):
{web}
- occasions coming up soon in {country} (sales seasons like White/Black Friday, Ramadan, Eid, back to school,
  Mother's Day, Valentine's, summer, winter...), only if they are within about a month of today.
Rules: each one is a short natural request in correct Egyptian Arabic, written the way a shopper would type it in a
search box (e.g. "هدية لأمي في حدود ٥٠٠", "سخان كهربا ٥٠ لتر رخيص", "ايفون ١٦ برو ماكس ٢٥٦"), at most 40 characters,
with a budget only when it helps. Never marketing or headline words ("عرض", "عروض", "سعر خاص", "سعر مخفض", "الأكثر
مبيعًا", "مميزة", "في مصر", "أونلاين"): the site already finds the best price. Never services, courses, subscriptions,
vapes or tobacco, medicines, or anything not sold as a product in those stores. Mix different kinds of products.
Never copy anything personal, rude or odd from the searches; generic themes only.
Reply JSON: {{"ideas": [{{"ar": "...", "en": "the same request in short English", "kind": "one of the kinds"}}]}}"""

REVIEW = """These are example searches shown as chips under the search box of a price-comparison site in {country}
(a shopper taps one and the site looks for the cheapest price of that product in the online stores):
{ideas}
Check each one like a careful Egyptian shopper and editor:
- it must be a physical product the online stores in {country} sell, in one of these kinds: {kinds}.
  Drop services, courses, subscriptions, vapes or tobacco, medicines, and anything odd or unclear.
- it must read as correct, natural Egyptian Arabic that a shopper would type: fix spelling and wording, remove
  marketing / headline words ("عرض", "سعر خاص", "سعر مخفض", "الأكثر مبيعًا", "مميزة", "في مصر"...) and words that
  don't belong. Product and model names stay as people write them (ايفون ١٦ برو ماكس، سامسونج، لينوفو i5).
- at most 40 characters; the English twin says the same thing.
Keep the order. Reply JSON: {{"ideas": [{{"ar": "...", "en": "...", "kind": "..."}}]}} with only the good ones."""


def _ok(x) -> bool:
    return isinstance(x, str) and 2 <= len(x.strip()) <= MAX_LEN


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


def _pairs(ideas: list[dict]) -> tuple[list[str], list[str]]:
    """Arabic ideas with their English twins (same position); [] English if any is missing."""
    ideas = ideas[:SHOWN]
    ar, en = [i["ar"] for i in ideas], [i.get("en") for i in ideas]
    return ar, en if all(en) else []


async def _make(mk: str) -> dict | None:
    m = market.MARKETS[mk]
    recent = await asyncio.to_thread(db.recent_requests, mk)
    web = []
    if websearch.available():
        month = time.strftime("%B %Y")
        try:
            async with httpx.AsyncClient() as client:
                web = await websearch.search(client, f"الأكثر مبيعا والأكثر طلبا أونلاين في {m.country_ar} {month}",
                                             max_results=8)
        except (websearch.SearchError, httpx.HTTPError) as e:
            log.info("trending: web search failed: %s", e)
    kinds = _kinds()
    prompt = PROMPT.format(
        n=SHOWN + 2, country=m.country_en, today=time.strftime("%A %d %B %Y"),
        kinds="\n".join(f"  {k}: {ar}" for k, ar in kinds.items()),
        recent="\n".join(f"  {r}" for r in recent[:60]) or "  (none yet)",
        web="\n".join(f"  {h.get('title', '')[:100]} | {h.get('snippet', '')[:160]}" for h in web) or "  (none)")
    ideas = _ideas(await llm.ask_json(prompt, timeout=15, budget=25, prefer="strong", step="trending"))
    if len(ideas) < 3:
        return None
    # a second look before anything is shown: wording fixed, anything that isn't a product the stores sell dropped
    review = REVIEW.format(country=m.country_en, kinds=", ".join(kinds),
                           ideas=json.dumps(ideas, ensure_ascii=False))
    ar, en = _pairs(_ideas(await llm.ask_json(review, timeout=15, budget=25, prefer="strong", step="trending")))
    if len(ar) < 3:
        return None
    return {"ar": ar, "en": en, "at": time.time(), "v": VERSION}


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
    have = _memory.get(mk)
    if have is None:
        try:
            have = await asyncio.to_thread(db.cached_search, db.cache_key(db.TRENDING_KEY, mk), 30 * 24 * 3600)
        except Exception:
            have = None
        if have:
            _memory[mk] = have
    if have and have.get("v") != VERSION:  # made by an older recipe: the page keeps its own examples until new ones
        have = None
    if not llm.available():
        return _shown(have)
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
    return _shown(have)


def _shown(d: dict | None) -> dict:
    return {"ar": d["ar"], "en": d.get("en") or []} if d and d.get("ar") else {}
