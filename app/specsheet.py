"""A product's spec sheet and the filters made from it ("رام 8 جيجا أو أكتر", "بطارية 6000"), like idealo's and
Geizhals' (European study, 2026-12-23).

Two sources, both the stores' own words: the offers' titles ("(256GB / 8GB Ram / 6.7 Inch / 5G)") and the specs their
product pages write (devicespecs, kept with each offer when its price is checked: offer["specs"]). Nothing is
guessed: a spec no store writes is left out, one the stores disagree about evenly is left out too, and a filter only
keeps the products a store states that spec for.

What changes the price between offers of one page (memory, network) follows the cheapest offer, the one whose price
the lists show.
"""
import re
from collections import Counter
from urllib.parse import urlsplit

from . import devicespecs, priceindex
from .cards import latin_digits

# sheet fields in the order shown: (Arabic, English)
LABELS = {
    "size": ("المقاس / المساحة", "Size / storage"), "ram": ("الرامات", "Memory (RAM)"),
    "chip": ("المعالج", "Processor"), "screen": ("الشاشة", "Screen"), "camera": ("الكاميرا الأساسية", "Main camera"),
    "battery": ("البطارية", "Battery"), "charge": ("الشحن", "Charging"), "net": ("الشبكة", "Network"),
    "res": ("الدقة", "Resolution"), "features": ("المميزات", "Features"),
}
SSD_MIN = 120  # a laptop's smaller size is its memory, not its storage
DEVICES = ("phones", "tablets", "laptops")
MOBILE = ("phones", "tablets")
MOBILE_HZ_MAX = 185  # a phone's "Maximum 240Hz, default 120Hz" is how fast it reads touches, not its picture

_RAM_SAID = re.compile(r"(?<![\d.+])(\d{1,2})\s?(?:\+\s?\d{1,2}\s?)?(?:gb|g|جيجا)\s*(?:of\s*)?(?:l?p?ddr\d\w*\s*)?(?:ram|رام)"
                       r"|(?<![\d.+])(\d{1,3})\s?gb\s*(?:l?p?ddr\d)|\bram\s*:?\s*(\d{1,3})\s?gb|رام(?:ات)?\s*:?\s*(\d{1,3})", re.I)
_SIZES_GB = re.compile(r"(?<![\d.+])(\d{1,4})\s?g(?:b|(?=/\d))", re.I)
_RAMS = {2, 3, 4, 6, 8, 12, 16, 18, 20, 24, 32, 36, 48, 64, 96, 128}
_INCH = re.compile(r"(?<![\d.])(\d{1,2}(?:\.\d{1,2})?)\s?-?(?:inch(?:es)?\b|in\b|بوصة|\"|”)", re.I)
_MP = re.compile(r"(?<![\d.])(\d{2,3})\s?mp\b(?!\s*(?:front|selfie))", re.I)
_LAPTOP_CPU = re.compile(r"\b(core\s+ultra\s+[579x]|ultra\s+[579]|core\s+i[3579]|i[3579]|core\s+[3579]|ryzen\s+(?:ai\s+)?[3579]"
                         r"|snapdragon\s+x|celeron|pentium|athlon)\b", re.I)
_APPLE_M = re.compile(r"\b(m[1-9])\b(?:.{0,8}?\b(pro|max|ultra)\b)?", re.I)
_RES = (("4K", re.compile(r"\b4k\b|\buhd\b|2160", re.I)), ("8K", re.compile(r"\b8k\b", re.I)),
        ("Full HD", re.compile(r"\bfhd\b|full\s?hd|1080p", re.I)), ("HD", re.compile(r"\bhd\b", re.I)))
_TV_PANEL = (("QD-Mini LED", re.compile(r"qd[\s-]*mini\s?-?led", re.I)), ("Mini LED", re.compile(r"mini\s?-?led", re.I)),
             ("QLED", re.compile(r"qled", re.I)), ("OLED", re.compile(r"\boled", re.I)),
             ("NanoCell", re.compile(r"nano\s?cell|\bnano\b", re.I)), ("LED", re.compile(r"\bled\b", re.I)))
