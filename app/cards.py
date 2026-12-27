"""Product cards of a store's listing page (search results, a category), read with no LLM call.

Most store pages carry their products as data (app/extract.py). Many others only show them as HTML: a card per
product, with the product's own link, its name and its price. Every store theme lays its cards out differently,
but they all share the same shape, and that shape is what is read here (no store-specific selectors):

- a card is the biggest element around a product link that holds no link to another product;
- its price is the one current price the card shows: a number written with the currency, or a price element
  (class "price", itemprop="price", data-price-amount), with crossed-out old prices removed. A card with two
  different current prices (installments, "from ... to ...") is not clear and is left out;
- its name is the link's text, or the card's heading, or the picture's alt text.

A page counts as a listing only when MIN_CARDS cards or more read this way: one priced link on a page is more
likely a banner than a product list. Whatever is read here is a candidate, like the LLM's reading: its price is
checked on the product's own page before a shopper sees it.
"""
import functools
import re
from html import unescape
from urllib.parse import unquote, urlparse

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from .extract import CONDITION_WORDS, OOS_WORDS
from .models import Product
from .utils import join_url

MIN_CARDS = 3          # priced cards that make a page a product list
MAX_CARD_DEPTH = 25    # levels above a product link searched for its card
MIN_PRICE = 5
_ARABIC_NUMS = str.maketrans("٠١٢٣٤٥٦٧٨٩٬٫", "0123456789,.")
_HAS_ARABIC_NUM = re.compile("[٠-٩٬٫]")


def latin_digits(text: str) -> str:
    """Arabic digits written as 0-9. str.translate goes through every character in Python's slow per-character
    path: on a whole store page (1-2 MB) and on thousands of small texts it was a big part of a page's CPU on the free
    server; most texts have no Arabic digit at all, and a regex finds that out at C speed."""
    return text.translate(_ARABIC_NUMS) if _HAS_ARABIC_NUM.search(text) else text
_CURRENCY = r"(?:EGP|E\.?G\.?P|L\.?E\.?|ج\.?\s?م\.?|جنيه(?:\s?مصري)?|جم)"
_PRICE_TEXT = re.compile(r"(?:" + _CURRENCY + r"\s*(\d[\d,]*(?:\.\d{1,2})?)|(\d[\d,]*(?:\.\d{1,2})?)\s*" + _CURRENCY
                         + r")(?![\w؀-ۿ])", re.I)
_NUMBER = r"\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"  # 1,299 / 1.299,00 / 1299.5
_CURRENCY_FIRST = re.compile(r"(?<![A-Za-z\u0600-\u06ff])" + _CURRENCY + r"\s*(" + _NUMBER + r")(?![\d.,]*\d)", re.I)
_CURRENCY_AFTER = re.compile(r"(?<![\d.,])(" + _NUMBER + r")\s*" + _CURRENCY + r"(?![\w\u0600-\u06ff])", re.I)
_OLD_WORD = re.compile(r"old|was|before|regular|strike|crossed|compare|original|list|line-?through|del", re.I)


@functools.lru_cache(maxsize=8192)  # (the same few class names, asked for every text of a page)
def _is_old_class(classes: str) -> bool:
    """A class naming a crossed-out price: "old-price", "price--compare", "regular-price", "strike"... A word like
    "washing" in a category class ("product_cat-washing-machines") is not one."""
    for c in classes.lower().split():
        if ":" in c or "[" in c:
            continue  # a utility class styling its children ("[&_.old-price]:hidden"), not this element
        if c in ("strike", "crossed", "was", "old") or c.endswith(("line-through", "strikethrough")):
            return True
        if ("price" in c or "amount" in c) and _OLD_WORD.search(c.replace("price", " ")):
            return True
    return False


_CROSSED_STYLE = re.compile(r"text-decoration[^;]*line-through", re.I)


def _crossed(node) -> bool:
    """This element's own markup crosses its text out: its tag, its class or its style."""
    if node.tag in ("del", "s", "strike"):
        return True
    has = node.attributes
    return _is_old_class(has.get("class") or "") or bool(_CROSSED_STYLE.search(has.get("style") or ""))


_PRICE_CLASS = re.compile(r"(?:^|[\s_-])(?:price|amount|money|final-price|special-price|sale-price)(?:$|[\s_-])", re.I)
_NOT_PRODUCT = re.compile(r"/(?:cart|checkout|account|login|register|wishlist|compare|search|tag|tags|blog|"
                          r"page|pages|policy|policies|privacy|terms|returns?|refund|shipping|delivery|contact|about|faq|brands?|customer|"
                          r"my-account)(?:/|$)|سياس[ةه]|الاسترجاع|الشحن|اتصل", re.I)
