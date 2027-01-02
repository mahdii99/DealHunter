"""Turn a free-text request (Arabic or English) into a structured query.

Rule-based by default (free, no API). If GEMINI_API_KEY is set, app.llm
can be used first and this module is the fallback.
"""
import re
import unicodedata
from functools import lru_cache

from .models import ParsedQuery
from .utils import normalize

# Small Arabic -> English vocabulary so stores (which index English titles) find results.
AR_VOCAB = {
    "باور بانك": "power bank", "باوربانك": "power bank", "شاحن متنقل": "power bank",
    "بطارية متنقلة": "power bank", "بطاريه متنقله": "power bank",
    "شاحن": "charger", "كابل": "cable", "وصلة": "cable", "سماعة": "earbuds", "سماعه": "earbuds",
    "ايربودز": "earbuds", "سماعات": "earbuds", "ساعة ذكية": "smart watch", "ساعه ذكيه": "smart watch",
    "موبايل": "phone", "تليفون": "phone", "لابتوب": "laptop", "ماوس": "mouse", "كيبورد": "keyboard",
    "سريع": "fast", "لاسلكي": "wireless", "وايرلس": "wireless",
}
STOPWORDS = {
    "عايز", "عاوز", "محتاج", "ابغى", "اريد", "ارخص", "أرخص", "رخيص", "حلو", "كويس", "في", "من", "على",
    "علي", "لو", "سمحت", "ممكن", "يا", "ال", "the", "a", "an", "i", "want", "need", "cheap", "cheapest",
    "best", "for", "with", "please", "find", "me", "جنيه", "ج", "egp", "le",
}
# "في حدود 500": what a shopper still calls "around" that amount. Over it only a little (live 2026-12-02: 33,100 and
# 34,444 for "في حدود 30 ألف" read as over budget), and such an offer is marked "a bit over your budget"
AROUND_LOW, AROUND_HIGH = 0.7, 1.05
# a budget the shopper wrote, read with no model. An amount is a number with its thousands word ("15 ألف", "15k")
# and maybe its currency; the words before it say how it limits the price
_AMOUNT = r"(\d[\d,]*(?:\.\d+)?)\s*(الف|ألف|آلاف|الاف|k(?![a-z]))?\s*(?:جنيه|جنية|جنيهات|ج\.?\s?م|egp|le(?![a-z])|pounds?)?"
_UNDER = r"تحت|اقل من|أقل من|مش اكتر من|مش أكتر من|ما يزيدش عن|ميزانيتي|ميزانيه|ميزانية|بحد اقصى|بحد أقصى|لحد|under|below|less than|max|<"
_OVER = r"فوق|اكتر من|أكتر من|اكثر من|أكثر من|over|above|more than|min|>"
_AROUND = r"في حدود|فى حدود|حدود|حوالي|حوالى|تقريبا|تقريبًا|around|about|approximately|~"
_FROM_TO = re.compile(rf"(?:من|بين|between|from)\s*{_AMOUNT}\s*(?:-|–|لحد|لـ|ل|الى|إلى|و|to|and)\s*{_AMOUNT}", re.I)
_DASHED = re.compile(rf"(?<![\w.]){_AMOUNT}\s*(?:-|–)\s*{_AMOUNT}", re.I)
# "20 الف ل 40 الف" with no "من": a range when the first amount says it is money itself ("ايفون 15 ل 20 الف" isn't)
_THOUSANDS_TO = re.compile(rf"(?<![\w.])(?=\d[\d,.]*\s*(?:الف|ألف|آلاف|الاف|k(?![a-z])|جنيه)|\d{{4,}}|\d+,\d{{3}}){_AMOUNT}\s*"
                           rf"(?:لحد|لـ|ل|الى|إلى|to)\s*{_AMOUNT}", re.I)
_LIMITED = re.compile(rf"(?:(?P<u>{_UNDER})|(?P<o>{_OVER})|(?P<a>{_AROUND}))\s*{_AMOUNT}", re.I)
# an amount alone counts only with a money word next to it ("موبايل 15 ألف", "بـ 9000 جنيه"): "ايفون 15" is a model
_BARE = re.compile(r"(?:(?<![\w])بـ?\s*)?(\d[\d,]*(?:\.\d+)?)\s*(?:(الف|ألف|آلاف|الاف|k(?![a-z]))\s*(?:جنيه|جنية|جنيهات|ج\.?\s?م|egp)?"
                   r"|(?:جنيه|جنية|جنيهات|ج\.?\s?م|egp|le(?![a-z])|pounds?))", re.I)


def _money(num: str, thousands: str | None) -> float | None:
    try:
        n = float(num.replace(",", ""))
    except ValueError:
        return None
    if thousands and n < 1000:
        n *= 1000
    return n if n > 0 else None


_MONEY_WORD = re.compile(r"الف|ألف|آلاف|الاف|\dk|جنيه|جنية|ج\.?\s?م|egp|le\b|pound", re.I)
_UNIT_AFTER = re.compile(r"\s*(?:بوصه|بوصة|انش|inch|قدم|كيلو|kg|لتر|liter|مل(?![\u0600-\u06ff])|ml|مللي|ملي|جيجا|gb|tb|تيرا|وات|w\b|"
                         r"حصان|hp|mah|امبير|hz|mp|سم(?![\u0600-\u06ff])|cm)", re.I)


def _is_price(text: str, m: re.Match, *amounts: float) -> bool:
    """The amounts are a price: a money word says so, or each is a big number with no unit after it ("من 9000 لـ
    12000"), never a size range ("50 - 60 بوصة", "تحت 65 بوصة")."""
    if _UNIT_AFTER.match(text, m.end()):
        return False  # "10 الاف مللي" is a power bank's size
    return bool(_MONEY_WORD.search(m.group(0))) or all(n >= 100 for n in amounts)


# "4K", "8K": a screen's or camera's resolution, not 4,000 EGP (live 2026-12-02: "شاشة LG 55 4K" was searched at
# 2,800-4,200). A bare "Nk" with one of these numbers and no money word after it is never a budget
_RESOLUTION_K = {"1", "2", "3", "4", "5", "6", "8", "10", "12", "16"}
_CURRENCY = re.compile(r"جنيه|جنية|ج\.?\s?م|egp|le(?![a-z])|pound", re.I)


def _bare_price(text: str) -> re.Match | None:
    """The first amount with a money word next to it ("موبايل 15 ألف", "15k", "بـ 9000 جنيه"), skipping a
    resolution ("4K", "8k") written with no currency."""
    for m in _BARE.finditer(text):
        thousands = (m.group(2) or "").lower()
        if thousands == "k" and m.group(1) in _RESOLUTION_K and not _CURRENCY.search(m.group(0)):
            continue
        return m
    return None


# amounts written in words, the way Egyptians type a budget ("من الف لالفين", "تلات تلاف", "الف ونص", "خمسمية
# جنيه"): turned into digits with their thousands word ("1 الف"), so the budget readers below see them (live
# 2026-12-19: "اير بودز من الف لالفين" read as no budget at all, and 100 EGP wired earphones were shown)
_AR = r"(?<![\u0600-\u06ff\w])"  # word start (an Arabic letter or a digit before it is another word)
_AR_END = r"(?![\u0600-\u06ff\w])"
_ONES = {"تلات": 3, "تلاتة": 3, "تلاته": 3, "ثلاث": 3, "ثلاثة": 3, "ثلاثه": 3, "اربع": 4, "اربعة": 4, "اربعه": 4,
         "أربع": 4, "أربعة": 4, "خمس": 5, "خمسة": 5, "خمسه": 5, "ست": 6, "ستة": 6, "سته": 6, "سبع": 7, "سبعة": 7,
         "سبعه": 7, "تمن": 8, "تمان": 8, "تمانية": 8, "تمانيه": 8, "ثمان": 8, "ثمانية": 8, "ثماني": 8, "تسع": 9,
         "تسعة": 9, "تسعه": 9, "عشر": 10, "عشرة": 10, "عشره": 10}
_TEENS_TENS = {"حداشر": 11, "احداشر": 11, "اتناشر": 12, "اطناشر": 12, "تلتاشر": 13, "اربعتاشر": 14, "اربعطاشر": 14,
               "خمستاشر": 15, "خمسطاشر": 15, "ستاشر": 16, "سطاشر": 16, "سبعتاشر": 17, "سبعطاشر": 17,
               "تمنتاشر": 18, "تمنطاشر": 18, "تسعتاشر": 19, "تسعطاشر": 19, "عشرين": 20, "تلاتين": 30, "ثلاثين": 30,
               "اربعين": 40, "أربعين": 40, "خمسين": 50, "ستين": 60, "سبعين": 70, "تمانين": 80, "ثمانين": 80,
               "تسعين": 90, "مية": 100, "ميه": 100, "مائة": 100, "مئة": 100}
_HUNDREDS = {"مية": 100, "ميه": 100, "مائة": 100, "مئة": 100, "ميت": 100, "ميتين": 200, "متين": 200, "مئتين": 200,
             "مائتين": 200, "تلتمية": 300, "تلاتمية": 300, "تلتميه": 300, "ثلاثمائة": 300, "ربعمية": 400,
             "ربعميه": 400, "اربعمية": 400, "أربعمائة": 400, "اربعمائة": 400, "خمسمية": 500, "خمسميه": 500,
             "خمسمائة": 500, "ستمية": 600, "ستميه": 600, "ستمائة": 600, "سبعمية": 700, "سبعميه": 700,
             "سبعمائة": 700, "تمنمية": 800, "تمنميه": 800, "ثمانمائة": 800, "تسعمية": 900, "تسعميه": 900,
             "تسعمائة": 900}
_THOUSAND_WORD = r"(?:الف|ألف|آلاف|الاف|ألاف|تلاف|تالاف|آلف)"
_ALT = lambda words: "|".join(sorted(map(re.escape, words), key=len, reverse=True))
_COUNT_THOUSANDS = re.compile(rf"{_AR}(?P<pre>[لب]ـ?)?(?P<n>{_ALT(list(_ONES) + list(_TEENS_TENS))})\s+{_THOUSAND_WORD}{_AR_END}")
_TWO_THOUSAND = re.compile(rf"{_AR}(?P<pre>[لبو]ـ?)?(?:الفين|ألفين|الفان|ألفان){_AR_END}")
_ONE_THOUSAND = re.compile(rf"(?<!\d )(?<!\d){_AR}(?P<pre>[لب]ـ?)?(?:الف|ألف){_AR_END}")
_HUNDRED_WORD = re.compile(rf"{_AR}(?P<pre>[لب]ـ?)?(?P<n>{_ALT(_HUNDREDS)}){_AR_END}")
_AND_HALF = re.compile(r"(\d+(?:\.\d+)?) الف\s+(?:و\s*نص|ونص|و\s*نصف|ونصف)" + _AR_END)
# a lone "الف" is money only next to a price word: "من الف", "تحت الف", "الف جنيه" (never "ألف ليلة وليلة")
_MONEY_CUE_BEFORE = re.compile(r"(?:من|لحد|تحت|فوق|حدود|حوالي|حوالى|تقريبا|اقل من|أقل من|اكتر من|أكتر من|ميزانيتي|"
                               r"ميزانية|ميزانيه|بين|max|under|around)\s*$")
_MONEY_CUE_AFTER = re.compile(r"\s*(?:جنيه|جنية|جنيهات|ج\.?\s?م|egp|و\s*نص|ونص|لـ?\s*\d|لالف|لألف|ل\s*الف|$)")


