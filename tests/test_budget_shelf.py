"""A request with a budget and no exact model never ends empty while our checked price pages (/p) have products of
that kind in the budget (live 2026-12-02: "موبايل كاميرته حلوة في حدود 15 ألف" gave 0 offers in 106 s)."""
import asyncio
import time

import pytest

from app import agent, db, llm


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield
    db.close()


def _page(slug, name, price, brand="", category="phones", hours_ago=1.0, store="Jumia"):
    at = time.time() - hours_ago * 3600
    offers = [{"title": name, "store": store, "url": f"https://{store.lower()}.com/{slug}", "price": price,
               "old_price": None, "image": "https://img.eg/a.jpg", "checked_at": at}]
    db.save_product_page(slug, "EG", name, category, brand, [o["url"] for o in offers], offers, at)


def _stock():
    _page("samsung-galaxy-a26-256gb", "Samsung Galaxy A26 256GB", 13999, "Samsung")
    _page("samsung-galaxy-a16-128gb", "Samsung Galaxy A16 128GB", 10599, "Samsung")
    _page("xiaomi-redmi-note-14-256gb", "Xiaomi Redmi Note 14 256GB", 12499, "Xiaomi")
    _page("honor-x8c-256gb", "Honor X8c 256GB", 11999, "Honor")
    _page("apple-iphone-15-128gb", "Apple iPhone 15 128GB", 54444, "Apple")  # over the budget
    _page("itel-a70-64gb", "itel A70 64GB", 3999, "itel")  # under it
    _page("oppo-a6-128gb", "OPPO A6 128GB", 12999, "OPPO", hours_ago=30)  # checked too long ago
    _page("lg-55-tv", "LG 55 Inch UA8500 TV", 14999, "LG", category="tvs")  # another kind


def test_budget_shelf_gives_the_checked_products_of_that_kind_in_the_budget():
    _stock()
    plan = {"product": {"kind": "smartphone"}, "need_based": True}
    got = agent.budget_shelf(plan, "موبايل كاميرته حلوة في حدود 15 ألف", 10500, 17250)
    assert sorted(p.price for p in got) == [10599, 11999, 12499, 13999]
    assert all(p.verified and p.checked_at for p in got)  # its price was checked on the store page (and when)
    sam = agent.budget_shelf({"product": {"kind": "smartphone", "brand": "Samsung"}}, "موبايل سامسونج", 10500, 17250)
    assert [p.price for p in sam] == [10599, 13999]
    # one exact model asked for, or no budget: not this
    assert agent.budget_shelf({"product": {"kind": "smartphone", "model": "A56"}}, "سامسونج A56", 10500, 17250) == []
    assert agent.budget_shelf(plan, "موبايل كاميرته حلوة", None, None) == []


def test_shelf_ranking_by_the_asked_feature(monkeypatch):
    _stock()
    shelf = agent.budget_shelf({"product": {"kind": "smartphone"}, "need_based": True}, "موبايل", 10500, 17250)

    async def ranked(prompt, **kw):
        assert "camera" in prompt.lower() or "كاميرته" in prompt
        n = next(i for i, p in enumerate(shelf, 1) if "Redmi" in p.title)
        return {"order": [n], "why": {str(n): "كاميرا 108 ميجا"}}
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", ranked)
    got = asyncio.run(agent.rank_shelf(shelf, "موبايل كاميرته حلوة"))
    assert "Redmi" in got[0].title and got[0].note == "كاميرا 108 ميجا" and len(got) == 4

    async def busy(prompt, **kw):
        raise llm.LLMError(details="every model is resting")
    monkeypatch.setattr(llm, "ask_json", busy)
    assert len(asyncio.run(agent.rank_shelf(shelf, "موبايل"))) == 4  # no model: as they are


