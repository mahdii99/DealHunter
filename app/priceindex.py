"""Price index pages ("أسعار شاشات 55 بوصة في مصر", "أسعار موبايلات سامسونج في مصر"): one page per section of the
product pages (app/pages.py), per brand in a section and per size in a section, for shoppers who search Google for a
kind of product, not one model.

Each page is made from what the site already knows, with no LLM call:
- the prices are the product pages' offers checked on their store page recently (pages.fresh_offers): the price
  accuracy rule holds, a price we didn't see on the store page is never shown or counted;
- the trend is each product's own price history (db.histories of its offers' store pages): its cheapest price now
  against the cheapest it asked DAYS days ago. A product with less than MIN_DAYS of history has no trend, and a page
  says nothing about the trend until TREND_MIN products have one (an honest "we don't know yet", never a guess);
- "اشتري ولا استنى" follows from that trend and from how many products are at their lowest price of the window.

A page needs MIN_PRODUCTS products (a thin page helps no shopper and Google doesn't like it). Everything here is
general: the sizes are read from the product names with their units (inch, GB, kg, HP, liter, foot), the brands are
the product pages' own brands, whatever the section.
"""
import re
import statistics
import time

from . import pages, pricechart, specsheet

DAYS = 30            # the trend compares now with this many days ago
MIN_DAYS = 14        # a product whose history is shorter has no trend
MIN_PRODUCTS = 3     # an index page needs at least this many products with a checked price
TREND_MIN = 3        # ... and this many with a trend before it says anything about the trend
FLAT = 0.03          # a middle change under 3% either way is "steady"
AT_LOW = 0.01        # a price within 1% of its lowest in the window is "at its lowest"
SANE = (0.5, 2.0)    # a product whose price moved further than this is another product under the same page (skipped)

# size words in a product name: (pattern, slug unit, Arabic unit). The first that matches is the product's size
_SIZES = [
    (re.compile(r"(?<![\d.])(\d{2,3})\s*(?:inch(?:es)?|in\b|\"|”|بوصة)", re.I), "inch", "بوصة"),
    (re.compile(r"\b(\d{1,2}(?:\.\d)?)\s*(?:kg|كيلو)\b", re.I), "kg", "كيلو"),
    (re.compile(r"\b(\d(?:\.\d{1,2})?)\s*(?:hp|حصان)\b", re.I), "hp", "حصان"),
    (re.compile(r"\b(\d{1,2})\s*(?:ft|feet|foot|قدم)\b", re.I), "ft", "قدم"),
    (re.compile(r"\b(\d{2,4})\s*(?:l|liters?|litres?|لتر)\b", re.I), "l", "لتر"),
    (re.compile(r"\b(\d{1,2})\s*tb\b(?!\s*(?:ram|ddr))", re.I), "tb", "تيرا"),
    (re.compile(r"\b(\d{2,4})\s*gb?\b(?!\s*(?:ram|ddr|lpddr|memory))", re.I), "gb", "جيجا"),
]


def size_of(name: str) -> tuple[str, str] | None:
    """('55-inch', '55 بوصة') / ('256gb', '256 جيجا') for the size a product name says, or None. Memory ('16GB RAM')
    isn't a size; a name with a storage size and a memory size ('128GB/6GB') takes the first."""
    for rx, unit, ar in _SIZES:
        m = rx.search(name or "")
        if m:
            n = m.group(1).rstrip("0").rstrip(".") if "." in m.group(1) else m.group(1)
            if unit == "gb" and int(n) < 32:  # '8GB' alone is a phone's memory, not its storage
                continue
            slug = f"{n.replace('.', '-')}{'-' if unit in ('inch', 'hp', 'ft') else ''}{unit}"
            return slug, f"{n} {ar}"
    return None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def brand_name_ar(brand: str) -> str:
    from .choices import _BRAND_AR
    return _BRAND_AR.get((brand or "").strip().lower()) or brand