def money_words(text: str) -> str:
    """The text with budgets written in Arabic words as digits and a thousands word: "من الف لالفين" -> "من 1 الف ل
    2 الف", "تلات تلاف" -> "3 الف", "الف ونص" -> "1.5 الف", "خمسمية جنيه" -> "500 جنيه". Other words stay."""
    text = _COUNT_THOUSANDS.sub(lambda m: f"{m.group('pre') or ''} {_ONES.get(m.group('n')) or _TEENS_TENS[m.group('n')]} الف",
                                text)
    text = _TWO_THOUSAND.sub(lambda m: f"{m.group('pre') or ''} 2 الف", text)

    def one(m: re.Match) -> str:
        if m.group("pre") or _MONEY_CUE_BEFORE.search(text[:m.start()]) or _MONEY_CUE_AFTER.match(text, m.end()):
            return f"{m.group('pre') or ''} 1 الف"
        return m.group(0)
    text = _ONE_THOUSAND.sub(one, text)
    text = _AND_HALF.sub(lambda m: f"{float(m.group(1)) + 0.5:g} الف", text)

    def hundreds(m: re.Match) -> str:  # ("ميت مرة" is no money)
        if m.group("pre") or _MONEY_CUE_BEFORE.search(text[:m.start()]) or _MONEY_CUE_AFTER.match(text, m.end()):
            return f"{m.group('pre') or ''} {_HUNDREDS[m.group('n')]}"
        return m.group(0)
    text = _HUNDRED_WORD.sub(hundreds, text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def budget_in(text: str) -> tuple[float | None, float | None, list[str]]:
    """The price range the shopper wrote, read with no model, as (min, max, the phrases that say it):
    "تحت 2000" -> (None, 2000), "فوق 10 الاف" -> (10000, None), "من 9 لـ 12 ألف" -> (9000, 12000), and "في حدود
    15 ألف" / "حوالي 15k" / "موبايل 15 ألف جنيه" -> a band near 15,000 (what a shopper still calls "around" it).
    A bare number with no price word ("ايفون 15", "شاشة 55") is never a budget. Amounts in words count too
    ("من الف لالفين": money_words)."""
    text = money_words(normalize(text or ""))
    if m := _FROM_TO.search(text) or _DASHED.search(text) or _THOUSANDS_TO.search(text):
        thousands = m.group(2) or m.group(4)  # "من 9 لـ 12 ألف": the first end takes the second's thousands word
        lo, hi = _money(m.group(1), thousands), _money(m.group(3), m.group(4) or thousands)
        if lo and hi and _is_price(text, m, lo, hi):
            return min(lo, hi), max(lo, hi), [m.group(0)]
    lo = hi = None
    said: list[str] = []
    for m in _LIMITED.finditer(text):
        n = _money(m.group(4), m.group(5))
        if not n or not _is_price(text, m, n):
            continue
        said.append(m.group(0))
        if m.group("u"):
            hi = n
        elif m.group("o"):
            lo = n
        else:
            lo, hi = round(n * AROUND_LOW), round(n * AROUND_HIGH)
    if not said and (m := _bare_price(text)) and (n := _money(m.group(1), m.group(2))) and n >= 50 \
            and _is_price(text, m, n):
        lo, hi = round(n * AROUND_LOW), round(n * AROUND_HIGH)
        said.append(m.group(0))
    if lo and hi and lo > hi:
        lo, hi = hi, lo
    return lo, hi, said


def around_amount(lo: float | None, hi: float | None) -> float | None:
    """The amount a band for "في حدود X" was made from (lo = 70% of X, hi = 105% of X), or None for any other range
    ("تحت 1500", "من 9 لـ 12 ألف"). An offer above it is in the band but over what the shopper said: marked so."""
    if not lo or not hi:
        return None
    x = hi / AROUND_HIGH
    return round(x) if abs(lo - x * AROUND_LOW) <= max(2.0, x * 0.002) else None


# a follow-up that is only another amount: "طب لو ب ١٥٠٠", "ولو 2000؟", "خليها 1500", "ب 3 الاف"
_NEW_AMOUNT = re.compile(
    r"^\s*(?:(?:طب|طيب|و|ولو|لو|بس|خلي|خليها|خليه|خلاص|ممكن|يبقي|يبقى|معايا|معاي|بقي|بقى)\s+)*(?P<b>ب|بـ|بي|ل|لـ|لحد)?\s*"
    r"(?P<n>\d[\d,.]*)\s*(?P<k>k|الف|ألف|الاف|آلاف|الآف|تلاف)?\s*(?:جنيه|جنيها|ج\.?م\.?|egp)?\s*(?:بس|كده)?\s*[؟?.!]*\s*$", re.I)


def _new_amount(text: str, lo: float | None, hi: float | None) -> tuple[float | None, float | None, list[str]]:
    """The budget (lo, hi) in force with the amount a follow-up gives instead ("طب لو ب ١٥٠٠" after "في حدود 1000"):
    the same kind of budget. Only an amount near the old one: a bare "256" or "15" after it is a storage or a model."""
    m = _NEW_AMOUNT.match(money_words(normalize(text or "")))
    if not m or not (lo or hi):
        return None, None, []
    n, old = _money(m.group("n"), m.group("k")), hi or lo
    if not n or n < 50 or not old / 5 <= n <= old * 5 or (not m.group("b") and n in _STORAGE_AMOUNTS):
        return None, None, []
    if lo and hi:
        lo, hi = round(n * AROUND_LOW), round(n * AROUND_HIGH)
    else:
        lo, hi = (n, None) if lo else (None, n)
    return lo, hi, [m.group(0).strip()]


_STORAGE_AMOUNTS = {64, 128, 256, 512, 1024}


_AGE = re.compile(
    r"(?:(?<![\u0600-\u06ff])(?:مقاس|سن|عمر|من|size|ages?|aged)\s+)*\d{1,2}\s*(?:(?:-|–|ل|لـ|لحد|الي|الى|إلى|او|أو|و|to)\s*\d{1,2}\s*)?"
    r"(?:سنين|سنوات|سنه|سنة|شهور|اشهر|أشهر|شهر|years?|yrs?|months?)(?![a-z\u0600-\u06ff])", re.I)


def without_age(text: str) -> str:
    """The text without a child's age ("من 4 ل 5 سنين", "4-5 years"): a size to check on the page, never a model
    number the titles must have (live 2026-12-26, no judge: girls' clothes for 4-5 years matched "4 5" against
    processors, and kept 1 of 69)."""
    return " ".join(_AGE.sub(" ", normalize(text or "")).split())


def latest_budget(said: str) -> tuple[float | None, float | None, list[str]]:
    """The budget in the shopper's newest message that states one (messages joined with " | "): a later budget
    replaces an earlier one, never mixes with it ("تحت 1500" then "فوق 1000" is not 1000-1500)."""
    lo, hi, phrases = None, None, []
    for part in (said or "").split(" | "):
        got = budget_in(part)
        if not got[2]:  # (live 2026-12-25: "طب لو ب ١٥٠٠" after a budget of 1000 kept the 700-1050)
            got = _new_amount(part, lo, hi)
        if got[2]:
            lo, hi, phrases = got
    return lo, hi, phrases


def without_budget(text: str) -> str:
    """The request without its budget ("في حدود 15 ألف"): a price is not a product word to search or match."""
    text = normalize(text or "")
    if budget_in(text)[2]:
        text = money_words(text)  # (amounts in words too: "من الف لالفين")
    # every budget it states: "في حدود 10 الاف (السعر من 7000 لحد 10500 ج.م)" (the request with the range in force
    # added to it) has two, and budget_in reads one at a time (live 2026-12-14: the "10" left behind read as a model
    # number, "Samsung 10", and every Samsung phone in the budget was shown as "another model")
    for _ in range(4):
        phrases = [p for p in budget_in(text)[2] if p.strip() and p in text]
        if not phrases:
            break
        for phrase in phrases:
            text = text.replace(phrase, " ")
    text = re.sub(r"\(\s*(?:السعر)?\s*\)", " ", text)  # (the brackets the range was written in)
    return re.sub(r"\s+", " ", text).strip()


UNIT_TOKEN = re.compile(r"^\d+(?:\.\d+)?(mah|w|gb|tb|mp|hz|inch|ml)$")
_BATTERY = re.compile(r"power\s*bank|powerbank|باور|بطاري|شاحن|امبير|أمبير|mah", re.I)


def battery_request(text: str) -> bool:
    """The request is for a battery or a power bank: its "مللي" is mAh, not millilitres."""
    return bool(_BATTERY.search(text or ""))


def parse_query(raw: str) -> ParsedQuery:
    min_price, max_price, _ = budget_in(raw)
    text = without_budget(raw.strip())

    # Arabic capacity phrasing: "10000 مللي" / "10 الاف مللي"
    # "مللي" is mAh for a battery ("باور بانك 10 الاف مللي") and millilitres for anything else ("برفان 100 مللي")
    unit = "mah" if battery_request(text) else "ml"
    text = re.sub(r"(\d+)\s*(?:الاف|آلاف|ألف|الف)\s*(?:مللي|ملي|مل)", lambda m: f" {int(m.group(1)) * 1000}{unit} ", text)
    text = re.sub(r"(\d+(?:\.\d+)?)\s*(?:مللي|ملي|ملل|مل)(?![\u0600-\u06ff])(?:\s*(?:امبير|أمبير))?", rf" \1{unit} ", text)
    text = re.sub(r"(\d+(?:\.\d+)?)\s*وات", r" \1w ", text)
    text = re.sub(r"(\d+)\s*جيجا", r" \1gb ", text)
    text = re.sub(r"\bpowerbank\b", "power bank", text)

    for ar in sorted(AR_VOCAB, key=len, reverse=True):
        text = text.replace(ar, f" {AR_VOCAB[ar]} ")

    tokens = [t.strip(".,!?؟،") for t in text.split()]
    tokens = [t for t in tokens if t and t not in STOPWORDS]

    must_have = [t for t in tokens if UNIT_TOKEN.match(t)]
    keywords = [t for t in tokens if t not in must_have and not re.search(r"[؀-ۿ]", t)]
    # keep untranslated Arabic words only if nothing else is left
    if not keywords:
        keywords = [t for t in tokens if t not in must_have]
    return ParsedQuery(raw=raw, keywords=keywords, must_have=must_have, max_price=max_price, min_price=min_price)


# Words shoppers write in Arabic for brands, kinds of products and units, with the English word stores use in their
# titles. Matched word by word (never inside another word). Used when no model is free to translate the request:
# the big stores' own search pages (English titles) are searched with these words.
AR_WORDS = {
    # brands
    "سامسونج": "samsung", "شاومي": "xiaomi", "ريلمي": "realme", "اوبو": "oppo", "أوبو": "oppo", "ابل": "apple",
    "آبل": "apple", "ايفون": "iphone", "آيفون": "iphone", "هواوي": "huawei", "انفنكس": "infinix",
    "إنفينكس": "infinix", "انفينكس": "infinix", "تكنو": "tecno", "هونر": "honor", "نوكيا": "nokia", "فيفو": "vivo",
    "موتورولا": "motorola", "لينوفو": "lenovo", "ديل": "dell", "ايسر": "acer", "أيسر": "acer", "اسوس": "asus",
    "أسوس": "asus", "توشيبا": "toshiba", "شارب": "sharp", "تورنيدو": "tornado", "فريش": "fresh",
    "زانوسي": "zanussi", "بيكو": "beko", "اريستون": "ariston", "يونيون": "unionaire", "كاريير": "carrier",
    "جري": "gree", "هايسنس": "hisense", "سوني": "sony", "باناسونيك": "panasonic", "فيليبس": "philips",
    "براون": "braun", "انكر": "anker", "أنكر": "anker", "ساوندكور": "soundcore", "بوش": "bosch",
    "كينوود": "kenwood", "تيفال": "tefal", "هيتاشي": "hitachi", "ميديا": "midea", "شاومى": "xiaomi",
    "اورايمو": "oraimo", "أورايمو": "oraimo", "هاما": "hama", "بيسوس": "baseus", "ايدفاير": "edifier",
    # product lines written alone ("ريدمي نوت 14")
    "ريدمي": "redmi", "ردمي": "redmi", "بوكو": "poco", "جالاكسي": "galaxy", "جلاكسي": "galaxy", "جالكسي": "galaxy",
    "ايربودز": "airpods",
    # kinds of products
    "شاشة": "tv", "شاشه": "tv", "تلفزيون": "tv", "تليفزيون": "tv", "غسالة": "washing machine",
    "غساله": "washing machine", "تلاجة": "refrigerator", "تلاجه": "refrigerator", "ثلاجة": "refrigerator",
    "ثلاجه": "refrigerator", "تكييف": "air conditioner", "مكيف": "air conditioner", "ميكروويف": "microwave",
    "سخان": "water heater", "بوتاجاز": "cooker", "مكنسة": "vacuum", "مكنسه": "vacuum", "قلاية": "air fryer",
    "قلايه": "air fryer", "جراب": "case", "جرابات": "case", "كفر": "cover", "حافظة": "case", "اسكرينة": "protector",
    "اسكرينه": "protector", "لاصقة": "protector", "تابلت": "tablet", "ايباد": "ipad", "موبايل": "phone", "تليفون": "phone",
    "لابتوب": "laptop", "لاب": "laptop", "سماعة": "earbuds", "سماعه": "earbuds", "سماعات": "earbuds",
    "ساعة": "watch", "ساعه": "watch", "شاحن": "charger", "خلاط": "blender", "مكواة": "iron", "مكواه": "iron",
    "ديب": "freezer", "فريزر": "freezer", "مروحة": "fan", "مروحه": "fan", "كاميرا": "camera", "طابعة": "printer",
    "طابعه": "printer", "راوتر": "router", "بلايستيشن": "playstation",
    # clothes and shoes
    "جاكيت": "jacket", "جاكت": "jacket", "جواكت": "jacket", "جاكيتات": "jacket", "بالطو": "coat", "بلطو": "coat",
    "جينز": "jeans", "بنطلون": "pants", "بنطلونات": "pants", "هودي": "hoodie", "هودى": "hoodie", "تيشيرت": "t-shirt",
    "تيشرت": "t-shirt", "قميص": "shirt", "بلوفر": "sweater", "سويتر": "sweater", "فستان": "dress", "جزمة": "shoes",
    "جزمه": "shoes", "حذاء": "shoes", "كوتشي": "sneakers", "كوتش": "sneakers", "بيجامة": "pajamas",
    "بيجامه": "pajamas", "شورت": "shorts", "ترينج": "tracksuit", "ترنج": "tracksuit", "شراب": "socks",
    # units and model words
    "بوصة": "inch", "بوصه": "inch", "انش": "inch", "قدم": "ft", "اقدام": "ft", "وات": "w", "واط": "w", "كيلو": "kg", "جيجا": "gb", "جيجابايت": "gb", "تيرا": "tb",
    "حصان": "hp", "لتر": "liter", "برو": "pro", "بلس": "plus", "ماكس": "max", "الترا": "ultra", "ألترا": "ultra",
    "لايت": "lite", "ميني": "mini", "نوت": "note", "نووت": "note", "اوتوماتيك": "automatic", "أوتوماتيك": "automatic", "اتوماتيك": "automatic",
    "ساخن": "heat", "سخن": "heat", "بارد": "cool", "نوفروست": "no frost", "ديفروست": "defrost",
    "كريستال": "crystal", "سمارت": "smart", "انفرتر": "inverter", "ديجيتال": "digital", "وايرلس": "wireless",
    "لاسلكي": "wireless", "لاسلكيه": "wireless", "بلوتوث": "bluetooth", "بلوتووث": "bluetooth",
    "العاب": "gaming", "الالعاب": "gaming", "للالعاب": "gaming", "للعاب": "gaming", "جيمنج": "gaming",
    "جيمينج": "gaming", "جيمنغ": "gaming", "جيمر": "gaming", "قيمنق": "gaming",
    "هيدفون": "headphones", "هيدسيت": "headset", "سبيكر": "speaker", "اسبيكر": "speaker",
    # accessories, so a request for one is understood as one (and its results aren't left out as accessories)
    "شنطة": "bag", "شنطه": "bag", "حقيبة": "bag", "حقيبه": "bag", "ستاند": "stand", "حامل": "holder",
    "منظف": "cleaner", "كابل": "cable", "وصلة": "cable", "وصله": "cable", "ماوس": "mouse", "كيبورد": "keyboard",
    # beauty and personal care: brands
    "لانكوم": "lancome", "لوريال": "loreal", "ميبلين": "maybelline", "مايبلين": "maybelline", "نيفيا": "nivea",
    "دوف": "dove", "بانتين": "pantene", "جارنييه": "garnier", "جارنيه": "garnier", "سيرافي": "cerave",
    "سيرافيه": "cerave", "فيشي": "vichy", "بيوديرما": "bioderma", "ايفا": "eva", "إيفا": "eva", "ستارفيل": "starville",
    "نيوتروجينا": "neutrogena", "اسنس": "essence", "إسنس": "essence", "بورجوا": "bourjois", "ريميل": "rimmel",
    "فلورمار": "flormar", "نارس": "nars", "شانيل": "chanel", "ديور": "dior", "فيرساتشي": "versace",
    "فرزاتشي": "versace", "ارماني": "armani", "أرماني": "armani", "جوتشي": "gucci", "غوتشي": "gucci",
    "بربري": "burberry", "زارا": "zara", "بالموليف": "palmolive", "صانسيلك": "sunsilk", "سانسيلك": "sunsilk",
    "تريزيمي": "tresemme", "فاتيكا": "vatika", "ريمنجتون": "remington", "بيبيليس": "babyliss",
    "بابليس": "babyliss", "سيتافيل": "cetaphil", "اوليه": "olay", "أوليه": "olay", "جيليت": "gillette",
    "ريكسونا": "rexona", "لاتافا": "lattafa", "لطافة": "lattafa", "كيكو": "kiko", "كاتريس": "catrice",
    "ريفلون": "revlon", "كلينيك": "clinique", "ايسترلودر": "esteelauder", "اوردينري": "ordinary",
    "إيفرز": "evers", "شيجلام": "sheglam", "انفيوزد": "infused", "يوسيرين": "eucerin",
    "ايسدين": "isdin", "سباستيان": "sebastian", "كيراستاس": "kerastase", "شوارزكوف": "schwarzkopf", "جليس": "gliss",
    "كامينا": "kamena", "هيمالايا": "himalaya", "فازلين": "vaseline", "جونسون": "johnsons",
    # beauty and personal care: kinds of products
    "برفان": "perfume", "بارفان": "perfume", "برفيوم": "perfume", "بيرفيوم": "perfume", "عطر": "perfume",
    "عطور": "perfume", "سبلاش": "splash", "ديودرانت": "deodorant", "شامبو": "shampoo", "بلسم": "conditioner",
    "كونديشنر": "conditioner", "سيروم": "serum", "سيرم": "serum", "كريم": "cream", "مرطب": "moisturizer",
    "لوشن": "lotion", "غسول": "cleanser", "تونر": "toner", "روج": "lipstick", "ماسكرا": "mascara",
    "ماسكارا": "mascara", "مسكرة": "mascara", "ايلاينر": "eyeliner", "ايلانر": "eyeliner", "كحل": "eyeliner",
    "فاونديشن": "foundation", "كونسيلر": "concealer", "بودرة": "powder", "بودره": "powder", "بلاشر": "blush",
    "بلشر": "blush", "هايلايتر": "highlighter", "ايشادو": "eyeshadow", "باليت": "palette", "جلوس": "gloss",
    "مانيكير": "nail polish", "مناكير": "nail polish", "استشوار": "hair dryer", "سشوار": "hair dryer",
    "سيشوار": "hair dryer", "اسشوار": "hair dryer", "ابيلاتور": "epilator", "تريمر": "trimmer", "صابون": "soap",
    "صابونة": "soap", "ماسك": "mask", "صبغة": "hair color", "صبغه": "hair color", "ميكب": "makeup",
    "مكياج": "makeup", "ميكاب": "makeup", "سكرب": "scrub",
    "مقشر": "scrub", "زيت": "oil", "جل": "gel", "رموش": "lashes", "فرشاة": "brush", "فرشاه": "brush",
    "مزيل": "remover", "تستر": "tester", "تواليت": "edt", "اكستريت": "parfum", "إكستريت": "parfum", "مات": "matte", "هيالورونيك": "hyaluronic", "نياسيناميد": "niacinamide",
    "ريتينول": "retinol", "كولاجين": "collagen", "كيراتين": "keratin", "ارجان": "argan", "أرجان": "argan",
    "بشرة": "skin", "بشره": "skin", "للبشرة": "skin", "للبشره": "skin", "شعر": "hair", "للشعر": "hair",
    "حريمي": "women", "نسائي": "women", "رجالي": "men", "للرجال": "men", "للستات": "women", "للبنات": "women",
    # beauty units: millilitres and grams
    "مل": "ml", "ملي": "ml", "مللي": "ml", "ملل": "ml", "ميلي": "ml", "جرام": "gram", "جم": "gram", "غرام": "gram",
}
# Brands and words shoppers write as several Arabic words ("جي بي ال" = JBL): made one word before anything else.
AR_PHRASES = {
    "جي بي ال": "jbl", "جى بى ال": "jbl", "جي بي إل": "jbl", "ال جي": "lg", "ال جى": "lg", "إل جي": "lg",
    "اتش بي": "hp", "اتش بى": "hp", "إتش بي": "hp", "تي سي ال": "tcl", "تى سى ال": "tcl", "ام اس اي": "msi",
    "إم إس آي": "msi", "ون بلس": "oneplus", "وان بلس": "oneplus", "لاب توب": "لابتوب", "نو فروست": "نوفروست",
    "مكبر صوت": "speaker", "هيد فون": "هيدفون", "سمارت واتش": "smartwatch", "ساعة ذكية": "smartwatch",
    "ساعه ذكيه": "smartwatch",
    "ايفون اكس ماكس": "iphone xs max", "ايفون اكس اس ماكس": "iphone xs max", "ايفون اكس اس": "iphone xs",
    "ايفون اكس ار": "iphone xr", "ايفون اكس": "iphone x", "ايفون اس اي": "iphone se", "ايفون إكس": "iphone x",
    "آيفون اكس": "iphone x", "آيفون اكس ماكس": "iphone xs max", "اكس ماكس": "iphone xs max",
    "شنطة سفر": "luggage", "شنطه سفر": "luggage", "شنط سفر": "luggage", "حقيبة سفر": "luggage", "حقيبه سفر": "luggage",
    "حقائب سفر": "luggage", "شنطة السفر": "luggage", "شنطه السفر": "luggage", "شنط السفر": "luggage",
    # a kind named in two words whose first word alone is another kind ("غسالة" is a washing machine)
    "غسالة اطباق": "dishwasher", "غسالة أطباق": "dishwasher", "غساله اطباق": "dishwasher", "غساله أطباق": "dishwasher",
    "غسالة الاطباق": "dishwasher", "غسالة الأطباق": "dishwasher", "غسالة صحون": "dishwasher", "غساله صحون": "dishwasher",
    # beauty and personal care
    "مكواة شعر": "hair straightener", "مكواه شعر": "hair straightener", "مكواة الشعر": "hair straightener",
    "مكواه الشعر": "hair straightener", "مكوة شعر": "hair straightener", "فير شعر": "hair straightener",
    "مجفف شعر": "hair dryer", "مجفف الشعر": "hair dryer", "ماكينة حلاقة": "shaver", "ماكينه حلاقه": "shaver",
    "مكنة حلاقة": "shaver", "ماكينة ازالة الشعر": "epilator", "ماكينه ازاله الشعر": "epilator",
    "جهاز ازالة الشعر": "epilator", "جهاز ازاله الشعر": "epilator", "احمر شفاه": "lipstick", "أحمر شفاه": "lipstick",
    "احمر شفايف": "lipstick", "أحمر شفايف": "lipstick", "كريم اساس": "foundation", "كريم أساس": "foundation",
    "واقي شمس": "sunscreen", "واقى شمس": "sunscreen", "صن بلوك": "sunscreen", "صن سكرين": "sunscreen",
    "مزيل عرق": "deodorant", "مزيل العرق": "deodorant", "رول اون": "deodorant", "بودي سبلاش": "splash",
    "بودي ميست": "splash", "بودى سبلاش": "splash", "طلاء اظافر": "nail polish", "طلاء أظافر": "nail polish",
    "غسول وجه": "cleanser", "غسول الوجه": "cleanser", "شاور جل": "shower gel", "جل استحمام": "shower gel",
    "مرطب شفايف": "lip balm", "مرطب شفاه": "lip balm", "ليب بالم": "lip balm", "ليب جلوس": "gloss",
    "مزيل مكياج": "makeup remover", "مزيل ميكب": "makeup remover", "ميسيلار": "micellar", "ميك اب": "makeup",
    "صبغة شعر": "hair color", "صبغه شعر": "hair color", "زيت شعر": "hair oil", "ماسك شعر": "hair mask",
    "هيد اند شولدرز": "head-shoulders", "هيد آند شولدرز": "head-shoulders", "هيد اند شولدر": "head-shoulders",
    "لاروش بوزيه": "la-roche-posay", "لا روش بوزيه": "la-roche-posay", "ذا اوردينري": "ordinary",
    "ذا أوردينري": "ordinary", "هدى بيوتي": "huda-beauty", "هدي بيوتي": "huda-beauty",
    "كالفن كلاين": "calvin-klein", "كارولينا هيريرا": "carolina-herrera", "كارولينا هيرera": "carolina-herrera",
    "ايف سان لوران": "ysl", "إيف سان لوران": "ysl", "سان لوران": "ysl", "هوجو بوس": "hugo-boss",
    "فيكتوريا سيكريت": "victorias-secret", "فكتوريا سيكريت": "victorias-secret", "ماري كي": "mary-kay",
    "استي لودر": "esteelauder", "إستي لودر": "esteelauder", "جونسون اند جونسون": "johnsons", "لا في ايبل": "la vie est belle",
    "كارت شاشة": "graphics card", "كارت شاشه": "graphics card", "كارت الشاشة": "graphics card",
    "كارت الشاشه": "graphics card", "كروت شاشة": "graphics card",
    "فيتامين سي": "vitamin c", "فيتامين c": "vitamin c", "فيتامين اي": "vitamin e", "فيتامين إي": "vitamin e",
    "للبشرة الدهنية": "oily skin", "للبشره الدهنيه": "oily skin", "بشرة دهنية": "oily skin", "البشرة الدهنية": "oily skin",
    "للبشرة الجافة": "dry skin", "للبشره الجافه": "dry skin", "بشرة جافة": "dry skin", "البشرة الجافة": "dry skin",
    "للبشرة الحساسة": "sensitive skin", "للبشره الحساسه": "sensitive skin", "بشرة حساسة": "sensitive skin",
    "للبشرة المختلطة": "combination skin", "للشعر الجاف": "dry hair", "للشعر الدهني": "oily hair",
    "للشعر المجعد": "curly hair", "للشعر الكيرلي": "curly hair", "ضد القشرة": "anti dandruff", "ضد القشره": "anti dandruff",
    "او دو بارفان": "edp", "او دي بارفان": "edp", "او دو برفان": "edp", "او دي برفان": "edp", "أو دو بارفان": "edp",
    "او دو تواليت": "edt", "او دي تواليت": "edt", "أو دو تواليت": "edt", "او دو كولون": "edc", "او دي كولون": "edc",
    "لافي ايبل": "la vie est belle", "لا في إيبل": "la vie est belle", "سوبر ستاي": "superstay", "فيت مي": "fit me",
}
_PHRASE_RE = re.compile("|".join(rf"(?<![\u0600-\u06ff]){re.escape(k)}(?![\u0600-\u06ff])"
                                 for k in sorted(AR_PHRASES, key=len, reverse=True)))


def phrased(text: str) -> str:
    """The shopper's text with multi-word names made one word ("سماعة جي بي ال" -> "سماعة jbl")."""
    return _PHRASE_RE.sub(lambda m: AR_PHRASES[m.group(0)], text or "")
_UNITS = {"inch", "kg", "gb", "tb", "hp", "liter", "ml", "gram", "ft", "w"}
BRANDS = {"samsung", "xiaomi", "realme", "oppo", "apple", "iphone", "huawei", "infinix", "tecno", "honor", "nokia",
          "vivo", "motorola", "lenovo", "dell", "acer", "asus", "toshiba", "sharp", "tornado", "fresh", "zanussi",
          "beko", "ariston", "unionaire", "carrier", "gree", "hisense", "sony", "panasonic", "philips", "braun",
          "anker", "soundcore", "bosch", "kenwood", "tefal", "hitachi", "midea", "lg", "hp", "tcl", "jbl", "oneplus",
          "redmi", "poco", "msi", "haier", "white", "whirlpool", "ikon", "kiriazi", "olympic", "jac",
          # audio and wearables (an answer's text named Oraimo over B.TECH's Anker and Hama, live 2026-12-06)
          "oraimo", "joyroom", "qcy", "edifier", "baseus", "haylou", "hama", "ugreen", "bose", "beats", "sennheiser",
          "marshall", "amazfit",
          # beauty and personal care
          "lancome", "loreal", "maybelline", "nivea", "dove", "pantene", "garnier", "cerave", "vichy", "bioderma",
          "eva", "starville", "neutrogena", "essence", "bourjois", "rimmel", "flormar", "nars", "chanel", "dior",
          "versace", "armani", "gucci", "burberry", "zara", "palmolive", "sunsilk", "tresemme", "vatika", "remington",
          "babyliss", "cetaphil", "olay", "gillette", "rexona", "lattafa", "kiko", "catrice", "revlon", "clinique",
          "esteelauder", "ordinary", "sheglam", "eucerin", "isdin", "kerastase", "schwarzkopf", "gliss", "kamena",
          "himalaya", "vaseline", "johnsons", "head-shoulders", "la-roche-posay", "huda-beauty", "calvin-klein",
          "carolina-herrera", "ysl", "hugo-boss", "victorias-secret", "mary-kay"} - {"white"}
# How store titles write the brands whose name isn't one plain word ("L'Oréal Paris", "Head & Shoulders"): a title
# names the brand when it has any of these (matched as whole words, accents and apostrophes ignored).
BRAND_ALIASES = {
    "loreal": ("loreal", "l'oreal", "l oreal"), "head-shoulders": ("head & shoulders", "head and shoulders",
    "head&shoulders", "head shoulders"), "la-roche-posay": ("la roche-posay", "la roche posay", "laroche posay"),
    "huda-beauty": ("huda beauty",), "calvin-klein": ("calvin klein",), "carolina-herrera": ("carolina herrera",),
    "ysl": ("ysl", "yves saint laurent", "saint laurent"), "hugo-boss": ("hugo boss", "boss"),
    "victorias-secret": ("victoria's secret", "victorias secret", "victoria secret"), "mary-kay": ("mary kay",),
    "esteelauder": ("estee lauder", "esteelauder"), "ordinary": ("the ordinary",), "johnsons": ("johnson's",
    "johnsons", "johnson"), "tresemme": ("tresemme",), "lancome": ("lancome",), "kerastase": ("kerastase",),
}
_AR_UNITS = {"inch": "بوص|بوصه|بوصة|انش", "kg": "كيلو|كجم|كغ", "gb": "جيجا|جيجابايت", "tb": "تيرا", "hp": "حصان|horse\\s*power",
             "liter": "لتر", "ml": "مل|ملي|مللي|ملل|milliliters?|millilitres?|ml",
             "gram": "grams?|gms?|gr|g|جرام|جم|غرام", "ft": "قدم|اقدام|أقدام|feet|foot|ft|cu\\.?\\s*ft|cubic\\s*feet",
             "w": "w|watts?|وات|واط"}
AR_UNITS = _AR_UNITS  # (the Arabic words of each unit, for matching sizes elsewhere)


_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
# length, width and height of one thing ("55 x 40 x 23", "٥٥ * ٤٠ * ٢٣ سم", "55 في 40 في 23"), with a unit or none
_BOX = re.compile(r"(?<![\d.,])(\d+(?:\.\d+)?)\s*(?:x|×|\*|في|فى|by)\s*(\d+(?:\.\d+)?)\s*(?:x|×|\*|في|فى|by)\s*"
                  r"(\d+(?:\.\d+)?)(?![\d.,]*\d)(\s*(?:cm|mm|inch(?:es)?|سم|مم|بوصة|بوصه)(?![a-z\u0600-\u06ff]))?", re.I)


def box_to_side(text: str, said: str = "") -> str:
    """A thing's three dimensions as its longest side ("luggage 55x40x23 cm" -> "luggage 55 cm"), how stores name it:
    their own search finds nothing right for all three (live 2026-12-25: suitcase covers, 2 suitcases of 60 offers;
    15 of them for "55 cm"). The judge still gets the three. Two dimensions (a 160x230 carpet) stay as they are.
    `said`: the request; its three numbers are also found when the planner wrote them bare ("شنطة كابين 55 40 23")."""
    def side(m: re.Match) -> str:
        unit = (m.group(4) or "").strip() or ("سم" if re.search(r"[\u0600-\u06ff]", text) else "cm")
        return f"{max(m.group(1), m.group(2), m.group(3), key=float)} {unit}"
    text = (text or "").translate(_ARABIC_DIGITS)
    if box := _BOX.search((said or "").translate(_ARABIC_DIGITS)):
        a, b, c = (re.escape(n) for n in box.groups()[:3])
        text = re.sub(rf"(?<![\d.,]){a} +{b} +{c}(?![\d.,]*\d)", "x".join(box.groups()[:3]), text)
    return _BOX.sub(side, text)


def longest_side(said: str) -> float | None:
    """The longest of the three dimensions the request names, in cm (none named: None)."""
    if not (box := _BOX.search((said or "").translate(_ARABIC_DIGITS))):
        return None
    unit = (box.group(4) or "").strip().lower()
    return max(float(n) for n in box.groups()[:3]) * _TO_CM.get(unit, 1)


_TO_CM = {"mm": .1, "مم": .1, "inch": 2.54, "inches": 2.54, "بوصة": 2.54, "بوصه": 2.54}
_LENGTH = re.compile(r"(\d+(?:\.\d+)?)\s*-?\s*(cm|سم|inch(?:es)?|بوصة|بوصه)(?![a-z\u0600-\u06ff])", re.I)


def longer_than(title: str, side: float) -> bool:
    """The title names a length well over the one asked for ("Trolley 80 cm", "28 Inch" for a 55 cm bag); inches are
    how bags are named by their body, so a little over is let through."""
    return any(float(n) * _TO_CM.get(u.lower(), 1) > side * 1.1
               for n, u in _LENGTH.findall((title or "").translate(_ARABIC_DIGITS)))


def box_as_word(text: str) -> str:
    """A thing's three dimensions as one word ("55 * 40 * 23" -> "55x40x23"), for code that reads word by word."""
    return _BOX.sub(lambda m: " " + "x".join(m.groups()[:3]) + (m.group(4) or "") + " ",
                    (text or "").translate(_ARABIC_DIGITS))


def without_box(text: str) -> str:
    """The text without a thing's three dimensions: with no model to read the pages, no title says them."""
    return " ".join(_BOX.sub(" ", (text or "").translate(_ARABIC_DIGITS)).split())


def wanted_sizes(eng: str) -> list[tuple[str, str]]:
    """The sizes the request names in english_words' output ("55 inch", "10 kg"): (number, unit)."""
    return re.findall(r"(\d+(?:\.\d+)?) (" + "|".join(sorted(_UNITS)) + r")\b", eng)


def names_a_size(title: str, unit: str) -> bool:
    """The title names some size in this unit (any number): then a size it doesn't show is another size, not one it
    leaves unsaid (a fridge titled "338 Liter" says nothing about feet)."""
    t = normalize(title)
    ar = _AR_UNITS.get(unit, unit)
    if unit in ("ml", "gram", "ft", "w"):
        return bool(re.search(rf"\d\s*(?:-\s*)?(?:{ar})(?![a-z\u0600-\u06ff])", t))
    return bool(re.search(rf"\d\s*(?:-\s*)?(?:{unit}|{ar}|\"|''|”)", t))


def shows_size(title: str, number: str, unit: str) -> bool:
    """The title names this size, in English or Arabic ("55 Inch", "55-inch", '55"', "55 بوصة", "10 كجم")."""
    t = normalize(title)
    ar = _AR_UNITS.get(unit, unit)
    if unit in ("ml", "gram", "ft", "w"):  # "100 مل" is not "100 ملم" (mm), "50 g" is not "50 gb", '16"' not 16 feet
        return bool(re.search(rf"(?<![\d.]){re.escape(number)}\s*(?:-\s*)?(?:{ar})(?![a-z\u0600-\u06ff])", t))
    return bool(re.search(rf"(?<![\d.]){re.escape(number)}\s*(?:-\s*)?(?:{unit}|{ar}|\"|''|”)", t))


def english_words(text: str) -> str:
    """The shopper's request in the English words stores use in their titles, with no model: each Arabic word we
    know replaced by its English word, Latin words and numbers kept, numbers joined to their unit ("55 بوصة" ->
    "55inch"); Arabic words we don't know are left out. '' when nothing is left."""
    out: list[str] = []
    battery = battery_request(text)
    for w in normalize(phrased(text)).split():
        w = w.strip(".,!?؟،()")
        if m := re.fullmatch(r"(\d+(?:\.\d+)?)(ml|kg|gb|tb|inch)", w):  # "100ml" typed as one word: "100 ml"
            if m.group(1) not in out:
                out.append(m.group(1))
            w = m.group(2)
        plus = len(w) > 1 and w.endswith("+")  # "برو+" / "pro+": the plus model
        w = w.rstrip("+") if plus else w
        w = w[2:] if w.startswith("ال") and w[2:] in AR_WORDS else w
        w = w[1:] if w.startswith("و") and w not in AR_WORDS and w[1:] in AR_WORDS else w  # "بارد وساخن": "and hot"
        eng = AR_WORDS.get(w) or (w if re.fullmatch(r"[a-z0-9][a-z0-9+.\-]*", w) else "")
        if battery and eng == "ml":  # "10000 مللي" for a power bank is mAh: not a size we check
            continue
        if not eng or eng in STOPWORDS:
            continue
        if eng in _UNITS and out and out[-1].isdigit():
            out[-1] += " " + eng
        elif eng not in out:
            out.append(eng)
        if plus and "plus" not in out:
            out.append("plus")
    return " ".join(out)


# The kinds of products a shopper names, with the words store titles use for each (English and Arabic, folded:
# ة->ه, أ->ا). With no model to judge, an offer whose title names another kind and not the one asked for is not
# what the shopper wants: a Sharp TV for "ثلاجة شارب", a fridge's "freezer" is fine since it says refrigerator too.
KIND_WORDS = {
    "luggage": ("luggage", "suitcase", "suitcases", "trolley bag", "carry on bag", "شنطه سفر", "شنط سفر", "حقيبه سفر",
                "حقائب سفر"),
    "tv": ("tv", "television", "شاشه", "تلفزيون", "تليفزيون"),
    "refrigerator": ("refrigerator", "fridge", "ثلاجه", "تلاجه", "ثلاجات", "تلاجات"),
    "washing machine": ("washing machine", "washer", "غساله"),
    "dishwasher": ("dishwasher", "dishwashers", "dish washer", "غساله اطباق", "غساله صحون"),
    "air conditioner": ("air conditioner", "air conditioners", "split", "تكييف", "مكيف"),
    "microwave": ("microwave", "ميكروويف"),
    "water heater": ("water heater", "heater", "سخان"),
    "cooker": ("cooker", "gas stove", "بوتاجاز"),
    "vacuum": ("vacuum", "مكنسه"),
    "air fryer": ("air fryer", "fryer", "قلايه"),
    "tablet": ("tablet", "ipad", "تابلت", "ايباد"),
    "phone": ("phone", "smartphone", "mobile", "iphone", "ايفون", "موبايل", "تليفون", "هاتف"),
    "laptop": ("laptop", "notebook", "macbook", "لابتوب", "لاب توب"),
    "earbuds": ("earbuds", "earphones", "headphones", "headset", "earphone", "headphone", "سماعه", "سماعات"),
    "speaker": ("speaker", "speakers", "soundbar", "سبيكر", "مكبر صوت", "مكبرات صوت"),
    "watch": ("smart watch", "smartwatch", "watch", "ساعه"),
    "freezer": ("freezer", "ديب", "فريزر"),
    "fan": ("fan", "مروحه"),
    "printer": ("printer", "طابعه"),
    "router": ("router", "راوتر"),
    "blender": ("blender", "خلاط"),
    "iron": ("iron", "مكواه"),
    "camera": ("camera", "كاميرا"),
    # clothes and shoes
    "jacket": ("jacket", "jackets", "parka", "puffer", "windbreaker", "جاكيت", "جاكت", "جواكت"),
    "coat": ("overcoat", "trench coat", "winter coat", "بالطو"),
    "jeans": ("jeans", "denim", "جينز"),
    "pants": ("pants", "trousers", "chino", "chinos", "jeans", "بنطلون", "بنطلونات"),
    "hoodie": ("hoodie", "hoodies", "sweatshirt", "هودي"),
    "t-shirt": ("t-shirt", "t-shirts", "tshirt", "tee", "تيشيرت", "تيشرت"),
    "shirt": ("shirt", "shirts", "قميص"),
    "sweater": ("sweater", "pullover", "jumper", "cardigan", "بلوفر", "سويتر"),
    "dress": ("dress", "dresses", "فستان", "فساتين"),
    "shoes": ("shoes", "shoe", "sneakers", "sneaker", "trainers", "boots", "sandals", "slippers", "جزمه", "حذاء",
              "كوتشي"),
    "pajamas": ("pajama", "pajamas", "pyjama", "pyjamas", "sleepwear", "loungewear", "بيجامه"),
    "shorts": ("shorts", "شورت"),
    "tracksuit": ("tracksuit", "track suit", "ترينج"),
    # beauty and personal care
    "perfume": ("perfume", "perfumes", "parfum", "eau de parfum", "eau de toilette", "edp", "edt", "fragrance",
                "cologne", "برفان", "بارفان", "برفيوم", "بيرفيوم", "عطر", "عطور"),
    "aftershave": ("after shave", "aftershave", "after-shave", "افتر شيف", "بعد الحلاقه"),
    "body splash": ("splash", "body splash", "body mist", "fragrance mist", "سبلاش", "بودي سبلاش", "بودي ميست"),
    "deodorant": ("deodorant", "deodorants", "antiperspirant", "deo", "roll on", "roll-on", "مزيل عرق", "ديودرانت"),
    "shampoo": ("shampoo", "شامبو"),
    "hair conditioner": ("conditioner", "hair conditioner", "بلسم", "كونديشنر"),
    "serum": ("serum", "سيروم", "سيرم"),
    "sunscreen": ("sunscreen", "sunblock", "sun block", "sun screen", "sun cream", "واقي شمس", "صن بلوك"),
    "cream": ("cream", "moisturizer", "moisturiser", "lotion", "body butter", "كريم", "مرطب", "لوشن"),
    "cleanser": ("cleanser", "face wash", "facial wash", "cleansing gel", "cleansing foam", "micellar", "غسول"),
    "toner": ("toner", "تونر"),
    "lipstick": ("lipstick", "lipsticks", "lip color", "lip colour", "lip tint", "lip crayon", "روج", "احمر شفاه"),
    "lip gloss": ("gloss", "lip gloss", "جلوس"),
    "lip balm": ("lip balm", "ليب بالم", "مرطب شفاه", "مرطب شفايف"),
    "mascara": ("mascara", "ماسكرا", "ماسكارا", "مسكره"),
    "eyeliner": ("eyeliner", "eye liner", "kohl", "kajal", "ايلاينر", "كحل"),
    "foundation": ("foundation", "bb cream", "cc cream", "فاونديشن", "كريم اساس"),
    "concealer": ("concealer", "كونسيلر"),
    "face powder": ("face powder", "compact powder", "setting powder", "loose powder", "pressed powder", "بودره"),
    "blush": ("blush", "blusher", "بلاشر", "بلشر"),
    "eyeshadow": ("eyeshadow", "eye shadow", "ايشادو"),
    "nail polish": ("nail polish", "nail lacquer", "nail color", "مانيكير", "مناكير", "طلاء اظافر"),
    "hair dryer": ("hair dryer", "hairdryer", "blow dryer", "hair dryers", "استشوار", "سشوار", "مجفف شعر"),
    "hair straightener": ("straightener", "hair straightener", "flat iron", "hair iron", "straightening brush",
                          "مكواه شعر"),
    "hair curler": ("curler", "curling iron", "curling wand", "hair curler", "كيرلي"),
    "epilator": ("epilator", "ipl", "hair removal device", "ابيلاتور"),
    "shaver": ("shaver", "trimmer", "razor", "clipper", "clippers", "grooming kit", "تريمر", "ماكينه حلاقه"),
    "soap": ("soap", "soaps", "صابون", "صابونه"),
    "shower gel": ("shower gel", "body wash", "شاور جل"),
    "hair color": ("hair color", "hair colour", "hair dye", "صبغه"),
}
# The kinds above that are clothes and shoes: a number or a letter with them ("36", "XL", "43") is a size, not a model.
WEAR_KINDS = {"jacket", "coat", "jeans", "pants", "hoodie", "t-shirt", "shirt", "sweater", "dress", "shoes", "pajamas",
              "shorts", "tracksuit"}
# The kinds above that are beauty and personal-care products: their titles say "kit", "cover" ("full cover"),
# "skin" or "cleansing" without being an accessory of another product.
BEAUTY_KINDS = {"perfume", "aftershave", "body splash", "deodorant", "shampoo", "hair conditioner", "serum",
                "sunscreen", "cream",
                "cleanser", "toner", "lipstick", "lip gloss", "lip balm", "mascara", "eyeliner", "foundation",
                "concealer", "face powder", "blush", "eyeshadow", "nail polish", "hair dryer", "hair straightener",
                "hair curler", "epilator", "shaver", "soap", "shower gel", "hair color"}
# Arabic punctuation as its Latin sign: the whole-word checks treat Arabic letters as word characters, and the Arabic
# comma sits in the same Unicode block, so "توشيبا،" never named Toshiba (live 2026-12-02: B.TECH's and Amazon's
# Arabic titles "غسالة ... توشيبا، تحميل علوي، 10 كجم" left out of a Toshiba washer answer). One character for one.
_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي", "،": ",", "؛": ";", "؟": "?", "٪": "%",
                       "«": '"', "»": '"', "٫": ".", "٬": ",", **{chr(0x660 + i): str(i) for i in range(10)}})


