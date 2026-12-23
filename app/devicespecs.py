"""A device's real specs (chip, main camera, battery, screen) as its store page writes them, read with no LLM call
(mahdy, 2026-12-23: the comparison under "أحسن موبايل من 20 لـ 40 ألف" said "strong for games", not which chip).

Two sources, on pages the price check opens anyway: what the page says of its own product (its data's description),
where a chip or a battery is the product's; and the page's visible words, where the menus and other products are too,
so a spec there counts only next to its own label ("Battery Capacity: 5200 mAh"). Nothing is guessed: a spec the page
doesn't write is left out. No rule per store: the labels are the words shops write in English and Arabic."""
from __future__ import annotations

import re
from collections import Counter

from .cards import latin_digits

MAIN_CAMERA_MIN = 12
FIELDS = ("chip", "camera", "battery", "charge", "screen", "hz", "panel")

_CHIP = re.compile(
    r"\b(snapdragon\s+(?:x\s+(?:elite|plus)|\d+[a-z]?\+?(?:\s+(?:elite|plus))?(?:\s+gen\s*\d+)?)"
    r"|dimensity\s+\d{3,5}[a-z]?\+?(?:[\s-]+(?:ultra|ultimate|max|pro|energy|apex|extreme|turbo)\b)?"
    r"|exynos\s+\d{3,4}|helio\s+[a-z]\d{2,3}(?:\s+(?:ultra|ultimate|pro|max)\b)?|kirin\s+\d{3,4}[a-z]?"
    r"|unisoc\s+(?:tiger\s+)?[a-z]{1,2}\d{3,4}|(?:google\s+)?tensor\s+g\d|apple\s+[am]\d{1,2}(?:\s+(?:pro|max|ultra|bionic)\b)?"
    r"|core\s+(?:ultra\s+)?i?[3579][\s-]+\d{3,5}[a-z]{0,2}|ryzen\s+(?:ai\s+)?[3579]\s+(?:pro\s+)?\d{3,4}[a-z]{0,2})", re.I)
_CHIP_LABEL = r"processor|chipset|\bcpu\b|\bsoc\b|معالج|المعالج|بروسيسور|شرائح"
_MP = r"(?<![\d.])(\d{1,3})\s?(?:mp\b|mega\s?pixels?|ميجا\s?بكسل|ميجا\s?بيكسل)"
_REAR = re.compile(r"(?:(?:main|primary|rear|back|triple|dual|quad)\s+(?:rear\s+)?cameras?|(?:الكاميرا|كاميرا)\s+"
                   r"(?:ال)?(?:رئيسية|رئيسيه|خلفية|خلفيه|أساسية|اساسية))(.{0,90})", re.I | re.S)
_FRONT = re.compile(r"front|selfie|أمامي|امامي|سيلفي", re.I)
_MAH = r"(?<![\d.,])(\d{1,2}[,.]?\d{3})\s?(?:m\s?ah\b|مل+ي\s?[اأ]مبير|مل+ي?\s?[اأ]مبير)"
_BATTERY = re.compile(r"(?:battery|البطارية|بطارية|البطاريه|بطاريه)((?:(?!power\s*bank|باور).){0,60}?)" + _MAH, re.I | re.S)
_MAH_BATTERY = re.compile(_MAH + r"[^.\n]{0,25}?(?:battery|بطارية)", re.I)
_CHARGE = re.compile(r"(?:charg\w*|شحن)[^\d]{0,40}(\d{2,3})\s?(?:w\b|watts?\b|وات|واط)"
                     r"|(?<![\d.])(\d{2,3})\s?(?:w|watts?|وات|واط)\b[^.\d]{0,25}(?:charg|wired|شحن)", re.I)
_INCH = re.compile(r"(?<![\d./])(\d{1,2}\.\d{1,2})\s?-?\s?(?:inch|\"|”|بوصة|بوصه|انش|إنش)", re.I)
_HZ = re.compile(r"(?<![\d.])(60|90|120|144|165|180|240)\s?(?:hz\b|هرتز)", re.I)
_PANEL = re.compile(r"\b((?:super\s+|dynamic\s+|ltpo\s+)?amoled|p?oled|ips(?:\s+lcd)?|lcd)\b", re.I)
_SCREEN_LABEL = re.compile(r"(?:display|screen|الشاشة|شاشة)(.{0,140})", re.I | re.S)


def _chip_name(text: str) -> str:
    """"MediaTek Dimensity 7400-Ultra" -> "Dimensity 7400 Ultra": one spelling for every store's."""
    words = re.sub(r"[\s-]+", " ", text).split()
    out = " ".join(w.upper() if re.fullmatch(r"[a-z]{1,2}\d+", w, re.I) else
                   w.capitalize() if w.isalpha() else w.lower() for w in words)
    # a processor's own number is written with its letters big ("i5 13420H")
    return re.sub(r"\b(\d{3,5}[a-z]{1,2})$", lambda m: m.group(1).upper(), out) \
        if re.match(r"core|ryzen", out, re.I) else out


