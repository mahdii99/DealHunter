"""One page per product ("سعر Galaxy A56 256GB في مصر"), for shoppers who start on Google.

A product here is what the LLM read from the store titles in our price list (catalog.understand): the same brand,
line and size, whichever store sells it. Its page lists the offers of every store we read, cheapest first.

Prices follow the same rule as everywhere on the site: an offer is listed with a price only after its own store page
was opened and showed that price (agent.checked_only), and the page says when that was. The pages are made after each
price list run and every two hours in between (POST /api/cron/pages from .github/workflows/scrape-prices.yml and
price-pages.yml), and a page opened by a shopper whose check is over RECHECK_MINUTES old is checked again first
(refresh; a crawler gets the page at once and the check runs behind it). An offer whose check is older than SHOW_HOURS is no longer shown; a page left with no checked offer stays
reachable (its address doesn't break) but tells search engines not to list it until a new check, and it's left out of
the sitemap.

A product's section is what the product is (the LLM's "kind"), not the store page it was read from: a monitor read
from a store's computers pages isn't a laptop. Laptops with another processor or memory are other products.
"""
import asyncio
import json
import logging
import re
import time
from collections import Counter

from . import agent, catalog, db, market, shelf
from .query import is_accessory
from .models import Product

log = logging.getLogger("uvicorn.error")

SHOW_HOURS = 6           # an offer checked longer ago than this isn't shown (the pages are checked every 2 hours)
LIST_HOURS = 40          # price list rows this recent are the products' candidates (the list is read twice a day)
RECHECK_MINUTES = 60     # a page opened by a shopper whose last check is older is checked again before it's shown
RECHECK_SECONDS = 12     # ... at most this long (else the last check is shown, while still within SHOW_HOURS)
MAX_PAGES = 180          # products checked per run (each offer is one store page, read with no LLM call)
OFFERS_PER_PAGE = 6      # offers opened per product, cheapest first, at most PER_STORE per store
PER_STORE = 2
BATCH = 25               # pages opened together (agent.checked_only's batch, as in deals.build)
OUTLIER = 0.5            # an offer under half the product's middle price is something else (a part, a case...)
BANDS = 5                # each section's products split by price into this many bands, cheapest to dearest ...
PER_BAND = 3             # ... and this many of each band always get a page: every budget finds products of the kind
PER_BAND_IN = {"airfryers": 2, "cookers": 2, "microwaves": 1}  # (sections with fewer shoppers get fewer pages)
STORE_CHEAPEST = 4       # for every store, this many products sold elsewhere too where it asks the lowest price get a page
CATEGORY_ORDER = ["phones", "tvs", "washers", "fridges", "laptops", "acs", "tablets", "headphones", "smartwatches",
                  "airfryers", "cookers", "microwaves"]


def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().replace("-", " ").split())


def _size(text: str) -> str:
    """'256 GB' / '256gb' -> '256gb', '55 Inch' -> '55 inch': the same size however a store writes it."""
    t = _norm(text)
    return re.sub(r"(\d)\s+(gb|tb|mb|kg|l|w|hp)\b", r"\1\2", t)


_SIZES = re.compile(r"(\d+(?:\.\d+)?)\s*(gb|tb|inch|kg|hp)\b")


def _size_values(text: str) -> tuple[str, set[float]] | None:
    """The sizes a text names, by kind: storage in GB (a TB is 1024; under 32 GB is memory, not storage), screens
    in inches, washers in kg, ACs in hp. None when it names none."""
    found: dict[str, set[float]] = {}
    for n, unit in _SIZES.findall(_size(text)):
        v = float(n) * (1024 if unit == "tb" else 1)
        kind = "gb" if unit in ("gb", "tb") else unit
        if kind == "gb" and v < 32:
            continue
        found.setdefault(kind, set()).add(v)
    return found or None


def other_size(title: str, size: str) -> bool:
    """Does an offer's title name a size of the page's kind but not the page's own? (A shop's listing shows its first
    option for sale: Dream 2000's "iPhone 17 Pro - 12GB / 256GB" at 89,900 sat on the 512GB page as its cheapest, read
    as 512GB when that option was the first for sale, live 2026-12-27.) A title naming no size says nothing."""
    want, have = _size_values(size or ""), _size_values(title or "")
    if not want or not have:
        return False
    return any(kind in have and not (vals & have[kind]) for kind, vals in want.items())


def page_size(page: dict) -> str:
    """A saved page's size, from its name ("Apple iPhone 17 Pro 512GB" -> "512gb"); '' when it names none."""
    m = list(_SIZES.finditer(_size(page.get("name") or "")))
    return m[-1].group(0) if m else ""


def same_page(slug: str) -> str:
    """One address for one product however stores space its name: "oppo-reno16f-256gb" and "oppo-reno-16f-256gb"
    were two pages of one phone (live 2026-12-27)."""
    return slug.replace("-", "")