@lru_cache(maxsize=8192)
def _folded(text: str) -> str:
    """Lower case, Arabic spelling variants made one (ة->ه, أ->ا), accents and curly apostrophes plain ("L’Oréal" ->
    "l'oreal")."""
    # folded before NFKD: NFKD splits "أ" into "ا" + a hamza mark that was kept, so "أطباق" never matched "اطباق"
    text = unicodedata.normalize("NFKD", (text or "").replace("’", "'").replace("`", "'").translate(_FOLD))
    return "".join(c for c in text if not unicodedata.combining(c) or "\u0600" <= c <= "\u06ff").lower().translate(_FOLD)


def _says(title: str, word: str) -> bool:
    """The title has this word or phrase as a whole word (never inside another: "lg" is not in "50LG8070Q", "tv" not
    in "ctv"). Arabic words may carry ال before them."""
    return bool(_word_pattern(word).search(_folded(title)))


@lru_cache(maxsize=8192)
def _word_pattern(word: str) -> re.Pattern:
    # compiled once per word: _says runs for every brand and kind word on every title (the deals page: 300 titles
    # x thousands of words took over 30 s of CPU and froze the server, live 2026-11-28)
    return re.compile(rf"(?<![a-z0-9؀-ۿ])(?:ال)?{re.escape(_folded(word))}(?![a-z0-9؀-ۿ])")