def product_trend(points: list[dict], now: float) -> dict | None:
    """{"then", "low", "days"} of one offer's store page: its price DAYS days ago (the one that held then, or its
    first one when the history starts later but at least MIN_DAYS ago) and its lowest in the window, or None."""
    if not points:
        return None
    start = now - DAYS * 86400
    held = [p for p in points if p["seen_at"] <= start][-1:]
    first = held[0] if held else points[0]
    days = int((now - max(first["seen_at"], start)) // 86400)
    if days < MIN_DAYS:
        return None
    window, _ = pricechart.window(points, now, DAYS)
    return {"then": first["price"], "low": min(window) if window else first["price"], "days": days}


def _item(page: dict, hist: dict, now: float) -> dict | None:
    offers = sorted(pages.fresh_offers(page, now), key=lambda o: o["price"])
    if not offers:
        return None
    best = offers[0]
    item = {"slug": page["slug"], "name": page["name"], "brand": (page.get("brand") or "").strip(),
            "category": page["category"], "price": best["price"], "high": offers[-1]["price"], "store": best["store"],
            "url": best["url"], "checked_at": best.get("checked_at") or 0, "offers": len(offers), "stores": len({o["store"] for o in offers}),
            "specs": specsheet.sheet(page, offers), "change": None, "at_low": None, "days": None, "image": next(
                (o["image"] for o in offers if str(o.get("image") or "").startswith("https://")), "")}
    trends = [t for o in offers if (t := product_trend(hist.get(o["url"]) or [], now))]
    if trends:
        then = min(t["then"] for t in trends)  # the product's cheapest price then, across the stores we check now
        low = min(t["low"] for t in trends)
        change = best["price"] / then - 1 if then else None
        if change is not None and SANE[0] <= 1 + change <= SANE[1]:
            item.update(change=change, at_low=best["price"] <= low * (1 + AT_LOW),
                        days=min(t["days"] for t in trends))
    return item


def advice(items: list[dict]) -> dict | None:
    """"اشتري ولا استنى" for a group of products, or None when too few have a history to say anything. kind: "buy"
    (prices going up, or most are at their lowest now), "wait" (going down: following the price may pay), "steady"."""
    known = [i for i in items if i["change"] is not None]
    if len(known) < TREND_MIN:
        return None
    mid = statistics.median(i["change"] for i in known)
    low_share = sum(bool(i["at_low"]) for i in known) / len(known)
    days = min(i["days"] for i in known)
    pct = f"{abs(mid) * 100:.0f}%"
    if mid >= FLAT:
        kind, text = "buy", (f"الأسعار طالعة: زادت حوالي {pct} في آخر {days} يوم. لو محتاجه، الشرا دلوقتي أحسن من "
                             "الاستنا.")
    elif mid <= -FLAT:
        kind, text = "wait", (f"الأسعار نازلة: قلّت حوالي {pct} في آخر {days} يوم. لو مش مستعجل، تابع سعر اللي "
                              "عاجبك ونقولك لما ينزل أكتر.")
    elif low_share >= 0.5:
        kind, text = "buy", (f"الأسعار ثابتة، و{round(low_share * 100)}% من المنتجات عند أقل سعر ليها في آخر "
                             f"{days} يوم: وقت كويس تشتري.")
    else:
        kind, text = "steady", (f"الأسعار ثابتة تقريبًا في آخر {days} يوم. اشتري وقت ما تحتاج، أو تابع السعر لو "
                                "مستني عرض.")
    return {"kind": kind, "text": text, "change": mid, "days": days, "known": len(known), "at_low": low_share}


def summary(items: list[dict]) -> dict:
    prices = [i["price"] for i in items]
    cheapest = min(items, key=lambda i: i["price"])
    return {"count": len(items), "low": min(prices), "high": max(prices), "avg": statistics.fmean(prices),
            "median": statistics.median(prices), "cheapest": cheapest, "advice": advice(items),
            "stores": len({i["store"] for i in items})}


USED: dict[str, dict] = {}  # a new product's address -> its second-hand page and cheapest price (from the last build)


def twin(index: dict[str, dict], page: dict) -> dict | None:
    """The same product in the other condition: {"slug", "price"}, or None."""
    if not pages.is_used(page):
        return USED.get(page.get("slug") or "")
    slug = page["slug"].removesuffix(pages.USED_END)
    items = (index.get(page.get("category") or "") or {}).get("items") or []
    return next(({"slug": i["slug"], "price": i["price"]} for i in items if i["slug"] == slug), None)


def build(rows: list[dict], hist: dict, now: float | None = None) -> dict[str, dict]:
    """{path: index page} from the listed product pages (pages.listed) and their offers' histories. path is
    'phones', 'phones/samsung', 'tvs/55-inch'. A page: {"path", "section", "facet" (None, "brand" or "size"),
    "label" (Arabic: 'شاشات 55 بوصة'), "items" (cheapest first), **summary}; only groups of MIN_PRODUCTS."""
    now = now or time.time()
    items = [i for p in pages.distinct(rows)
             if p["category"] in pages.KINDS and not pages.is_used(p) and (i := _item(p, hist, now))]
    USED.clear()
    for p in rows:
        if pages.is_used(p) and (offers := pages.fresh_offers(p, now)):
            USED[p["slug"].removesuffix(pages.USED_END)] = {"slug": p["slug"], "price": min(o["price"] for o in offers)}
    groups: dict[str, dict] = {}

    def add(path, section, facet, label, value, item):
        g = groups.setdefault(path, {"path": path, "section": section, "facet": facet, "label": label,
                                     "value": value, "items": []})
        g["items"].append(item)
    for i in items:
        sec = i["category"]
        sec_ar = pages.category_name(sec)
        add(sec, sec, None, sec_ar, "", i)
        if i["brand"] and (b := _slug(i["brand"])):
            add(f"{sec}/{b}", sec, "brand", f"{sec_ar} {brand_name_ar(i['brand'])}", i["brand"], i)
        if size := size_of(i["name"]):
            add(f"{sec}/{size[0]}", sec, "size", f"{sec_ar} {size[1]}", size[1], i)
    out = {}
    for path, g in groups.items():
        if len(g["items"]) < MIN_PRODUCTS:
            continue
        g["items"].sort(key=lambda i: (i["price"], i["slug"]))
        out[path] = {**g, **summary(g["items"])}
    return out


def children(index: dict[str, dict], section: str, facet: str) -> list[dict]:
    """A section's brand or size pages, the ones with most products first (sizes: smallest first)."""
    got = [g for g in index.values() if g["section"] == section and g["facet"] == facet]
    if facet == "size":
        return sorted(got, key=lambda g: (float(re.match(r"[\d.]+", g["value"]).group()), g["path"]))
    return sorted(got, key=lambda g: (-g["count"], g["path"]))


def sections(index: dict[str, dict]) -> list[dict]:
    order = {c: n for n, c in enumerate(pages.CATEGORY_ORDER)}
    return sorted((g for g in index.values() if g["facet"] is None), key=lambda g: (order.get(g["section"], 99), g["path"]))


def for_product(index: dict[str, dict], page: dict) -> list[dict]:
    """The index pages a product page belongs to (its section, brand and size), to link from it."""
    sec = page.get("category") or ""
    paths = [sec, f"{sec}/{_slug(page.get('brand') or '')}"]
    if size := size_of(page.get("name") or ""):
        paths.append(f"{sec}/{size[0]}")
    return [index[p] for p in paths if p in index]


_STORAGE = re.compile(r"\b(?:\d{2,4}\s*gb?|\d{1,2}\s*tb)\b", re.I)  # (two digits up: "5G" is part of the model)


def _same_model(name: str) -> str:
    return " ".join(_STORAGE.sub(" ", name or "").lower().split())


def sizes(index: dict[str, dict], page: dict) -> list[dict]:
    """The same model in every storage size we have a checked price for (idealo's variants row), smallest first, this
    page's product among them. [] when there's only one. Only names that differ in storage alone count: a model
    named with anything more ('A17 5G' beside 'A17') is another product."""
    size = size_of(page.get("name") or "")
    if not size or not re.fullmatch(r"\d+(?:gb|tb)", size[0]):
        return []
    model, brand = _same_model(page["name"]), (page.get("brand") or "").strip().lower()
    got: dict[str, dict] = {}
    for i in (index.get(page.get("category") or "") or {}).get("items") or []:  # cheapest first
        s = size_of(i["name"])
        if s and i["brand"].lower() == brand and _same_model(i["name"]) == model and (
                s[0] not in got or i["slug"] == page.get("slug")):
            got[s[0]] = i | {"size": s[0], "size_label": s[1]}
    if len(got) < 2 or got.get(size[0], {}).get("slug") != page.get("slug"):
        return []

    def gigas(slug: str) -> int:
        n = int(re.match(r"\d+", slug).group())
        return n * 1024 if slug.endswith("tb") else n
    return [got[k] for k in sorted(got, key=gigas)]