# appliance words in either language: (key, Arabic, English, pattern)
_FEATURES = {
    "tvs": [("smart", "سمارت", "Smart", r"\bsmart\b|سمارت"),
            ("receiver", "ريسيفر داخلي", "Built-in receiver", r"built[\s-]*in receiver|ريسيفر داخلي|رسيفر داخلي")],
    "fridges": [("nofrost", "نو فروست", "No frost", r"no[\s-]?frost|نو ?فروست"),
                ("inverter", "انفرتر", "Inverter", r"inverter|[إا]نفرتر")],
    "washers": [("auto", "أوتوماتيك", "Automatic", r"(?<!semi )(?<!semi-)\bautomatic\b|(?<!نص )(?<!نصف )[أا]وتوماتيك"),
                ("inverter", "انفرتر", "Inverter", r"inverter|[إا]نفرتر"), ("dryer", "بمجفف", "With dryer", r"dryer|مجفف")],
    "acs": [("hotcold", "بارد ساخن", "Cooling and heating", r"بارد\s*(?:و|/|-)?\s*ساخن|cool\w*\s*(?:and|&|/|-)\s*heat\w*|heat\w*\s*(?:and|&|/)\s*cool"),
            ("inverter", "انفرتر", "Inverter", r"inverter|[إا]نفرتر")],
}


def _ram(title: str, category: str) -> int | None:
    """The memory a title says: "8GB RAM", or in a phone's title the small one of its two sizes ("8GB / 256GB").
    Memory added from the storage ("6+6GB RAM") isn't memory: the first number is."""
    if m := re.search(r"(?<![\d.])(\d{1,2})\s?\+\s?\d{1,2}\s?gb\s*ram", title, re.I):
        return int(m.group(1))
    if m := _RAM_SAID.search(title):
        n = int(next(g for g in m.groups() if g))
        if n in _RAMS:
            return n
    if category in MOBILE:
        found = {int(x) for x in _SIZES_GB.findall(title)}
        small, big = [n for n in found if n in _RAMS and n < 32], [n for n in found if n >= 32]
        if len(small) == 1 and len(big) == 1:
            return small[0]
    return None


def _cpu(text: str) -> str:
    """A laptop processor's family ("Core i7", "Ryzen 5", "Apple M4"): what shoppers filter by."""
    if m := _LAPTOP_CPU.search(text):
        w = re.sub(r"\s+", " ", m.group(1).lower())
        w = "core " + w if re.match(r"i\d|ultra", w) else w
        return " ".join(p if re.fullmatch(r"i\d", p) else "AI" if p == "ai" else p.capitalize() for p in w.split())
    if re.search(r"macbook|\bmac\b|apple", text, re.I) and (m := _APPLE_M.search(text)):
        return " ".join(["Apple", m.group(1).upper()] + ([m.group(2).capitalize()] if m.group(2) else []))
    return ""


def of_offer(offer: dict, category: str) -> dict:
    """One offer's specs: what its page writes, and over it what its title says (the title is this offer's own)."""
    title = latin_digits(offer.get("title") or "")
    out = {k: v for k, v in (offer.get("specs") or {}).items() if v} if category in DEVICES else {}
    said: dict = {}
    if category in DEVICES:
        said = {"ram": _ram(title, category), "screen": next((float(x) for x in _INCH.findall(title) if 4 <= float(x) <= 19), None)}
        if category in MOBILE:
            t = devicespecs.read(title)
            said |= {k: t.get(k) for k in ("chip", "battery", "charge", "hz", "panel")}
            mp = [int(x) for x in _MP.findall(title)]
            said["camera"] = t.get("camera") or (max(mp) if mp and max(mp) >= devicespecs.MAIN_CAMERA_MIN else None)
        else:
            said["cpu"] = _cpu(title)
    if category == "phones":
        said["net"] = "5G" if re.search(r"\b5g\b", title, re.I) else "4G" if re.search(r"\b4g\b|\blte\b", title, re.I) else None
    if category == "smartwatches":
        said["screen"] = next((float(x) for x in _INCH.findall(title) if 0.8 <= float(x) <= 3), None)
    if category == "tvs":
        said["res"] = next((n for n, rx in _RES if rx.search(title)), None)
        said["panel"] = next((n for n, rx in _TV_PANEL if rx.search(title)), None)
    if category in _FEATURES:
        said["features"] = tuple(k for k, _, _, rx in _FEATURES[category] if re.search(rx, title, re.I)) or None
    out.update({k: v for k, v in said.items() if v})
    if category in MOBILE and (out.get("hz") or 0) > MOBILE_HZ_MAX:
        out.pop("hz")
    return out