def kinds_in(text: str) -> set[str]:
    """The kinds of products a text names (by KIND_WORDS). A word inside a longer one another kind names doesn't
    count: "conditioner" in "air conditioner" isn't hair conditioner, "iron" in "hair iron" isn't a clothes iron."""
    return set(_kinds_in(text or ""))


@lru_cache(maxsize=16384)
def _kinds_in(text: str) -> frozenset[str]:
    # every KIND_WORDS word tried on the title: the same titles are read again and again by the price pages, the
    # deals and the searches (one run read each title several times, seconds of CPU on the free server)
    hits = [(k, _folded(w)) for k, words in KIND_WORDS.items() for w in words if _says(text, w)]
    return frozenset(k for k, w in hits
                     if not any(k2 != k and len(w2) > len(w) and re.search(rf"(?<![a-z0-9])(?:ال)?{re.escape(w)}(?![a-z0-9])", w2)
                                for k2, w2 in hits))


def same_kind(title: str, wanted: set[str]) -> bool:
    """With no model to judge: an offer is not another kind of product than the one the shopper named. A title that
    names no kind at all ("Samsung Galaxy A36 256GB") is kept; one that names only other kinds is not."""
    if not wanted:
        return True
    named = kinds_in(title)
    # a fridge's "top freezer" and a phone's "watch face" don't make it another product while it names the one asked
    return not named or bool(named & wanted)


