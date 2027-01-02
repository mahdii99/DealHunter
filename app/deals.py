"""Today's best deals: the products of our price list (app/catalog.py) that really got cheaper, checked on their own
store page just before they're listed.

A shopper trusts a deal only when it's real. Stores often show a high "old price" that the product never sold at, so
what counts most here is our own history: a price below what the same store page asked for it in the last 30 days.
A store's own discount is listed after those (its own tab), and says it's the store's number, not ours: no big "-N%"
badge or crossed-out price on its card unless our history backs it (proven: read twice or more, a day apart). One from a "before" price the page
never asked in our 30 days of history is left out (app/pricechart.verdict says "fake"), and so is any over
UNPROVEN_MAX% that our history doesn't back.

Prices on the page are never older than their check: every deal was opened on its store page (the same check as a
search result, agent.checked_only) when the list was made, and the page shows when that was. The list is made
after each price list run (.github/workflows/scrape-prices.yml).

The page is never left empty between those runs (live 2026-11-30/12-01: GitHub skipped or delayed a scheduled run, or
the run failed, the 14-hour-old list stopped being shown and the page said "no deals" for up to 10 hours). So:
- a new list replaces the shown one only when it came out whole (build): a run that confirmed nothing, or far fewer
  deals than the list being shown, keeps the shown one;
- the shown list's pages are opened again when it's older than REFRESH_HOURS (refresh: from the 2-hourly price pages
  workflow and on a visit), so its prices stay fresh without the stores' category pages being read again; a deal now
  dearer or sold out is dropped, one whose page didn't answer keeps its last check;
- each card says when its price was checked, and a deal not confirmed for SHOW_HOURS stops being shown.
"""
import asyncio
import json
import logging
import math
import re
import time
from collections import Counter

from . import agent, catalog, coupons, db, extract, market, pages, pricechart, query, shelf
from .models import Product
from .trust import domain

log = logging.getLogger("uvicorn.error")

KEY = "__deals__"           # the list is kept in `searches` under this request
SHOW_HOURS = 36             # a deal whose page hasn't confirmed its price for this long isn't shown (prices move)
REFRESH_HOURS = 6           # the shown list's pages are opened again once it's this old
KEEP_SHOWN_UNDER = 0.25     # a new list with under this share of the shown list's deals doesn't replace it
HISTORY_DAYS = 30
MIN_DROP = 5                # % below the lowest price seen before today, to count as a real drop
MIN_STORE_DISCOUNT = 15     # % off the store's own old price, for the store-discount part
BIG_SAVING = 1000           # EGP: a phone or TV 1,000 pounds cheaper is a deal to a shopper even at 8% off
BIG_SAVING_PCT = 8
UNPROVEN_MAX = 20           # % off a store's "before" price that our own history must back (reviewer 2026-12-06:
                            # 50 let 375 of 528 store cards through with up to -49% from a "before" we never saw, e.g.
                            # a phone at 25,595 "instead of" 50,000; a shopper who opens the store and sees no such
                            # price stops trusting the page)
CHECK = 800                 # candidates opened per run (each one is a store page, read with no LLM call: ~1 s each)
BATCH = 25                  # opened together (agent.checked_only checks at most VERIFY_MAX pages per call)
PER_STORE_BATCH = 4         # pages of one store in a batch (2 open at a time per site): each one gets its full time
GIVE_UP_AFTER = 12          # pages of a store opened without one price confirmed: it isn't answering us today
PER_CATEGORY = None         # no cap on a category's deals (mahdy 2026-11-28: shoppers want them all)
PER_STORE = 400

# "Real deals" (mahdy 2026-12-11: most deals online feel fake; a section of only the ones we are 100% sure of, seen
# with our own eyes on the same store page at a higher price before the drop). Not the store's crossed-out "before"
# price at all: our own readings of that page. The price before the drop is the LOWEST we saw in the 30 days before
# it (a store that raises a price for a week and "discounts" it back is not a deal), seen SURE_SEEN times or more over
# SURE_DAYS days or more (one misread or a one-day spike is no proof), and today's price, checked on the page itself,
# is SURE_DROP% or more under it. Shoes and cosmetics come first in the section (mahdy: what he cares about most).
SURE_DROP = 5               # % under the lowest price we saw before the drop
SURE_DAYS = 7               # our readings of the higher price cover this many days before the drop
SURE_SEEN = 3               # readings of the page before the drop (one a day at most: db.record_prices)
SURE_RECENT_DAYS = 7        # the drop is this recent (older: today's price is its usual one now)
SURE_LEVEL = pricechart.LEVEL  # readings this close to today's price are the drop already
SURE_MAX = 70               # % : a bigger "drop" is a misread, not a deal
# A price backs a discount only when it held: read on the page twice or more, a day apart. One reading is no proof (live
# 2026-12-24: a phone read at 13,970, 59,970, 21,970 and 9,970 in three days, sellers taking turns on one page, was
# shown as a confirmed -80% from the store's 61,000).
HELD_SEEN = 2
HELD_APART = 20 * 3600      # (a day's readings are a little under 24 h apart)
# Many products of one store dropping by the same % at once, with under SURE_DAYS of readings before it: a sale, or our
# reader took the store's crossed-out price for its price until then (live 2026-12-24: 104 Raya Shop products
# "dropped" exactly 20% the day its pages were read right again). We can't tell which, so it stays the store's word.
IN_STEP_MIN = 8
IN_STEP_SHARE = 0.5         # of the store's drops with that little history
BEAUTY = {"perfumes", "makeup", "skincare", "haircare", "hair_tools", "deodorants", "beauty"}
FOCUS = BEAUTY | {"shoes"}  # mahdy 2026-12-11: more of these on the deals page, real deals or not
FOCUS_TURNS = 2             # deals a focus section gets in each turn of the page's order (others get 1)