def _same(a, b) -> bool:
    """Two stores' ways of writing one spec: 6.7 and 6.75 inches, "LCD" and "IPS LCD"."""
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) <= 0.11
    if isinstance(a, str) and isinstance(b, str):
        a, b = a.lower(), b.lower()
        return bool(re.search(rf"\b{re.escape(a)}\b", b) or re.search(rf"\b{re.escape(b)}\b", a))
    return a == b


def _agreed(said: list[tuple[str, object]]):
    """What most stores say, each store counted once; None when they split evenly between different values."""
    votes = list(dict(reversed(said)).values())[::-1]  # a store's first (cheapest) offer speaks for it
    if not votes:
        return None
    score = [(sum(_same(v, o) for o in votes), v) for v in votes]
    best = max(n for n, _ in score)
    top = [v for n, v in score if n == best]
    if any(not _same(top[0], v) for v in top[1:]):
        return None
    counts = Counter(top)
    return max(top, key=lambda v: (counts[v], len(str(v))))  # as written most often, then the fuller way


def sheet(page: dict, offers: list[dict]) -> dict:
    """A product's specs from its offers, cheapest first: {"ram": 8, "battery": 5000, "size": (...), ...}."""
    cat, name = page.get("category") or "", latin_digits(page.get("name") or "")
    got = [(urlsplit(o.get("url") or "").netloc or str(n), of_offer(o, cat)) for n, o in enumerate(offers)]
    out: dict = {}
    size = priceindex.size_of(name)
    if size and not (cat == "laptops" and (_gigas(size) or 999) < SSD_MIN):  # ("MacBook Pro M4 Max 36GB": its memory)
        out["size"] = size
    for f in ("chip", "camera", "battery", "charge", "screen", "hz", "panel", "res"):
        if (v := _agreed([(st, s[f]) for st, s in got if s.get(f)])) is not None:
            out[f] = v
    # a laptop's page is one processor and memory, named in its own name (pages._variant)
    named = {"ram": _ram(name, cat), "cpu": _cpu(name)} if cat == "laptops" else {}
    for f in ("ram", "net", "cpu"):  # the cheapest offer's own; else what every offer that says it says
        values = [s[f] for _, s in got if s.get(f)]
        if named.get(f):
            out[f] = named[f]
        elif values and (got[0][1].get(f) or len(set(values)) == 1):
            out[f] = values[0]
            if others := sorted(set(values) - {values[0]}):
                out[f + "_also"] = others
    if got and got[0][1].get("features"):
        out["features"] = got[0][1]["features"]  # (the cheapest offer's: another may be the other kind)
    if cat == "laptops" and not out.get("cpu") and (c := _cpu(str(out.get("chip") or ""))):
        out["cpu"] = c
    return out


def label(field: str, category: str, en: bool = False) -> str:
    """A sheet field's name on a product of this section."""
    if field == "size":
        return ("Storage" if en else "المساحة") if category in DEVICES else ("Size" if en else "المقاس")
    return LABELS[field][en]