_OOS_CLASSES = {"outofstock", "out-of-stock", "out_of_stock", "sold-out", "soldout", "is-sold-out", "unavailable"}
_JUNK_NAME = re.compile(r"^(?:add to (?:cart|bag|basket)|buy now|shop now|quick ?view|view (?:full )?details|view product|"
                        r"more details|learn more|read more|select options|choose options|compare|"
                        r"[اأ]ضف (?:الى|إلى|لل)\s?السل[ةه]|اشتري? الآن|شراء|عرض سريع|معاينة سريعة|التفاصيل|"
                        r"عرض التفاصيل|اقرأ المزيد|قراءة المزيد)$", re.I)


_BADGES = re.compile(r"^\s*\d+\s*/\s*\d+\b|(?:خصم|off|sale|save|وفر)?\s*-?\d+(?:\.\d+)?\s*%\s*(?:off|خصم)?|"
                     r"لفترة محدودة|نفذ(?:ت)? الكمية|out of stock|sold out|new arrival|\bnew\b|\bsale\b|جديد", re.I)


def _num(text: str) -> float | None:
    text = latin_digits(text).strip()
    # the last mark before 1-2 digits is the decimal point ("1.299,00", "800,00", "1,299.50"); every other mark
    # groups thousands
    if m := re.fullmatch(r"([\d.,]*?)[.,](\d{1,2})", text):
        text = re.sub(r"[.,]", "", m.group(1)) + "." + m.group(2)
    else:
        text = re.sub(r"[.,]", "", text)
    try:
        v = float(text)
    except ValueError:
        return None
    return v if v >= MIN_PRICE else None


def _key(url: str) -> str:
    p = urlparse(url)
    return (p.netloc.lower().removeprefix("www.") + p.path.rstrip("/").lower()) if p.path else ""


def _product_link(href: str, base: str, site: str) -> str | None:
    """A link that can be a product page of this store: same site, a path long enough to name a product."""
    href = (href or "").strip()
    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
        return None
    url = join_url(base, href)
    if not url:
        return None
    p = urlparse(url)
    if p.scheme not in ("http", "https") or p.netloc.lower().removeprefix("www.") != site:
        return None
    path = p.path.rstrip("/")
    if len(path) < 9 or _NOT_PRODUCT.search(unquote(path)) or re.search(r"\.(?:jpe?g|png|webp|gif|svg|pdf|css|js)$", path, re.I):
        return None
    return url.split("#")[0]


# not what the shopper pays now: a monthly installment ("Takseety 1338 EGP/ 36 mo", "1,200 ج.م / شهر") and the
# money saved written as a minus amount ("- 4,975 EGP" beside the price, live Raya Shop 2026-12-23: its new cards
# showed price, saving and installment, so no card had one price and the whole store read 0 products)
_INSTALLMENT = re.compile(r"(?<![\d.,])(" + _NUMBER + r")\s*(?:" + _CURRENCY + r")?\s*(?:/|per|a|في|كل|x|×)\s*"
                          r"(?:\d+\s*)?(?:mo\b|mos\b|months?\b|monthly\b|شهر|شهور|اشهر|أشهر|month)", re.I)
_MINUS_AMOUNT = re.compile(r"(?:^|\s)[-−–]\s*(?:" + _CURRENCY + r")?\s*(" + _NUMBER + r")(?!\s*%)", re.I)


def _not_paid(text: str) -> set[float]:
    """The installment and saved amounts a card's text writes (never its price)."""
    text = latin_digits(text)
    return {n for rx in (_INSTALLMENT, _MINUS_AMOUNT) for m in rx.finditer(text) if (n := _num(m.group(1)))}


def _prices(card) -> set[float]:
    """The current prices one card shows (old crossed-out prices, installments and saved amounts removed)."""
    found = _prices_shown(card)
    if len(found) > 1 and (extra := _not_paid(_shown_text(card))) and (left := found - extra):
        return left
    return found