# what each section's products are (words of the LLM's English "kind"); a section not here takes any kind
KINDS = {
    "phones": ("phone", "smartphone", "mobile", "mobile phone", "cell phone"),
    "tvs": ("tv", "television", "smart tv", "led tv", "oled tv", "qled tv"),
    "washers": ("washing machine", "washer", "dryer", "washer dryer"),
    "fridges": ("refrigerator", "fridge", "freezer"),
    "acs": ("air conditioner", "conditioner", "ac", "split ac"),
    "laptops": ("laptop", "notebook", "macbook", "chromebook", "ultrabook"),
    "tablets": ("tablet", "ipad"),
    "headphones": ("headphone", "headphones", "earbuds", "earbud", "earphones", "earphone", "headset"),
    "smartwatches": ("smartwatch", "smart watch", "watch", "smart band", "fitness band"),
    "airfryers": ("air fryer", "air fryer oven", "airfryer"),
    "cookers": ("gas cooker", "gas stove", "stove", "cooking range", "electric cooker"),
    "microwaves": ("microwave", "microwave oven"),
}
MIXED = {"home", "appliances", "electronics", "flash"}
_KIND_RE = {c: re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")s?\b") for c, words in KINDS.items()}
_KIND_RE["cookers"] = re.compile(_KIND_RE["cookers"].pattern + r"|^cookers?$")  # (not a rice or a pressure cooker)
_CPU = re.compile(r"\b(?:core\s*)?(i[3579])\b|\b(ultra\s*[3579])\b|\b(ryzen\s*[3579])\b|\b(celeron|pentium)\b"
                  r"|\b(snapdragon\s*x(?:\s*(?:elite|plus))?)\b", re.I)
_APPLE_CHIP = re.compile(r"\b(m[1-5])(?:\s+(pro|max))?\b", re.I)  # only in a MacBook / iMac title
_RAM = re.compile(r"\b(\d{1,3})\s*gb\s*(?:of\s*)?(?:ram|ddr\d*x?|lpddr\d*x?|memory)\b|\bram\s*:?\s*(\d{1,3})\s*gb\b", re.I)
RAM_IN_KEY = {"laptops"}  # sections where the same line with more memory is another product at another price


def section(category: str, attrs: dict) -> str | None:
    """The section a price list row belongs in: its own store section when what it is fits there, else the section
    that fits it ("monitor" read from laptops pages fits none: no product page), its own when the kind is unknown."""
    kind = _norm((attrs or {}).get("kind"))
    if kind and category in MIXED:  # a store's page of several kinds ("home"): a kettle stays there, an air fryer doesn't
        return next((c for c, words in KINDS.items() if kind in words), category)
    if not kind or category not in KINDS or _KIND_RE[category].search(kind):
        return category
    return next((c for c, rx in _KIND_RE.items() if rx.search(kind)), None)


def _variant(title: str, attrs: dict, category: str) -> list[str]:
    """What tells two products of one line apart that the size doesn't: the processor ('i5', 'ryzen 7', 'm3'), and in
    RAM_IN_KEY sections the memory ('16gb ram')."""
    text = " ".join([title or ""] + [str(x) for x in (attrs or {}).get("specs") or []] + [str((attrs or {}).get("model") or "")])
    out = []
    m = _CPU.search(text) or (_APPLE_CHIP.search(text) if re.search(r"\b(macbook|imac)\b", text, re.I) else None)
    if m:
        out.append(re.sub(r"\s+", " ", " ".join(g.lower() for g in m.groups() if g)))
    if category in RAM_IN_KEY and (m := _RAM.search(text)):
        out.append(f"{m.group(1) or m.group(2)}gb ram")
    return out


