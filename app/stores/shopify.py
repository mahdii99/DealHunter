"""Shops built on Shopify (many Egyptian beauty shops: Source Beauty, Bloom Pharmacy...) all answer the same public
search address, /search/suggest.json?q=..., with their products as data: name, brand, price, picture and whether
it's for sale. Read with no LLM call. The price is still checked on the product's own page before it's shown."""
import json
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


def parse_collection(text: str, url: str, store: str) -> list[Product]:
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
        if option and option.lower() != "default title" and option.lower() not in title.lower():
            title = f"{title} - {option}"
        old = parse_price(str(sale.get("compare_at_price") or ""))
        link = urljoin(base, f"/products/{it['handle']}")
        imgs = [i for i in it.get("images") or [] if isinstance(i, dict) and i.get("src")]
        image = next((i["src"] for i in imgs if sale.get("id") in (i.get("variant_ids") or [])), None)
        image = image or (imgs[0]["src"] if imgs else None)
        out.append(Product(store=store, title=title[:200], price=price, url=link, image=image,
                           old_price=old if old and old > price else None, in_stock=True))
    return out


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
        out.append(Product(store=store, title=title[:200], price=price, url=url.split("?")[0],
                           old_price=old if old and old > price else None, in_stock=v["available"]))
    sale = [p for p in out if p.in_stock]
    return sale or out[:1]