def candidates(now: float | None = None, seen: set | None = None) -> list[dict]:
    """Price list products seen in the last day, with how their price moved, best deals first. `seen` gets the address
    of every product the price list saw in that day (a deal or not)."""
    now = now or time.time()
    mk = market.current().code
    rows = db.catalog_since(mk, now - 26 * 3600)
    seen_all = seen
    if seen is not None:
        seen.update(r["url"] for r in rows)
    if not rows:
        return []
    rows = _accessories_apart(rows)
    made_up = made_up_before([{**r, "was": r.get("old_price")} for r in rows])
    rows = [{**r, "made_up": True} if r["url"] in made_up else r for r in rows]
    by_url: dict[str, list[dict]] = {}
    for r in rows:
        by_url.setdefault(r["url"], []).append(r)
    found: dict[int, dict] = {}
    # the history a few hundred pages at a time, each chunk dropped once judged (all of it at once didn't fit the
    # free server's memory: see db.history_chunks)
    for hist in db.history_chunks(list(by_url), now - HISTORY_DAYS * 86400):
        for url, points in hist.items():
            for r in by_url.pop(url, []):
                if (d := _candidate(r, points, now)) is not None:
                    found[id(r)] = d
    for left in by_url.values():  # never priced before: only the store's own discount can make it a deal
        for r in left:
            if (d := _candidate(r, [], now)) is not None:
                found[id(r)] = d
    out = [found[id(r)] for r in rows if id(r) in found]  # the price list's order (ties keep it)
    def best(d: dict) -> tuple:  # a real drop first, then the biggest cut
        return d["kind"] != "drop", -d["pct"], -(d["was"] - d["price"])
    out.sort(key=best)
    by_cat: dict[str, list[dict]] = {}
    for d in out:
        by_cat.setdefault(d["category"], []).append(d)
    # each category's places go to its stores in turn: Amazon's and Jumia's many drops in "beauty" or "phones" would
    # otherwise take every place before a smaller store's real discount is even looked at
    # ...and the categories take turns at each store's PER_STORE places: one after another, the first categories
    # took all 400 of Jumia's and a new section (shoes, live 2026-12-11: 630 read, 0 candidates) got none
    # (shoes and cosmetics FOCUS_TURNS at a time, as on the page: without it they lost places to the rest, live
    # 2026-12-11: cosmetics deals 294 -> 228 once every section took turns)
    cats = list(by_cat)
    queues = [fair_share(by_cat[c]) for c in cats]
    out = []
    while queues:
        for c, q in zip(cats, queues):
            out += [q.pop(0) for _ in range(FOCUS_TURNS if c in FOCUS else 1) if q]
        cats = [c for c, q in zip(cats, queues) if q]
        queues = [q for q in queues if q]
    picked, per_cat, per_store, seen = [], {}, {}, set()
    for d in out:
        if (PER_CATEGORY and per_cat.get(d["category"], 0) >= PER_CATEGORY) or per_store.get(d["store"], 0) >= PER_STORE:
            continue
        same = (d["store"], " ".join(str(d.get("title") or "").lower().split()), d["price"])
        if same in seen:  # one product listed twice by its store (another seller's offer link): one card
            continue
        seen.add(same)
        per_cat[d["category"]] = per_cat.get(d["category"], 0) + 1
        per_store[d["store"]] = per_store.get(d["store"], 0) + 1
        picked.append(d)
    # the card's small chart, only for the picked ones (a trail for every product judged took ~70 MB)
    for hist in db.history_chunks([d["url"] for d in picked], now - HISTORY_DAYS * 86400):
        for d in picked:
            if d["url"] in hist:
                d["hist"] = [[round(p["seen_at"]), p["price"]] for p in hist[d["url"]]]
    for d in picked:
        d.setdefault("hist", [])
    more = _shelf_deals({domain(r["url"]) for r in rows})
    if seen_all is not None:
        seen_all.update(d["url"] for d in more)
    return sorted(picked + more, key=best)


_PC_PART = re.compile(r"\b(?:rtx|gtx|radeon|ssd|nvme|hdd|ddr[345]|motherboard|monitor|graphics?\s+card|processor|router|"
                      r"keyboard|mouse|power\s+supply)\b", re.I)


SHELF_DROPS = 120           # of the smaller stores' real drops per run, and ...
SHELF_CLAIMS = 120          # ... of their own discounts: each is a page to open and a card the page sends
SHELF_EACH = 30             # of each of the two, for one store


def _shelf_category(title: str) -> str | None:
    """The deals page section of a shop's product by its title alone; None when the title doesn't say what it is."""
    kinds = query.kinds_in(title)
    if len(kinds) == 1:
        category = _SHELF_KINDS.get(next(iter(kinds)))
        # a shop's whole list has phone coolers, conference phones and PC bundles with a screen: only a title that
        # surely is a phone, a laptop or a TV goes among them
        if category in ("phones", "tablets", "laptops", "tvs") and not catalog.guess_attrs(title, category):
            return None
        return category
    return "computing" if not kinds and _PC_PART.search(title) else None


def _shelf_deals(read_here: set[str]) -> list[dict]:
    """The smaller stores' deals (app/shelf.py), judged by the GitHub job (shelf_deals): every store in turn, the real
    drops and the stores' own discounts each up to their number. A store the price list reads itself (`read_here`) is
    judged there."""
    try:
        found = [d for d in shelf.deals() if domain(d["url"]) not in read_here]
    except Exception:  # (the file being replaced: this list goes on without it)
        log.exception("deals: the shelf's deals weren't read")
        return []
    return (fair_share([d for d in found if d["kind"] == "drop"])[:SHELF_DROPS]
            + fair_share([d for d in found if d["kind"] != "drop"])[:SHELF_CLAIMS])


