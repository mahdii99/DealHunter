import ctypes
import gc
import itertools
import re
import sys

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def parse_price(text: str | None) -> float | None:
    """'EGP 1,299.00' / '1,299 ج.م' -> 1299.0"""
    if not text:
        return None
    text = text.translate(_AR_DIGITS)
    m = re.search(r"\d[\d,]*(?:\.\d+)?", text)
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def normalize(text: str) -> str:
    text = text.translate(_AR_DIGITS).lower()
    # "10,000 mAh" / "10000 mah" / "10k mah" -> "10000mah"
    text = re.sub(r"(\d),(\d{3})", r"\1\2", text)
    text = re.sub(r"(\d+)\s*k\s*mah", lambda m: f"{int(m.group(1)) * 1000}mah", text)
    # storage typed the ways store titles misspell it: "256GGB", "128 G.B", "8G+256G" -> "256gb" (only the storage
    # sizes for a bare "G": "5G" is the network). Live 2026-12-06: an Amazon "Galaxy A15 ... 256GGB ROM" read as no
    # storage at all, so it passed for the 128GB asked for, as "the best deal".
    text = re.sub(r"(?<![\d.])(\d+)\s*g\.?\s*g?\.?\s*b\b", r"\1gb", text)
    if re.search(r"\d\s*gb\b|\b(?:ram|rom|storage|memory)\b", text):  # a device's name ("16 g" cream isn't)
        text = re.sub(r"(?<![\d.])(16|32|64|128|256|512)\s*g\b(?![\u0600-\u06ff])", r"\1gb", text)
    text = re.sub(r"(\d+)\s*(mah|w|gb|tb|mp|hz|inch)\b", r"\1\2", text)
    return text


# Page text helpers that stay linear on any page. Patterns like `<script.*?</script>` or `<[^<>]+>` scan to the end
# of the page for every opening that never closes (a cut page, a reader copy with stray "<" or "[" in it): on a big
# page that is minutes of CPU inside one regex call, which holds the interpreter lock, so the whole server (and
# Render's health check) waits. Live 2026-11-28.
_BLOCK_OPEN = {}
TAG = re.compile(r"<[^<>]+>")  # a tag: never crosses another "<"


def drop_blocks(html: str, tags: tuple[str, ...] = ("script", "style"), repl: str = " ") -> str:
    """The page without <tag ...>...</tag> blocks (case-insensitive); an unclosed one is dropped to the end."""
    key = tags
    if key not in _BLOCK_OPEN:
        _BLOCK_OPEN[key] = re.compile(r"<(" + "|".join(tags) + r")\b", re.I)
    opener = _BLOCK_OPEN[key]
    low = None
    out, pos = [], 0
    while (m := opener.search(html, pos)) is not None:
        if low is None:
            low = html.lower()
        out.append(html[pos:m.start()])
        out.append(repl)
        close = low.find("</" + m.group(1).lower(), m.end())
        if close < 0:
            return "".join(out)
        end = html.find(">", close)
        pos = len(html) if end < 0 else end + 1
    out.append(html[pos:])
    return "".join(out)


def strip_tags(html: str, repl: str = " ") -> str:
    return TAG.sub(repl, html)


def script_bodies(html: str):
    """The text inside each <script ...>...</script> (an unclosed one at the end of a cut page: to the end)."""
    low = html.lower()
    pos = 0
    while (start := low.find("<script", pos)) >= 0:
        open_end = html.find(">", start)
        if open_end < 0:
            return
        close = low.find("</script", open_end)
        yield html[open_end + 1:close if close >= 0 else len(html)]
        if close < 0:
            return
        pos = close + 8


class _Block:
    def __init__(self, inner: str):
        self._inner = inner

    def group(self, _n: int = 1) -> str:
        return self._inner