def values(s: dict, category: str, en: bool = False) -> dict[str, str]:
    """The sheet as the page writes it, {field: text} in LABELS' order."""
    unit = (lambda n, ar, e: f"{n:g} {e if en else ar}")
    out: dict[str, str] = {}
    if s.get("size"):
        out["size"] = s["size"][0].replace("-", " ").upper().replace("INCH", "inch") if en else s["size"][1]
    if s.get("ram"):
        out["ram"] = unit(s["ram"], "جيجا", "GB")
        if also := s.get("ram_also"):
            listed = (", " if en else "، ").join(str(n) for n in also)
            out["ram"] += f" (other offers: {listed} GB)" if en else f" (وفيه عروض بـ {listed})"
    if s.get("chip") or s.get("cpu"):
        out["chip"] = s.get("chip") if category in MOBILE else s.get("cpu") or s.get("chip")
    # (the panel last: a Latin word first turns the Arabic line around)
    screen = [s.get("screen") and unit(s["screen"], "بوصة", "inch"), s.get("hz") and unit(s["hz"], "هرتز", "Hz"), s.get("panel")]
    if any(screen):
        out["screen"] = (", " if en else "، ").join(str(x) for x in screen if x)
    for f, ar, e in (("camera", "ميجابكسل", "MP"), ("battery", "مللي أمبير", "mAh"), ("charge", "وات", "W")):
        if s.get(f):
            out[f] = unit(s[f], ar, e)
    if s.get("net"):
        out["net"] = s["net"]
        if also := s.get("net_also"):
            out["net"] += f" (other offers: {', '.join(also)})" if en else f" (وفيه عروض {'، '.join(also)})"
    if s.get("res"):
        out["res"] = s["res"]
    if s.get("features"):
        names = {k: (e if en else ar) for k, ar, e, _ in _FEATURES.get(category, [])}
        out["features"] = (", " if en else "، ").join(names[k] for k in s["features"] if k in names)
    return {k: out[k] for k in LABELS if out.get(k)}


def line(s: dict, category: str, en: bool = False) -> str:
    """The specs that tell products of a list apart, in a few words under their name."""
    v = values({k: x for k, x in s.items() if not k.endswith("_also")}, category, en)
    if category == "phones":
        parts = [v.get("ram") and (f"{v['ram']} RAM" if en else f"رام {v['ram']}"), v.get("battery"), v.get("net")]
    elif category == "laptops":
        parts = [v.get("chip"), v.get("ram") and (f"{v['ram']} RAM" if en else f"رام {v['ram']}"),
                 s.get("screen") and (f"{s['screen']:g} inch" if en else f"{s['screen']:g} بوصة")]
    elif category == "tablets":
        parts = [v.get("ram") and (f"{v['ram']} RAM" if en else f"رام {v['ram']}"),
                 s.get("screen") and (f"{s['screen']:g} inch" if en else f"{s['screen']:g} بوصة"), v.get("battery")]
    elif category == "tvs":
        parts = [v.get("res"), s.get("panel")]
    else:
        parts = [v.get("features")]
    return " · ".join(p for p in parts if p)


# ---------- colours ----------
# a store's colour name ("Awesome Graygreen", "Purple Dawn", "Golden Black") says its plain colour last; the names of
# metals and stones are a colour only when no plain one is said ("Mist Titanium", but "Titanium Black" is black)
_COLOURS = {
    "black": ("أسود", "Black", r"black|اسود|أسود"), "white": ("أبيض", "White", r"white|ابيض|أبيض"),
    "silver": ("فضي", "Silver", r"silver|فضي|سيلفر"), "grey": ("رمادي", "Grey", r"gr[ae]y(?:ish)?|رمادي|رصاصي"),
    "blue": ("أزرق", "Blue", r"blue|navy|cyan|ultramarine|ازرق|أزرق|كحلي"), "teal": ("تركواز", "Teal", r"teal|turquoise|تركواز"),
    "green": ("أخضر", "Green", r"green|mint|olive|اخضر|أخضر"), "gold": ("ذهبي", "Gold", r"gold|ذهبي|دهبي"),
    "purple": ("بنفسجي", "Purple", r"purple|violet|lavender|بنفسجي|موف"), "pink": ("وردي", "Pink", r"pink|وردي|بينك"),
    "red": ("أحمر", "Red", r"(?<![a-z])red|burgundy|احمر|أحمر"), "orange": ("برتقالي", "Orange", r"orange|برتقالي"),
    "yellow": ("أصفر", "Yellow", r"yellow|اصفر|أصفر"), "brown": ("بني", "Brown", r"(?:reddish\s+)?brown|(?<!\w)بني"),
    "beige": ("بيج", "Beige", r"beige|cream|بيج"),
}
_COLOUR = re.compile("|".join(f"(?P<{k}>{rx})" for k, (_, _, rx) in _COLOURS.items()), re.I)
_COLOUR_END = re.compile(r"(?!\w)", re.I)
_METAL = (("black", re.compile(r"\bmidnight\b", re.I)), ("grey", re.compile(r"\b(?:graphite|charcoal|titanium)\b", re.I)), ("gold", re.compile(r"\bgolden\b", re.I)))
_NOT_ITS_COLOUR = re.compile(r"with\s+(?:a\s+)?free\s+gift\s*\([^)]*\)|\([^)]*free gift[^)]*\)"  # a gift named before the colour
                             r"|(?:\s\+\s*(?!esim)(?=[a-z])|\bfree\b(?!\s*(?:dos|sync))).*$"  # ... or after it ("+ Free Redmi Buds 8 Active \"Black\"")
                             r"|\b\w+\s+(?:backlit|keyboard|light\s+(?:sensor|filter))", re.I)


