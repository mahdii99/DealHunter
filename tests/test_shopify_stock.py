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
PAGE = ('<html><head><link href="https://dreamstores-eg.com/cdn/shop/t/1/x.css"></head><body><h1>Anker SoundCore C30I</h1>'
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
