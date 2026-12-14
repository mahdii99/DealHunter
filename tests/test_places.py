"""A place the shopper names ("معرض في دمياط او الزقازيق") is about the store's branches, never the product title."""
import asyncio

import httpx

from app import agent, places
from app.models import Product


def test_places_named_by_the_shopper_and_by_the_planner():
    assert places.places_in("دورلي في المودرن بس وعايز معرض يكون في دمياط او الزقازيق") == ["دمياط", "الشرقية"]
    assert places.places_in("showroom in Damietta or Zagazig") == ["دمياط", "الشرقية"]
    for text in ["لابتوب انتل الجيل العاشر", "خاتم دهب عيار 21", "غسالة توشيبا 10 كيلو", "انتريه مودرن"]:
        assert places.places_in(text) == [], text


def test_a_store_has_a_branch_where_its_address_says_not_where_it_ships():
    page = ("معرضنا: ش الجمهورية - دمياط الجديدة. نشحن لكل المحافظات القاهرة والجيزة والاسكندرية والمنصورة. "
            "Our branches: Mansoura showroom, Gomhoria street")
    assert places.store_places(page) == ["دمياط", "الدقهلية"]


def test_a_place_is_not_a_product_requirement_nor_a_store_search_word():
    plan = {"requirements": ["modern style", "showroom in Damietta or Zagazig"], "preferences": [],
            "queries": ["modern living room set Damietta"], "web_queries": ["انتريه مودرن دمياط"]}
    places.drop_places(plan, ["دمياط", "الشرقية"])
    assert plan["requirements"] == ["modern style"] and plan["queries"] == ["modern living room set"]
    assert plan["web_queries"] == ["انتريه مودرن دمياط"]  # (the web search finds the shops there)


def test_stores_with_a_branch_there_are_marked_and_learned_once(monkeypatch):
    pages = {"https://damietta-furn.com/": '<a href="/pages/contact">اتصل بنا</a> مرحبا',
             "https://damietta-furn.com/pages/contact": "<p>العنوان: شارع الجلاء - دمياط الجديدة</p>",
             "https://cairo-furn.com/": "<footer>Address: Abbas El Akkad St, Nasr City, Cairo</footer>"}
    opened = []

    def handler(request):
        opened.append(str(request.url))
        return httpx.Response(200, text=pages.get(str(request.url), ""))
    real = httpx.AsyncClient
    monkeypatch.setattr(places.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler)))
    kept = {}
    monkeypatch.setattr(places, "_kept", lambda d: kept.get(d))
    monkeypatch.setattr(places, "_keep", lambda d, p: kept.__setitem__(d, p))
    picks = [Product("Cairo Furn", "انتريه مودرن ايفا", 30000, "https://cairo-furn.com/p/1"),
             Product("Damietta Furn", "انتريه مودرن كوبرا", 40000, "https://damietta-furn.com/p/2"),
             Product("Jumia", "انتريه مودرن", 25000, "https://www.jumia.com.eg/x.html")]
    got, line = asyncio.run(agent._branches_first(picks, ["دمياط", "الشرقية"]))
    assert [p.branch for p in got] == [None, "فرع في دمياط", None] and "دمياط" in line
    assert kept == {"damietta-furn.com": ["دمياط"], "cairo-furn.com": ["القاهرة"]}
    assert not any("jumia" in u for u in opened)  # (a marketplace has no showroom of its own)
    n = len(opened)
    asyncio.run(agent._branches_first(picks, ["دمياط"]))
    assert len(opened) == n  # learned: no page read the second time