def names_brand(title: str, brand: str) -> bool:
    """The title names this brand as a whole word, in English or in the Arabic shoppers write."""
    return any(_says(title, w) for w in _brand_words(brand))


@lru_cache(maxsize=1024)
def _brand_words(brand: str) -> tuple[str, ...]:
    """The brand, its aliases, and the Arabic words and phrases shoppers write for it."""
    return ((brand,) + tuple(BRAND_ALIASES.get(brand, ())) + tuple(a for a, e in AR_WORDS.items() if e == brand)
            + tuple(a for a, e in AR_PHRASES.items() if e == brand))


# Features a title can say it does NOT have: with no model to judge, an offer that says it lacks what the shopper
# asked for is left out (a "cool only" air conditioner for "بارد ساخن", a non-inverter one for "انفرتر").
LACKS = {
    "heat": r"cool(?:ing)?\s*only|بارد\s*فقط|تبريد\s*فقط|بارد\s*بس",
    "inverter": r"non[\s-]*inverter|بدون\s*انفرتر",
    "no frost": r"\bdefrost\b|ديفروست",
}


def lacks_wanted(title: str, eng: str) -> bool:
    """The title says it lacks a feature the request (english_words output) asks for."""
    t = _folded(title)
    return any(re.search(pat, t) for feat, pat in LACKS.items() if re.search(rf"(?<![a-z]){feat}(?![a-z])", eng))


# Words that make a title an accessory or a part for the product it names ("Laptop Stand", "Cleaning Kit for
# AirPods", "حقيبة لابتوب"): with no model to judge, never shown for a search of the product itself. Not when the
# word follows "with"/"مع" (a laptop "with backpack" is still the laptop) or the shopper asked for an accessory.
ACCESSORY_WORDS = {
    "case", "cases", "cover", "covers", "protector", "tempered", "film", "skins", "wrap", "holder", "mount",
    "replacement", "compatible", "sticker", "stickers", "pouch", "sleeve", "spare", "bracket", "tpu", "bumper",
    "shockproof", "stand", "bag", "backpack", "cleaning", "cleaner", "kit",
    "adapter", "charger", "cable", "dock", "docking", "hub", "decal", "lanyard", "organizer", "keycaps", "guard",
    "جراب", "جرابات", "كفر", "غطاء", "اسكرينه", "لاصقه", "حامل", "ستاند", "شنطه", "حقيبه", "منظف", "تنظيف",
    "شاحن", "كابل", "وصله", "بديل", "متوافق", "استيكر",
    # spare parts of appliances ("Toshiba refrigerator led lamp for 14 feet", "fridge shelves set")
    "lamp", "bulb", "barrier", "gasket", "knob", "knobs", "thermostat", "parts", "لمبه", "جوان",
    # furniture named after the product it holds ("Folding Laptop Table", "TV table", "ترابيزة لابتوب"): live
    # 2026-12-04 a 197 EGP laptop table was shown as the cheapest laptop for "لابتوب تحت 20000 جنيه"
    "table", "tables", "desk", "tray", "طاوله", "طربيزه", "ترابيزه", "تربيزه", "ترابيزات",
}
ACCESSORY_PHRASES = ("cooling pad", "mouse pad", "laptop pad", "قاعده تبريد",
                     "screen privacy", "privacy screen", "privacy glass")
_WITH = {"with", "w/", "+", "مع", "including", "includes"}
_FREE_PHRASES = ("table top", "table-top", "tabletop", "vacuum cleaner", "robot cleaner", "charging case", "wireless charging", "fast charging", "charging", "cleaning mode", "self cleaning",
                 "self-cleaning", "تنظيف ذاتي")


def wants_accessory(eng: str) -> bool:
    """The request (english_words output) names an accessory: then accessories are what they want."""
    return bool(set(eng.lower().split()) & ACCESSORY_WORDS) or any(p in eng.lower() for p in ACCESSORY_PHRASES)


# Words of ACCESSORY_WORDS that a beauty product's own title uses ("Makeup Kit", "Full Cover Concealer", "Hair
# Dryer with Stand", "Cleansing Gel", a straightener's "heat-resistant bag"): not an accessory there.
BEAUTY_FREE = {"kit", "cover", "covers", "case", "bag", "pouch", "stand", "cleaning", "cleaner", "charger", "cable",
               "adapter", "film", "guard", "sleeve", "skin"}
_BEAUTY_TITLE = r"make\s*-?\s*up|cosmetic|beauty|skin\s*care|skincare|hair\s*care|مكياج|ميكب|تجميل|العنايه"


_LUGGAGE_PART = re.compile(r"\b(?:scales?|tags?|straps?|belts?|locks? for)\b|(?<![\u0600-\u06ff])(?:ميزان|موازين)(?![\u0600-\u06ff])")


def is_accessory(title: str) -> bool:
    """The title is an accessory or a part (by ACCESSORY_WORDS), not a product sold with one."""
    t = _folded(title)
    free = BEAUTY_FREE if kinds_in(title) & BEAUTY_KINDS or re.search(_BEAUTY_TITLE, t) else set()
    if "luggage" in kinds_in(title):  # "Trolley Bag", "شنطة سفر": the bag is the product (a luggage cover still isn't)
        free = free | {"bag", "شنطه", "حقيبه"}
        if _LUGGAGE_PART.search(t):  # (live 2026-12-25: B.TECH's luggage scales shown as luggage)
            return True
    for phrase in _FREE_PHRASES:
        t = t.replace(phrase, " ")
    if any(p in t for p in ACCESSORY_PHRASES):
        return True
    words = [w for w in re.split(r"[^a-z0-9؀-ۿ/+&]+", t) if w]
    for i, w in enumerate(words):
        bare = w[2:] if w.startswith("ال") and w[2:] in ACCESSORY_WORDS else w
        bare = bare[1:] if bare.startswith("و") and bare[1:] in ACCESSORY_WORDS else bare
        if bare in ("compatible", "متوافق", "replacement", "بديل"):
            return True  # "... compatible with iPhone 15": made for the product, never the product
        if bare in free:
            continue
        if bare in ACCESSORY_WORDS and not (set(words[max(0, i - 4):i]) & _WITH or w.startswith("و") and bare != w):
            return True
    return False


# Features a shopper names that a title must say (in any of these words) when no model can judge: a "gaming laptop"
# request never shows a Celeron office laptop, an "inverter" one never a plain AC. Folded spelling (ة->ه, أ->ا).
FEATURES = {
    "gaming": r"gaming|gamer|game|جيمنج|جيمينج|العاب|للالعاب|rtx|gtx|radeon rx",
    "inverter": r"inverter|انفرتر|انفرتير",
    "no frost": r"no\s*-?\s*frost|nofrost|نو\s*فروست|نوفروست",
    "automatic": r"automatic|auto|اوتوماتيك|اتوماتيك|اوتوماتك",
    "wireless": r"wireless|bluetooth|tws|لاسلكي|بلوتوث|وايرلس",
    "bluetooth": r"bluetooth|wireless|tws|بلوتوث|لاسلكي|وايرلس",
    "smart": r"smart|سمارت|ذكي|android|google tv|webos|tizen|vidaa",
}


def misses_feature(title: str, eng: str) -> bool:
    """The request (english_words output) names a feature (FEATURES) the title never says."""
    t = _folded(title)
    words = set(eng.lower().split())
    return any(feat in words or (" " in feat and feat in eng.lower())
               for feat in FEATURES if not re.search(FEATURES[feat], t))


# Words that make a phone or a device another model of the same number: a "Realme 12 Pro" request never shows the
# "12 Pro+" or the plain "12", an "iPhone 16 Pro Max" request never the "16 Pro".
VARIANTS = {"pro", "plus", "max", "ultra", "lite", "mini", "fe", "neo", "prime", "edge", "air"}


def _variants_after(words: list[str], i: int) -> frozenset:
    got = set()
    for w in words[i + 1:i + 4]:
        if w in VARIANTS:
            got.add(w)
        elif w not in ("5g", "4g"):
            break
    return frozenset(got)


_CODE = re.compile(r"[a-z]\d{1,3}[a-z]?")  # one letter and the model's number: "a15", "s24", "g54", "x9b", "r50"


def _single_letter(w: str) -> bool:
    return len(w) == 1 and "a" <= w <= "z"


def _model_names(words: list[str]) -> list[tuple[str, int]]:
    """Each model name the words carry, with where its variant words start: the word itself, and a code written
    apart joined ("A 15" / "A-15": "a15")."""
    out = []
    for j, w in enumerate(words):
        out.append((w, j))
        if _single_letter(w) and j + 1 < len(words) and words[j + 1].isdigit() and len(words[j + 1]) <= 3:
            out.append((w + words[j + 1], j + 1))
    return out


# Words a phone line's number comes right after ("galaxy 24", "redmi note 13", "iphone 16"), besides the brands
SERIES = {"galaxy", "note", "nova", "reno", "pixel", "spark", "camon", "pova", "hot", "magic", "find", "nord", "narzo",
          "poco", "redmi", "iphone", "ipad", "zenfone", "rog", "moto", "edge", "honor", "smart"}
# The kinds whose line is named by a number alone ("ريلمي 12 برو بلس", "ايفون 16 برو"): for a fridge, a TV or a
# shoe a number alone is a size ("ثلاجة 16 قدم", "شاشة سامسونج 55", "مقاس 46")
NUMBERED_KINDS = {"phone", "tablet", "watch", "earbuds"}


def _numbered_model(req: list[str], i: int, kinds: set[str]) -> bool:
    """The number at req[i] names a phone line ("realme 12 pro plus", "iphone 16 pro"): it comes right after a brand
    or a line's word and the request names no kind other than a phone, a tablet, a watch or earbuds."""
    return (i > 0 and (req[i - 1] in BRANDS or req[i - 1] in SERIES) and kinds <= NUMBERED_KINDS
            and len(req[i]) <= 3)


