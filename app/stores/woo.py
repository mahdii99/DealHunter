"""WooCommerce shops (WordPress): many small Egyptian furniture, home and appliance shops. Their public Store API
(/wp-json/wc/store/v1/products) gives each product's name, price, old price, stock and link as data: a few KB instead
of a 250-500 KB page whose price our readers often can't tell from the related products' prices around it (live
2026-12-14: living-room and bedroom searches found ~20 furniture shops and read almost none without the LLM, which was
busy). Read the same way for every shop on WooCommerce; nothing per store.

  - a category page /product-category/.../<slug>/  -> products?category=<slug>
  - a product page   /product/<slug>/              -> wp/v2/product?slug=<slug> (its id) -> products/<id>

The price is still checked on the product's own data before it's shown (agent.checked_only), and a product with no
price (many furniture shops write "call us"), not for sale or sold out is left out."""
from __future__ import annotations

import html as htmllib
import json
import re
from urllib.parse import quote, unquote, urlparse

from ..models import Product

API = "/wp-json/wc/store/v1/products"
PER_PAGE = 30
LIVE_MARK = "<!-- woocommerce product data -->"  # what stands in for a product page read as its shop's data

_NOT_WOO: set[str] = set()  # shops whose Store API didn't answer this run: their pages are opened as pages
_WOO: set[str] = set()      # shops whose Store API answered


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _slug(url: str, part: str) -> str:
    segs = [s for s in urlparse(url).path.split("/") if s]
    if part not in segs or segs[-1] == part:
        return ""
    return segs[-1]


def kind(url: str) -> str:
    """'category' or 'product' for a page at WooCommerce's usual addresses, '' otherwise (or a shop known not to be)."""
    if _host(url) in _NOT_WOO:
        return ""
    path = urlparse(url).path
    if "/product-category/" in path and _slug(url, "product-category"):
        return "category"
    if "/product/" in path and _slug(url, "product"):
        return "product"
    return ""


def category_url(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}{API}?category={quote(unquote(_slug(url, 'product-category')), safe='')}&per_page={PER_PAGE}"


def id_url(url: str) -> str:
    """The WordPress address that gives a product page's id (the Store API doesn't look products up by slug)."""
    p = urlparse(url)
    # (slugs of Arabic names are kept percent-encoded by WordPress: sent as they are in the page address)
    return f"{p.scheme}://{p.netloc}/wp-json/wp/v2/product?slug={quote(_slug(url, 'product'), safe='%')}&_fields=id"


def product_url(url: str, pid: int) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}{API}/{pid}"


def product_id(text: str) -> int | None:
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if isinstance(data, list) and data and isinstance(data[0], dict) and isinstance(data[0].get("id"), int):
        return data[0]["id"]
    return None


def remember(url: str, ok: bool) -> None:
    (_WOO if ok else _NOT_WOO).add(_host(url))


def known(url: str) -> bool:
    return _host(url) in _WOO and kind(url) == "product"


def _price(prices: dict, key: str) -> float | None:
    raw = prices.get(key)
    try:
        value = int(str(raw))
    except (TypeError, ValueError):
        return None
    minor = prices.get("currency_minor_unit")
    minor = minor if isinstance(minor, int) and 0 <= minor <= 4 else 2
    return value / 10 ** minor


def parse(text: str, store: str, one: bool = False) -> list[Product] | None:
    """The Store API's answer (a list, or one product) as offers; None when the text isn't one (not a WooCommerce
    shop, or its API is off). A list keeps what's for sale; one product (one=True) stays when sold out, as sold out."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    items = [data] if isinstance(data, dict) and "prices" in data else data
    if not isinstance(items, list) or any(not isinstance(x, dict) or "prices" not in x for x in items):
        return None
    out = []
    for x in items:
        prices = x.get("prices") if isinstance(x.get("prices"), dict) else {}
        if str(prices.get("currency_code") or "").upper() != "EGP":
            continue  # another country's shop, or one whose data doesn't say its money: never taken as pounds
        price = _price(prices, "price")
        name = " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", str(x.get("name") or ""))).split())
        link = str(x.get("permalink") or "")
        if not (price and price >= 5 and name and link.startswith("http")) or x.get("is_purchasable") is False:
            continue  # no price shown ("call us"): never a price we'd guess
        old = _price(prices, "regular_price")
        images = x.get("images") if isinstance(x.get("images"), list) else []
        image = next((i.get("src") for i in images if isinstance(i, dict) and str(i.get("src", "")).startswith("http")), None)
        stock = x.get("is_in_stock")
        out.append(Product(store=store, title=name[:200], price=price, url=link, image=image,
                           old_price=old if old and old > price else None,
                           in_stock=stock if isinstance(stock, bool) else None))
    sale = [p for p in out if p.in_stock is not False]
    return (sale or out[:1]) if one else sale