def first_block(html: str, tag: str, limit: int = 3000) -> "_Block | None":
    """The first <tag ...>...</tag> of the page whose inside is at most `limit` characters (like re.search's match:
    .group(1) is the inside), found without scanning the page once per opening."""
    low, opener = html.lower(), "<" + tag
    pos = 0
    while (start := low.find(opener, pos)) >= 0:
        nxt = low[start + len(opener):start + len(opener) + 1]
        if nxt and (nxt.isalnum() or nxt in "-_:"):  # <h10>, <h1x>: another tag
            pos = start + 1
            continue
        end = html.find(">", start)
        if end < 0:
            return None
        close = low.find("</" + tag, end, end + 1 + limit + len(tag) + 2)
        if close >= 0:
            return _Block(html[end + 1:close])
        pos = end + 1
    return None


def give_back_memory() -> None:
    """After a big background job (today's deals, the product pages): what Python freed goes back to the system.
    Without this the process keeps its biggest size for good, and the next job on the 512 MB free server starts from
    there (Render: "Ran out of memory" during the price checks, 2026-11-28..12-01)."""
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):  # not glibc (macOS, Windows): nothing to do
        pass


def trim_memory() -> None:
    """give_back_memory without the garbage collection, which stops every thread for a moment."""
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def _size(x, depth: int = 4, sample: int = 25) -> int:
    """About how many bytes a kept thing takes: a few of its entries measured, the rest taken to be like them."""
    n = sys.getsizeof(x, 64)
    if depth and isinstance(x, (dict, list, tuple, set, frozenset)) and x:
        some = list(itertools.islice(x.items() if isinstance(x, dict) else x, sample))
        n += sum(_size(v, depth - 1, 8) for v in some) * len(x) // len(some)
    return n


def biggest_kept(most: int = 6) -> dict[str, float]:
    """{"main._thumbs": MB}: the modules' own kept things (caches) that take the most memory."""
    got = {}
    for name, mod in list(sys.modules.items()):
        if not name.startswith("app.") or mod is None:
            continue
        for var, x in list(vars(mod).items()):
            if isinstance(x, (dict, list, set)) and not var.startswith("__") and x:
                try:
                    got[id(x)] = (_size(x) / 1e6, f"{name[4:]}.{var}")
                except RuntimeError:  # changed by another thread meanwhile
                    continue
    return {name: round(mb, 1) for mb, name in sorted(got.values(), reverse=True)[:most] if mb >= 1}


def join_url(base: str, href: str) -> str:
    """A link on a page made whole, or '' when it can't be one: a page's broken link ("http://[offer_link]", a
    template left unfilled) made urljoin raise, and one such link ended a whole search (live 2026-12-14)."""
    from urllib.parse import urljoin
    try:
        return urljoin(base, href)
    except ValueError:
        return ""



# Arabic counted nouns: 1 "عرض واحد", 2 "عرضين", 3-10 the plural ("3 عروض"), 11 and up the singular ("15 عرض").
# Written "3 عرض" / "5 مناسب" read wrong to shoppers (outside review 2026-12-15).
AR_COUNTED = {
    "عرض": ("عرض واحد", "عرضين", "عروض"),
    "منتج": ("منتج واحد", "منتجين", "منتجات"),
    "متجر": ("متجر واحد", "متجرين", "متاجر"),
    "صفحة": ("صفحة واحدة", "صفحتين", "صفحات"),
    "سعر": ("سعر واحد", "سعرين", "أسعار"),
    "مناسب": ("واحد مناسب", "اتنين مناسبين", "مناسبين"),
    "مطابق": ("واحد مطابق", "اتنين مطابقين", "مطابقين"),
    "بديل": ("بديل واحد", "بديلين", "بدائل"),
    "تخفيض": ("تخفيض واحد", "تخفيضين", "تخفيضات"),
    "خصم": ("خصم واحد", "خصمين", "خصومات"),
}


def count_ar(n: int, noun: str) -> str:
    """'3 عروض', 'عرضين', '15 عرض': a number with the Arabic noun it counts, in the form that number takes."""
    one, two, few = AR_COUNTED[noun]
    n = int(n)
    if n == 1:
        return one
    if n == 2:
        return two
    if n == 0 or 3 <= n <= 10:
        return f"{n} {few}"
    return f"{n} {noun}"


_PAGE = 4096


def rss_mb() -> float:
    """This process's memory in use now (MB), 0 where it can't be read (not Linux). Cheap: one small file read."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * _PAGE / 1048576
    except (OSError, ValueError, IndexError):
        return 0.0