def test_every_model_resting_still_answers_from_the_price_pages(monkeypatch):
    _stock()

    async def checked(picks, options="", patient=False, quick=False, use_llm=True):
        return [], [], 0  # no store page opened (live: Amazon/Jumia time-outs)

    async def no_stores(queries):
        return [], {"amazon.eg search": "TimeoutError"}
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "_store_search", no_stores)
    raw = "موبايل كاميرته حلوة في حدود 15 ألف"
    out = asyncio.run(agent._outage_answer(raw, agent.plain_request([agent._without_budget(raw)]), None, ""))
    assert [r["price"] for r in out["results"]] == [10599, 11999, 12499, 13999]
    assert "صفحات الأسعار" in out["summary"] and out["no_llm_funnel"]["price_pages"] == 4


def test_a_search_with_a_budget_never_ends_empty_while_the_price_pages_have_some(monkeypatch):
    """The live failure: the web and the stores gave nothing that passed (time-outs), the judge kept nothing."""
    from app import websearch
    _stock()
    shown = []

    async def nothing_found(queries, seed=None, famous=None, want="", named=None):
        return [], {"amazon.eg": "TimeoutError"}

    async def judge_keeps_nothing(prompt, **kw):
        if kw.get("step") == "shelf_rank":
            return {"order": [], "why": {}}
        return {"matches": [], "summary": ""}

    async def no_widen(*a, **kw):
        raise AssertionError("no extra round in other stores: the price pages answer")
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(agent, "_web_find", nothing_found)
    monkeypatch.setattr(agent, "_widen", no_widen)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", judge_keeps_nothing)
    token = agent.PARTIAL.set(shown.append)
    try:
        plan = {"action": "recommend", "request": "موبايل كاميرته حلوة في حدود 15 ألف", "simple": True,
                "need_based": True, "product": {"kind": "smartphone"}, "min_price": 10500, "max_price": 17250,
                "budget_ok": True, "web_queries": ["موبايل كاميرا حلوة 15 ألف"]}
        out = asyncio.run(agent.run("موبايل كاميرته حلوة في حدود 15 ألف", plan=plan))
    finally:
        agent.PARTIAL.reset(token)
    assert sorted(r["price"] for r in out["results"]) == [10599, 11999, 12499, 13999]
    assert "صفحات الأسعار" in out["summary"] and not out["more_stores"]
    assert shown and len(shown[0]["results"]) == 4  # on screen right away, before the web search


def test_offers_already_shown_stay_in_a_thinner_final_answer(monkeypatch):
    """Live 2026-12-02: phones from our index were shown (checked on their pages), then the final answer had none.
    Offers the judge didn't turn down stay; ones it turned down go."""
    import json as _json
    from app import websearch
    rows = [{"url": f"https://www.jumia.com.eg/phone-{i}.html", "store": "Jumia", "title": t, "price": pr}
            for i, (t, pr) in enumerate([("Samsung Galaxy A37 256GB 8GB", 24399), ("Honor X9d 256GB", 22988)])]
    db.save_catalog(rows, "EG", "phones")
    db.save_understood([(r["url"], _json.dumps({"kind": "smartphone", "brand": r["title"].split()[0]}), "موبايل")
                        for r in rows])

    async def checked(picks, options="", patient=False, quick=False, use_llm=True, **kw):
        for p in picks:
            p.verified = True
        return picks, [], 0

    async def nothing_found(queries, seed=None, famous=None, want="", named=None):
        return [], {}

    async def judged(products, plan, raw, minp, maxp, codes, web_queries, vkey, known=None, **kw):
        refused = [p for p in products if "Honor" in p.title]
        agent._note_refused(refused)  # (as the real judge notes what it read and turned down)
        return refused, [], "", None, []  # the judge turned the Honor down and didn't see the Samsung

    async def no_widen(*a, **kw):
        return [], [], 0, 0
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(agent, "_web_find", nothing_found)
    monkeypatch.setattr(agent, "_judge", judged)
    monkeypatch.setattr(agent, "_widen", no_widen)
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    monkeypatch.setattr(llm, "available", lambda: True)
    plan = {"action": "recommend", "request": "موبايل حلو للالعاب في حدود 25 الف", "simple": True, "need_based": True,
            "product": {"kind": "smartphone"}, "min_price": 17500, "max_price": 28750, "budget_ok": True,
            "suggested_products": ["Xiaomi Redmi Note 13 Pro (108MP)"], "web_queries": ["موبايل للالعاب"]}
    out = asyncio.run(agent.run("موبايل حلو للالعاب في حدود 25 الف", plan=plan))
    assert [r["title"] for r in out["results"]] == ["Samsung Galaxy A37 256GB 8GB"]
    assert out["suggested_products"] == ["Samsung Galaxy A37"]  # not the planner's old model nobody sells now