def colour(title: str) -> str | None:
    """The plain colour of an offer, from its title: "blue" for "Deepblue Tides", None when it names none."""
    # (a gift named before the colour: "+ Free FreeBuds SE 2 - Golden Black", so the title's last part is read too)
    last = re.split(r"\s-\s|[,|/(]", (title or "").rstrip(" )."))[-1]
    for text in (_NOT_ITS_COLOUR.sub(" ", title or ""), "" if re.search(r"\+|\bfree\b", last, re.I) else _NOT_ITS_COLOUR.sub(" ", last)):
        found = [m.lastgroup for m in _COLOUR.finditer(text) if _COLOUR_END.match(text, m.end())]
        if got := found[-1] if found else next((k for k, rx in _METAL if rx.search(text)), None):
            return got
    return None


def colour_name(key: str | None, en: bool = False) -> str:
    return _COLOURS[key][1 if en else 0] if key in _COLOURS else ""


def colours(offers: list[dict]) -> list[dict]:
    """The colours a product's offers come in, each with its cheapest price: [] unless there are two to choose from."""
    got: dict[str, float] = {}
    for o in sorted(offers, key=lambda o: o["price"]):
        if k := colour(o.get("title") or ""):
            got.setdefault(k, o["price"])
    return [{"key": k, "label": colour_name(k), "price": p} for k, p in got.items()] if len(got) > 1 else []


# ---------- filters ----------
# "at least" steps, exact values, or named bands; each product carries the tokens of every option it fits
_STEPS = {
    "phones": [("ram", (4, 6, 8, 12, 16)), ("battery", (5000, 6000, 7000)), ("camera", (50, 108, 200)), ("hz", (90, 120, 144))],
    "tablets": [("ram", (4, 6, 8, 12)), ("screen", (10, 11, 12)), ("battery", (7000, 8000, 10000))],
    "laptops": [("ram", (8, 12, 16, 32))],
}
_EXACT = {"phones": ("net", "maker"), "laptops": ("cpu",), "tvs": ("res", "panel"), "tablets": ()}
_FACET = {  # name, and how an "at least" option reads: (Arabic, English)
    "ram": ("الرامات", "Memory"), "battery": ("البطارية", "Battery"), "camera": ("الكاميرا", "Camera"),
    "hz": ("سرعة الشاشة", "Refresh rate"), "screen": ("الشاشة", "Screen"), "storage": ("المساحة", "Storage"),
    "size": ("المقاس", "Size"), "net": ("الشبكة", "Network"), "maker": ("نوع المعالج", "Processor"),
    "cpu": ("المعالج", "Processor"), "res": ("الدقة", "Resolution"), "panel": ("نوع الشاشة", "Panel"),
    "features": ("المميزات", "Features"),
}
_UNIT = {"ram": ("جيجا", "GB"), "battery": ("مللي أمبير", "mAh"), "camera": ("ميجابكسل", "MP"), "hz": ("هرتز", "Hz"),
         "screen": ("بوصة", "inch"), "storage": ("جيجا", "GB")}
