"""An ad by a seller on a buy-and-sell site (one item, one owner), told from a shop's product page by what the page
itself says, whatever the site. Live 2026-12-27: a 9-month-old ad for a used iPhone XS Max shown as "in stock, checked"
(its price was on its page, but the phone was most likely long sold)."""
import datetime as dt
import re

from .cards import latin_digits
from .extract import _visible_text

MAX_DAYS = 90  # an older ad isn't shown: the item is likely sold and the site never took the ad down

# what buy-and-sell sites write around an ad; a shop's product page says none of it, or one by chance
_AD = r"(?:ال)?[إاأ]علان"
_SIGNS = [re.compile(rx, re.I) for rx in (
    r"\breport (?:this |the )?(?:ad|listing)\b|(?:[إاأ]بلاغ|بل[ّ]?غ|[أا]بلغ) عن (?:هذا |أي )?" + _AD,
    r"\b(?:similar|related) ads\b|[إاأ]علانات (?:مشابه|شبه|شبيه|ذات صلة|مماثل)",
    r"\bads? (?:details|description)\b|(?:تفاصيل|وصف|سعر) " + _AD,
    r"\bad (?:id|number|no\.?)\b|رقم " + _AD,
    r"\bpost (?:your |an? |free )*ads?\b|(?:انشر|[أا]ضف|ضيف|نز[ّ]?ل) " + _AD,
    r"\bprivate seller\b|\bseller['’]?s description\b|بائع (?:خاص|فردي)|وصف البائع",
)]
_HINT = re.compile(r"[إاأ]علان|\bads?\b|\blisting\b", re.I)

_MONTHS = {name: i + 1 for i, names in enumerate((
    "jan يناير", "feb فبراير", "mar مارس", "apr أبريل ابريل إبريل", "may مايو", "jun يونيو يونيه", "jul يوليو يوليه",
    "aug أغسطس اغسطس", "sep سبتمبر", "oct أكتوبر اكتوبر", "nov نوفمبر", "dec ديسمبر")) for name in names.split()}
_MONTH = "(" + "|".join(_MONTHS) + r")[a-z]*\.?"
_POSTED = r"(?:published|posted|date posted|listed|تاريخ النشر|ن[ُ]?شر|[إا]?تنشر|منشور)(?: (?:on|في|يوم|بتاريخ))?\s*:?\s*"
_ON_DAY = re.compile(_POSTED + r"(\d{1,2}) " + _MONTH + r",? (\d{4})", re.I)
_ON_MONTH = re.compile(_POSTED + _MONTH + r" (\d{1,2}),? (\d{4})", re.I)
_ON_ISO = re.compile(r"(?:" + _POSTED + r"|\"date(?:Published|Posted)\"\s*:\s*\")(\d{4})-(\d{1,2})-(\d{1,2})", re.I)
_UNITS = (("year|سنة|سنه|سنين|سنوات|عام", 365), ("month|شهر|شهور|أشهر|اشهر", 30), ("week|أسبوع|اسبوع|أسابيع|اسابيع", 7),
          ("day|يوم|أيام|ايام", 1), ("hour|minute|ساعة|ساعه|ساعات|دقيقة|دقيقه|دقائق|دقايق", 0))
_UNIT = "(" + "|".join(words for words, _ in _UNITS) + ")(ين)?"
_AGO = re.compile(_POSTED + r"(?:(?:منذ|من|قبل) (\d{1,3})? ?" + _UNIT + r"|(\d{1,3}|an?) " + _UNIT + r"s? ago)", re.I)


def is_ad(page: str) -> bool:
    """The page is one seller's ad on a buy-and-sell site: two of the things only such pages say."""
    if not page or not _HINT.search(page):
        return False
    text = _visible_text(page)
    return sum(bool(rx.search(text)) for rx in _SIGNS) >= 2


def age_days(page: str, today: dt.date | None = None) -> int | None:
    """How many days ago the ad was published, as its page says; None when it doesn't say."""
    today = today or dt.date.today()
    text = latin_digits(_visible_text(page))
    try:
        if m := _ON_DAY.search(text):
            day = dt.date(int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1)))
        elif m := _ON_MONTH.search(text):
            day = dt.date(int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2)))
        elif m := _AGO.search(text):
            n, unit, two = (m.group(1), m.group(2), m.group(3)) if m.group(2) else (m.group(4), m.group(5), m.group(6))
            days = next(d for words, d in _UNITS if unit.lower() in words.split("|"))
            return days * (2 if two else int(n) if n and n.isdigit() else 1)
        elif m := _ON_ISO.search(text) or _ON_ISO.search(page):
            day = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        else:
            return None
    except ValueError:  # "31 February": not a date
        return None
    return max(0, (today - day).days)