def _prices_shown(card) -> set[float]:
    found: set[float] = set()
    for node in card.css("[itemprop=price], [data-price-amount]"):
        v = node.attributes.get("content") or node.attributes.get("data-price-amount")
        if v and (n := _num(v)):
            if not _old(node, card):
                found.add(n)
    if found:
        return found
    def number(node) -> float | None:
        text = latin_digits(" ".join(node.text(deep=True, separator=" ").split()))
        if (got := _text_prices(text)) and len(got) == 1:  # the number written with the currency
            return got.pop()
        nums = [n for x in re.findall(_NUMBER, text) if (n := _num(x))]
        return nums[0] if len(nums) == 1 else None
    priced = [n for n in card.css("*") if _PRICE_CLASS.search(n.attributes.get("class") or "")]
    for node in priced:
        if _old(node, card):
            continue
        # the innermost price elements that show a number (a price box holds the old and new prices as children)
        inner = [c for c in node.css("*") if c.mem_id != node.mem_id and _PRICE_CLASS.search(c.attributes.get("class") or "")
                 and not _old(c, card) and number(c)]
        if not inner and (n := number(node)):
            found.add(n)
    if found:
        return found
    return _text_prices(_shown_text(card))


def _text_prices(text: str) -> set[float]:
    """Prices written with the currency. A card writes them one way ("EGP 2,792" or "2,792 ج.م"): read either
    way, "5 من 5 EGP 2,792" (a rating before the price) would also give 5, so the way that reads the most
    numbers next to a currency, each only once, wins; a tie reads both."""
    text = latin_digits(text)
    first = {n for m in _CURRENCY_FIRST.finditer(text) if (n := _num(m.group(1)))}
    after = {n for m in _CURRENCY_AFTER.finditer(text) if (n := _num(m.group(1)))}
    if first and after and first != after:
        # the same price read both ways is a price, and so is any other number near its size: "50,399 EGP 60,000 EGP"
        # reads 60,000 both ways, but the shopper pays 50,399. Otherwise the bigger numbers are the prices (a rating
        # or a count beside the currency is small)
        both = first & after
        if both:
            return both | {n for n in first | after if n * 10 >= min(both)}
        return first if min(first) >= min(after) else after
    return first or after


_SAVED = re.compile(r"(?:\bsav(?:e|ed|ing|ings)\b|\bdiscount\b|وفر|خصم)[\s:]*(?:" + _CURRENCY + r")?\s*(" + _NUMBER + r")(?!\s*%)|"
                    r"(?<![\d.,])(" + _NUMBER + r")\s*(?:" + _CURRENCY + r")?\s*(?:\boff\b|خصم)", re.I)
_SAVED_PERCENT = re.compile(r"(?<![\d.,])(\d{1,2}(?:\.\d+)?)\s*[%٪]|[%٪]\s*(\d{1,2}(?:\.\d+)?)(?![\d.,])")


def _sale(text: str, prices: set[float]) -> tuple[float, float] | None:
    """(price now, price before) of a card that shows both with nothing in its markup saying which is crossed out
    (the store does it in its stylesheet): the card's own "4,826 EGP Off" or "-18%" must be exactly what lies between
    the two. None when it isn't: the card's price stays unknown."""
    text = latin_digits(text)
    saved = {n for m in _SAVED.finditer(text) if (n := _num(m.group(1) or m.group(2)))}
    amounts = sorted(prices - saved)
    if len(amounts) != 2:
        return None
    now, before = amounts
    if any(abs(before - now - n) < 1 for n in saved):
        return now, before
    percents = {float(m.group(1) or m.group(2)) for m in _SAVED_PERCENT.finditer(text)}
    if any(p and abs((1 - now / before) * 100 - p) < 1 for p in percents):
        return now, before
    return None


def _old(node, card) -> bool:
    """A crossed-out / "was" price: the element or a parent inside the card says so."""
    n = node
    while n is not None:
        if n.mem_id == card.mem_id:
            return False
        if _crossed(n):
            return True
        n = n.parent
    return False


def _shown_text(card) -> str:
    parts = []
    stop = card.mem_id
    old_at: dict[int, bool] = {}  # each element's answer, once: its texts share it (and so do its children's)

    def is_old(n) -> bool:
        path = []
        while n is not None and n.mem_id != stop:
            if (known := old_at.get(n.mem_id)) is not None:
                old = known
                break
            path.append(n)
            if _crossed(n):
                old = True
                break
            n = n.parent
        else:
            old = False
        for m in path:  # (the elements below the one that decided share its answer)
            old_at[m.mem_id] = old
        return old
    for node in card.traverse(include_text=True):
        if node.tag == "-text" and not is_old(node.parent):
            parts.append(node.text_content or "")
    return " ".join(" ".join(parts).split())


