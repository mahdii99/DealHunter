"""Shopify product pages are checked with the shop's own live product data (/products/<handle>.js), not words on
the page: its themes keep a hidden "Sold out" badge in every page (live 2026-11-28: Kimo Store and Dream Stores
deals all came back "sold out")."""
import asyncio
import json

import httpx
import pytest

from app import agent, fetchers
from app.models import Product
from app.stores import shopify

URL = "https://dreamstores-eg.com/products/anker-soundcore-c30i"
PAGE = ('<html><head><link href="https://dreamstores-eg.com/cdn/shop/t/1/x.css">'
        '<script>Shopify.currency = {"active":"EGP","rate":"1.0"};</script></head><body><h1>Anker SoundCore C30I</h1>'
        '<span class="price">LE 2,580.00 EGP</span><span class="badge price__badge-sold-out">Sold out</span>'
        '<script type="application/ld+json">{"@type": "Product", "name": "Anker SoundCore C30I", "url": "' + URL + '",'
        '"offers": [{"@type": "Offer", "availability": "http://schema.org/InStock", "price": 2580.0}]}</script></body></html>')


def _data(*variants):
    return json.dumps({"title": "Anker SoundCore C30I", "variants": [
        {"title": t, "price": cents, "compare_at_price": None, "available": ok} for t, cents, ok in variants]})


@pytest.fixture(autouse=True)
def _allowed(monkeypatch):
    async def allowed(client, url):
        return True
    monkeypatch.setattr(agent.fetchers, "robots_allows", allowed)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    yield
    fetchers._ROBOTS.clear()


def _check(monkeypatch, data):
    def handler(request):
        if request.url.path.endswith(".js"):
            return httpx.Response(200, text=data)
        return httpx.Response(200, text=PAGE, headers={"content-type": "text/html"})
    real = httpx.AsyncClient
    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler)))
    agent.new_search()
    picks = [Product("Dream Stores", "Anker SoundCore C30I - White", 2580, URL)]
    return asyncio.run(agent.checked_only(picks, patient=True, use_llm=False))


def test_an_option_for_sale_is_confirmed_even_with_a_hidden_sold_out_badge(monkeypatch):
    shown, unchecked, gone = _check(monkeypatch, _data(("White", 258000, True), ("Black", 258000, False)))
    assert [(p.price, p.in_stock) for p in shown] == [(2580.0, True)] and not unchecked and gone == 0


def test_a_product_with_no_option_for_sale_is_sold_out(monkeypatch):
    shown, unchecked, gone = _check(monkeypatch, _data(("White", 258000, False), ("Black", 258000, False)))
    assert not shown and gone == 1


def test_the_option_at_our_price_is_the_one_checked():
    got = shopify.parse_product_js(_data(("64GB", 900000, True), ("128GB", 1090000, True), ("256GB", 1290000, False)),
                                   URL, "Kimo Store")
    assert [(p.price, p.in_stock) for p in got] == [(9000.0, True), (10900.0, True)]
    assert shopify.parse_product_js("<html>", URL, "x") == []
    assert shopify.product_data_url(URL + "/") == URL + ".js"


def _count(monkeypatch, data, url, page=PAGE):
    asked = []

    def handler(request):
        asked.append(request.url.path)
        if request.url.path.endswith(".js"):
            return httpx.Response(200, text=data)
        return httpx.Response(200, text=page, headers={"content-type": "text/html"})
    real = httpx.AsyncClient
    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler)))
    agent.new_search()
    got = asyncio.run(agent.checked_only([Product("Shop", "Anker SoundCore C30I", 2580, url)], patient=True,
                                         use_llm=False))
    return got, asked


def test_a_known_shopify_shop_is_checked_with_its_small_data_not_its_huge_page(monkeypatch):
    """Source Beauty's product page is ~970 KB: on the free server 98 of 106 of its deals went unchecked in a run
    (live 2026-12-08). A shop known to run on Shopify is checked with its ".js" data alone."""
    data = json.dumps({"title": "Anker SoundCore C30I", "featured_image": "//cdn.shopify.com/a.jpg", "variants": [
        {"title": "White", "price": 249900, "compare_at_price": 300000, "available": True}]})
    (shown, unchecked, gone), asked = _count(monkeypatch, data, URL)
    assert asked == ["/", "/products/anker-soundcore-c30i.js"]  # (its money once a day) the page itself never opened
    assert [(p.price, p.old_price) for p in shown] == [(2499.0, 3000.0)]  # the shop's own data: its new price taken
    assert shown[0].image == "https://cdn.shopify.com/a.jpg"


def test_a_new_shopify_shop_is_learned_from_its_data(monkeypatch):
    """Small clothes shops' big pages often don't open in time on the free server (live 2026-12-14: 13 of 16): a
    "/products/" page of a shop not known either way is asked for its small ".js" data first."""
    url = "https://newshop.example/products/anker-soundcore-c30i"
    monkeypatch.setattr(shopify, "_HOSTS", set(shopify._HOSTS))
    monkeypatch.setattr(shopify, "_NOT_HOSTS", set())
    assert not shopify.known(url)
    (shown, _, _), asked = _count(monkeypatch, _data(("White", 258000, True)), url)
    # (its home page once, to know it sells in EGP, then its data; the product page itself never opened)
    assert asked == ["/", "/products/anker-soundcore-c30i.js"] and shown
    assert shopify.known(url) and not shopify.known("https://newshop.example/collections/all")


def test_a_shop_whose_data_isnt_shopify_is_opened_and_remembered(monkeypatch):
    url = "https://other.example/products/anker-soundcore-c30i"
    monkeypatch.setattr(shopify, "_HOSTS", set(shopify._HOSTS))
    monkeypatch.setattr(shopify, "_NOT_HOSTS", set())
    page = PAGE.replace("https://dreamstores-eg.com/cdn/shop/t/1/x.css", "/x.css").replace(URL, url)
    (shown, _, _), asked = _count(monkeypatch, "<html>not found</html>", url, page=page)
    assert asked == ["/", "/products/anker-soundcore-c30i.js", "/products/anker-soundcore-c30i"]
    assert not shopify.maybe(url)  # next time its page straight away