def named_model(eng: str) -> bool:
    """The request (english_words output) names one model: a code with a letter ("a15") or a phone line's number
    ("realme 12 pro plus"), not a size."""
    return other_variant("", eng, codes_only=True)


def _title_words(title: str) -> list[str]:
    t = _folded(title)
    if re.search(r"[\u0621-\u064a]", t):
        # an Arabic title writes the variant words in Arabic ("ايفون 16 برو ماكس"): their English words, with the
        # Latin words it has, so "برو ماكس" counts as Pro Max
        t = t + " " + english_words(title)
    t = re.sub(r"\+", " plus ", t)
    return [w for w in re.split(r"[^a-z0-9.]+", t) if w]


# iPhones named by letters, not a number ("XS Max", "XR", "SE"), and how they're written in Arabic
_LETTERED = {"x", "xs", "xr", "se"}


_GLUED_LETTERS = re.compile(r"(?:(?:iphone|[اآأ]يفون)\s*)?(?:(?<![a-z0-9])xs?\s*-?\s*max(?![a-z])|"
                            r"(?<![\u0600-\u06ff])[اإ]كس\s*(?:[اإ]س\s*)?ماكس(?![\u0621-\u064a]))", re.I)


def _xs_max_spelled(title: str) -> str:
    """The ways small shops write it ("اكس ماكس256", "iphone xsmax") as "iphone xs max"."""
    return _GLUED_LETTERS.sub(" iphone xs max ", (title or "").translate(_ARABIC_DIGITS))


def lettered_model(words: list[str]) -> tuple[str, frozenset] | None:
    """The iPhone these words name by its letters, with its variant words ("iphone xs max" -> ("xs", {"max"}));
    "X Max", which Apple never made, is how shoppers write the XS Max. None when they name none."""
    for i, w in enumerate(words[:-1]):
        if w == "iphone" and words[i + 1] in _LETTERED:
            got, more = words[i + 1], _variants_after(words, i + 1)
            return ("xs", more) if got == "x" and "max" in more else (got, more)
    return None


def other_variant(title: str, eng: str, codes_only: bool = False) -> bool:
    """The request names a model number ("12" in "realme 12 pro", "a15" in "galaxy a15", not a size like "55 inch")
    and the title never names that model: the number isn't in it (a "C85 Pro", an "A16" for an "A15"), or every time
    it is it's another variant of it (Pro+ for Pro, Pro for Pro Max, Pro for the plain one). codes_only: only the
    model codes with a letter ("a15") and a phone line's number ("realme 12", "iphone 16"), never any other number
    alone ("ثلاجة 16 قدم", "مقاس 46" are sizes no rule can tell)."""
    req = eng.lower().split()
    if letters := lettered_model(req):  # (live 2026-12-27: iPhone 17 and 18 Pro Max shown as "iPhone XS Max")
        return lettered_model(_title_words(_xs_max_spelled(title))) != letters
    sizes = {n for n, _ in wanted_sizes(eng)}  # "256" next to "256 gb" in the same request is that size, not a model
    t_words = _title_words(title)
    if _other_line_model(t_words, req):
        return True
    names = _model_names(t_words)
    kinds = kinds_in(eng) if codes_only else set()
    for w, i in _model_names(req):
        if w.isdigit():
            if codes_only and not (i < len(req) and req[i] == w and _numbered_model(req, i, kinds)):
                continue
            if (i + 1 < len(req) and req[i + 1] in _UNITS) or len(w) >= 4 or w in sizes:
                continue
            if i > 0 and _single_letter(req[i - 1]):
                continue  # "a 15": checked as "a15"
        elif not _CODE.fullmatch(w) or w in ("5g", "4g"):
            continue
        want = _variants_after(req, i)
        seen = [_variants_after(t_words, j) for x, j in names if x == w]
        if not seen and not w.isdigit():
            # an Arabic title writes the letter in Arabic ("جالاكسي ايه 15"): its number alone counts, unless a
            # Latin letter before it makes it another model ("M 15")
            num = re.sub(r"[a-z]", "", w)
            # (only in an Arabic title, and never a count: live 2027-01-01, a MacBook Neo's "5-core GPU" read as "M5")
            seen = [_variants_after(t_words, j) for j, x in enumerate(t_words)
                    if x == num and not (j and _single_letter(t_words[j - 1]))
                    and t_words[j + 1:j + 2] not in (["core"], ["cores"])] if _ARABIC_LETTER.search(title) else []
        if not seen and w.isdigit() and i > 0 and (req[i - 1] in BRANDS or req[i - 1] in SERIES):
            # the shopper's "اس 24" is read as "galaxy 24" (the Arabic letter left out): the title's "S24" is it
            seen = [_variants_after(t_words, j) for x, j in names if re.fullmatch(rf"[a-z]{w}", x)]
        if not want and i and req[i - 1] in VARIANTS:
            # the variant word comes before the code in one and after it in the other ("MacBook Air M5", "M5 Air Chip")
            seen = [frozenset() if got == {req[i - 1]} else got for got in seen]
        if want not in seen:
            return True
    return False


_ARABIC_LETTER = re.compile(r"[\u0621-\u064a]")
# Lines whose models are named by the word after them, whatever chip or number follows ("MacBook Air M5", "iPad Pro 11")
_WORD_LINES = {"macbook", "ipad"}


def _other_line_model(t_words: list[str], req: list[str]) -> bool:
    """The request names one of a line's models by its word ("macbook air") and the title names that line but another
    of its models ("MacBook Pro M5", "MacBook Neo"). A title with the word elsewhere ("iPad 11-inch Air") is it."""
    for i, w in enumerate(req):
        want = _variants_after(req, i) if w in _WORD_LINES else None
        if not want:
            continue
        named = [_variants_after(t_words, j) for j, x in enumerate(t_words) if x == w]
        if named and not any(got == want if got else want <= set(t_words) for got in named):
            return True
    return False


_FOR = {"for", "fits", "fit", "compatible", "لـ", "متوافق"}


def made_for(title: str, eng: str) -> bool:
    """The title names the requested brand or product line only after "for" ("Power Bank for iPhone 15"): it's made
    for that product, not that product."""
    words = [w for w in re.split(r"[^a-z0-9\u0600-\u06ff]+", _folded(title)) if w]
    brands = [b for b in eng.lower().split() if b in BRANDS]
    if not brands:
        return False
    at = [i for i, w in enumerate(words) if w in brands]
    return bool(at) and all(set(words[max(0, i - 3):i]) & _FOR for i in at)


# A perfume or a cosmetic sold as something else's copy ("Inspired by La Vie Est Belle", "Dupe", "عطر مستوحى من")
# or a tester (no box, often no cap): not the product the shopper named, unless they asked for one.
COPY = r"inspired|inspiration|impression of|dupe|alternative to|similar to|our version of|clone|مستوحي|مستوحى|شبيه|تقليد|كوبي|هاي كوبي"
TESTER = r"(?<![a-z])tester(?![a-z])|تستر"


def copy_or_tester(title: str, eng: str) -> str | None:
    """'copy' when the title says it's another product's copy, 'tester' when it's a tester, and the request (english_
    words output) didn't ask for that; else None."""
    t = _folded(title)
    if re.search(COPY, t) and not re.search(COPY, eng.lower()):
        return "copy"
    if re.search(TESTER, t) and "tester" not in eng.lower().split():
        return "tester"
    return None


# Who a product is for, when the shopper says it ("برفان حريمي", "مزيل عرق رجالي"): a title made only for the other
# one isn't what they want. A title that says neither (most unisex products) is kept.
GENDERS = {
    "women": r"women|woman|womens|female|ladies|lady|for her|pour femme|femme|girls?|حريمي|نسائي|للنساء|للبنات|للستات",
    "men": r"(?<![a-z])(?:men|man|mens|male|for him|pour homme|homme|boys?)(?![a-z])|رجالي|للرجال",
}


def other_gender(title: str, eng: str) -> bool:
    """The request (english_words output) names women or men and the title names only the other."""
    words = set(eng.lower().split())
    t = _folded(title)
    for want, other in (("women", "men"), ("men", "women")):
        if want in words and other not in words:
            return bool(re.search(GENDERS[other], t)) and not re.search(GENDERS[want], t) and "unisex" not in t
    return False


def kind_synonyms(word: str) -> set[str]:
    """Every word store titles use for the kind of product this request word names ("perfume" -> "eau de parfum",
    "edp", "fragrance"...): a title saying any of them has the word."""
    return {w for k in kinds_in(word) for w in KIND_WORDS[k]}


BEAUTY_BRANDS = {"lancome", "loreal", "maybelline", "nivea", "dove", "pantene", "garnier", "cerave", "vichy", "bioderma",
                 "eva", "starville", "neutrogena", "essence", "bourjois", "rimmel", "flormar", "nars", "chanel", "dior",
                 "versace", "armani", "gucci", "burberry", "palmolive", "sunsilk", "tresemme", "vatika", "babyliss",
                 "cetaphil", "olay", "rexona", "lattafa", "kiko", "catrice", "revlon", "clinique", "esteelauder",
                 "ordinary", "sheglam", "eucerin", "isdin", "kerastase", "schwarzkopf", "gliss", "kamena", "himalaya",
                 "vaseline", "johnsons", "head-shoulders", "la-roche-posay", "huda-beauty", "calvin-klein",
                 "carolina-herrera", "ysl", "hugo-boss", "victorias-secret", "mary-kay"}
_BEAUTY_REQUEST = r"makeup|cosmetic|skin|hair|serum|perfume|lipstick|mascara|cream|lotion|nail|beauty"


def is_beauty(eng: str) -> bool:
    """The request (English words) is for a beauty or personal-care product: a kind, a brand or a word of those."""
    words = set(eng.lower().split())
    return bool(kinds_in(eng) & BEAUTY_KINDS or words & BEAUTY_BRANDS or re.search(_BEAUTY_REQUEST, eng.lower()))


# A perfume's other editions sold under the same name ("La Vie Est Belle Intensément", "L'Elixir", "Iris Absolu", a
# refill bottle): another product than the one named, unless the shopper names that edition too.
FLANKERS = r"intense|intensement|elixir|absolu|absolue|extreme|prive|privee|nuit|night|noir|refill|recharge|l'eau|" \
           r"eau fraiche|sport|legere|florale|soleil|edition"


def other_edition(title: str, eng: str) -> bool:
    """The request (english_words output) is for a perfume and the title is another edition of it (FLANKERS), or
    another perfume whose name holds the requested one after "Eau" ("Eau Sauvage" is not "Sauvage")."""
    if not is_perfume(eng):
        return False
    asked = _folded(eng)
    t = _folded(title)
    if any(m.group(0)[:5] not in asked for m in re.finditer(rf"(?<![a-z])(?:{FLANKERS})(?![a-z])", t)):
        return True
    for m in re.finditer(r"(?<![a-z'])eau\s+(?!de\b|du\b|d'|des\b)([a-z]{3,})", t):
        line = m.group(1)
        if line in asked.split() and not re.search(rf"(?<![a-z])eau\s+{line}(?![a-z])", asked):
            return True
    return False


def is_perfume(eng: str) -> bool:
    return bool({"perfume", "body splash"} & kinds_in(eng)) or bool(set(eng.lower().split()) & set(CONCENTRATIONS))


# A perfume's concentration: the same name as EDT and as EDP are two products (another scent strength, another
# price). Matched on the folded title; "parfum" alone (not "eau de parfum") is the strongest one.
CONCENTRATIONS = {
    "edp": r"eau\s*de\s*parfum|(?<![a-z])edp(?![a-z])|او\s*(?:دو|دي)\s*(?:بارفان|برفان|بارفيوم)",
    "edt": r"eau\s*de\s*toilette|(?<![a-z])edt(?![a-z])|تواليت",
    "edc": r"eau\s*de\s*cologne|(?<![a-z])edc(?![a-z])|كولون",
    "parfum": r"(?<![a-z])(?:extrait(?:\s*de\s*parfum)?|parfum)(?![a-z])|اكستريت",
}
CONCENTRATION_LABEL = {"edp": "EDP", "edt": "EDT", "edc": "EDC", "parfum": "Parfum"}


def concentration(text: str) -> str | None:
    """The concentration a title (or a request's English words) names, or None. "Eau de Parfum" is EDP, never Parfum."""
    t = _folded(text)
    for c in ("edp", "edt", "edc"):
        if re.search(CONCENTRATIONS[c], t):
            return c
    return "parfum" if re.search(CONCENTRATIONS["parfum"], t) else None


def other_concentration(title: str, eng: str) -> bool:
    """The request names a concentration (EDT, EDP...) and the title names another one."""
    want = concentration(eng) if is_perfume(eng) else None
    got = concentration(title)
    return bool(want and got and got != want)


# A narrower kind of the product a title can be, which a shopper who didn't name it rarely wants: a hand cream for
# "كريم مرطب", a semi-automatic (twin tub) washer for "غسالة" (live 2026-12-02: Cerave hand cream first for a
# moisturizer, a half-automatic Toshiba among two washers). Patterns on _folded text; the label goes on its card.
SUBTYPES = (
    (r"semi\s*-?\s*auto|half\s*-?\s*auto|twin\s*-?\s*tub|نصف?\s*(?:ا|او|اوت)?توماتيك|نصف?\s*اوتوماتك|حوضين|"
     r"غساله\s*هاف\b", "نص أوتوماتيك"),
    (r"\b(?:baby|kids?|mini|portable)\s*wash(?:er|ing)|غساله\s*(?:ال)?(?:اطفال|بيبي|صغيره|ميني)\b", "غسالة أطفال صغيرة"),
    (r"\bmanual\b.{0,25}\bwash|\bwash\w*.{0,25}\bmanual\b|غساله\s*(?:\w+\s+){0,2}مانوال", "غسالة مانوال (مش أوتوماتيك)"),
    (r"\bhands?\s*(?:&|and)?\s*(?:nails?\s*)?(?:cream|lotion)|كريم\s*(?:ال)?(?:يد|يدين|ايد|ايدين)\b|"
     r"(?:مرطب|كريم)\s*(?:ل|لل)(?:يد|يدين|ايد|ايدين)\b", "كريم إيدين"),
    (r"\b(?:foot|feet)\s*(?:cream|lotion)|كريم\s*(?:ال)?(?:قدم|قدمين|رجل|رجلين)\b|(?:مرطب|كريم)\s*(?:ل|لل)(?:قدم|قدمين|رجل|رجلين)\b",
     "كريم رجلين"),
    (r"\beye\s*(?:cream|gel|serum)|كريم\s*(?:ال)?(?:عين|عيون|عينين)\b|(?:محيط|حول|حوالين)\s*(?:ال)?(?:عين|عيون)",
     "للعين بس"),
    # (live 2027-01-01: a 25 W coffee whisk came first for "خلاط كهربائي"; a blender "with coffee grinder" is a blender)
    (r"\bcoffee\s*(?:blender|mixer)|(?:خلاط|مضرب)\s*(?:ال)?(?:قهوه|نسكافيه)\b", "خلاط قهوة صغير"),
    (r"\blip\s*(?:balm|cream|care|moisturi[sz]er)|(?:مرطب|كريم|بلسم)\s*(?:ال)?(?:شفايف|شفاه)", "للشفايف"),
)


