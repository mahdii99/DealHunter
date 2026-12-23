"""When an offer arrives, what its delivery costs and whether it's paid at the door, as its store page writes them
(idealo shows delivery next to every price; European study, 2026-12-23).

Read with no LLM call from the page the price check opens anyway, only next to the words that name them ("Delivery Fees
EGP 30.00", "Delivery Time Inside Cairo & Giza: Next Day", "التوصيل خلال 3 إلى 5 أيام"). Nothing is guessed: what the
page doesn't write isn't shown. No rule per store. A fee depends on the address, so it's never added to the price.
"""
import datetime as dt
import re

from .cards import latin_digits

WINDOW = 600  # characters of the page after a label, tags included, where its value is
_LABEL = re.compile(r"ready for delivery|estimated delivery|expected delivery|delivery time|delivery fees?|shipping fees?|deliver(?:y|ed)\s+(?:with)?in\b"
                    r"|(?:التوصيل|التسليم|الشحن)[^<>\"]{0,30}خلال|موعد التوصيل|(?:رسوم|مصاريف) (?:التوصيل|الشحن)", re.I)
# the words every label starts from, found with plain searches first: a page is up to a million characters, and the
# free server has a tenth of a processor
_WORDS = ("ready for delivery", "estimated delivery", "expected delivery", "delivery time", "delivery fee", "shipping fee",
          "delivery within", "delivery in", "delivered within", "delivered in", "التوصيل", "التسليم", "الشحن")
_COD_WORDS = ("cash on delivery", "الدفع عند الاستلام")
_COD = re.compile(r">\s*(?:cash on delivery|الدفع عند الاستلام)\s*(?:<|\(cod\))", re.I)  # shown to the shopper, not a word in a script
_MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
_M = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
_DATE = rf"(?:(\d{{1,2}})\s+{_M}|{_M}\s+(\d{{1,2}}))"
_DATES = re.compile(rf"^\W*(?:between\s+)?{_DATE}\s*(?:-|–|and|to)\s*{_DATE}", re.I)
_ONE_DATE = re.compile(rf"^\W*on\s+{_DATE}", re.I)
_FREE = re.compile(r"free (?:delivery|shipping)\W*$|(?:توصيل|شحن) مجاني\W*$", re.I)  # right before when it arrives
_DAYS = re.compile(r"^\W*(\d{1,2})\s*(?:(?:-|–|to|إلى|الى|لـ|ل)\s*(\d{1,2})\s*)?(?:business\s+|working\s+)?(?:days?\b|أيام|ايام|يوم)", re.I)
_SOON = re.compile(r"^\W*(same|next)\s+day\b", re.I)
_PLACE = re.compile(r"^\W*(inside|outside)\s+cairo(?:\s*(?:&|and)\s*giza)?", re.I)
_FEE = re.compile(r"^\W*(?:(?:egp|ج\.?م\.?|جنيه)\s*(\d{1,4}(?:\.\d+)?)|(\d{1,4}(?:\.\d+)?)\s*(?:egp|ج\.?م|جنيه))", re.I)
MAX_DAYS = 60


def _dates(m: re.Match, today: dt.date) -> list[str] | None:
    out = []
    for d1, m1, m2, d2 in (m.groups()[:4], m.groups()[-4:]):  # (one date: from and to are the same day)
        try:
            day = dt.date(today.year, _MONTHS[(m1 or m2).lower()], int(d1 or d2))
        except ValueError:
            return None
        if (today - day).days > 180:  # "Jan 01" read in December
            day = day.replace(year=today.year + 1)
        out.append(day)
    ok = today <= out[0] <= out[1] and (out[1] - today).days <= MAX_DAYS
    return [d.isoformat() for d in out] if ok else None


def _days(text: str) -> list[int] | None:
    if m := _SOON.match(text):
        return [0, 0] if m.group(1).lower() == "same" else [1, 1]
    if m := _DAYS.match(text):
        lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
        return [lo, hi] if lo <= hi <= MAX_DAYS else None
    return None


def _at(low: str, words: tuple[str, ...]):
    """Where any of the words is, in the page's order."""
    found = set()
    for w in words:
        i = low.find(w)
        while i >= 0:
            found.add(i)
            i = low.find(w, i + len(w))
    return sorted(found)