_STORAGE = (128, 256, 512, 1024)
KNOWN_SHARE = 1 / 3  # a spec fewer of the section's products state than this makes no filter: it would hide most


def _slug(v) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(v).lower()).strip("-")


def _gigas(size) -> int | None:
    m = re.fullmatch(r"(\d+)(gb|tb)", size[0]) if size else None
    return int(m.group(1)) * (1024 if m.group(2) == "tb" else 1) if m else None


def tokens(s: dict, category: str) -> list[str]:
    """Every filter option the product fits: ["ram-4", "ram-6", "net-5g", ...]."""
    out = []
    for f, steps in _STEPS.get(category, []):
        out += [f"{f}-{n}" for n in steps if (s.get(f) or 0) >= n]
    if category in DEVICES:
        out += [f"storage-{n}" for n in _STORAGE if (_gigas(s.get("size")) or 0) >= n]
    elif s.get("size"):
        out.append(f"size-{s['size'][0]}")
    vals = dict(s, maker=str(s.get("chip") or "").replace("Google ", "").split(" ")[0])
    out += [f"{f}-{_slug(vals[f])}" for f in _EXACT.get(category, ()) if vals.get(f)]
    return out + [f"features-{k}" for k in s.get("features") or ()]


def facets(sheets: list[dict], category: str) -> list[dict]:
    """A section's filters from its products' sheets: [{"key", "label", "label_en", "options": [{"v", "label",
    "label_en", "n"}]}]. An option every product fits, or none, isn't a choice; a spec few products state isn't one."""
    count = Counter(t for s in sheets for t in tokens(s, category))
    names: dict[str, tuple[str, str]] = {}
    for s in sheets:
        if s.get("size"):
            names[f"size-{s['size'][0]}"] = (s["size"][1], values(s, category, True)["size"])
        for f in ("net", "cpu", "res", "panel"):
            if s.get(f):
                names[f"{f}-{_slug(s[f])}"] = (str(s[f]),) * 2
        if s.get("chip"):
            maker = s["chip"].replace("Google ", "").split(" ")[0]
            names[f"maker-{_slug(maker)}"] = (maker,) * 2
    names |= {f"features-{k}": (ar, en) for k, ar, en, _ in _FEATURES.get(category, [])}
    source = {"storage": lambda s: _gigas(s.get("size")), "maker": lambda s: s.get("chip")}

    def add(key: str, options: list[tuple[str, str, str]]):
        known = sum(bool(source.get(key, lambda s: s.get(key))(s)) for s in sheets)
        opts = [{"v": v, "label": ar, "label_en": en, "n": count[v]} for v, ar, en in options if 0 < count[v] < len(sheets)]
        if opts and known >= max(2, len(sheets) * KNOWN_SHARE):
            out.append({"key": key, "label": _FACET[key][0], "label_en": _FACET[key][1], "options": opts})

    def steps(key: str, ns) -> list[tuple[str, str, str]]:
        ar, en = _UNIT[key]
        return [(f"{key}-{n}", f"{'1 تيرا' if n == 1024 else f'{n} {ar}'} أو أكتر", f"{'1 TB' if n == 1024 else f'{n} {en}'} or more")
                # (a step that keeps the same products as the next one up says nothing more)
                for n, up in zip(ns, (*ns[1:], None)) if count[f"{key}-{n}"] != count.get(f"{key}-{up}")]

    def exact(key: str) -> list[tuple[str, str, str]]:
        got = [t for t in count if t.startswith(key + "-") and t in names]
        num = (lambda t: float(m.group()) if (m := re.search(r"[\d.]+", names[t][0])) else 0.0)
        return [(t, *names[t]) for t in sorted(got, key=(lambda t: (num(t), t)) if key == "size" else lambda t: (-count[t], t))]
    out: list[dict] = []
    if category in DEVICES:
        add("storage", steps("storage", _STORAGE))
    else:
        add("size", exact("size"))
    for f, ns in _STEPS.get(category, []):
        add(f, steps(f, ns))
    for f in _EXACT.get(category, ()):
        add(f, exact(f))
    if category in _FEATURES:
        add("features", exact("features"))
    return out
