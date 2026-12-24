"""Prices written so the piasters can never be read as part of the pounds.

"44,95" or "٤٤٫٩٥" reads as 4495 to many shoppers, and "89,7" as 897 (mahdy, 2026-12-24). So a price is written the
way Amazon writes it: the pounds large and the two-digit fraction small and raised ("44⁹⁵ ج.م", html_* below). Where
the text is plain (an answer's words, a page description, an alert, a share text) it is written in words instead:
"44 جنيه و95 قرش". A whole price stays as it was ("1,299 ج.م"), and a price is never rounded any more: the card says
what the store's page says (a page asked 44.95 and the card said 45)."""
import re

# the pounds and piasters of each market's currency, in words (Egypt: جنيه / قرش)
_UNITS = {"EG": ("جنيه", "قرش"), "SA": ("ريال", "هللة"), "AE": ("درهم", "فلس")}
_CODES = {"EG": "EGP", "SA": "SAR", "AE": "AED"}
_SIGNS = {"EG": "ج.م", "SA": "ر.س", "AE": "د.إ"}


def parts(n: float) -> tuple[int, int]:
    """44.95 -> (44, 95); 1299 -> (1299, 0); 89.7 -> (89, 70). (Negative amounts: by their size.)"""
    cents = round(abs(float(n)) * 100)
    return cents // 100, cents % 100


def _mk(mk: str | None) -> str:
    if mk:
        return mk
    try:
        from . import market
        return market.current().code
    except Exception:  # noqa: BLE001  (no market set up: Egypt)
        return "EG"


def text_ar(n: float, sign: str | None = "ج.م", mk: str | None = None) -> str:
    """Plain text: "1,299 ج.م" for a whole price, "44 جنيه و95 قرش" with piasters (no sign: "1,299")."""
    whole, frac = parts(n)
    if not frac:
        return f"{whole:,} {sign}" if sign else f"{whole:,}"
    pound, piaster = _UNITS.get(_mk(mk), _UNITS["EG"])
    return f"{whole:,} {pound} و{frac} {piaster}"


def text_en(n: float, mk: str | None = None) -> str:
    """Plain English: "EGP 1,299", "EGP 44.95" (the point is the English way: never read as thousands)."""
    whole, frac = parts(n)
    code = _CODES.get(_mk(mk), "EGP")
    return f"{code} {whole:,}" + (f".{frac:02d}" if frac else "")


def _raised(whole: int, frac: int) -> str:
    # the hidden point keeps a copied price "44.95" (Amazon does the same); the fraction is drawn small and raised
    return f'{whole:,}' + (f'<span class="dp">.</span><sup class="fr">{frac:02d}</sup>' if frac else "")


def html_ar(n: float, sign: str | None = "ج.م") -> str:
    """For a page: '44<span class="dp">.</span><sup class="fr">95</sup> ج.م' (the CSS is in FRACTION_CSS)."""
    return _raised(*parts(n)) + (f" {sign}" if sign else "")


def html_en(n: float, mk: str | None = None) -> str:
    return f'{_CODES.get(_mk(mk), "EGP")} ' + _raised(*parts(n))


# every page that shows html_* prices carries this (the dot stays in the text for copying, not on screen)
FRACTION_CSS = (".dp{font-size:0;line-height:0}"
                ".fr{font-size:.6em;vertical-align:.55em;line-height:0;margin-inline-start:1px;font-weight:inherit}")

# a number written with a decimal comma or point (Western or Arabic digits): "44,95", "44.95", "٤٤٫٩٥", "89,7"
_DECIMAL = re.compile(r"(?<![\d٠-٩.,٫٬])([\d٠-٩]{1,3}(?:[٬,][\d٠-٩]{3})*|[\d٠-٩]+)[.,٫]([\d٠-٩]{1,2})(?![\d٠-٩])"
                      r"(\s*(?:ج\.?\s?م|جنيه|جنية|EGP|LE|ريال|ر\.س|SAR|درهم|د\.إ|AED)\b)?")
_TO_WESTERN = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def clear_decimals(text: str, prices=()) -> str:
    """An answer's words name a price with its fraction the shopper may misread ("89,7" as 897): written in words
    ("89 جنيه و70 قرش"). Only a number that is one of the prices on the cards, or that has a currency after it, is
    rewritten (a screen of "6.7 بوصة" or "2.4 GHz" is left alone). English words keep the English point ("EGP 44.95")."""
    if not text:
        return text
    known = {round(float(p), 2) for p in prices if isinstance(p, (int, float))}
    english = not re.search(r"[\u0600-\u06FF]", text)  # an English answer: "44.95", the point the English way

    def fix(m: re.Match) -> str:
        whole = m.group(1).translate(_TO_WESTERN).replace(",", "").replace("٬", "")
        frac = m.group(2).translate(_TO_WESTERN)
        value = round(float(f"{whole}.{frac}"), 2)
        if not m.group(3) and value not in known:
            return m.group(0)
        if english:
            whole, frac = parts(value)
            return f"{whole:,}" + (f".{frac:02d}" if frac else "") + (m.group(3) or "")
        return text_ar(value, sign="ج.م" if m.group(3) else None)

    return _DECIMAL.sub(fix, text)
