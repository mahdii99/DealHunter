"""WooCommerce shops (many small furniture / home shops) read as their own Store API data, no page and no LLM."""
import asyncio
import json

import httpx

from app import agent
from app.stores import woo

CAT = "https://shop-furn.com/product-category/%d8%a7%d9%86%d8%aa%d8%b1%d9%8a%d9%87%d8%a7%d8%aa/"
PROD = "https://shop-furn.com/product/%d8%a7%d9%86%d8%aa%d8%b1%d9%8a%d9%87-%d9%85%d8%a7%d8%b3%d8%a9/"


def item(pid, name, price, link, stock=True, purchasable=True, regular=None, minor=2, cur="EGP"):
    return {"id": pid, "name": name, "permalink": link, "is_in_stock": stock, "is_purchasable": purchasable,
            "images": [{"src": f"https://shop-furn.com/img/{pid}.jpg"}],
            "prices": {"price": str(price * 10 ** minor), "regular_price": str((regular or price) * 10 ** minor),
                       "currency_code": cur, "currency_minor_unit": minor}}


def test_store_api_data_as_offers():
    data = [item(1, "انتريه ماسة &#8211; مودرن", 65000, PROD, regular=70000),
            item(2, "انتريه رونق", 0, "https://shop-furn.com/product/b/", purchasable=False),  # "call us": no price
            item(3, "انتريه لازوردي", 70000, "https://shop-furn.com/product/c/", stock=False)]
    got = woo.parse(json.dumps(data), "Shop Furn")
    assert [(p.title, p.price, p.old_price) for p in got] == [("انتريه ماسة – مودرن", 65000, 70000)]
    assert woo.parse(json.dumps(item(3, "انتريه", 7000, PROD, stock=False)), "S", one=True)[0].in_stock is False
    assert woo.parse(json.dumps([item(4, "Sofa", 500, PROD, cur="SAR")]), "S") == []  # another country's shop
    assert woo.parse(json.dumps([item(5, "Sofa", 500, PROD, cur="")]), "S") == []  # its money not said: not pounds
    assert woo.parse("<html>not json</html>", "S") is None
    assert woo.kind(CAT) == "category" and woo.kind(PROD) == "product" and woo.kind("https://x.com/shop/") == ""


def test_a_woocommerce_page_is_read_from_the_shops_data(monkeypatch):
    calls = []

    def handler(request):
        u = str(request.url)
        calls.append(u)
        if "robots.txt" in u:
            return httpx.Response(404)
        if "/wp-json/wc/store/v1/products?category=" in u:
            return httpx.Response(200, json=[item(1, "انتريه ماسة", 65000, PROD)])
        if "/wp-json/wp/v2/product?slug=" in u:
            return httpx.Response(200, json=[{"id": 7}])
        if u.endswith("/wp-json/wc/store/v1/products/7"):
            return httpx.Response(200, json=item(7, "انتريه ماسة", 64000, PROD))
        return httpx.Response(404, text="")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return (await agent._woo_read(client, CAT, "category"), await agent._woo_read(client, PROD, "product"))
    listing, one = asyncio.run(go())
    assert [(p.title, p.price) for p in listing] == [("انتريه ماسة", 65000)]
    assert [(p.title, p.price, p.url) for p in one] == [("انتريه ماسة", 64000, PROD)]
    assert woo.known(PROD)  # its offers' prices are then checked on this data, not the page
    assert not any("/product-category/" in c and "wp-json" not in c for c in calls)  # the page itself never opened