def shelf_deals(rows: list[dict], readings: dict[str, list], now: float) -> list[dict]:
    """For the job (scripts/build_shelf.py), which has the time and the memory: the deals among the shelf's products
    (store, title, price, old_price, url) under the same rules as the price list's own (_candidate): a drop by our
    readings, or the store's own discount (mahdy 2027-01-02: under the "store's own discounts" tab), which is left out
    once our readings say the page never asked that "before" price."""
    rows = [{**r, "category": c} for r in rows if (c := _shelf_category(r["title"]))
            and not query.is_accessory(r["title"]) and not pages.said_used(r["title"])]
    prices: dict[str, list[float]] = {}
    for r in rows:
        prices.setdefault(r["category"], []).append(r["price"])
    mid = {c: sorted(v)[len(v) // 2] for c, v in prices.items()}
    made_up = made_up_before([{**r, "was": r.get("old_price")} for r in rows])
    by_store: dict[tuple, list[dict]] = {}
    for r in rows:
        if r["category"] in _CATEGORY_KIND and r["price"] < mid[r["category"]] * ACCESSORY_SHARE:  # (a TV's remote)
            continue
        hist = readings.get(r["url"]) or []
        d = _candidate({**r, "made_up": r["url"] in made_up}, [{"seen_at": t, "price": p, "in_stock": None} for t, p in hist], now)
        if d:
            by_store.setdefault((r["store"], d["kind"]), []).append({**d, "hist": hist})
    return [d for group in by_store.values() for d in shopper_order(group)[:SHELF_EACH]]


def _candidate(r: dict, points: list[dict], now: float) -> dict | None:
    """One price list product as a deal candidate (with how its price moved), or None."""
    held = sure({"price": r["price"], "hist": [[p["seen_at"], p["price"]] for p in points]}, now)
    if held:  # a drop of the last few days we saw ourselves (the 20-hour rule below sees only today's)
        return {**r, "kind": "drop", "was": held["was"], "pct": held["pct"], "sure": True}
    pts = _points([[p["seen_at"], p["price"]] for p in points if p["seen_at"] >= now - HISTORY_DAYS * 86400])
    low = low_before(pts, r["price"], now)
    drop = round((low - r["price"]) / low * 100) if low else 0
    off = (round((r["old_price"] - r["price"]) / r["old_price"] * 100)
           if r.get("old_price") and r["old_price"] > r["price"] else 0)
    if MIN_DROP <= drop <= SURE_MAX:
        return {**r, "kind": "drop", "was": low, "pct": drop}
    if off:
        judged = pricechart.verdict(points, r["price"], r.get("old_price"), now)
        backed = _backed(pts, r["price"], r["old_price"], now)
        if _store_deal(r["price"], r["old_price"], judged, backed) and (backed or not r.get("made_up")):
            # a "before" price this page never asked in 30 days is no deal (stores inflate it)
            return {**r, "kind": "store", "was": r["old_price"], "pct": off,
                    "real": backed and bool(judged and judged["kind"] == "real")}
    return None


def _points(hist: list | None) -> list[tuple[float, float]]:
    """A deal's price readings as (time, price), oldest first."""
    return sorted((float(p[0]), float(p[1])) for p in hist or []
                  if isinstance(p, (list, tuple)) and len(p) == 2 and p[0] and p[1])


def _held(pts: list[tuple[float, float]]) -> bool:
    return len(pts) >= HELD_SEEN and pts[-1][0] - pts[0][0] >= HELD_APART


def asked(pts: list[tuple[float, float]], price: float, was: float | None) -> bool:
    """We saw the page really ask about `was` (within 5%, as in pricechart.verdict), above today's price, for a day or more. A spike of one
    reading is no proof: a misread, or another seller's price for some hours."""
    return bool(was) and _held([p for p in pts if p[1] >= was * pricechart.NEVER_SOLD and p[1] > price * SURE_LEVEL])


def low_before(pts: list[tuple[float, float]], price: float, now: float | None = None) -> float | None:
    """The lowest price we read before the drop to today's price, or None when it isn't a drop we can vouch for
    (pricechart.drop), or too few readings came before it."""
    got = pricechart.drop(pts, price, now)
    return min(p for _, p in got[0]) if got and _held(got[0]) else None


def _backed(pts: list[tuple[float, float]], price: float, was: float | None, now: float | None = None) -> bool:
    """The store's "before" price is one we saw asked, and today's price is a drop from it: not a price it has asked
    for weeks since, nor one dearer than some days ago (live 2026-12-24: 152 "confirmed" cards whose own price history
    said "its usual price" or "it was cheaper")."""
    return asked(pts, price, was) and low_before(pts, price, now) is not None


def settled(d: dict, now: float | None = None) -> dict | None:
    """A listed deal with its "before" price and kind as our own readings back them, or None when nothing makes it a
    deal. A drop's "before" price is the store's only when we saw the page ask it, else the lowest we read before the
    drop; a "drop" our readings don't hold up is only the store's claim, under that claim's rules (UNPROVEN_MAX)."""
    price, was = float(d.get("price") or 0), float(d.get("was") or 0)
    pts = _points(d.get("hist"))
    held = sure(d, now)
    backed = proven(d, now)
    if d.get("in_step") and not held:
        d = {**d, "kind": "store"}
    low = held["was"] if held else low_before(pts, price, now)
    drop = round((low - price) / low * 100) if low else 0
    pct = round((was - price) / was * 100) if was > price else 0
    if d.get("kind") == "drop" and MIN_DROP <= drop <= SURE_MAX:
        if backed and pct <= SURE_MAX:
            return {**d, "pct": pct, "real": True}
        return {**d, "was": low, "was_from": "ours", "pct": drop, "real": True}
    if not pct or pct > SURE_MAX or d.get("was_from") == "ours" or (pct > UNPROVEN_MAX and not backed):
        return None
    return {**d, "kind": "store", "pct": pct, "real": backed and bool(d.get("real")) and d.get("kind") == "store"}


def in_step(rows: list[dict], now: float | None = None) -> list[dict]:
    """The deals with those that dropped in step with the rest of their store (IN_STEP_MIN) as the store's claim only."""
    by_store: dict[str, list[dict]] = {}
    for d in rows:
        if d.get("in_step") or (proven(d, now) and not sure(d, now) and _short(d)):
            by_store.setdefault(d.get("store") or "", []).append(d)
    marked = set()
    for group in by_store.values():
        same = Counter(d["pct"] for d in group).most_common(1)[0]
        if same[1] >= IN_STEP_MIN and same[1] >= len(group) * IN_STEP_SHARE:
            marked |= {id(d) for d in group if d["pct"] == same[0]}
    out = [settled({**d, "in_step": True}, now) if id(d) in marked else d for d in rows]
    return [d for d in out if d]


def _short(d: dict) -> bool:
    """Our readings of the price before today's cover under SURE_DAYS days."""
    before = [t for t, p in _points(d.get("hist")) if p > float(d.get("price") or 0) * SURE_LEVEL]
    return not before or before[-1] - before[0] < SURE_DAYS * 86400


def _store_deal(price: float, old: float, judged: dict | None, backed: bool) -> bool:
    """A store's own discount worth listing: 15% off, or 8% off when that is 1,000 pounds or more (big-ticket things
    rarely go 15% off, and 1,500 pounds off a phone draws shoppers). Never one our history calls fake, and a very big
    one (over UNPROVEN_MAX: "50,000 -> 25,595") only when our own history saw the page ask about that "before" price."""
    off = round((old - price) / old * 100)
    if judged and judged["kind"] == "fake":
        return False
    if not (off >= MIN_STORE_DISCOUNT or (off >= BIG_SAVING_PCT and old - price >= BIG_SAVING)) or off > 70:
        return False
    return off <= UNPROVEN_MAX or backed


MADE_UP_MIN = 8             # products of one store's section needed to tell a formula from chance
MADE_UP_SHARE = 0.7         # of them whose "before" price is the same markup of today's price


def made_up_before(rows: list[dict]) -> set[str]:
    """Addresses of products whose "before" price is worked out from today's price, not a price they were sold at: in
    one store's section most "before" prices are the same markup, rounded up (live 2026-12-23: 45 of a store's 49
    phones at today's price x 1.2 up to the next hundred, 19,490 -> 23,400). `rows`: price, was, store, category, url.
    A real sale is left alone: there today's price is a whole % off the "before" one, so such products never count."""
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        if r.get("price") and (r.get("was") or 0) > r["price"]:
            groups.setdefault((r.get("store"), r.get("category")), []).append(r)
    out: set[str] = set()
    for group in groups.values():
        if len(group) < MADE_UP_MIN:
            continue
        fits: dict[tuple, set[str]] = {}
        for r in group:
            price, was = float(r["price"]), float(r["was"])
            if abs(was * (1 - round((was - price) / was * 100) / 100) - price) <= 1:  # a whole % off: a real sale's sum
                continue
            for step in (10, 50, 100):
                if was % step or step > price * 0.02:  # (coarse rounding of a small price fits any markup)
                    continue
                # the markups (in whole %) that round up to this "before" price
                for up in range(math.floor((was - step) / price * 100 + 1e-6) + 1, math.floor(was / price * 100 + 1e-6) + 1):
                    fits.setdefault((up, step), set()).add(r["url"])
        best = max(fits.values(), key=len, default=set())
        if len(best) >= MADE_UP_MIN and len(best) >= len(group) * MADE_UP_SHARE:
            out |= best
    return out


def fair_share(found: list[dict]) -> list[dict]:
    """The best deals of every store in turn (each store's own order kept), so the checks of a run aren't all spent
    on the stores with the most products: a smaller store's real deals reach the page too."""
    by_store: dict[str, list[dict]] = {}
    for d in found:
        by_store.setdefault(d["store"], []).append(d)
    out, queues = [], list(by_store.values())
    while queues:
        out += [q.pop(0) for q in queues]
        queues = [q for q in queues if q]
    return out


ACCESSORY = "accessories"
ACCESSORY_SHARE = 0.15      # far under the usual price of its category: a case, a bag, a stand, not the product


def _accessories_apart(rows: list[dict]) -> list[dict]:
    """A store's search for "washing machine" also lists washer bags and covers. Shoppers browsing washers don't want
    those, so anything priced far under its category's middle price goes under accessories instead."""
    by_cat: dict[str, list[float]] = {}
    for r in rows:
        conf = catalog.CATEGORIES.get(r["category"], {})
        if not conf.get("broad") and not conf.get("mixed"):  # one kind of product at one kind of price
            by_cat.setdefault(r["category"], []).append(r["price"])
    mid = {c: sorted(v)[len(v) // 2] for c, v in by_cat.items() if len(v) >= 10}
    out = []
    for r in rows:
        if r["category"] in mid and r["price"] < mid[r["category"]] * ACCESSORY_SHARE:
            r = {**r, "category": ACCESSORY}
        elif catalog.CATEGORIES.get(r["category"], {}).get("broad"):
            # a water heater read from a store's "home" offers is shown with the water heaters: a shopper who picks
            # "سخانات" expects every heater deal there. Only when the title names one kind of product, and not at a
            # price far under that kind's usual one (a TV remote names "TV" too)
            kinds = query.kinds_in(r.get("title") or "")
            home = KIND_CATEGORY.get(next(iter(kinds))) if len(kinds) == 1 else None
            if home and home in mid and r["price"] >= mid[home] * ACCESSORY_SHARE:
                r = {**r, "category": home}
        out.append(r)
    return out


# the kinds of products (query.KIND_WORDS) that have their own category on the deals page
KIND_CATEGORY = {"tv": "tvs", "refrigerator": "fridges", "washing machine": "washers", "air conditioner": "acs",
                 "microwave": "microwaves", "water heater": "heaters", "cooker": "cookers", "vacuum": "vacuums",
                 "air fryer": "airfryers", "tablet": "tablets", "phone": "phones", "laptop": "laptops",
                 "earbuds": "headphones", "watch": "smartwatches", "perfume": "perfumes",
                 "shoes": "shoes"}
_SHELF_KINDS = {"fan": "home", "iron": "home", "blender": "home", "speaker": "electronics", "camera": "electronics",
                "printer": "computing", "cream": "skincare", "cleanser": "skincare", "serum": "skincare",
                "toner": "skincare", "shampoo": "haircare", "freezer": "fridges"} | KIND_CATEGORY


async def build() -> dict:
    """Opens the best candidates on their store pages and keeps those still at (or under) that price."""
    # the candidates in the page's order (every category in turn, phones first): ordered by % alone, the 800 checks
    # went to fashion and beauty and not one phone was checked (live 2026-11-28 night: 0 phones, 86 fashion)
    listed: set[str] = set()
    # the database and every title read: in a worker thread, never on the event loop (seconds of CPU on the free
    # server: the health check fails while the loop is held, see pages.build)
    every = await asyncio.to_thread(_ordered_candidates, listed)
    found = every[:CHECK]
    # no picture given: the product page opened for the check gives its own (a list page's can be broken or old)
    picks = [Product(store=d["store"], title=d["title"], price=d["price"], url=d["url"], image=None,
                     old_price=d.get("old_price"), trusted=True, trust_score=100) for d in found]
    by_url = {d["url"]: d for d in found}
    async with _BUSY:
        shown, unchecked, gone = await _open(picks)
        deals, carried, before = await asyncio.to_thread(_confirmed, shown, by_url, every, picks, unchecked, listed)
        payload = {"checked_at": time.time(), "deals": deals, "candidates": len(found), "sold_out": gone,
                   "unchecked": len(unchecked), "carried": len(carried),
                   "by_store": _by_store(found, deals, unchecked)}
        if _replaces(deals, before):
            await asyncio.to_thread(_save, payload)
        else:  # this run failed or came out thin (stores not answering, the server restarted...): the shown list stays
            payload["kept_shown"] = len(before.get("deals") or [])
            log.warning("deals: only %d confirmed this run, the shown list of %d stays", len(deals), payload["kept_shown"])
    try:  # codes the stores print on the product pages just opened (/coupons)
        payload["page_codes"] = await asyncio.to_thread(coupons.save_noted)
    except Exception as e:
        log.warning("deals: page codes not saved: %s", type(e).__name__)
    log.info("deals: %d of %d candidates checked on their page (%d sold out)", len(deals), len(found), gone)
    return payload


def _ordered_candidates(listed: set[str]) -> list[dict]:
    """The candidates in the page's order, the drops we saw ourselves first (shoes and cosmetics first among them):
    the real deals section must not lose them to the CHECK cap."""
    every = shopper_order(candidates(None, listed))
    return ([d for d in every if d.get("sure") and focus(d)] + [d for d in every if d.get("sure") and not focus(d)]
            + [d for d in every if not d.get("sure")])


def _confirmed(shown: list[Product], by_url: dict, every: list[dict], picks: list[Product], unchecked: list[dict],
               listed: set[str]) -> tuple[list[dict], list[dict], dict]:
    """The new list from the pages just opened, with the shown list's deals this run said nothing new about:
    (deals, carried, the saved list before). CPU and database work: run in a worker thread."""
    deals = []
    for p in shown:
        d = by_url[p.url]
        if p.price > d["price"] + 1:  # dearer than when we listed it: not a deal any more
            continue
        # the crossed-out price is the store's own (what its page shows next to today's price), never our
        # history's: amazon.eg showed 25,011 for a TV we listed "was 25,894" (live 2026-12-02). A drop the
        # store shows no "before" price for has no crossed-out price: the card says our lowest in 30 days (as for a
        # drop whose store price we never saw asked: settled)
        store_was = p.old_price if p.old_price and p.old_price > p.price else None
        if d["kind"] == "store" and not store_was:  # its page no longer shows the discount
            continue
        was = store_was or d["was"]
        if was <= p.price:
            continue
        about = _attrs(d)
        key = pages.product_key(about, d["title"], pages.section(d["category"], about) or d["category"])
        deal = settled({"pkey": key[0] if key else None, "title": tidy_title(p.title), "store": p.store, "url": p.url,
                        "image": _secure(p.image) or _secure(d["image"]), "price": p.price, "was": was,
                        "was_from": "store" if store_was else "ours",
                        "pct": round((was - p.price) / was * 100), "kind": d["kind"], "category": d["category"],
                        "checked_at": p.checked_at, "hist": d.get("hist") or [],
                        "real": d["kind"] == "drop" or bool(d.get("real")),
                        "brand": about.get("brand"), "kind_ar": about.get("kind_ar")})
        if deal:
            deals.append(deal)
    before = _saved()
    carried = _carried(before, deals, unchecked, {d["url"] for d in every[CHECK:]}, {p.url for p in picks}, listed)
    deals = shopper_order(one_per_product(in_step(deals + carried)))
    return deals, carried, before


def _carried(before: dict, new: list[dict], unchecked: list[dict], not_opened: set[str], opened: set[str],
             listed: set[str]) -> list[dict]:
    """The shown list's deals that this run couldn't say anything new about, kept with their last check (until
    SHOW_HOURS, and the 6-hourly refresh opens them again): a page that didn't answer this time, a deal past this
    run's CHECK places, or one whose store's category pages weren't read in the last day. A run used to replace the
    whole list, so a store whose pages were slow that night (Kimo Store: 72 of 72 unanswered, then 71 of 73 shown the
    next run; Amazon 43 one run, 262 the next, live 2026-12-03..08) vanished from /deals for half a day. A deal
    whose page answered with a dearer price, sold out or without the discount, or one the price list now prices
    out of being a deal, is not kept."""
    now = time.time()
    have = {d["url"] for d in new}
    waiting = {u["url"] for u in unchecked}
    out = []
    for d in _timed(before):
        url = d.get("url")
        if not url or url in have or not _fresh(d, now) or (d := settled(d, now)) is None:
            continue
        if url in waiting or url in not_opened or (url not in opened and url not in listed):
            out.append(d)
    return out


RETRY_AFTER = 3600          # seconds between refresh attempts of a list nothing confirmed
_TRIED = {"at": 0.0}
_BUSY = asyncio.Lock()  # one check of the list at a time (a refresh and a new list would write over each other)


def _saved() -> dict:
    """The saved list as it was saved (shown or not), or {}."""
    return db.cached_search(db.cache_key(KEY, market.current().code), 30 * 86400) or {}


def _save(payload: dict) -> None:
    db.save_search(db.cache_key(KEY, market.current().code), market.current().code, payload)
    if kept := KEPT.get(market.current().code):
        kept["stale"] = True  # the next visitor reads the new list (the old one stays only if the database is busy)


# The shown list as last read from the database, per market: {"got": current(), "at": time read, "stale": a newer list
# was saved since}. The database is one connection behind a lock that a heavy job can hold for a minute and more:
# /deals waited up to 90 s on it, then showed "no deals" (mahdy 2026-12-14). Visitors get this copy instead of waiting.
KEPT: dict[str, dict] = {}


def remember(got: dict) -> dict:
    """Keeps a list just read from the database (current()) for the next visitors."""
    KEPT[market.current().code] = {"got": got, "at": time.time(), "stale": False}
    return got


def kept() -> dict | None:
    """The kept copy of the shown list ({"got", "at", "stale"}), or None before the first read."""
    return KEPT.get(market.current().code)


def still_shown(got: dict, now: float | None = None) -> dict:
    """A kept list as it may be shown now: a deal whose check got older than SHOW_HOURS meanwhile is left out."""
    now = now or time.time()
    return {**got, "deals": [d for d in got.get("deals") or [] if _fresh(d, now)]}


def _fresh(d: dict, now: float) -> bool:
    """Its price was confirmed on its page within SHOW_HOURS."""
    return now - (d.get("checked_at") or 0) < SHOW_HOURS * 3600


def _timed(saved: dict) -> list[dict]:
    """The saved list's deals, each with its own check time (a deal saved without one: the list's)."""
    return [{**d, "checked_at": d.get("checked_at") or saved.get("checked_at")} for d in saved.get("deals") or []]


def _replaces(new: list[dict], before: dict) -> bool:
    """A new list replaces the saved one unless it's empty or far thinner than what's still being shown."""
    now = time.time()
    shown = [d for d in _timed(before) if _fresh(d, now)]
    if not new:
        return not shown
    return len(new) >= len(shown) * KEEP_SHOWN_UNDER


async def refresh(force: bool = False) -> dict:
    """Opens the shown list's pages again (no LLM, no category pages): a deal still at (or under) its price stays with
    the new check time, a dearer or sold-out one goes, one whose page didn't answer keeps its last check (until
    SHOW_HOURS). Nothing is saved when nothing was confirmed. Skipped while the list is fresh or another check runs."""
    if _BUSY.locked():
        return {"skipped": "busy"}
    async with _BUSY:
        saved = await asyncio.to_thread(_saved)
        now = time.time()
        rows = [d for d in _timed(saved) if _fresh(d, now)]
        if not rows:
            return {"skipped": "no list"}
        if not force and now - (saved.get("checked_at") or 0) < REFRESH_HOURS * 3600:
            return {"skipped": "fresh"}
        if not force and now - _TRIED["at"] < RETRY_AFTER:  # tried lately and nothing answered: not on every visit
            return {"skipped": "tried lately"}
        _TRIED["at"] = now
        picks = [Product(store=d["store"], title=d["title"], price=d["price"], url=d["url"], image=None,
                         old_price=d.get("was") if d.get("was_from") != "ours" else None, trusted=True,
                         trust_score=100) for d in rows]
        shown, unchecked, gone = await _open(picks)
        got = {p.url: p for p in shown}
        waiting = {u["url"] for u in unchecked}
        keep = []
        for d in rows:
            if (p := got.get(d["url"])) is not None:
                if p.price > d["price"] + 1:  # dearer now: no longer this deal
                    continue
                # a picture we saved (main.keep_deal_pictures) stays: the page's picture can change from one
                # check to the next (another size, a placeholder), and a card whose picture changed went blank
                image = d.get("image") if d.get("pic") else _secure(p.image) or d.get("image")
                keep.append({**d, "price": p.price, "pct": round((d["was"] - p.price) / d["was"] * 100),
                             "checked_at": p.checked_at or now, "image": image})
            elif d["url"] in waiting:  # its page didn't answer this time: the last check stands (and is shown)
                keep.append(d)
        out = {"confirmed": len(got), "unanswered": len(waiting & {d["url"] for d in keep}),
               "dropped": len(rows) - len(keep), "sold_out": gone}
        if not got:  # nothing confirmed (stores down, the check failed): the list stays as it was
            log.warning("deals refresh: no page confirmed, the list stays")
            return out | {"deals": len(rows), "saved": False}
        await asyncio.to_thread(lambda: _save({**saved, "checked_at": now, "deals": shopper_order(keep), "refreshed": True}))
        log.info("deals refresh: %d confirmed, %d kept unanswered, %d dropped", len(got), out["unanswered"], out["dropped"])
        return out | {"deals": len(keep), "saved": True}


async def set_pictures(pics: dict[str, str]) -> int:
    """The saved list's cards get these pictures (product page address: picture address), each one we saved a copy
    of (`pic`: the page shows our copy first). Returns how many cards changed."""
    async with _BUSY:  # not in the middle of a check that writes the list
        saved = await asyncio.to_thread(_saved)
        rows = saved.get("deals") or []
        changed = 0
        for d in rows:
            img = pics.get(d.get("url"))
            if img and (d.get("image") != img or not d.get("pic")):
                d["image"], d["pic"] = img, True
                changed += 1
        if changed:
            await asyncio.to_thread(_save, {**saved, "deals": rows})
        return changed


async def _open(picks: list[Product]) -> tuple[list[Product], list[dict], int]:
    """Opens these offers on their store pages a few at a time (no LLM): (confirmed, unanswered, sold out)."""
    shown, unchecked, gone = [], [], 0
    tried: dict[str, list[int]] = {}  # store: [pages opened, prices confirmed]
    queue = list(picks)
    while queue:  # a few at a time: each batch gets the agent's full time to check its pages
        batch, rest, per = [], [], {}
        for p in queue:
            t = tried.get(p.store, [0, 0])
            if t[0] >= GIVE_UP_AFTER and not t[1]:  # this store isn't answering today: stop knocking
                unchecked.append({"store": p.store, "title": p.title, "url": p.url})
            elif len(batch) < BATCH and per.get(p.store, 0) < PER_STORE_BATCH:
                per[p.store] = per.get(p.store, 0) + 1
                batch.append(p)
            else:
                rest.append(p)
        queue = rest
        if not batch:
            break
        got = await agent.checked_only(batch, patient=True, use_llm=False)
        shown += got[0]
        unchecked += got[1]
        gone += got[2]
        for p in batch:
            t = tried.setdefault(p.store, [0, 0])
            t[0] += 1
        for p in got[0]:
            tried[p.store][1] += 1
    return shown, unchecked, gone


def _by_store(found: list[dict], deals: list[dict], unchecked: list[dict]) -> dict:
    """Per store: candidates opened, deals shown, pages that didn't confirm the price (to see a store that stopped
    answering, or one whose pages we can't read, without guessing)."""
    out: dict[str, dict] = {}
    for key, rows in (("candidates", found), ("deals", deals), ("unchecked", unchecked)):
        for d in rows:
            out.setdefault(d.get("store") or "?", {"candidates": 0, "deals": 0, "unchecked": 0})[key] += 1
    return out


def _secure(image: str | None) -> str | None:
    """Pictures over https only: the page is https, so a browser blocks an http:// picture (Shopify's og:image is
    often http://), and the card would show none."""
    if not image or extract.site_wide_image(image):  # the store's logo isn't the product's picture
        return None
    return "https://" + image[len("http://"):] if image.startswith("http://") else image


def current() -> dict:
    """The latest checked list, if it's recent enough to show (in the shopper's order: a list made before that
    order existed is put in it too)."""
    got = db.cached_search(db.cache_key(KEY, market.current().code), SHOW_HOURS * 3600)
    if not got:
        return {"checked_at": None, "deals": []}
    now = time.time()
    # (settled: a list made before today's rules is held to them too)
    rows = [{**s, "title": tidy_title(s.get("title") or "")} for d in _timed(got)
            if _fresh(d, now) and (s := settled(d, now))]
    rows = in_step(rows, now)
    made_up = made_up_before([d for d in rows if d.get("kind") == "store"])  # (a list made before this rule too)
    rows = [d for d in rows if d["url"] not in made_up or proven(d, now)]
    return {**got, "deals": shopper_order(one_per_product(rows))}


def proven(d: dict, now: float | None = None) -> bool:
    """We measured this deal ourselves: the page really asked its "before" price, for a day or more, and today's is a
    drop from it (_backed). Only these get the big "-N%" badge, a crossed-out price and a place in alerts; the rest are the store's
    own claim and say so."""
    return not d.get("in_step") and _backed(_points(d.get("hist")), float(d.get("price") or 0), d.get("was"), now)


def sure(d: dict, now: float | None = None) -> dict | None:
    """{"was", "pct", "since", "dropped", "seen"} when this deal is one we are sure of (see SURE_DROP): `was` is the
    lowest price we read on this same page in the 30 days before the drop, `since` our first reading of it, `dropped`
    when we first read today's price, `seen` how many readings back it. None otherwise."""
    price = float(d.get("price") or 0)
    pts = _points(d.get("hist"))
    if not price or not pts:
        return None
    now = now or time.time()
    got = pricechart.drop(pts, price, now)
    if not got or now - got[1] > SURE_RECENT_DAYS * 86400:
        return None
    before, dropped = got  # the 30 days of history (and the price that held when they began)
    if len(before) < SURE_SEEN or dropped - before[0][0] < SURE_DAYS * 86400:
        return None
    was = min(p for _, p in before)
    pct = round((was - price) / was * 100)
    if not SURE_DROP <= pct <= SURE_MAX:
        return None
    return {"was": was, "pct": pct, "since": pts[0][0], "dropped": dropped, "seen": len(before)}


def focus(d: dict) -> bool:
    """Shoes and cosmetics: first in the real deals section (mahdy 2026-12-11)."""
    return (d.get("category") or "") in FOCUS or "shoes" in query.kinds_in(d.get("title") or "")


def sure_first(rows: list[dict]) -> list[dict]:
    """The page's order with the deals we are sure of first (shoes and cosmetics first among them), then the other
    discounts we measured ourselves, and the stores' own claims after all of them: once we count fewer measured
    deals than claims, a claim must still never come before one (mahdy 2026-12-24)."""
    held = [d for d in rows if sure(d)]
    ids = {id(d) for d in held}
    rest = [(d, proven(d)) for d in rows if id(d) not in ids]
    return ([d for d in held if focus(d)] + [d for d in held if not focus(d)]
            + [d for d, ours in rest if ours] + [d for d, ours in rest if not ours])


# What a shopper sees first. Sorting by the biggest % put a 609-pound baby cardigan, a 22-pound pencil and batteries
# at the top, and the phones far down (live 2026-11-28). Shoppers come for phones, TVs and appliances first (our
# market report), and judge a deal by what it saves them too. So the page goes through the categories in their
# order (catalog.CATEGORIES: phones, TVs, washers, fridges, ACs, laptops..., then beauty, then the broad sections),
# one deal of each in turn, each category's best first; deals that save under MIN_SAVING pounds come after all those.
MIN_SAVING = 100


_CATEGORY_KIND = {c: k for k, c in KIND_CATEGORY.items()}


def _value(d: dict) -> float:
    """How good a deal is inside its category: the % off, weighed by the pounds it saves; our own history's proof
    (a real drop) counts more than a store's word. In a category of one kind, a product that names another kind
    (a subwoofer or a TV remote among the TVs, a washer bag among the washers) comes after its real products."""
    save = max(0.0, (d.get("was") or 0) - (d.get("price") or 0))
    proof = 1.25 if d.get("kind") == "drop" or d.get("real") else 1.0
    value = (d.get("pct") or 0) * math.log10(save + 10) * proof
    own = _CATEGORY_KIND.get(d.get("category") or "")
    if own:
        named = query.kinds_in(d.get("title") or "")
        if own in named:
            value *= 1.5
        elif named:
            value *= 0.3
    return value


def shopper_order(rows: list[dict]) -> list[dict]:
    order = {c: i for i, c in enumerate(catalog.CATEGORIES)}
    out = []
    for worth in (True, False):
        by_cat: dict[str, list[dict]] = {}
        for d in rows:
            if ((d.get("was") or 0) - (d.get("price") or 0) >= MIN_SAVING) == worth:
                by_cat.setdefault(d.get("category") or "", []).append(d)
        # each category's best first, its stores in turn (Amazon's many drops don't hide a smaller store's)
        queues = [fair_share(sorted(by_cat[c], key=_value, reverse=True))
                  for c in sorted(by_cat, key=lambda c: (order.get(c, len(order)), c))]
        cats = sorted(by_cat, key=lambda c: (order.get(c, len(order)), c))
        broad = [_broad(c) for c in cats]
        turn = 0
        while queues:
            # the broad sections (grocery, car, gaming, fashion...) wait FOCUS_ROUNDS turns: sushi vinegar, a gearbox
            # keychain and an Xbox 360 adapter were among the first 25 cards (live 2026-12-02), each the best of its
            # section's first turn
            late = turn < FOCUS_ROUNDS and any(not b for b, q in zip(broad, queues) if q)
            for c, b, q in zip(cats, broad, queues):
                if q and not (late and b):
                    # shoes and cosmetics get FOCUS_TURNS places a turn: more of them checked and shown (mahdy)
                    out += [q.pop(0) for _ in range(FOCUS_TURNS if c in FOCUS else 1) if q]
            cats = [c for c, q in zip(cats, queues) if q]
            broad = [b for b, q in zip(broad, queues) if q]
            queues = [q for q in queues if q]
            turn += 1
    return out


FOCUS_ROUNDS = 3


def _broad(category: str) -> bool:
    return category == ACCESSORY or bool(catalog.CATEGORIES.get(category, {}).get("broad"))


def one_per_product(rows: list[dict]) -> list[dict]:
    """One card per product of a store: the same phone in gold and in black at one price ("Infinix Smart 10 ...
    TWILIGHT Gold" / "... Sleek Black"), or the same product read from two of the store's sections, is one deal.
    Same store, same price, titles the same but for colour words and a few letters of a colour code; a size or
    storage word that differs (128GB / 256GB, 50 / 80 liter) keeps both."""
    kept: list[dict] = []
    groups: dict[tuple, list[str]] = {}
    for d in rows:
        title = d.get("title") or ""
        key = (d.get("store"), round(float(d.get("price") or 0)))
        if any(query.same_item(title, other) for other in groups.get(key, [])):
            continue
        groups.setdefault(key, []).append(title)
        kept.append(d)
    return cheapest_store(kept)


def cheapest_store(rows: list[dict]) -> list[dict]:
    """One card per product across the stores: the one at the lowest price (mahdy 2026-12-08: the same phone on
    Jumia and on Amazon is Jumia's deal when Jumia's price is lower, even when Amazon's % off is bigger: a shopper
    wants the cheapest place to buy it). The same product is the same product page key (pages.product_key: brand,
    line, size from the price list's reading of its title) or, for a deal without one, the same name in the same
    section, strictly: the same words but for colour words, or the same long model code with no size that differs
    (query.same_item's "most words shared" called "iPhone 16 Pro" and "iPhone 16 Pro Max" one product, and across
    stores at different prices the dearer model would be hidden). The page's order is kept."""
    by_price = sorted(range(len(rows)), key=lambda i: float(rows[i].get("price") or 0))
    keys: set[str] = set()
    words_seen: set[tuple] = set()          # (section, the name's words): the same name
    codes_seen: dict[tuple, list] = {}      # (section, model code): the names that carry it
    keep: set[int] = set()
    for i in by_price:  # each name read once: the page asks for this list on every visit
        d = rows[i]
        key, title, cat = d.get("pkey"), d.get("title") or "", d.get("category") or ""
        words = frozenset(query.title_words(title))
        codes = query.model_codes(title)
        if key and key in keys:
            continue
        if words and (cat, words) in words_seen:
            continue
        if any(not query._other_size(words, other) for c in codes for other in codes_seen.get((cat, c), [])):
            continue
        if key:
            keys.add(key)
        words_seen.add((cat, words))
        for c in codes:
            codes_seen.setdefault((cat, c), []).append(words)
        keep.add(i)
    return [d for i, d in enumerate(rows) if i in keep]


def tidy_title(title: str) -> str:
    """A store page's name with the brand written twice ("Eveready Eveready Black C Batteries"), or once whole and
    once cut ("L'Oreal Paris eal Paris Infaillible ..."): the brand once. Spaces before commas closed up."""
    words = " ".join((title or "").split()).split(" ")
    for n in (3, 2, 1):  # "X Y X Y rest" -> "X Y rest"
        if len(words) > 2 * n and [w.lower() for w in words[:n]] == [w.lower() for w in words[n:2 * n]]:
            words = words[:n] + words[2 * n:]
            break
    for n in (3, 2, 1):  # "L'Oreal Paris eal Paris" -> "L'Oreal Paris"
        head = words[:n]
        for k in range(2, n + 1):
            frag = words[n:n + k]
            if (len(frag) == k and frag[1:] == head[n - k + 1:] and len(frag[0]) >= 2
                    and head[n - k].lower() != frag[0].lower() and head[n - k].lower().endswith(frag[0].lower())):
                words = head + words[n + k:]
                break
        else:
            continue
        break
    return re.sub(r"\s+,", ",", " ".join(words)).strip()


def category_name(key: str) -> str:
    if key == ACCESSORY:
        return "إكسسوارات"
    return catalog.CATEGORIES.get(key, {}).get("ar", key)


def _attrs(d: dict) -> dict:
    """What the price list's title reading (catalog.understand, done once per product) knows about it: brand, kind."""
    try:
        got = json.loads(d.get("attrs") or "{}")
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


# The filters inside a category (brand, kind of product) and the search box of the deals page: all from what we
# already know about each product (its title, and the brand/kind read once when it entered the price list), with no
# LLM call when the page is shown.
_NOT_BRANDS = {"the", "new", "original", "set", "pack", "for", "with", "and", "men", "women", "kids", "baby", "mini",
               "pro", "max", "plus", "smart", "portable", "wireless", "digital", "electric", "classic", "premium"}
_KIND_AR = {k: next((w for w in words if re.search(r"[\u0600-\u06ff]", w)), k) for k, words in query.KIND_WORDS.items()}
_KIND_AR.update({"tv": "شاشات", "refrigerator": "تلاجات", "washing machine": "غسالات", "phone": "موبايلات",
                 "laptop": "لابتوبات", "earbuds": "سماعات", "watch": "ساعات", "perfume": "برفانات",
                 "body splash": "بودي سبلاش", "cream": "كريمات ولوشن", "air conditioner": "تكييفات"})

_LINES = {"iphone": "Apple", "redmi": "Xiaomi", "poco": "Xiaomi", "soundcore": "Anker", "lg": "LG", "hp": "HP",
          "tcl": "TCL", "jbl": "JBL", "msi": "MSI", "ysl": "YSL", "loreal": "L'Oreal", "oneplus": "OnePlus"}


def _first_word(title: str) -> str:
    w = (title or "").split()[:1]
    w = re.sub(r"[^\w&'-]", "", w[0]).strip("-'") if w else ""
    return w if len(w) >= 2 and re.fullmatch(r"[A-Za-z][A-Za-z&'-]*", w) and w.lower() not in _NOT_BRANDS else ""


def facets(rows: list[dict]) -> list[dict]:
    """Each deal's brand and kind of product for the page's filters: [{"brand", "brand_name", "kind", "kind_name"}].
    The brand: the one read with the title, else a brand we know named in the title, else the title's first word
    when other deals start with it too ("Fabyo Men Winter Jacket", "Fabyo Kids Jacket")."""
    firsts: dict[str, int] = {}
    for d in rows:
        if w := _first_word(d.get("title", "")).lower():
            firsts[w] = firsts.get(w, 0) + 1
    out = []
    for d in rows:
        title = d.get("title") or ""
        brand = str(d.get("brand") or "").strip()
        if not brand:
            named = [b for b in query.BRANDS if query.names_brand(title, b)]
            low = query._folded(title)
            named.sort(key=lambda b: (low.find(b.replace("-", " ")) % 10_000, b))  # the one written first
            brand = _LINES.get(named[0], named[0].replace("-", " ").title()) if named else ""
        if not brand and firsts.get((w := _first_word(title)).lower(), 0) >= 2:
            brand = w if not w.isupper() or len(w) <= 4 else w.title()
        kinds = sorted(query.kinds_in(title))
        kind_name = _KIND_AR.get(kinds[0], "") if len(kinds) == 1 else ""
        kind_name = kind_name or str(d.get("kind_ar") or "").strip()
        out.append({"brand": _key(brand), "brand_name": brand[:30], "kind": _key(kind_name), "kind_name": kind_name[:30]})
    return out


def _key(text: str) -> str:
    return re.sub(r"\s+", " ", query._folded(text)).strip()


_SYNONYMS: dict[str, set[str]] = {}
for _ar, _en in list(query.AR_WORDS.items()) + list(query.AR_PHRASES.items()):
    if not re.search(r"[\u0600-\u06ff]", _en):  # an Arabic word -> the English word store titles use
        _SYNONYMS.setdefault(query._folded(_en).replace("-", " "), set()).add(query._folded(_ar))
for _en, _aliases in query.BRAND_ALIASES.items():
    for _a in _aliases:
        _SYNONYMS.setdefault(query._folded(_a), set()).update(_SYNONYMS.get(query._folded(_en).replace("-", " "), ()))

# Arabic kind words that are really a brand's product line ("ايفون" is a phone, but only Apple's)
_NAMES = {query._folded(ar) for ar, en in query.AR_WORDS.items() if en in query.BRANDS | {"iphone", "ipad", "airpods"}}


def search_text(d: dict, facet: dict, category: str) -> str:
    """The words the search box matches a deal by, folded like the box folds what's typed (أ->ا, ة->ه): its title,
    brand, kind and category, and the Arabic words shoppers write for the English words of its title ("سامسونج" finds
    "Samsung Galaxy A56", "غسالة" finds "Washing Machine")."""
    title = query._folded(d.get("title") or "")
    words = re.findall(r"[a-z0-9\u0600-\u06ff]+", title.replace("'", ""))
    grams = set(words) | {" ".join(words[i:i + 2]) for i in range(len(words) - 1)}
    extra = {ar for g in grams for ar in _SYNONYMS.get(g, ())}
    extra |= {query._folded(w) for k in query.kinds_in(title) for w in query.KIND_WORDS[k]
              if re.search(r"[\u0600-\u06ff]", w) and query._folded(w) not in _NAMES}
    parts = [title, facet["brand"], facet["kind"], query._folded(category), " ".join(sorted(extra))]
    return " ".join(p for p in parts if p)[:600]


# The home page's strip of the strongest confirmed discounts (Instinct 2026-12-24: the deals we measured ourselves are
# our strongest thing and the home page only had a button to /deals). Only what the /deals page counts as confirmed
# (sure / proven, the same rule, not changed here), never a store's claim; one store or section never fills it.
TOP_SHOWN = 6   # cards in the strip (few: our server's monthly bandwidth is small)
TOP_LEAST = 4   # fewer confirmed deals than this: no strip at all (two lonely cards look like a broken page)
TOP_PER_STORE = 2  # at most this many cards of one store (and of one section)
TOP_MIN_PCT = 10   # a 5% drop is real but no "strongest discount"


def top(rows: list[dict], now: float | None = None, n: int = TOP_SHOWN, least: int = TOP_LEAST) -> list[dict]:
    """The strongest confirmed deals for the home page, as the /deals page shows them (a real deal 💯 carries the price
    we saw ourselves as "before"). Worth a shopper's look: it saves MIN_SAVING pounds or more. Strongest by _value (the %
    off weighed by the pounds saved) and TOP_MIN_PCT or more off, strongest first; the first round takes one per store and
    per section (the narrow sections before the broad ones), the next rounds up to TOP_PER_STORE of each. [] when
    fewer than `least` are worth showing."""
    now = now or time.time()
    picked: list[dict] = []
    for d in rows:
        held = sure(d, now)
        if held:
            d = {**d, "was": held["was"], "pct": held["pct"], "was_from": "seen"}
        elif not proven(d, now):
            continue
        if (d.get("was") or 0) - (d.get("price") or 0) < MIN_SAVING or not TOP_MIN_PCT <= (d.get("pct") or 0) <= SURE_MAX:
            continue
        picked.append(d)
    picked.sort(key=_value, reverse=True)
    out: list[dict] = []
    stores: dict[str, int] = {}
    cats: dict[str, int] = {}

    def where(d: dict) -> str:
        return coupons.domain_of(d.get("url") or "") or str(d.get("store") or "")
    for most, narrow in ((1, True), (1, False), (TOP_PER_STORE, False)):
        for d in picked:
            if len(out) >= n:
                break
            s, c = where(d), d.get("category") or ""
            if (any(d is o for o in out) or (narrow and _broad(c))
                    or stores.get(s, 0) >= most or cats.get(c, 0) >= most):
                continue
            out.append(d)
            stores[s] = stores.get(s, 0) + 1
            cats[c] = cats.get(c, 0) + 1
    out.sort(key=_value, reverse=True)
    return out if len(out) >= least else []
