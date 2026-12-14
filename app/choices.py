"""Tap answers and next-step chips the shopper can trust: a chip that sends the shopper to another product, brand, size
or budget is only shown when our price index already has offers for it (fresh prices, trusted stores), so tapping it
ends with results and not with "nothing found". No LLM call: one database query per chip.

mahdy 2026-12-01: after "توشيبا" the agent offered تليفزيون / لابتوب / ثلاجة, and picking لابتوب found nothing.
"""
import json
import logging
import re
import time
from collections import Counter

from . import catalog, db, market, trust
from .deals import KIND_CATEGORY
from .query import (AR_PHRASES, AR_UNITS, AR_WORDS, BRANDS, KIND_WORDS, budget_in, english_words, is_accessory, kinds_in, names_brand,
                    shows_size, wanted_sizes)

log = logging.getLogger("choices")
_CATEGORY_KIND = {c: k for k, c in KIND_CATEGORY.items()}

MIN_OFFERS = 2      # one offer is a poor answer to a tap (feedback-think-like-shopper): a chip needs at least two
MIN_OPTIONS = 2     # fewer tap answers than this: add the kinds / brands the index really has
ADD_MAX = 4
ROWS = 300

# how a kind is written on a chip (KIND_WORDS holds folded spellings, e.g. "ثلاجه")
KIND_LABELS = {
    "tv": "تليفزيون", "refrigerator": "ثلاجة", "washing machine": "غسالة", "dishwasher": "غسالة أطباق", "air conditioner": "تكييف",
    "microwave": "ميكروويف", "water heater": "سخان", "cooker": "بوتاجاز", "vacuum": "مكنسة", "air fryer": "قلاية هوائية",
    "tablet": "تابلت", "phone": "موبايل", "laptop": "لابتوب", "earbuds": "سماعات", "speaker": "سماعة سبيكر",
    "watch": "ساعة سمارت", "freezer": "ديب فريزر", "fan": "مروحة", "printer": "طابعة", "router": "راوتر",
    "blender": "خلاط", "iron": "مكواة", "camera": "كاميرا", "perfume": "برفان",
}
# a brand's Arabic name on a chip ("samsung" -> "سامسونج"): the first Arabic spelling we know
_BRAND_AR = {}
# brands first, product lines after ("Apple iPhone 16" counts for Apple)
_BRAND_ORDER = sorted(BRANDS - {"iphone", "redmi", "poco", "soundcore"}) + ["iphone", "redmi", "poco", "soundcore"]
for _ar, _en in [*AR_WORDS.items(), *AR_PHRASES.items()]:
    # (not a unit's Arabic word: "حصان" is horsepower, "hp", not the brand HP)
    if _en in BRANDS and re.search("[؀-ۿ]", _ar) and _ar not in AR_UNITS.get(_en, "").split("|"):
        _BRAND_AR.setdefault(_en, _ar)


def _brands(eng: str) -> list[str]:
    return [w for w in eng.split() if w in BRANDS]


def _codes(eng: str) -> list[str]:
    """Model numbers ("a56", "s24", "fj16ex"): letters and digits in one word."""
    return [w for w in eng.split() if re.search(r"[a-z]", w) and re.search(r"\d", w) and w not in BRANDS]


def _need(text: str, lo=None, hi=None) -> dict:
    eng = english_words(text)
    t_lo, t_hi, _ = budget_in(text)
    return {"kinds": kinds_in(eng) | kinds_in(text), "brands": _brands(eng), "sizes": wanted_sizes(eng),
            "codes": _codes(eng), "budget": (t_lo, t_hi) if (t_lo or t_hi) else (lo, hi)}


def _changes(option: dict) -> bool:
    """The chip sends the shopper to a product, brand, size or budget we can look up (not "للجيم", "أنهي أحسن؟")."""
    return bool(option["kinds"] or option["brands"] or option["sizes"] or option["codes"] or any(option["budget"]))


def _merged(base: dict, option: dict) -> dict:
    """What the search after the tap asks for: the chip's own kind / brand / size / budget replace the request's (a
    chip is a change to the current request, as the planner reads it)."""
    out = {k: option[k] if (any(option[k]) if k == "budget" else option[k]) else base[k] for k in base}
    if option["kinds"] and option["kinds"] != base["kinds"]:  # a TV's "55 inch" or model isn't the laptop's
        out["sizes"], out["codes"] = option["sizes"], option["codes"]
    elif option["brands"] and set(option["brands"]) != set(base["brands"]):  # another brand: not the old model
        out["codes"] = option["codes"]
    return out


def _rows(need: dict) -> list[dict] | None:
    """Fresh offers of the index that may fit (None when the database can't be read)."""
    words = list(need["codes"]) + list(need["brands"])
    for k in need["kinds"]:
        words += [w for w in KIND_WORDS.get(k, (k,))][:3]
    if not words:
        return []
    now = time.time()
    try:
        return db.catalog_like(words[:8], market.current().code, now - catalog.FRESH_HOURS * 3600, ROWS,
                               now - catalog.FOUND_DAYS * 86400,
                               categories=tuple(KIND_CATEGORY[k] for k in sorted(need["kinds"]) if k in KIND_CATEGORY))
    except Exception as e:
        log.warning("choices: index not readable: %s", type(e).__name__)
        return None