def _name(card, anchors, short: bool = False) -> str:
    """The product's name: the text (or title) of its own link, else the card's heading, else its picture's alt
    text. Buttons ("View Full Details"), prices and slide counters ("1 / 6") aren't names. `short`: a word and a number
    is enough ("iPhone 13")."""
    def fine(n: str) -> str:
        n = _BADGES.sub(" ", " ".join(unescape(n or "").split()))
        n = " ".join(n.strip(" ·|-–—").split())
        words = [w for w in n.split() if re.search(r"[^\W\d_]{2,}", w)]
        return n if ((len(words) >= 2 or short and words and re.search(r"\d", n)) and 8 <= len(n) <= 220 and not _JUNK_NAME.match(n)
                     and not _text_prices(n)) else ""
    groups = [[t for a in anchors for t in (" ".join(a.text(deep=True, separator=" ").split()), a.attributes.get("title"))],
              # (a link that is the whole card has its price in its text: the element its class calls the name)
              [" ".join(n.text(deep=True, separator=" ").split()) for n in card.css("[class]")
               if re.search(r"(?:^|[\s_-])(?:title|name)(?:$|[\s_-])", n.attributes.get("class") or "", re.I)],
              [" ".join(h.text(deep=True, separator=" ").split()) for h in card.css("h1, h2, h3, h4, h5, h6")],
              [img.attributes.get("alt") for img in card.css("img[alt]")]]
    for group in groups:
        if ok := [n for x in group if (n := fine(x))]:
            return max(ok, key=len)  # (the title link's text is longer than the picture link's alt or a badge)
    return ""


def _image(card, base: str) -> str | None:
    for img in card.css("img"):
        for k in ("data-src", "data-lazy-src", "data-original", "src"):
            v = (img.attributes.get(k) or "").strip()
            if v and not v.startswith("data:"):
                return join_url(base, v)
    return None


def listing_cards(html: str, store: str, base_url: str, few: bool = False) -> list[Product]:
    """The products of a listing page's cards, [] when the page isn't clearly a list of priced products. `few`: a page
    we know is a site's own search results, where one or two cards are a whole answer ("iPhone 13" a whole name)."""
    least = 1 if few else MIN_CARDS
    site = urlparse(base_url).netloc.lower().removeprefix("www.")
    if not site:
        return []
    tree = HTMLParser(html)
    tree.strip_tags(["script", "style", "noscript", "svg", "template"])
    if tree.body is None:
        return []
    page = _key(base_url)
    by_key: dict[str, list] = {}
    under: dict[int, set[str]] = {}  # element -> the product links inside it (filled once, walking up from each link)
    for a in tree.body.css("a[href]"):
        url = _product_link(a.attributes.get("href"), base_url, site)
        if not url or (k := _key(url)) == page:
            continue
        by_key.setdefault(k, []).append((url, a))
        n = a.parent
        while n is not None:
            got = under.setdefault(n.mem_id, set())
            if k in got and len(got) > 1:
                break  # (everything above already has it, and another link too)
            got.add(k)
            n = n.parent
    if len(by_key) < least:
        return []
    out, seen = [], set()
    for k, links in by_key.items():
        url, a = links[0]
        card, node = None, a
        # a link that is the whole card (name, picture and price inside it) is the card: walking up from a slider's
        # only card reached the slider's heading ("Top Picks For You" named a Galaxy A18, Raya Shop 2026-12-24)
        own = _prices(a)
        for _ in range(0 if len(own) == 1 and _name(a, [a], few) else MAX_CARD_DEPTH):
            up = node.parent
            if up is None or up.tag in ("body", "html") or under.get(up.mem_id, set()) - {k}:
                break
            node = up
            card = up
        if card is None and len(own) == 1:
            card = a
        if card is None or k in seen:
            continue
        prices = _prices(card)
        sale = _sale(_shown_text(card), prices) if len(prices) > 1 else None
        if len(prices) != 1 and not sale:
            continue
        name = _name(card, [x for _, x in links], few)
        if not name:
            continue
        seen.add(k)
        raw = (card.html or "").lower()
        classes = {c for attr in re.findall(r'class="([^"]*)"', raw) for c in attr.split()}
        text = _shown_text(card).lower()
        condition = next((label for label, words in CONDITION_WORDS.items()
                          if any(re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", text) for w in words)), None)
        old = [v for node in card.css("*") if _crossed(node)
               and (m := re.search(_NUMBER, latin_digits(node.text(deep=True))))
               and (v := _num(m.group(0)))]
        price = sale[0] if sale else prices.pop()
        if sale:
            old.append(sale[1])
        out.append(Product(store=store, title=name[:200], price=price, url=url, image=_image(card, base_url),
                           old_price=max(old) if old and price < max(old) <= price * 10 else None,
                           condition=condition,
                           in_stock=False if (classes & _OOS_CLASSES or any(w in text for w in OOS_WORDS)) else None))
    return out if len(out) >= least else []