def read(html: str, today: dt.date | None = None) -> dict:
    """{"dates": [from, to], "days": [n, n], "cairo": [n, n], "outside": [n, n], "fee": 30.0, "cod": True}, each only
    when the page writes it."""
    today = today or dt.date.today()
    out: dict = {}
    html = html or ""
    low = html.lower()
    if len(low) != len(html):  # (a few letters change length in lower case: the places would shift)
        low = html
    for i in _at(low, _WORDS):
        # (an Arabic label can start a word earlier: "رسوم التوصيل", "موعد التوصيل")
        m = _LABEL.search(html, max(0, i - 8), i + 60)
        if not m or m.end() <= i:
            continue
        if low.rfind("<script", 0, i) > low.rfind("</script", 0, i):
            continue  # not on the page: a pop-up's general terms ("Express products ... within 1-3 business days")
        label = m.group(0).lower()
        near = re.sub(r"<[^>]*>", " ", html[m.end():m.end() + WINDOW]).replace("&amp;", "&").replace("&nbsp;", " ")
        near = latin_digits(re.sub(r"\s+", " ", near)).lstrip(" :")
        if re.search(r"fee|رسوم|مصاريف", label):
            if "fee" not in out and (f := _FEE.match(near)):
                out["fee"] = float(f.group(1) or f.group(2))
            continue
        if place := _PLACE.match(near):
            if days := _days(near[place.end():]):
                out.setdefault("cairo" if place.group(1).lower() == "inside" else "outside", days)
        elif (d := _DATES.match(near) or _ONE_DATE.match(near)) and (dates := _dates(d, today)):
            out.setdefault("dates", dates)
            before = re.sub(r"<[^>]*>", " ", html[max(0, i - 200):i])
            if "fee" not in out and _FREE.search(before):
                out["fee"] = 0.0
        elif days := _days(near):
            out.setdefault("days", days)
    if any(_COD.match(html, html.rfind(">", 0, i)) for i in _at(low, _COD_WORDS) if html.rfind(">", 0, i) >= 0):
        out["cod"] = True
    return out


_AR_MONTHS = "يناير فبراير مارس أبريل مايو يونيو يوليو أغسطس سبتمبر أكتوبر نوفمبر ديسمبر".split()


def _days_text(d: list[int], en: bool) -> str:
    lo, hi = d
    if hi == 0:
        return "same day" if en else "نفس اليوم"
    if lo == hi == 1:
        return "next day" if en else "تاني يوم"
    n = f"{lo}-{hi}" if lo != hi else str(hi)
    return f"{n} days" if en else f"{n} {'أيام' if 2 < hi < 11 else 'يوم'}"


def text(d: dict | None, en: bool = False) -> str:
    """The offer's delivery in one line, '' when its page writes nothing."""
    if not d:
        return ""
    parts = []
    if d.get("dates"):
        a, b = (dt.date.fromisoformat(x) for x in d["dates"])
        if en:
            first, last = f"{a.day} {a:%b}", f"{b.day} {b:%b}"
            parts.append(f"Arrives {first}" if a == b else f"Arrives {first} - {last}")
        else:
            first = f"{a.day}" if a.month == b.month else f"{a.day} {_AR_MONTHS[a.month - 1]}"
            last = f"{b.day} {_AR_MONTHS[b.month - 1]}"
            parts.append(f"يوصل {last}" if a == b else f"يوصل بين {first} و{last}")
    elif d.get("cairo") or d.get("outside"):
        c, o = d.get("cairo"), d.get("outside")
        named = [c and (f"Cairo & Giza {_days_text(c, en)}" if en else f"القاهرة والجيزة {_days_text(c, en)}"),
                 o and (f"elsewhere {_days_text(o, en)}" if en else f"باقي المحافظات {_days_text(o, en)}")]
        parts.append(("Delivery: " if en else "التوصيل: ") + (", " if en else "، ").join(x for x in named if x))
    elif d.get("days"):
        parts.append(f"Delivery: {_days_text(d['days'], en)}" if en else f"التوصيل: {_days_text(d['days'], en)}")
    if d.get("fee") == 0:
        parts.append("free delivery for some addresses" if en else "توصيل مجاني لبعض العناوين")
    elif d.get("fee"):
        parts.append(f"delivery about EGP {d['fee']:g}, by address" if en else f"رسوم التوصيل {d['fee']:g} ج.م وبتختلف حسب العنوان")
    if d.get("cod"):
        parts.append("cash on delivery" if en else "الدفع عند الاستلام")
    return " · ".join(parts)