# A narrower kind the request rules out by naming the full one (pattern on the _folded request): a half-automatic or
# a kids' washer is never what "غسالة فوق أوتوماتيك" asks for, not even as an alternative (live 2026-12-19)
_AUTOMATIC = r"(?<!نص )(?<!نصف )(?<!هاف )\b(?:فوق\s*)?(?:ا|او)?توماتيك|fully\s*auto|\bautomatic|\btop\s*load|\bfront\s*load"
RULED_OUT = {"نص أوتوماتيك": _AUTOMATIC, "غسالة أطفال صغيرة": _AUTOMATIC, "غسالة مانوال (مش أوتوماتيك)": _AUTOMATIC}


def ruled_out_kind(label: str | None, request: str) -> bool:
    """The request names the full kind that this narrower kind (a SUBTYPES label) isn't."""
    pat = RULED_OUT.get(label or "")
    return bool(pat and re.search(pat, _folded(request or "")))


_SIZE_NUMBER = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kg|كيلو|كجم|ك\.?جم|liters?|لتر|l\b|inch|بوصه|gb|جيجا|tb|"
                          r"hp|حصان|ml|مل|قدم|ft|feet)", re.I)
_SIZE_UNIT = {"كيلو": "kg", "كجم": "kg", "ك.جم": "kg", "liter": "l", "liters": "l", "لتر": "l", "بوصه": "inch",
              "جيجا": "gb", "حصان": "hp", "مل": "ml", "قدم": "ft", "feet": "ft"}


@lru_cache(maxsize=4096)
def title_sounds(title: str) -> tuple[frozenset[str], ...]:
    """A title's words (no bare numbers or sizes) by their consonants, the way they sound in either script
    (_ar_skeleton / _latin_skeletons: "فريش ستار" and "Fresh STAR" sound the same); words of under 3 sounds left out.
    Model codes ("TMH-HS07") are kept as written."""
    out = []
    for w in re.findall(r"[a-z\u0600-\u06ff][\w-]*", _SIZE_NUMBER.sub(" ", _folded(title))):
        if w in COLORS:  # (two products of one colour aren't one product)
            continue
        if re.search(r"\d", w):
            ways = {re.sub(r"[^a-z0-9]", "", w)}
        elif re.search(r"[\u0600-\u06ff]", w):
            ways = {_ar_skeleton(re.sub(r"^(?:ال|لل)(?=\w{3})", "", w))}
        else:
            ways = _latin_skeletons(w)
        if ways := frozenset(k for k in ways if len(k) >= 3):
            out.append(ways)
    return tuple(out)


def title_sizes(title: str) -> set[tuple[str, str]]:
    """The sizes a title names, units made one ("7 كيلو" = "7 KG")."""
    out = set()
    for n, u in _SIZE_NUMBER.findall(_folded(title)):
        u = u.lower()
        out.add((n.replace(",", ".").rstrip("0").rstrip(".") if "." in n or "," in n else n, _SIZE_UNIT.get(u, u)))
    return out


SAME_PRODUCT_WORDS = 2  # rare words two titles must share (with the same sizes) to be one product in two stores
RARE_SHARE = 0.15  # a word in more than this share of the search's titles is common ("washing", "غسالة"), not a name


def kind_from_twin(title: str, others: list[str], request: str) -> str | None:
    """The narrower kind (SUBTYPES label) the request didn't name that another store's title for this very product
    says, when this title doesn't: Amazon's "Fresh Washing Machine STAR 7 KG" is El Boghdady's "غسالة هاف فريش 7 كيلو
    ستار" (live 2026-12-19: shown for "فوق أوتوماتيك"). The same product = the same sizes, both naming one, and at
    least SAME_PRODUCT_WORDS words in common that few of the search's titles have (brand and line names, never the
    kind's own words), in either script, at least one of them rare (the brand may be most of the search's offers:
    live, Fresh), and no two different model codes."""
    sizes = title_sizes(title)
    if not sizes or narrower_kind(title, request):
        return None
    pool = [(o, set().union(*title_sounds(o))) for o in dict.fromkeys(others) if o and o != title]
    if not pool:
        return None
    common = max(2, int(len(pool) * RARE_SHARE))
    asked = set().union(*title_sounds(request or ""))  # (the kind's own words: "اوتوماتيك" = "Automatic")
    mine = [(w, sum(bool(w & sounds) for _, sounds in pool) <= common) for w in title_sounds(title) if not w & asked]
    codes = {k for w, _ in mine for k in w if re.search(r"\d", k)}
    for other, sounds in pool:
        label = narrower_kind(other, request)
        if not label or title_sizes(other) != sizes:
            continue
        theirs = {k for k in sounds if re.search(r"\d", k)}
        if codes and theirs and not codes & theirs:
            continue
        shared = [rare for w, rare in mine if w & sounds]
        if len(shared) >= SAME_PRODUCT_WORDS and any(shared):
            return label
    return None


def subtype_of(title: str) -> str | None:
    """The narrower kind (SUBTYPES label) the title says it is, whatever the request, or None."""
    t = _folded(title)
    return next((label for pat, label in SUBTYPES if re.search(pat, t)), None)


def narrower_kind(title: str, request: str) -> str | None:
    """The narrower kind (SUBTYPES) the title is and the request never named, as its card's label, or None."""
    t, r = _folded(title), _folded(request)
    for pat, label in SUBTYPES:
        if re.search(pat, t) and not re.search(pat, r):
            return label
    return None


CABLE_LABEL = "كابل بس من غير راس شاحن"
_CABLE = re.compile(r"\b(?:cables?|cords?)\b|(?<![\u0600-\u06ff])(?:ال)?(?:كابل|كابلات|وصله|وصلات)(?![\u0600-\u06ff])")
_CHARGER = re.compile(r"\b(?:chargers?|adapt[eo]rs?|power\s*bank)\b|(?<![\u0600-\u06ff])(?:ال)?(?:شاحن|شواحن|راس|ادابتر|باور)(?![\u0600-\u06ff])")


def only_a_cable(title: str, request: str) -> str | None:
    """CABLE_LABEL for a charging cable when the request is a charger ("شاحن") and says no cable: live 2026-12-29, three
    cables were among the first four of 30 for it. A charger sold with a cable names the charger first ("Wall
    Charger with Micro-USB Cable") or after a "with"/"+"."""
    t, r = _folded(title), _folded(request)
    if not _CHARGER.search(r) or _CABLE.search(r) or not (cable := _CABLE.search(t)):
        return None
    for m in _CHARGER.finditer(t):
        if m.start() < cable.start() or re.search(r"(?:\bwith|\+|&|\band|(?<![\u0600-\u06ff])مع)\s+(?:\S+\s+){0,4}$", t[cable.end():m.start()]):
            return None
    return CABLE_LABEL


# The form a product comes in. A shopper who names one ("كريم مرطب") reads another form of the same kind (a lotion)
# as the wrong item: it stays, labelled with its form, after the ones in the form asked (live 2026-12-15: three
# CeraVe lotions came before the cream for "كريم مرطب سيرافي"). Patterns on _folded text; the label goes on its card.
FORMS = (
    (r"\bcreams?\b|\bكريم\b", "كريم"),
    (r"\blotions?\b|\bلوشن\b", "لوشن"),
    (r"\bgels?\b|\b(?:جل|جيل)\b", "جل"),
    (r"\bsprays?\b|\bmists?\b|\b(?:سبراي|بخاخ|اسبراي)\b", "سبراي"),
    (r"\bfoam\b|\bmousse\b|\b(?:فوم|رغوه|موس)\b", "فوم"),
    (r"\bpowders?\b|\b(?:بودره|باودر)\b", "بودرة"),
)
FORM_LABELS = {label for _, label in FORMS}


def other_form(title: str, request: str) -> str | None:
    """The form (FORMS) the title names first, when the request named another one, as its card's label ("لوشن" for "كريم مرطب"), else None."""
    t, r = _folded(title), _folded(request)
    asked = [pat for pat, _ in FORMS if re.search(pat, r)]
    if not asked:
        return None
    # the form named first is what it is: "Body Lotion ... | Moisturising Body Cream" is a lotion (live 2026-12-15)
    named = sorted((m.start(), pat, label) for pat, label in FORMS if (m := re.search(pat, t)))
    return named[0][2] if named and named[0][1] not in asked else None


FT_LITERS = 28.3  # liters in a cubic foot: Egyptian stores name a fridge's size in feet or in liters
# How far a fridge's liters may be from its feet (x 28.3): stores sell it by its gross feet and often write its net
# liters, which run up to about a quarter under (Toshiba "14.5 cu ft" = 411 L net; a "14 قدم" fridge 330-400 L).
FT_LOW, FT_HIGH = 0.72, 1.1
LITER_NEAR = 0.05  # "397 L" is a 400-liter fridge
_LITERS = re.compile(r"(?<![\d.])(\d{2,4}(?:\.\d)?)\s*-?\s*(?:l|lt|ltr|liters?|litres?|لتر)(?![a-z\u0600-\u06ff])")
_FEET = re.compile(r"(?<![\d.])(\d{1,2}(?:\.\d)?)\s*-?\s*(?:قدم|اقدام|feet|foot|ft|cu\.?\s*ft|cubic\s*feet|cuft)"
                   r"(?![a-z\u0600-\u06ff])")


def _liters_in(title: str) -> list[float]:
    return [float(x) for x in _LITERS.findall(normalize(title))]


def _feet_in(title: str) -> list[float]:
    return [float(x) for x in _FEET.findall(_folded(normalize(title)))]


def _feet_fit_liters(feet: float, liters: float) -> bool:
    return feet * FT_LITERS * FT_LOW <= liters <= feet * FT_LITERS * FT_HIGH


def about_size(title: str, number: str, unit: str) -> bool | None:
    """A fridge's size asked in feet or liters, against a title that gives it the other way (or a little off): True
    when it's about that size ("411 L" for "14 قدم", "16 قدم" for "450 لتر", "14.5 cu ft" for "14 قدم", "397 L" for
    "400 لتر"), False when it's well off (a 463-liter fridge for "14 قدم"), None when the title says nothing to
    compare. Other units: None."""
    if unit not in ("ft", "liter"):
        return None
    n = float(number)
    liters, feet = _liters_in(title), _feet_in(title)
    if unit == "ft":
        if feet and any(abs(f - n) <= 0.5 for f in feet):
            return True
        if liters:
            return any(_feet_fit_liters(n, x) for x in liters)
        return False if feet else None
    if liters and any(abs(x - n) <= n * LITER_NEAR for x in liters):
        return True
    if feet:
        return any(_feet_fit_liters(f, n) for f in feet)
    return False if liters else None


def why_not(title: str, eng: str, model: bool = True) -> str | None:
    """Why a product with this title isn't what the request (english_words output) asks for, or None when it is.
    With no model to judge (the quick answer, noon's links), every offer passes these word checks first. model=False
    leaves the model number out: a close alternative (an "A16" for an "A15") passes, everything else is checked."""
    if lettered_model(eng.lower().split()):
        title = _xs_max_spelled(title)
    if not all(names_brand(title, brand) for brand in {w for w in eng.split() if w in BRANDS}):
        return "brand"  # as a whole word: an LG request never shows a Levon TV whose model code is "50LG8070Q"
    if not same_kind(title, kinds_in(eng)):
        return "kind"  # a "Sharp fridge" request never shows Sharp TVs
    if lacks_wanted(title, eng):
        return "lacks"  # "بارد ساخن" never shows a "Cooling Only" air conditioner
    if misses_feature(title, eng):
        return "feature"  # "لابتوب للالعاب" never shows a Celeron office laptop
    if model and other_variant(title, eng):
        return "model"  # "ريلمي 12 برو" never shows the 12 Pro+, the plain 12 or a C85 Pro
    if not wants_accessory(eng) and (is_accessory(title) or made_for(title, eng)):
        return "accessory"  # "سماعة" never shows a cleaning kit, "ايفون 15" never a stand "compatible with iPhone 15"
    if bad := copy_or_tester(title, eng):
        return bad  # "برفان لانكوم" never shows a perfume "inspired by" Lancome, or a tester
    if other_gender(title, eng):
        return "gender"  # "برفان حريمي" never shows a perfume for men
    if other_edition(title, eng):
        return "edition"  # "برفان لانكوم لافي ايبل" never shows its Intensément or L'Elixir, "ديور سوفاج" Eau Sauvage
    if other_concentration(title, eng):
        return "concentration"  # "سوفاج او دو تواليت" never shows the Eau de Parfum
    missing = [(n, u) for n, u in wanted_sizes(eng) if not shows_size(title, n, u)]
    # a fridge's feet and liters are two ways of saying one size: one converted to the other (about_size)
    about = {(n, u): about_size(title, n, u) for n, u in missing}
    if any(v is False for v in about.values()):
        return "size"  # a 463-liter fridge for "14 قدم" (about 400 liters), a 16-foot one for "350 لتر"
    missing = [x for x in missing if about[x] is None]
    if any(names_a_size(title, u) for _, u in missing):
        return "size"  # a 43-inch TV for "55 بوصة", a 16-foot fridge for "14 قدم"
    if missing:
        return "size?"  # the title names no size in that unit ("Toshiba fridge 338 L" for "14 قدم"): may be it
    return None


