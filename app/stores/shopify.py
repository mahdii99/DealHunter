"""Shops built on Shopify (many Egyptian beauty shops: Source Beauty, Bloom Pharmacy...) all answer the same public
search address, /search/suggest.json?q=..., with their products as data: name, brand, price, picture and whether
it's for sale. Read with no LLM call. The price is still checked on the product's own page before it's shown."""
import json
import re
from urllib.parse import urljoin, urlparse

from ..models import Product
from ..utils import parse_price

SUGGEST = "/search/suggest.json?q={q}&resources[type]=product&resources[limit]=10"


def parse_suggest(text: str, url: str, store: str) -> list[Product]:
    """The products of a Shopify search answer; [] when the text isn't one."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return []
    items = (((data or {}).get("resources") or {}).get("results") or {}).get("products") if isinstance(data, dict) else None
    base = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    out = []
    for it in items or []:
        if not isinstance(it, dict) or not it.get("title") or not it.get("url"):
            continue
        price = parse_price(str(it.get("price") or ""))
        if not price or price < 5:
            continue
        title = " ".join(str(it["title"]).split())
        brand = " ".join(str(it.get("vendor") or "").split())
        if brand and brand.lower() not in title.lower():
            title = f"{brand} {title}"  # "Glow Deep Serum" by "Beauty of Joseon": shoppers search the brand too
        old = parse_price(str(it.get("compare_at_price_max") or ""))
        link = urljoin(base, str(it["url"]).split("?")[0])
        image = it.get("image") if isinstance(it.get("image"), str) else None
        if not image and isinstance(it.get("featured_image"), dict):
            image = it["featured_image"].get("url")
        out.append(Product(store=store, title=title[:200], price=price, url=link, image=image or None,
                           old_price=old if old and old > price else None,
                           in_stock=it.get("available") if isinstance(it.get("available"), bool) else None))
    return out


_COLLECTION = re.compile(r"^(/(?:[a-z]{2}(?:-[a-z]{2})?/)?collections/[^/?#]+)/?$", re.I)


def collection_data_url(url: str) -> str | None:
    """A Shopify collection page (/collections/<name>) -> its public product list as data (products.json): each
    product with its options and their stock, a few KB instead of a ~400 KB page. None for any other address."""
    parts = urlparse(url)
    m = _COLLECTION.match(parts.path or "")
    return f"{parts.scheme}://{parts.netloc}{m.group(1)}/products.json?limit=50" if m else None


def parse_collection(text: str, url: str, store: str, name_option: bool = True) -> list[Product]:
    """A Shopify collection's public product list, /collections/<name>/products.json: each product with its options
    (variants), their prices and the store's own "before" price (compare_at_price). The option the product page
    opens on is the first one for sale, so that's the one listed (its price is the one the page shows first, and the
    one checked later on the page). [] when the text isn't one."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return []
    items = data.get("products") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    base = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    out = []
    for it in items:
        if not isinstance(it, dict) or not it.get("title") or not it.get("handle"):
            continue
        variants = [v for v in it.get("variants") or [] if isinstance(v, dict)]
        sale = next((v for v in variants if v.get("available") is True), None)
        if sale is None:  # nothing for sale (or the store hides stock): not a deal we can stand behind
            continue
        price = parse_price(str(sale.get("price") or ""))
        if not price or price < 5:
            continue
        title = " ".join(str(it["title"]).split())
        brand = " ".join(str(it.get("vendor") or "").split())
        if brand and brand.lower() not in title.lower() and brand.lower() not in base.lower():
            title = f"{brand} {title}"
        option = " ".join(str(sale.get("title") or "").split())
        # (a search for one size: the first size for sale isn't the one asked for, so the title doesn't name it; the
        # shopper's size is checked on the product's own data before it's shown)
        if name_option and option and option.lower() != "default title" and option.lower() not in title.lower():
            title = f"{title} - {option}"
        old = parse_price(str(sale.get("compare_at_price") or ""))
        link = urljoin(base, f"/products/{it['handle']}")
        imgs = [i for i in it.get("images") or [] if isinstance(i, dict) and i.get("src")]
        image = next((i["src"] for i in imgs if sale.get("id") in (i.get("variant_ids") or [])), None)
        image = image or (imgs[0]["src"] if imgs else None)
        out.append(Product(store=store, title=title[:200], price=price, url=link, image=image,
                           old_price=old if old and old > price else None, in_stock=True))
    return out


# What a product page fetched as Shopify's own data stands in for its HTML with (agent._verify_stock): no words to
# read, the data itself is the shop's live price and stock.
LIVE_MARK = "<!-- shopify product data -->"