def _kinds_of(row: dict) -> set[str]:
    kinds = kinds_in(row.get("title") or "")
    try:
        a = json.loads(row.get("attrs") or "{}")
    except ValueError:
        a = {}
    if isinstance(a, dict) and a.get("kind"):
        kinds |= kinds_in(str(a["kind"]))
    if not kinds and row.get("category") in _CATEGORY_KIND:  # "Samsung Galaxy A56" on a store's phones list
        kinds.add(_CATEGORY_KIND[row["category"]])
    return kinds


def _shown_store(row: dict) -> bool:
    """An offer the agent would show: a big store's own list, or a shop trusted enough."""
    if row.get("trust") is None and row.get("category") != db.FOUND:
        return True
    return trust.is_known(row["url"]) or (row.get("trust") or 0) >= catalog.MIN_TRUST


def _fits(row: dict, need: dict) -> bool:
    title = row.get("title") or ""
    price = row.get("price")
    if not isinstance(price, (int, float)) or price <= 0 or is_accessory(title):
        return False
    lo, hi = need["budget"]
    if (lo and price < lo) or (hi and price > hi):
        return False
    if need["kinds"] and not (_kinds_of(row) & need["kinds"]):  # the offer must SAY it's that kind of product
        return False
    if need["brands"] and not any(names_brand(title, b) for b in need["brands"]):
        return False
    low = title.lower().replace(" ", "").replace("-", "")
    if any(c.replace("-", "") not in low for c in need["codes"]):
        return False
    return all(shows_size(title, n, u) for n, u in need["sizes"]) and _shown_store(row)


def backed(need: dict) -> int | None:
    """How many fresh offers of the index fit this need (None: can't tell, the database didn't answer)."""
    rows = _rows(need)
    if rows is None:
        return None
    return len({r["url"] for r in rows if _fits(r, need)})


def _known(need: dict) -> bool:
    return bool(need["kinds"] or need["brands"] or need["codes"])


def doable(options: list[str], request: str, lo=None, hi=None, fill: bool = False, empty: bool = False) -> list[str]:
    """The chips worth showing for this request (`lo`/`hi`: the budget in force). A chip that names another kind,
    brand, model, size or budget stays only when the index has MIN_OFFERS offers for the search it leads to; other
    chips ("للشغل والدراسة", "أنهي أحسن؟") stay as they are, unless the answer shows nothing (`empty`): then only
    chips that lead to another search stay (live 2026-12-03: "compare RAM" under an answer with no offer). When the request itself is something the index doesn't
    know, a chip that only narrows it (size, budget) is kept: the search finds it on the web as it would without the
    chip; a chip that switches to another product or brand still needs offers. `fill`: tap answers to a question,
    so when fewer than MIN_OPTIONS are left, the kinds the index has for the brand asked for (or the brands it has
    for the kind) are added."""
    base = _need(request, lo, hi)
    base_known = backed(base) if _known(base) else 0
    if base_known is None:  # no database: nothing to check against, the chips stay as the planner wrote them
        return options
    kept = []
    for text in options:
        opt = _need(text)
        if not _changes(opt):
            if not empty:  # about the results ("قارن الرام", "أنهي أحسن؟"): nothing to tap on an empty answer
                kept.append(text)
            continue
        want = _merged(base, opt)
        if not _known(want):
            kept.append(text)  # "تحت 500" for "هدية": nothing to look up
            continue
        switches = bool(opt["kinds"] - base["kinds"] or set(opt["brands"]) - set(base["brands"]) or opt["codes"])
        if base_known < MIN_OFFERS and not switches:
            kept.append(text)
            continue
        n = backed(want)
        if n is None or n >= MIN_OFFERS:
            kept.append(text)
        else:
            log.info("choices: dropped %r for %r: %s offers in the index", text, request, n)
    if fill and len(kept) < MIN_OPTIONS:
        kept += [x for x in _from_index(base, kept) if x not in kept][:ADD_MAX - len(kept)]
    return kept


def _from_index(base: dict, have: list[str]) -> list[str]:
    """Tap answers the index can serve: for a brand with no kind ("توشيبا"), the kinds of product it has offers of;
    for a kind with no brand ("تلاجة"), its brands. Most offers first."""
    if bool(base["brands"]) == bool(base["kinds"]):
        return []
    rows = [r for r in _rows(base) or [] if _fits(r, base)]
    count: Counter = Counter()
    if base["brands"]:
        for r in rows:
            for k in _kinds_of(r):
                count[KIND_LABELS.get(k) or next((w for w in KIND_WORDS.get(k, ()) if re.search(r"[؀-ۿ]", w)), k)] += 1
    else:
        for r in rows:
            for b in _BRAND_ORDER:
                if b in (r.get("title") or "").lower() and names_brand(r["title"], b):
                    count[_BRAND_AR.get(b, b.title())] += 1
                    break
    taken = {english_words(h) for h in have}
    return [label for label, n in count.most_common() if n >= MIN_OFFERS and english_words(label) not in taken]