# One product shown twice: the same store sells it at one price under two names (its colours, an English and an
# Arabic title, the search card and the page) -- the shopper sees the same offer twice.
COLORS = {"black", "white", "silver", "gold", "golden", "blue", "red", "green", "grey", "gray", "pink", "purple",
          "violet", "rose", "orange", "yellow", "brown", "beige", "navy", "teal", "mint", "cream", "lavender",
          "titanium", "graphite", "midnight", "starlight", "twilight", "sleek", "dark", "light", "lt", "sky",
          "ocean", "space", "jet", "pearl", "coral", "olive", "burgundy", "aqua", "lime", "ice", "glacier",
          "lightgray", "lightgrey", "darkgray", "darkgrey", "inox", "stainless", "steel",
          "اسود", "ابيض", "فضي", "ذهبي", "ازرق", "احمر", "اخضر", "رمادي", "وردي", "بنفسجي", "بني", "بيج"}
_SIZE_WORD = re.compile(r"\d+(?:\.\d+)?(?:gb|tb|mb|inch|in|l|liter|litre|kg|g|ml|w|kw|hp|mah|ft|cm|mm)$")
_LONG_CODE = re.compile(r"(?=[a-z0-9-]*[a-z])(?=[a-z0-9-]*\d)[a-z0-9-]{7,}")
_PART_CODE = re.compile(r"(?:i[3579]|r[3579]|core|ryzen|rtx|gtx|rx\d|mx\d|ddr|lpddr|gen\d|snapdragon|helio|dimensity|"
                        r"exynos|apple|intel|amd|nvidia|geforce|radeon|usb|wifi|hdmi)")


def title_words(title: str) -> set[str]:
    """A product name's words, colour words left out."""
    return set(re.findall(r"[a-z0-9\u0600-\u06ff]+", _folded(title).replace("'", ""))) - COLORS


def model_codes(title: str) -> set[str]:
    """Long model codes in a name, letters and digits ("RDSG420M20SXBEG", "SM-A566B"): one code names one product.
    Sizes ("256gb", "1500w") and the codes of a part many products share (a CPU "i5-1135G7", a GPU) aren't."""
    return {c.replace("-", "") for c in _LONG_CODE.findall(_folded(title))
            if not _SIZE_WORD.fullmatch(c) and len(c.replace("-", "")) >= 7 and not _PART_CODE.match(c)}


def same_item(a: str, b: str) -> bool:
    """Two names a store gives one product: the same long model code, or the same words but for colour words and a
    word or two (>= 80% shared). A size or storage word that differs (128GB / 256GB, 50 / 80 liter) is another one."""
    wa, wb = title_words(a), title_words(b)
    differ = wa ^ wb
    if any(w.isdigit() or _SIZE_WORD.fullmatch(w) for w in differ):
        return bool(model_codes(a) & model_codes(b)) and not _other_size(wa, wb)
    if model_codes(a) & model_codes(b):
        return True
    return not differ or len(wa & wb) / max(1, len(wa | wb)) >= 0.8


def _other_size(wa: set[str], wb: set[str]) -> bool:
    """Both names give a size/storage and they differ (one name only giving it, the other leaving it out, is fine)."""
    sa = {w for w in wa if _SIZE_WORD.fullmatch(w)}
    sb = {w for w in wb if _SIZE_WORD.fullmatch(w)}
    return bool(sa and sb and sa != sb)


# Product and line names the shopper writes in Arabic letters that we don't know ("ديور سوفاج", "بلو دي شانيل"):
# heard against the Latin words of the store titles by their consonants, the way they sound in Egypt (ج = g or j,
# ف = f or v, تش = ch). With no model to translate them, the offers whose titles say that name come first and the
# others of the brand go (live 2026-12-02: "برفان بلو دي شانيل" showed Chance and No. 5, "ديور سوفاج" any Dior).
_AR_SOUND = {"ب": "b", "ت": "t", "ط": "t", "ث": "s", "ج": "j", "غ": "j", "ح": "", "ه": "", "خ": "k", "د": "d",
             "ض": "d", "ذ": "s", "ز": "s", "ظ": "s", "س": "s", "ص": "s", "ش": "x", "ر": "r", "ق": "k", "ك": "k",
             "ف": "f", "ل": "l", "م": "m", "ن": "n"}


def _ar_skeleton(word: str) -> str:
    w = _folded(word).replace("تش", "ش")
    out = "".join(_AR_SOUND.get(c, "") for c in w)
    return re.sub(r"(.)\1+", r"\1", out)


def _latin_skeletons(word: str) -> set[str]:
    """The consonants of a Latin word the ways an Egyptian may say it: "versace" fsx or fss, "chanel" xnl or knl."""
    w = re.sub(r"[^a-z]", "", _folded(word))
    w = re.sub(r"(.)\1+", r"\1", w).replace("ph", "f").replace("sh", "X").replace("ck", "k").replace("th", "t")
    ways = [""]
    i = 0
    while i < len(w):
        c, nxt = w[i], w[i + 1:i + 2]
        if c == "c" and nxt == "h":
            opts, i = ["x", "k"], i + 1
        elif c == "c":
            opts = ["s", "x"] if nxt in ("e", "i", "y") else ["k"]
        elif c == "g":
            opts = ["j"]
        elif c == "x":
            opts = ["ks"]
        elif c == "X":  # "sh" (never "ks": "fresh" is فريش)
            opts = ["x"]
        else:
            opts = [{"v": "f", "p": "b", "q": "k", "z": "s"}.get(c, c)] if c not in "aeiouyhw" else [""]
        ways = [s + o for s in ways for o in opts][:16]
        i += 1
    return {re.sub(r"(.)\1+", r"\1", s) for s in ways}


def unknown_names(text: str) -> list[str]:
    """The Arabic words of a request we have no English word for: maybe a product or line name ("سوفاج")."""
    out, prev = [], ""
    for w in normalize(phrased(text or "")).split():
        w, after_number = w.strip(".,!?؟،()"), prev.isdigit()
        prev = w
        if after_number:  # "20 الف", "100 ملي": an amount's word, not a name
            continue
        if (re.fullmatch(r"[؀-ۿ]{3,}", w) and w not in AR_WORDS and w not in STOPWORDS
                and w not in _FOLLOW_WORDS  # "مقاس", "لون", "ضمان": no product's name (live 2026-12-10: "مقاس"
                # was "heard" as "mix" in two women's sneakers, and every other men's shoe was dropped)
                and len(_ar_skeleton(w)) >= 2 and (w[2:] not in AR_WORDS if w.startswith("ال") else True)):
            out.append(w)
    return out


# words a shopper adds to the request on screen that name no product of their own: a color, a size, a brand, the
# warranty, "another one", "lighter" ("عايزه لون تاني", "مقاس اكبر شوية", "وبيكون ضمان سنتين")
_FOLLOW_WORDS = {
    "يكون", "تكون", "بيكون", "بتكون", "يبقى", "يبقي", "تبقى", "تبقي", "لون", "اللون", "الوان", "ألوان", "الألوان",
    "الالوان", "اسود", "أسود", "الاسود", "الأسود", "ابيض", "أبيض", "الابيض", "الأبيض", "احمر", "أحمر", "ازرق", "أزرق",
    "اخضر", "أخضر", "رمادي", "فضي", "ذهبي", "دهبي", "بني", "بيج", "كحلي", "وردي", "بينك", "مقاس", "المقاس", "مقاسات",
    "حجم", "الحجم", "اكبر", "أكبر", "اصغر", "أصغر", "كبير", "كبيرة", "كبيره", "صغير", "صغيرة", "صغيره", "تاني", "تانى",
    "تانية", "تانيه", "غير", "براند", "ماركة", "ماركه", "الماركة", "نوع", "النوع", "انواع", "أنواع", "ضمان", "الضمان",
    "سنة", "سنه", "سنتين", "خفيف", "خفيفة", "تقيل", "اغلى", "أغلى", "شوية", "شويه", "احسن", "أحسن", "افضل", "أفضل",
    "جديد", "مستعمل", "اصلي", "أصلي", "متاح", "متوفر", "توصيل", "شحن", "تقسيط", "قسط", "كمان", "برضه", "بدل", "طيب",
    "تمام", "ماشي", "ايوه", "أيوه", "لا", "اه", "ده", "دي", "دول", "اللي", "الي", "حاجة", "حاجه", "واحد", "واحدة",
    "رخيصة", "رخيصه", "ارخص", "أرخص", "غالي", "غالية", "غاليه", "اقل", "أقل", "سعر", "السعر", "بسعر", "اوفر", "أوفر",
    "عايزه", "عاوزه", "محتاجه", "كويسة", "كويسه", "حلوة", "حلوه",
}
# how a message that adds to the request on screen starts ("بس سامسونج", "مش بيسيب لمعان", "من غير سلك")
_FOLLOW_START = re.compile(r"^\s*(?:بس|و|مش|من غير|يكون|تكون|يبقى|ويكون|او|أو|ولا|طب|طيب|لا|بدل)(?:\s|$)")


def amounts_in(text: str) -> list[str]:
    """The sizes and amounts the shopper wrote, without their budget ("18 قدم", "مقاس 43", "256 جيجا", "1.5 حصان"):
    each number with the word next to it, as they wrote it."""
    text = without_budget(text)
    return [re.sub(r"\s+", " ", m.group(0)).strip()
            for m in re.finditer(r"(?:(?:مقاس|سعة|سعه|size)\s*)?\d+(?:[.,]\d+)?(?:\s*[^\W\d_]+)?", text)]


def only_amount(text: str) -> bool:
    """The message is only a size or an amount ("18 قدم", "مقاس 43", "256 جيجا", "تحت 5000"): it adds to the request
    being searched, never another product (live 2026-12-14: "18 قدم" right after "عايز تلاجه" was searched as
    something else)."""
    t = normalize(text or "")
    if not re.search(r"\d", t) or kinds_in(english_words(t)):
        return False
    words = [w for w in re.split(r"\s+", without_budget(t)) if w and not re.fullmatch(r"\d+(?:[.,]\d+)?", w)]
    # every other word names the unit or says it's a size ("دمبل 10 كيلو" names a product: not only an amount)
    return len(words) <= 2 and all(w in _SIZE_WORDS or wanted_sizes(english_words(f"5 {w}")) for w in words)


_SIZE_WORDS = {"مقاس", "سعة", "سعه", "size", "فرد", "افراد", "أفراد", "متر", "سم", "cm", "m", "مقاسه", "مقاسها"}


# words that point back at the product on screen: its price, on it, the same one
_POINTS_BACK = re.compile(r"(?:^|\s)(?:سعره|سعرها|سعرهم|ثمنه|ثمنها|بكامه|بكامها|عليه|عليها|فيه|نفسه|نفسها|بتاعه|بتاعها)(?:\s|$|[؟?.,!])")
# how a shopper names the store to look at ("على alfy coffee", "في موقع كايرو سيلز"): not a product's words
_AT_STORE = re.compile(r"\s(?:علي|على|عند|في|من)\s+(?:موقع|متجر|محل|صفحة|صفحه)?\s*([a-z][a-z0-9 .'&-]*)$", re.I)


def without_store_named(text: str) -> tuple[str, str]:
    """A follow-up that asks for the same product's price at a store ("ممكن تشوفلي سعره على alfy coffee"): (the words
    left, the store's name), so the store's name isn't searched as a product's; ("text", "") when it names none."""
    t = " ".join((text or "").split())
    m = _AT_STORE.search(t) if _POINTS_BACK.search(normalize(t)) else None
    return (t[:m.start()].strip(), m.group(1).strip()) if m else (t, "")


def another_product(newest: str, earlier: str) -> bool:
    """With no model to read the chat: whether the newest message asks for another product than the earlier request
    ("حلة ضغط 6 لتر" after "دمبل 10 كيلو"), not something to add to it ("بس يكون خفيف", "اللون الاسود"). Then it is
    searched alone: glued to the earlier request it searched the old product again (live 2026-12-07)."""
    if not (earlier or "").strip():
        return True
    if only_amount(newest):  # "18 قدم", "مقاس 43": the size of what is being searched
        return False
    if _POINTS_BACK.search(normalize(newest)):  # "ممكن تشوفلي سعره على alfy coffee": its price, the product on
        # screen, at another store (live 2026-12-24: searched "alfy coffee" alone, 0 offers)
        return False
    new_kinds = kinds_in(english_words(newest))
    if new_kinds:  # it names a kind of product: another one than the earlier request's
        return not new_kinds & kinds_in(english_words(earlier))
    if kinds_in(english_words(earlier)):  # the earlier request names its kind and this names none: what it's for, a
        # detail ("تجارة، وورد وإكسل وتصفح" after "لابتوب للمذاكرة", live 2026-12-19: searched alone, it showed
        # Microsoft Office licences)
        return False
    words = [w.strip(".,!?؟،()") for w in normalize(newest).split()]
    if len(words) < 2 or _FOLLOW_START.match(normalize(newest)):
        return False
    before = set(normalize(earlier).split())
    if any(w in before for w in words if not w.isdigit()):  # it repeats a word of the request: it adds to it
        return False
    names = [w for w in unknown_names(newest)
             if w not in _FOLLOW_WORDS and w.removeprefix("و") not in _FOLLOW_WORDS
             and not re.match(r"^و?(?:بي|بت|بن|هي|هت|هن)", w)]  # a verb ("بيسيب", "وبتشحن"): what it does
    return bool(names)


def heard_name(title: str, word: str) -> str | None:
    """The Latin word (or two words run together: "la vie") of the title that sounds like this Arabic word, or None."""
    want = _ar_skeleton(word)
    words = re.findall(r"[a-z]+", _folded(title))
    for w in words:
        if want in _latin_skeletons(w):
            return w
    for a, b in zip(words, words[1:]):  # "لافي": "la vie"; never a word with no consonant ("eau sauvage")
        if want in _latin_skeletons(a + b) and all(len(min(_latin_skeletons(x), key=len)) for x in (a, b)):
            return f"{a} {b}"
    return None