def product_key(attrs: dict, title: str = "", category: str = "") -> tuple[str, str] | None:
    """(address, name) of the product a store title is, from what the LLM read in it; None when the title doesn't say
    enough to tell one product from another (no brand or line), or it's an accessory."""
    if not isinstance(attrs, dict) or attrs.get("accessory"):
        return None
    brand, line, size = (str(attrs.get(k) or "").strip() for k in ("brand", "line", "size"))
    if category in catalog.CODE_KINDS and (code := catalog.model_code(title)):
        # a TV or an appliance is its maker's code: the same in every store, while what the stores (and the LLM) call it
        # isn't ("Class Mini LED UHD 4K Smart TV 65 inch" put several Samsung models on one page)
        brand = catalog.maker_of(title) or brand
        if brand and named_model(brand, code):
            size = catalog.main_size(title, category) or size
            inches = size if category == "tvs" and size.split(" ")[0] not in code else ""  # ("QNED85": several sizes)
            return (re.sub(r"[^a-z0-9]+", "-", f"{_norm(brand)} {catalog.code_key(code).lower()} {inches.lower()}").strip("-")[:90],
                    " ".join(x for x in (brand, code.upper(), size) if x)[:120])
    if not brand or not line:
        return None
    if _norm(line).startswith(_norm(brand) + " "):  # "Samsung Galaxy A56" given as the line too
        line = line[len(brand):].strip()
    if not specific(line) or not named_model(brand, line):
        return None
    extra = [v for v in _variant(title, attrs, category)
             if not re.search(r"\b" + re.escape(v) + r"\b", _norm(line) + " " + _size(size))]
    parts = [_norm(brand), _norm(line)] + extra + ([_size(size)] if size else [])
    slug = re.sub(r"[^a-z0-9]+", "-", " ".join(parts)).strip("-")
    if len(slug) < 3 or not re.search(r"[a-z]", slug):  # an Arabic-only name: no clean address for it
        return None
    shown = [f"Core {v}" if re.fullmatch(r"i\d", v) else v.upper() if re.fullmatch(r"m\d", v)
             else v.title().replace("Gb Ram", "GB RAM") for v in extra]
    name = " ".join(x for x in [brand, line] + shown + [size] if x)
    return slug[:90], name[:120]


# brands that name no maker: their page would gather unrelated products under one address
_NO_BRAND = {"generic", "unbranded", "no brand", "nobrand", "oem", "other", "others", "unknown", "none", "n/a"}
# words that say what a product is or what it looks like, not which model it is ("Smart TV 65 inch", "Air Conditioner")
_PLAIN = set("""air conditioner conditioners ac split tv television smart inch inches led hd fhd full 4k 8k
frameless android google webos refrigerator fridge freezer deep chest no frost nofrost washer washing machine automatic
fully half semi top front load loading digital inverter cooling heating cold hot laptop notebook tablet phone mobile
smartphone headphones headphone earbuds earphones wireless bluetooth black white silver gray grey gold blue steel
stainless new original version edition model series kg liter litre liters litres l hp gb tb cm horse power door doors
handle""".split())


def named_model(brand: str, line: str) -> bool:
    """Do the brand and line name a real model, in letters a web address can carry? A page needs a maker ('Fresh',
    not 'Generic' or an Arabic-only name: its address would be just numbers, 'fresh-329-329', '270-270l') and a
    model word beyond sizes and plain kind words ('Galaxy A56', 'X-Cool', 'F6000', not 'Smart TV 65 inch' or an
    Arabic description 'ثلاجة 329 لتر'): without one, products at very different prices would share a page."""
    b = _norm(brand)
    if b in _NO_BRAND or not re.search(r"[a-z]", b):
        return False
    words = re.split(r"[^a-z0-9.]+", _size(line))
    model = [w for w in words if re.search(r"[a-z]", w) and w not in _PLAIN and w not in b.split()
             and not re.fullmatch(r"[\d.]+(gb|tb|mb|kg|l|w|hp|inch|ml|cm)", w)]
    return bool(model)


def specific(line: str) -> bool:
    """Does the product line name one model? 'Galaxy A56', 'HOT 60i', 'MacBook Air' do; a bare series word like
    'Galaxy', 'Redmi', 'Smart' doesn't: under it every phone of the series (at very different prices) would be one
    product, and its page would be called 'Samsung Galaxy 128GB'."""
    words = _norm(line).split()
    return len(words) > 1 or any(ch.isdigit() for ch in line)


def _named_line(page: dict) -> str:
    """A saved page's line: its name without the brand and the size words. A bare number after a word is the model
    ("iPhone 16", "Redmi 15": those pages were missing from the lists until 2026-12-23), not the memory of "8/128GB"."""
    model = re.compile(r"(?<=[a-z]\s)(\d{1,2})(?=(?:\s+(?:single|dual))?(?:\s+sim)?\s+\d+(?:gb|tb)\b|$)")
    words = [w.lstrip("#") for w in model.sub(r"#\1", _size(page["name"])).replace("/", " ").split()
             if not re.fullmatch(r"\d+(\.\d+)?(gb|tb|g|mb|kg|l|w|hp|inch|ml|rom|ram)?", w) and w not in _NOISE]
    brand = _norm(page.get("brand") or "").split()
    if brand and words[:len(brand)] == brand:
        words = words[len(brand):]
    elif words and not brand:
        words = words[1:]  # pages saved before the brand was kept: the first word is the brand
    return " ".join(words)


# A second-hand product is another product at another price: it has a page of its own, so its price is never the
# "cheapest" beside new ones and never counted in the price index (idealo's new / used, European study 2026-12-23)
_USED = re.compile(r"\b(?:renewed|refurb\w*|pre[\s-]?owned|second[\s-]?hand|open[\s-]box)\b|(?:^|[\s(\[-])used(?=$|[\s)\],-])(?!\s+(?:for|to|in|with|by|as)\b)"
                   r"|مستعمل|(?<![\u0600-\u06ff])مجدد|متجدد|ريفربش|كسر\s*(?:ال)?زيرو|استعمال\s+(?:خارج|بره|برا)|[اأ]وبن\s*بوكس", re.I)