def _chip(text: str, own: bool) -> str | None:
    names = [(m, _chip_name(m.group(1))) for m in _CHIP.finditer(text)]
    if not names:
        return None
    for m, name in names:
        if re.search(_CHIP_LABEL, text[max(0, m.start() - 45):m.start()], re.I):
            return name
    # with no label: the product's own words, or the only chip the whole page names
    return names[0][1] if own or len({n for _, n in names}) == 1 else None


def _number(rx: re.Pattern, text: str, lo: float, hi: float) -> float | None:
    for m in rx.finditer(text):
        n = float(next(g for g in reversed(m.groups()) if g).replace(",", ""))
        if lo <= n <= hi:
            return n
    return None


def _battery(text: str) -> int | None:
    for rx in (_BATTERY, _MAH_BATTERY):
        for m in rx.finditer(text):
            n = int(re.sub(r"\D", "", m.group(m.lastindex)))
            if 1500 <= n <= 15000:
                return n
    return None


def _camera(text: str) -> int | None:
    """The main camera's megapixels: the biggest of the ones named with it ("50MP main camera with OIS + 8MP
    ultrawide", "Rear cameras 50MP + 8MP"), never the front one's. Under MAIN_CAMERA_MIN it's a second camera whose
    main one we didn't read: nothing is said."""
    # "Dual rear camera 200+12 MP": the unit is each number's
    text = re.sub(r"(?<![\d.])(\d{1,3})\s*\+\s*(?=\d{1,3}\s*(?:\+\s*\d{1,3}\s*)*(?:mp\b|mega|ميجا))", r"\1MP + ", text, flags=re.I)
    found = []
    for m in _REAR.finditer(text):
        near = _FRONT.split(m.group(1))[0]
        found += [int(n) for n in re.findall(_MP, near, re.I)]
        if before := re.search(_MP + r"[\s\-]*(?:\w+\s)?$", text[max(0, m.start() - 24):m.start()], re.I):
            found.append(int(before.group(1)))
    found = [n for n in found if MAIN_CAMERA_MIN <= n <= 250]
    return max(found) if found else None


def _read(text: str, own: bool) -> dict:
    text = re.sub(r"\s+", " ", latin_digits(re.sub(r"&nbsp;|\\n|\\t|<[^>]+>", " ", text or "")))
    out: dict = {"chip": _chip(text, own), "camera": _camera(text), "battery": _battery(text)}
    if out["battery"] or own:
        out["charge"] = _number(_CHARGE, text, 10, 240)
    for m in _SCREEN_LABEL.finditer(text):
        near = m.group(1)
        out["screen"] = out.get("screen") or _number(_INCH, near, 4, 20)
        out["hz"] = out.get("hz") or _number(_HZ, near, 60, 240)
        if not out.get("panel") and (p := _PANEL.search(near)):
            out["panel"] = re.sub(r"\s+", " ", p.group(1)).upper().replace("SUPER ", "Super ").replace("DYNAMIC ", "Dynamic ")
    return {k: v for k, v in out.items() if v}


def read(own: str, visible=None) -> dict:
    """The specs a product page writes. `own`: what the page says of its own product; `visible`: a function giving the
    page's visible words, asked only when the first doesn't have the main specs (it costs the server time)."""
    got = _read(own, True)
    if visible is not None and not (got.get("chip") and got.get("battery") and got.get("camera")):
        got = {**_read(visible(), False), **got}
    return got


def merged(all_specs: list[dict | None]) -> dict:
    """One model's specs from its offers' pages: for each spec what most pages say, the first page's at a tie."""
    out = {}
    for f in FIELDS:
        said = [s[f] for s in all_specs if s and s.get(f)]
        if said:
            out[f] = Counter(said).most_common(1)[0][0]  # (equal counts keep the order they were met in)
    return out


def words(specs: dict) -> str:
    """The specs in one line, for the model that orders the products."""
    parts = [specs.get("chip"), specs.get("camera") and f"{specs['camera']} MP main camera",
             specs.get("battery") and f"{specs['battery']} mAh", specs.get("charge") and f"{specs['charge']:g} W charging",
             _screen(specs, "inch", "Hz")]
    return ", ".join(p for p in parts if p)


def _screen(s: dict, inch: str, hz: str) -> str:
    return " ".join(p for p in (s.get("panel"), s.get("screen") and f"{s['screen']:g} {inch}",
                                s.get("hz") and f"{s['hz']:g} {hz}") if p)


def rows(models: list[dict]) -> list[list[str]]:
    """The comparison's rows, one cell per model; a spec fewer than half of the models' pages write has no row."""
    cells = {
        "المعالج": [s.get("chip") or "" for s in models],
        "الكاميرا الأساسية": [f"{s['camera']} ميجابكسل" if s.get("camera") else "" for s in models],
        "البطارية والشحن": ["، ".join(x for x in (
            f"{s['battery']} مللي أمبير" if s.get("battery") else "",
            f"شحن {s['charge']:g} وات" if s.get("charge") else "") if x) for s in models],
        "الشاشة": [_screen(s, "بوصة", "هرتز") for s in models],
    }
    return [[name] + [c or "مش مكتوب" for c in row] for name, row in cells.items()
            if sum(bool(c) for c in row) * 2 >= len(models) and sum(bool(c) for c in row) >= 2]