def test_a_kind_with_no_brand_shows_several_brands(monkeypatch):
    """Live 2026-12-02: "تلاجة كويسة في حدود 20 الف" showed six Toshiba fridges, mostly one model."""
    from app import websearch
    for slug, name, price, brand in [("sharp-sj-48c", "Sharp NoFrost Refrigerator 385L SJ-48C", 18999, "Sharp"),
                                     ("beko-rdne", "Beko NoFrost Refrigerator 400L RDNE448", 19500, "Beko"),
                                     ("lg-gr-b", "LG Refrigerator 395L GR-B", 21500, "LG")]:
        _page(slug, name, price, brand, category="fridges")
    toshiba = [agent.Product("Jumia", f"Toshiba Refrigerator 338L GR-RT468WE-PMN({c}) {color}", p,
                             f"https://jumia.com.eg/t{i}") for i, (c, color, p) in enumerate(
        [("49", "Grey", 19249), ("57", "Silver", 19301), ("58", "Black", 19999), ("Pro", "Grey", 20999),
         ("44", "White", 20999), ("59", "Beige", 21176)])]
    toshiba += [agent.Product("B.TECH", "Toshiba NoFrost Refrigerator 355 Liter GR-RT565", 21999, "https://btech.com/t9")]

    async def found(queries, seed=None, famous=None, want="", named=None):
        return list(toshiba), {}

    async def judge(products, plan, raw, minp, maxp, codes, web_queries, vkey, known=None, **kw):
        if kw.get("step") == "shelf_rank" or "Pick the" in str(products):
            return {"order": []}
        return products, list(products), "", None, []

    async def checked(picks, options="", patient=False, quick=False, use_llm=True, **kw):
        for p in picks:
            p.verified = True
        return picks, [], 0

    async def busy(prompt, **kw):
        raise llm.LLMError(details="busy")
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(agent, "_web_find", found)
    monkeypatch.setattr(agent, "_judge", judge)
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", busy)
    plan = {"action": "search", "request": "تلاجة كويسة في حدود 20 الف", "simple": True,
            "product": {"kind": "refrigerator"}, "min_price": 14000, "max_price": 23000, "budget_ok": True,
            "web_queries": ["تلاجة نوفروست 20 الف"]}
    out = asyncio.run(agent.run("تلاجة كويسة في حدود 20 الف", plan=plan))
    brands = [r["title"].split()[0] for r in out["results"]]
    assert brands.count("Toshiba") <= 3 and {"Sharp", "Beko", "LG"} <= set(brands)
    assert [r["price"] for r in out["results"]] == sorted(r["price"] for r in out["results"])
    # a brand asked for: all of it
    assert len(agent._shown_varied(toshiba, {"product": {"kind": "refrigerator", "brand": "toshiba"}})) == 7


def test_a_brand_the_shopper_never_wrote_is_not_a_filter():
    """Live 2026-12-02: the planner read "تلاجة كويسة" as Toshiba; the answer showed only Toshiba fridges."""
    for said, brand, kept in [("تلاجة كويسة في حدود 20 الف", "Toshiba", None),
                              ("تلاجة توشيبا 14 قدم", "Toshiba", "Toshiba"), ("ايفون 15", "Apple", "Apple"),
                              ("شاشة ال جي 55", "LG", "LG"), ("جالاكسي A56", "Samsung", "Samsung")]:
        plan = {"product": {"kind": "x", "brand": brand}}
        agent._drop_unasked_brand(plan, said)
        assert plan["product"]["brand"] == kept, said
    plan = {"product": {"kind": "refrigerator", "brand": "Toshiba"}}
    agent._drop_unasked_brand(plan, "تلاجة كويسة")
    assert agent._wants_variety(plan)