USED_END = "-used"


def said_used(title: str) -> bool:
    """Does the store's own title say it isn't new ("RENEWED Pre-owned HP...", "مستعمل")?"""
    return bool(_USED.search(title or ""))


def is_used(page: dict) -> bool:
    return str(page.get("slug") or "").endswith(USED_END)


def groups(rows) -> list[dict]:
    """The price list's products grouped by what they are, the ones most stores sell first."""
    by: dict[str, dict] = {}
    for r in rows:
        try:
            attrs = json.loads(r.get("attrs") or "{}")
        except ValueError:
            continue
        cat = section(r.get("category") or "", attrs)
        key = product_key(attrs, r.get("title") or "", cat) if cat is not None else None
        if not key:
            continue
        # (after the key: only products that would get a page are read word by word)
        if is_accessory(r.get("title") or ""):  # (a "USB C Docking" read as a laptop was the cheapest laptop page)
            continue
        if other_size(r.get("title") or "", str(attrs.get("size") or "")):  # read when the title named another size
            continue
        if said_used(r.get("title") or ""):
            key = (key[0][:90 - len(USED_END)].rstrip("-") + USED_END, key[1][:115] + " Used")
        g = by.setdefault(same_page(key[0]), {"slug": key[0], "names": Counter(), "category": Counter(), "rows": [],
                                              "brand": attrs.get("brand"), "size": str(attrs.get("size") or "")})
        # the spaced way of writing the name gives the address, whichever store came first (it never flips)
        if (key[0].count("-"), key[0]) > (g["slug"].count("-"), g["slug"]):
            g["slug"] = key[0]
        g["names"][key[1]] += 1
        g["category"][cat] += 1
        g["rows"].append(r)
    out = []
    for g in by.values():
        prices = sorted(r["price"] for r in g["rows"])
        mid = prices[len(prices) // 2]
        rows = sorted((r for r in g["rows"] if r["price"] >= mid * OUTLIER), key=lambda r: r["price"])
        per_store: Counter = Counter()
        picked = []
        for r in rows:
            if per_store[r["store"]] < PER_STORE and len(picked) < OFFERS_PER_PAGE:
                per_store[r["store"]] += 1
                picked.append(r)
        cat = g["category"].most_common(1)[0][0]
        out.append({"slug": g["slug"], "name": g["names"].most_common(1)[0][0], "brand": g["brand"], "category": cat,
                    "rows": picked, "stores": len(per_store), "size": g["size"]})
    rank = {c: i for i, c in enumerate(CATEGORY_ORDER)}
    out.sort(key=lambda g: (-min(g["stores"], 3), rank.get(g["category"], len(rank)), -len(g["rows"]), g["slug"]))
    return out


def _low(g: dict) -> float:
    return min(r["price"] for r in g["rows"]) if g["rows"] else 0.0


EDGES: dict[str, list] = {}  # the last build's price bands per section (cheapest, band edges, products): its report


def spread(ranked: list[dict], limit: int) -> list[dict]:
    """The products that get a page: in each section of KINDS, the PER_BAND first (most stores) of each of its BANDS price
    bands, then the rest in rank order up to `limit`. Ranked by stores alone, the pages were the products many stores
    sell, and those are the dear ones (live 2026-12-06: no laptop under 51,000 on /p, so "لابتوب تحت 20 ألف" found
    none on our price pages): cheap laptops are many models, each in one store."""
    by_section: dict[str, list[dict]] = {}
    for g in ranked:
        by_section.setdefault(g["category"], []).append(g)
    keep: set[str] = set()
    for section, items in by_section.items():
        if section not in KINDS:  # (the sections a budget search reads: agent.budget_shelf)
            continue
        prices = sorted(_low(g) for g in items)
        # bands by price ratio, not by count: by count the cheapest fifth of 348 laptops ran 13,450-39,999 (live
        # 2026-12-11) and its two pages were 33,000-40,000, so "تحت 20 ألف" found none. (A few odd ends, a 800 feature
        # phone, don't stretch the bands: from the 2nd to the 98th percentile.)
        lo = max(prices[len(prices) * 2 // 100], 1.0)
        hi = max(prices[min(len(prices) - 1, len(prices) * 98 // 100)], lo)
        edges = [lo * (hi / lo) ** (i / BANDS) for i in range(1, BANDS)]
        EDGES[section] = [round(prices[0])] + [round(e) for e in edges] + [len(items)]
        bands: dict[int, list[dict]] = {}
        for g in items:  # (rank order: the most stores first in each band)
            bands.setdefault(sum(_low(g) >= e for e in edges), []).append(g)
        for band in bands.values():
            # half by stores, half the band's cheapest: by stores alone the cheapest band's pages were its dearest
            # (live 2026-12-11: no laptop under 33,000 on /p while the list had new ones from 13,999)
            cheap = sorted(band, key=_low)
            picks = []
            for i in range(PER_BAND_IN.get(section, PER_BAND)):
                pool = band if i % 2 == 0 else cheap
                g = next((g for g in pool if g["slug"] not in picks), None)
                if g:
                    picks.append(g["slug"])
            keep.update(picks)
    cheapest = cheapest_per_store(ranked)
    first = cheapest + [g["slug"] for g in ranked if g["slug"] in keep and g["slug"] not in cheapest]
    picked = set(first[:limit])
    picked.update(g["slug"] for g in [g for g in ranked if g["slug"] not in picked][:max(0, limit - len(picked))])
    return [g for g in ranked if g["slug"] in picked]


def cheapest_per_store(ranked: list[dict]) -> list[str]:
    """For every store, the STORE_CHEAPEST products (most stores first) that another store sells too and where this
    store's price is the lowest. Ranked by stores and bands alone, the pages were mostly the big marketplaces'
    products; a shopper who googles "سعر X في مصر" wants the store that really sells it cheapest, and that is often
    an Egyptian chain (B.TECH, Raya Shop...) that other price sites don't read (reviewer 2026-12-21). Every store gets
    the same number, so no store is favoured."""
    by_store: dict[str, list[str]] = {}
    for g in ranked:
        if g.get("stores", 0) < 2 or not g["rows"]:  # "cheapest" means something only next to another store
            continue
        store = min(g["rows"], key=lambda r: r["price"]).get("store")
        if not store:
            continue
        got = by_store.setdefault(store, [])
        if len(got) < STORE_CHEAPEST:
            got.append(g["slug"])
    return [slug for slugs in by_store.values() for slug in slugs]


SHELF_PER_PAGE = 3       # offers of the shelf's stores (app/shelf.py) that may join a product's page, cheapest first
SHELF_WITHIN = (0.6, 1.5)  # ... priced within this share of the product's own offers (two sold together, a typo)


def _net(title: str) -> str:
    """The network a phone's title names: '5g', '4g' or ''. The same name in 4G and 5G is two phones (Galaxy A17)."""
    t = (title or "").lower()
    return ("5g" if re.search(r"\b5g\b", t) else "4g" if re.search(r"\b(?:4g|lte)\b", t) else
            "wifi" if re.search(r"\bwi-?fi\b", t) else "")


_GPU = re.compile(r"\b(?:rtx|gtx|rx|arc)\s*-?\s*([a-z]?\d{3,4}(?:\s*(?:ti|super|xt))?)\b", re.I)


def _build_of(title: str) -> tuple[str, str]:
    """A laptop title's graphics card and memory ('' when it doesn't say): another one is another laptop."""
    gpu, ram = _GPU.search(title or ""), _RAM.search(title or "")
    return (re.sub(r"\s", "", gpu.group(1).lower()) if gpu else "", (ram.group(1) or ram.group(2)) if ram else "")


def _same_name(slug: str) -> str:
    """A page address for comparing: some stores write 'Xiaomi Redmi A7', others 'Redmi A7'."""
    return same_page(re.sub(r"^(?:xiaomi|apple)-(?=redmi|poco|iphone|ipad)", "", slug))


def shelf_offers(g: dict) -> list[Product]:
    """The shelf's offers of a product that gets a page: the many smaller stores whose full lists are read ahead of
    time (app/shelf.py). They were found in searches only, so a page said "cheapest" of six stores while one of thirty
    others sold it for less (2027-01-02). An offer joins only when our own reading of its title gives this very page's
    address, and like every offer it is then opened on its store page before its price is shown."""
    if is_used({"slug": g["slug"]}) or not g["rows"] or g["category"] not in {**catalog.SECTION_KINDS, **catalog.CODE_KINDS}:
        return []
    titles = [r.get("title") or "" for r in g["rows"]]
    prices = sorted(r["price"] for r in g["rows"])
    mid = prices[len(prices) // 2]
    codes = {c for t in titles if (c := catalog.model_code(t))} if g["category"] in catalog.CODE_KINDS else set()
    line = _named_line({"name": g["name"], "brand": g.get("brand")})
    keys = {catalog.code_key(c) for c in codes}  # ("GTF402SBAN" is "GTF-402SBAN" in another shop's title)
    texts = sorted(codes | keys | {re.sub(r"^([A-Z]+)(?=\d)", r"\1 ", k) for k in keys})
    texts = texts or [f"{line} {_size(g.get('size') or '')}".strip()]
    have, nets = {r["url"] for r in g["rows"]}, {n for t in titles if (n := _net(t))}
    out: dict[str, Product] = {}
    for text in texts:
        if not shelf.model_words(shelf.words(text)):
            continue
        found = shelf.find(text, minp=mid * SHELF_WITHIN[0], maxp=mid * SHELF_WITHIN[1])
        # a page whose titles don't say: the network all the shelf's titles that do say agree on, else only those silent too
        said = nets or (set() if g["category"] == "tablets" else {n for p in found if (n := _net(p.title))})
        for p in found:
            attrs = catalog.guess_attrs(p.title, g["category"])
            key = attrs and product_key(attrs, p.title, g["category"])
            if (p.url in have or not key or _same_name(key[0]) != _same_name(g["slug"]) or said_used(p.title)
                    or other_size(p.title, g.get("size") or "")
                    or not codes and _net(p.title) and (len(said) > 1 or _net(p.title) not in said)
                    or g["category"] == "laptops" and _build_of(p.title) not in {_build_of(t) for t in titles}):
                continue
            out.setdefault(p.url, p)
    per_store: Counter = Counter(r["store"] for r in g["rows"])
    picked = []
    for p in sorted(out.values(), key=lambda p: p.price):
        if per_store[p.store] < 1 and len(picked) < SHELF_PER_PAGE:
            per_store[p.store] += 1
            picked.append(p)
    return picked


def with_shelf(todo: list[dict]) -> list[dict]:
    """The products that get a page, each with the shelf's offers of it beside its own rows (the cheapest are kept)."""
    for g in todo:
        try:
            more = shelf_offers(g)
        except Exception:  # (the file being replaced: this build goes on without it)
            log.exception("product pages: the shelf wasn't read")
            return todo
        if more:
            g["rows"] = sorted(g["rows"] + [{"store": p.store, "title": p.title, "price": p.price, "url": p.url, "image": p.image,
                                             "old_price": p.old_price} for p in more], key=lambda r: r["price"])[:OFFERS_PER_PAGE]
            g["shelf"] = sum(r["url"] in {p.url for p in more} for r in g["rows"])
    return todo


async def build(limit: int = MAX_PAGES) -> dict:
    """Opens the offers of the top products on their store pages and saves each product's page with the offers whose
    page showed a price just now."""
    mk = market.current().code
    since = time.time() - LIST_HOURS * 3600
    # grouping thousands of titles is seconds of CPU on the free server: in a worker thread, never on the event loop
    # (live 2026-12-12/13: groups() on the loop froze the server, Render's health check failed every 4 minutes and the
    # instance was killed, then the clock ran the same overdue job again after the restart). The rows come one at a
    # time: only those that get a page are kept (the whole list as dicts ran the server out of memory, 2026-12-22)
    todo = await asyncio.to_thread(lambda: with_shelf(spread(groups(db.catalog_since_iter(mk, since)), limit)))
    picks, owner = [], {}
    sizes = {g["slug"]: g.get("size") or "" for g in todo}
    for g in todo:
        for r in g["rows"]:
            owner[r["url"]] = g["slug"]
            picks.append(Product(store=r["store"], title=r["title"], price=r["price"], url=r["url"],
                                 image=r["image"] or None, old_price=r.get("old_price"), trusted=True, trust_score=100))
    shown, gone = [], 0
    for i in range(0, len(picks), BATCH):  # a few at a time: each batch gets the agent's full time to check its pages
        got = await agent.checked_only(picks[i:i + BATCH], patient=True, use_llm=False, take_moved=True)
        shown += got[0]
        gone += got[2]
    now = time.time()
    checked: dict[str, list[dict]] = {}
    for p in shown:
        if not other_size(p.title, sizes.get(owner[p.url], "")):  # (its page may show another option now)
            checked.setdefault(owner[p.url], []).append(_offer(p, now))
    tried, ok = Counter(p.store for p in picks), Counter(p.store for p in shown)
    made = 0
    for g in todo:
        offers = sorted(checked.get(g["slug"], []), key=lambda o: o["price"])
        await asyncio.to_thread(db.save_product_page, g["slug"], mk, g["name"], g["category"], g.get("brand") or "",
                                [r["url"] for r in g["rows"]], offers, now)
        made += bool(offers)
    await asyncio.to_thread(db.set_setting, db.PAGES_BUILT + mk, {"at": now})
    log.info("product pages: %d of %d products with checked offers (%d offers, %d sold out)",
             made, len(todo), len(shown), gone)
    cheap: dict[str, list] = {}
    for g in todo:
        if g["category"] in KINDS:
            cheap.setdefault(g["category"], []).append((_low(g), g["slug"], bool(checked.get(g["slug"]))))
    return {"bands": dict(EDGES),
            "cheapest": {c: [f"{s} {lo:.0f}{'' if ok else ' (no checked offer)'}" for lo, s, ok in sorted(v)[:4]]
                         for c, v in cheap.items()},
            "products": len(todo), "with_offers": made, "offers": len(shown), "sold_out": gone, "candidates": len(picks),
            "from_shelf": sum(g.get("shelf") or 0 for g in todo),
            "by_store": {st: f"{ok[st]}/{n}" for st, n in tried.most_common()}}


def _offer(p: Product, now: float) -> dict:
    """A confirmed offer as its page keeps it, with the specs and delivery its store page writes (read by the same
    check)."""
    specs, sent = agent.specs_of(p.url), agent.delivery_of(p.url)
    return {"title": p.title, "store": p.store, "url": p.url, "price": p.price, "old_price": p.old_price,
            "image": p.image or "", "checked_at": now, **({"specs": specs} if specs else {}),
            **({"delivery": sent} if sent else {})}


_rechecking: set[str] = set()
_recheck_sem = asyncio.Semaphore(2)  # a few at a time (search engines open many pages): the others show the last check


_background: set[asyncio.Task] = set()  # (kept so a running check isn't dropped by the garbage collector)


async def refresh(page: dict, wait: bool = True) -> dict:
    """A page a shopper (or a search engine) opened: when its last check is over RECHECK_MINUTES old, its offers are
    opened on their store pages again (no LLM call) and the page shows what they say now: the new price, sold-out
    offers gone. When that can't be done now, the last check is shown (while within SHOW_HOURS).
    wait=False (a search engine's crawler, which buys nothing): while the last check can still be shown the page is
    sent at once and the check runs behind it. Waiting up to RECHECK_SECONDS for store pages made product pages take
    12-20 s under load (live 2026-12-19), and search engines rank slow pages lower. Shoppers still wait: they're only
    shown the price the store page says now."""
    now = time.time()
    offers = page.get("offers") or []
    last = max((o.get("checked_at") or 0 for o in offers), default=0)
    if not offers or now - last < RECHECK_MINUTES * 60 or page["slug"] in _rechecking or _recheck_sem.locked():
        return page
    if not wait and fresh_offers(page, now):
        task = asyncio.create_task(_recheck(page))
        _background.add(task)
        task.add_done_callback(_background.discard)
        return page
    return await _recheck(page)


async def _recheck(page: dict) -> dict:
    """refresh's check: the page's offers opened on their store pages again, the confirmed ones saved."""
    if page["slug"] in _rechecking:
        return page
    offers = page.get("offers") or []
    _rechecking.add(page["slug"])
    try:
        async with _recheck_sem:
            picks = [Product(store=o["store"], title=o["title"], price=o["price"], url=o["url"],
                             image=o.get("image") or None, old_price=o.get("old_price"), trusted=True, trust_score=100)
                     for o in offers]
            try:
                shown, _, _ = await asyncio.wait_for(
                    agent.checked_only(picks, quick=True, use_llm=False, take_moved=True), RECHECK_SECONDS)
            except Exception as e:  # (a timeout too) the store pages didn't answer in time: the last check
                log.info("product page %s: check again failed: %s", page["slug"], e)
                return page
            now = time.time()
            known = {o["url"]: o["specs"] for o in offers if o.get("specs")}  # specs don't change: a check that
            fresh = sorted(({**({"specs": known[p.url]} if p.url in known else {}), **_offer(p, now)}  # didn't read
                            for p in shown if p.verified), key=lambda o: o["price"])  # them keeps the last ones
            if not fresh:
                return page  # nothing confirmed now (pages didn't open): the last check stays until it's too old
            await asyncio.to_thread(db.save_product_page, page["slug"], market.current().code, page["name"],
                                    page["category"], page.get("brand") or "", page.get("urls") or [], fresh, now)
            return {**page, "offers": fresh, "checked_at": now}
    finally:
        _rechecking.discard(page["slug"])


# An offer this far from the middle price of the same product's other offers is a placeholder, not a price (a Jumia
# seller listed a Galaxy A16 at 100,000 EGP beside four stores at 11-13k, live 2026-12-22; Google Shopping
# still showed it the next day). Needs 3+ offers to know the middle.
WILD = 2.5


def sane(offers: list[dict]) -> list[dict]:
    prices = sorted(o["price"] for o in offers if o.get("price"))
    if len(prices) < 3:
        return offers
    mid = prices[len(prices) // 2] if len(prices) % 2 else (prices[len(prices) // 2 - 1] + prices[len(prices) // 2]) / 2
    return [o for o in offers if not o.get("price") or mid / WILD <= o["price"] <= mid * WILD]


def fresh_offers(page: dict, now: float | None = None) -> list[dict]:
    """The page's offers whose check is recent enough to show their price (wild prices left out: sane; a second-hand
    offer only on a second-hand page)."""
    since, used, size = (now or time.time()) - SHOW_HOURS * 3600, is_used(page), page_size(page)
    return sane([o for o in page.get("offers") or []
                 if (o.get("checked_at") or 0) >= since and said_used(o.get("title") or "") == used
                 and not other_size(o.get("title") or "", size)])


def twin(slug: str, pages_listed: list[dict]) -> str | None:
    """The listed page of the same product under the address groups() keeps for it (same_page: the spaced spelling),
    when this address is the other one. The old address then sends shoppers and search engines there (301)."""
    key, rank = same_page(slug), (slug.count("-"), slug)
    better = [p["slug"] for p in pages_listed
              if same_page(p["slug"]) == key and (p["slug"].count("-"), p["slug"]) > rank]
    return max(better, key=lambda s: (s.count("-"), s)) if better else None


def get(slug: str) -> dict | None:
    return db.product_page(slug, market.current().code)


def listed() -> list[dict]:
    """Every product page with an offer checked recently enough to show (the sitemap and the /p list)."""
    since = time.time() - SHOW_HOURS * 3600
    shown = [p for p in db.product_pages(market.current().code, since)
             if fresh_offers(p) and specific(_named_line(p)) and named_page(p) and p["category"] in _sections_ok(p)]
    kept: dict[str, str] = {}  # one address per product (same_page): the one groups() keeps
    for p in shown:
        k = same_page(p["slug"])
        if k not in kept or (p["slug"].count("-"), p["slug"]) > (kept[k].count("-"), kept[k]):
            kept[k] = p["slug"]
    return [p for p in shown if kept[same_page(p["slug"])] == p["slug"]]


def named_page(page: dict) -> bool:
    """A saved page names a real model (named_model): pages made before that rule ('fresh-329-329') leave the lists
    and the sitemap, and their address answers 410 so search engines drop it."""
    brand = page.get("brand") or (page.get("name") or "").split(" ")[0]
    return named_model(brand, _named_line(page))


def _sections_ok(page: dict) -> set[str]:
    """Pages saved before sections followed what the product is: a page named like a monitor isn't listed under
    laptops (its next check moves or drops it)."""
    cat = page.get("category") or ""
    if cat not in KINDS:
        return {cat}
    names = " ".join([page.get("name") or ""] + [o.get("title") or "" for o in page.get("offers") or []][:3]).lower()
    other = re.search(r"\b(monitor|projector|printer|keyboard|mouse|router|speaker|case|cover|charger)s?\b", names)
    return set() if other and not _KIND_RE[cat].search(names) else {cat}


def category_name(key: str) -> str:
    return catalog.CATEGORIES.get(key, {}).get("ar", key)


_NOISE = {"single", "rom", "ram", "storage", "memory", "with", "and", "+"}


def _tokens(name: str) -> frozenset[str]:
    """The words of a product name, written one way: 'REDMI A7 Pro 128G ROM' and 'Redmi A7 Pro 128GB' match,
    '128GB/6GB' is two words."""
    words = re.split(r"[\s/|,()]+", _size(name).replace("+", " "))
    return frozenset(re.sub(r"^(\d+)g$", r"\1gb", w) for w in words if w and w not in _NOISE)


def distinct(rows: list[dict]) -> list[dict]:
    """The pages a shopper should see in the list, without the same phone twice: two pages whose names are the same
    words ('Redmi A7 Pro 128GB' / 'REDMI A7 Pro 128G ROM') are one product, so is a name whose words are all in a
    longer one at the same cheapest price ('HOT 60i 128GB' / 'HOT 60i 128GB 6GB', 9,999 both). The cheaper, then the
    one with more offers, then the more exact name stays. Different prices under a longer name ('OPPO A6 128GB' and
    'OPPO A6 128GB/6GB') stay apart: the extra word may well be another model."""
    def low(p):
        return min(o["price"] for o in fresh_offers(p))
    items = sorted(((p, _tokens(p["name"]), low(p)) for p in rows if fresh_offers(p)),
                   key=lambda x: (x[2], -len(fresh_offers(x[0])), -len(x[1]), x[0]["slug"]))
    kept: list[tuple[dict, frozenset, float]] = []
    for p, words, price in items:
        def same(k):
            q, kw, kp = k
            if q["category"] != p["category"] or is_used(q) != is_used(p):
                return False
            if kw == words:
                return True
            return abs(kp - price) <= max(1.0, 0.005 * price) and (kw <= words or words <= kw)
        twin = next((i for i, k in enumerate(kept) if same(k)), None)
        if twin is None:
            kept.append((p, words, price))
        elif len(words) > len(kept[twin][1]) and words >= kept[twin][1] and price <= kept[twin][2]:
            kept[twin] = (p, words, price)  # same price, the more exact name
    return [k[0] for k in kept]
