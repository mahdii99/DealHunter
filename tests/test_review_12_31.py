"""Shoppers' searches of 2026-12-30/31: undershirts named "White / M", a face wash named after a delivery rate, a serum
answered with a talk, and a shopper spoken to as a woman."""
import asyncio
import json

import pytest

from app import agent
from app.extract import extract_products, page_title
from app.models import Product


@pytest.mark.parametrize("title,weak", [
    ("White / M", True), ("S / أبيض / رقبة دائرية", True), ("رمال الصحراء / L", True), ("OFF White / S", True),
    ("256GB / Black", True), ("غسالة / نشافة توشيبا 8 كيلو", False), ("Dove Shampoo", False)])
def test_a_variants_own_name_is_weak(title, weak):
    assert agent._weak_title(title) is weak


def test_the_products_name_goes_before_its_option():
    p = Product("ruvr", "White / M", 400, "https://r.example/x")
    agent._name_weak_titles([p], "<h1>Base Undershirt</h1>")
    assert p.title == "Base Undershirt - White / M"
    assert page_title('<h1>Size Guide</h1><meta property="og:title" content="CloudKnit Crew Neck T-shirt">') \
        == "CloudKnit Crew Neck T-shirt"


def test_a_delivery_rate_is_no_product_and_cheap_piasters_are_read():
    url = "https://shop.example/products/clearsal"
    data = [{"name": "توصيل القاهرة والجيزة خلال 1–2 يوم", "price": 75},
            {"name": "Clearsal Cleanser 200 ml", "price": 16500}, {"name": "شحن رصيد فودافون", "price": 100}]
    html = (f'<html><body><h1>Clearsal Cleanser 200 ml</h1><span>LE 165.00</span><p>LE 100</p>'
            f'<script type="application/json">{json.dumps(data)}</script></body></html>')
    got = {p.title: p.price for p in extract_products(html, "s", url)}
    assert got == {"Clearsal Cleanser 200 ml": 165, "شحن رصيد فودافون": 100}
    real = html.replace("LE 165.00", "LE 16,500")
    assert {p.title: p.price for p in extract_products(real, "s", url)}["Clearsal Cleanser 200 ml"] == 16500


def test_no_gender():
    assert agent._no_gender("تقدري تلاقي سيروم، ده اللي طلبتيه بالظبط") == "تقدر تلاقي سيروم، ده اللي طلبته بالظبط"
    assert agent._no_gender("المنتج اللي طلبته") == "المنتج اللي طلبته"


def test_a_product_named_by_its_kind_is_searched(monkeypatch):
    async def ask(*a, **k):
        return {"action": "answer", "reply": "السيروم ده للبشرة الدهنية", "request": "سيروم لاروش ايفاكلار"}
    monkeypatch.setattr(agent.llm, "ask_json", ask)

    def action(said):
        return asyncio.run(agent.plan_turn([{"role": "user", "text": said}], "", []))["action"]
    assert action("سيروم لاروش ايفاكلار") == "search"
    assert action("محتاج نصيحة عن سيروم للبشرة") == "answer" and action("ايه رأيك في سيروم لاروش؟") == "answer"