def live_html(text: str) -> str:
    """What stands in for a product page fetched as its Shopify data: LIVE_MARK, then each option's name, stock and
    price as page data that extract.variant_stock reads, so a size or color the shopper asked for is checked on the
    shop's own live data with no LLM call (live 2026-12-09: with only the mark, every Shopify offer for a jacket in
    XL went to an LLM that had nothing to read, and was dropped). Just LIVE_MARK when the text has no options."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return LIVE_MARK
    rows = []
    for v in (data.get("variants") if isinstance(data, dict) else None) or []:
        if not isinstance(v, dict) or not isinstance(v.get("available"), bool):
            continue
        names = v.get("options") if isinstance(v.get("options"), list) else [v.get(k) for k in ("option1", "option2", "option3")]
        names = [" ".join(str(x).split()) for x in names if isinstance(x, (str, int, float)) and str(x).strip()]
        names = [x for x in names if x.lower() != "default title"]
        cents = v.get("price")
        price = cents / 100 if isinstance(cents, (int, float)) else parse_price(str(cents or ""))
        if names and price and price >= 5:
            rows.append({"options": names, "available": v["available"], "display_price": round(price, 2)})
    if not rows:
        return LIVE_MARK
    return LIVE_MARK + '<script type="application/json">' + json.dumps({"variants": rows}, ensure_ascii=False) + "</script>"


# Shops known to run on Shopify: their product pages are checked through the small ".js" data first. Their HTML is
# huge (Source Beauty's product page ~970 KB, live 2026-12-08) and on the free server it often didn't arrive or parse
# in time: 98 of 106 Source Beauty deals and all 72 Kimo Store deals of a run went unchecked, so those stores were
# on /deals one day and gone the next. Seeded with the shops our price list reads as Shopify; any other shop joins
# the first time one of its pages shows it's Shopify (remember).
_HOSTS: set[str] = {"sourcebeauty.com", "www.bloompharmacy.com", "bloompharmacy.com", "kimostore.net",
                    "www.compumarts.com", "compumarts.com", "dreamstores-eg.com", "drdawoodstore.com", "eg.feel22.com",
                    "dream2000.com", "www.pinkngreens.com", "pinkngreens.com", "myxprs.com", "ennap.com",
                    "alfouadpharmacies.com"}


def remember(url: str) -> None:
    _HOSTS.add((urlparse(url).hostname or "").lower())


_NOT_HOSTS: set[str] = set()  # shops whose "/products/<handle>.js" wasn't Shopify's data: their pages are opened


def forget(url: str) -> None:
    _NOT_HOSTS.add((urlparse(url).hostname or "").lower())


def maybe(url: str) -> bool:
    """A "/products/<handle>" page of a shop not yet known either way: most small Egyptian clothes and beauty shops
    run on Shopify, and their small ".js" data arrives where their big page times out on the free server (live
    2026-12-09/14: 13 of 16 result pages of small clothes shops didn't open in time)."""
    parts = urlparse(url)
    host = (parts.hostname or "").lower()
    return "/products/" in parts.path and host not in _HOSTS and host not in _NOT_HOSTS


def known(url: str) -> bool:
    """A product page (/products/<handle>) of a shop we know runs on Shopify."""
    parts = urlparse(url)
    return "/products/" in parts.path and (parts.hostname or "").lower() in _HOSTS


def is_product_page(url: str, html: str) -> bool:
    """A Shopify shop's product page (/products/<handle>): its live product data is at the same address + ".js"."""
    return "/products/" in urlparse(url).path and ("cdn.shopify.com" in html or "Shopify.shop" in html
                                                    or "/cdn/shop/" in html)


def product_data_url(url: str) -> str:
    parts = urlparse(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}.js"


def parse_product_js(text: str, url: str, store: str) -> list[Product]:
    """Shopify's own live data for one product page (/products/<handle>.js): each option with its price and whether
    it's for sale right now (the shop's stock count, not a word somewhere on the page: themes keep a hidden "Sold out"
    badge in every page). Every option for sale, or one sold-out entry when none is. [] when the text isn't one."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, dict) or not isinstance(data.get("variants"), list) or not data.get("title"):
        return []
    title = " ".join(str(data["title"]).split())
    image = data.get("featured_image") if isinstance(data.get("featured_image"), str) else None
    if image and image.startswith("//"):
        image = "https:" + image
    out = []
    for v in data["variants"]:
        if not isinstance(v, dict) or not isinstance(v.get("available"), bool):
            continue
        cents = v.get("price")
        price = cents / 100 if isinstance(cents, (int, float)) else parse_price(str(cents or ""))
        if not price or price < 5:
            continue
        old_cents = v.get("compare_at_price")
        old = old_cents / 100 if isinstance(old_cents, (int, float)) else None
        out.append(Product(store=store, title=title[:200], price=price, url=url.split("?")[0], image=image,
                           old_price=old if old and old > price else None, in_stock=v["available"]))
    sale = [p for p in out if p.in_stock]
    return sale or out[:1]
