"""Every free model resting: the shopper gets an answer in seconds from our own price list (each price checked on
its store page), not a minute of searching that ends empty."""
import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import agent, db, llm, main, websearch


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield
    db.close()


def _stock():
    db.save_catalog([
        {"url": "https://www.jumia.com.eg/galaxy-a15-1.html", "store": "Jumia",
         "title": "Samsung Galaxy A15 128GB 6GB Black", "price": 7999},
        {"url": "https://www.amazon.eg/dp/B0A15A15A1", "store": "Amazon.eg",
         "title": "Samsung Galaxy A15 4G 128GB Blue", "price": 7850},
        {"url": "https://www.amazon.eg/dp/B0A15CASE1", "store": "Amazon.eg",
         "title": "Samsung Galaxy A15 silicone back case", "price": 150},
        {"url": "https://www.jumia.com.eg/galaxy-a55.html", "store": "Jumia",
         "title": "Samsung Galaxy A55 256GB", "price": 17999},
        {"url": "https://www.jumia.com.eg/sony-buds.html", "store": "Jumia",
         "title": "Sony WF-C700N wireless earbuds noise cancelling", "price": 1899},
        {"url": "https://www.jumia.com.eg/jbl-buds.html", "store": "Jumia",
         "title": "JBL Tune Flex wireless earbuds", "price": 2600},
    ], "EG", "phones")
    # what the indexing step (an LLM, offline) wrote for each title: Arabic words too
    db.save_understood([
        ("https://www.amazon.eg/dp/B0A15CASE1", json.dumps({"kind": "phone case", "accessory": True}), "جراب سامسونج"),
        ("https://www.jumia.com.eg/galaxy-a15-1.html", json.dumps({"kind": "phone"}), "موبايل سامسونج جالاكسي"),
        ("https://www.amazon.eg/dp/B0A15A15A1", json.dumps({"kind": "phone"}), "موبايل سامسونج جالاكسي"),
        ("https://www.jumia.com.eg/sony-buds.html", json.dumps({"kind": "earbuds"}), "سماعة بلوتوث عزل الضوضاء سوني"),
        ("https://www.jumia.com.eg/jbl-buds.html", json.dumps({"kind": "earbuds"}), "سماعة بلوتوث جي بي ال"),
    ])


def test_price_list_offers_for_the_shoppers_own_words():
    _stock()
    got = agent._shelf_offers("موبايل سامسونج A15", "موبايل سامسونج A15")
    assert [p.price for p in got] == [7850, 7999]  # the phone itself (not its case, not the A55), cheapest first
    buds = agent._shelf_offers("سماعات بلوتوث عزل ضوضاء تحت 2000 جنيه", "سماعات بلوتوث عزل ضوضاء تحت 2000 جنيه")
    assert [f"{p.store}{p.price:g}" for p in buds] == ["Jumia1899"]  # Arabic words, the budget kept
    assert agent._shelf_offers("غسالة اطباق", "غسالة اطباق") == []


def test_free_in_says_how_long_every_model_rests(monkeypatch):
    async def listed(client):
        return [("groq", "m1", None), ("gemini", "m2", None)]
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "_attempts", listed)
    monkeypatch.setattr(llm, "_COOLDOWN", {"m1": time.time() + 600, "m2": time.time() + 120})
    assert 100 < asyncio.run(llm.free_in()) <= 120
    monkeypatch.setattr(llm, "_COOLDOWN", {"m1": time.time() + 600})
    assert asyncio.run(llm.free_in()) == 0


def test_every_model_resting_answers_at_once_with_checked_offers(monkeypatch):
    _stock()
    asked = []

    async def free_later():
        return 900.0

    async def no_model(*a, **kw):
        asked.append(kw.get("step"))
        raise llm.LLMError(details="every model is resting")

    async def no_web(*a, **kw):
        raise AssertionError("no web search when no model can judge its pages")

    async def checked(picks, options="", patient=False, quick=False, use_llm=True):
        for p in picks:
            p.verified = True
        return picks, [], 0
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "free_in", free_later)
    monkeypatch.setattr(llm, "ask_json", no_model)
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(agent, "_web_find", no_web)
    monkeypatch.setattr(agent, "shopper_hits", no_web)
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(main, "DAILY_LIMIT", 0)
    c = TestClient(main.app)
    t = time.monotonic()
    d = c.post("/api/chat", json={"messages": [{"role": "user", "text": "موبايل سامسونج A15"}]}).json()
    assert time.monotonic() - t < 5
    assert asked == []  # no planner call either: it would only fail
    assert d["outage"] and d["deals_link"]
    assert [r["price"] for r in d["results"]] == [7850, 7999]
    assert all(r["unconfirmed"] for r in d["results"])  # no model compared them to the request: "check the model"
    assert "كمان 15 دقيقة" in d["summary"]

    d = c.post("/api/chat", json={"messages": [{"role": "user", "text": "غسالة اطباق بوش"}]}).json()
    assert d["results"] == [] and d["deals_link"] and "عروض النهارده" in d["summary"]


def test_no_model_never_shows_another_kind_or_a_brand_inside_a_model_code():
    db.save_catalog([
        {"url": "https://www.btech.com/sharp-tv-50.html", "store": "B.TECH",
         "title": "Sharp 50 Inch Smart TV , 4K UHD LED - 4T-C50FJ16EX", "price": 19499},
        {"url": "https://www.btech.com/sharp-fridge.html", "store": "B.TECH",
         "title": "ثلاجة شارب نوفروست 16 قدم - SJ-58C", "price": 37898},
        {"url": "https://www.amazon.eg/dp/B0SHARPFR1", "store": "Amazon.eg",
         "title": "Sharp NoFrost Top Freezer Refrigerator 384 Liter, Black", "price": 31495},
    ], "EG", "appliances")
    got = agent._shelf_offers("ثلاجة شارب 16 قدم", "ثلاجة شارب 16 قدم")
    assert got and all("TV" not in p.title for p in got)
    eng = "lg 50 inch tv"
    levon = agent.Product(store="B.TECH", title="Levon 50 Inch Smart TV , 4K UHD QLED - 50LG8070Q", price=1, url="x")
    lg = agent.Product(store="B.TECH", title="LG 50 Inch Smart TV , 4K UHD LED - 50UA85006LA", price=1, url="y")
    assert [agent._matches_request(p, eng) for p in (levon, lg)] == [False, True]
    tv = agent.Product(store="B.TECH", title="Sharp 50 Inch Smart TV - 4T-C50FJ16EX", price=1, url="z")
    phone = agent.Product(store="Amazon.eg", title="Samsung Galaxy A36 5G 256GB", price=1, url="w")
    assert not agent._matches_request(tv, "refrigerator sharp 16")
    assert agent._matches_request(phone, "phone samsung galaxy a36")  # a title naming no kind is kept


def test_budget_read_with_no_model():
    """The shopper's budget as they write it, never a model number: "في حدود 15 ألف" is about 15,000 EGP."""
    from app.query import budget_in, parse_query, without_budget
    assert budget_in("موبايل كاميرته حلوة في حدود 15 ألف")[:2] == (10500, 15750)
    assert budget_in("موبايل 15k")[:2] == (10500, 15750)
    assert budget_in("لابتوب ب 30 الف")[:2] == (21000, 31500)
    assert budget_in("غسالة من 9 لـ 12 ألف")[:2] == (9000, 12000)
    assert budget_in("تلاجة تحت 20000")[:2] == (None, 20000)
    assert budget_in("شاشة 55 بوصة فوق 10 الاف")[:2] == (10000, None)
    for no_budget in ("عايز ايفون 15 برو", "شاشة 50 - 60 بوصة", "شاشة تحت 65 بوصة", "برفان 100 مل"):
        assert budget_in(no_budget)[:2] == (None, None), no_budget
    assert without_budget("موبايل كاميرته حلوة في حدود 15 ألف") == "موبايل كاميرته حلوة"
    assert parse_query("لابتوب تحت 25 الف").max_price == 25000  # the thousands word counts
    assert agent.describes("كاميرته") and agent.describes("حلوة") and not agent.describes("موبايل")


def test_every_model_resting_keeps_to_the_budget(monkeypatch):
    """Live 2026-11-28: "موبايل كاميرته حلوة في حدود 15 ألف" with every model resting showed an iPhone 15 at 54,444
    ("15" read as its model). The quick answer keeps to the budget, and says what it couldn't compare."""
    db.save_catalog([
        {"url": "https://www.jumia.com.eg/iphone-15.html", "store": "Jumia",
         "title": "Apple iPhone 15 128GB Black", "price": 54444},
        {"url": "https://www.jumia.com.eg/redmi-note-14.html", "store": "Jumia",
         "title": "Xiaomi Redmi Note 14 256GB 8GB", "price": 13999},
        {"url": "https://www.amazon.eg/dp/B0A56A56A5", "store": "Amazon.eg",
         "title": "Samsung Galaxy A26 5G 256GB", "price": 12500},
        {"url": "https://www.jumia.com.eg/itel.html", "store": "Jumia", "title": "itel A70 64GB", "price": 3999},
    ], "EG", "phones")
    db.save_understood([(u, json.dumps({"kind": "phone"}), "موبايل") for u in (
        "https://www.jumia.com.eg/iphone-15.html", "https://www.jumia.com.eg/redmi-note-14.html",
        "https://www.amazon.eg/dp/B0A56A56A5", "https://www.jumia.com.eg/itel.html")])
    moved = {"https://www.jumia.com.eg/redmi-note-14.html": 18999}  # its page shows a new price: over the budget now

    async def checked(picks, options="", patient=False, quick=False, use_llm=True):
        for p in picks:
            p.verified, p.price = True, moved.get(p.url, p.price)
        return picks, [], 0

    async def no_stores(queries):
        return [], {}
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "_store_search", no_stores)
    raw = "موبايل كاميرته حلوة في حدود 15 ألف"
    out = asyncio.run(agent._outage_answer(raw, agent.plain_request([agent._without_budget(raw)]), None, ""))
    assert [r["price"] for r in out["results"]] == [12500]
    assert (out["min_price"], out["max_price"]) == (10500, 15750)
    assert "10,500" in out["summary"] and "كاميرته حلوة" in out["summary"]
    assert out["no_llm_funnel"]["out_of_budget"] == 1


def test_a_need_shows_several_models_not_ten_colors_of_one():
    """Live 2026-11-28: "موبايل كاميرته حلوة في حدود 15 ألف" showed ten Galaxy A16 (colors and stores) and nothing
    else, though the planner suggested the A36 and the Redmi Note 14 too."""
    plan = {"need_based": True, "suggested_products": ["Samsung Galaxy A36 5G (50MP camera AMOLED)",
                                                       "Samsung Galaxy A16 (AMOLED display)",
                                                       "Xiaomi Redmi Note 14 (AMOLED camera)"]}
    P = lambda store, title, price: agent.Product(store, title, price, f"https://{store}.com/{price}/{len(title)}")
    a16 = [P("jumia", f"Samsung Galaxy A16 Dual SIM 4G 128GB/4GB - {c}", 10599 + i, ) for i, c in
           enumerate(["Light Green", "Grey", "Black", "Blue", "Gold", "Silver"])]
    others = [P("btech", "Samsung Galaxy A36 5G 256GB 8GB", 16999), P("amazon", "Xiaomi Redmi Note 14 256GB", 12999)]
    assert agent._suggested("Samsung Galaxy A36 5G 256GB 8GB", plan)  # the spec in brackets isn't in titles
    shown = agent._shown_varied(agent._ordered(a16 + others), plan)
    assert [p.price for p in shown] == [10599, 10600, 12999, 16999]  # cheapest first, two of each model
    judged = agent._candidates(a16 * 3 + others, plan)
    assert {p.price for p in others} <= {p.price for p in judged}
    # one exact model asked for: every color and store stays
    assert len(agent._shown_varied(a16, {"need_based": False})) == 6
    # a need where only one model was found: all its offers stay (one result is worse)
    assert len(agent._shown_varied(a16, plan)) == 6


def test_no_model_resting_offers_other_models_as_alternatives(monkeypatch):
    """The model asked for isn't in our price list: the same brand's other models, marked as alternatives, and the
    answer says first there's no confirmed match (never shown as the model asked for)."""
    _stock()

    async def free_later():
        return 900.0

    async def no_model(*a, **kw):
        raise llm.LLMError(details="every model is resting")

    async def nothing(*a, **kw):
        return [], {}

    async def checked(picks, options="", patient=False, quick=False, use_llm=True):
        return picks, [], 0
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "free_in", free_later)
    monkeypatch.setattr(llm, "ask_json", no_model)
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(agent, "_store_search", nothing)
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(main, "DAILY_LIMIT", 0)
    d = TestClient(main.app).post("/api/chat", json={"messages": [{"role": "user", "text": "موبايل سامسونج A35"}]}).json()
    assert d["results"] and all(r["alternative"] and r["other_model"] for r in d["results"])
    assert "Case" not in " ".join(r["title"] for r in d["results"])  # an accessory is no alternative
    assert "مفيش تطابق مؤكد للموديل ده" in d["summary"]


def test_no_model_reads_a_clothes_number_as_its_size_not_a_model(monkeypatch):
    """Live 2026-12-09: "بنطلون جينز رجالي مقاس 36" with every model resting: real jeans, all shown as "other models of
    the same brand" (36 read as a model number); "مقاس XL" before that brought HP batteries "SR04XL"."""
    from app.models import Product
    found = [Product("Amazon.eg", "Men's Slim Fit Denim Jeans, Black", 599, "https://www.amazon.eg/dp/B0JEANS001"),
             Product("Jumia", "Wrangler MEN'S JEANS PANTS - Sky Blue", 349, "https://www.jumia.com.eg/wrangler-jeans.html"),
             Product("B.TECH", "Generic HP SR04XL Laptop Battery for HP Omen 15", 2000, "https://btech.com/en/p/sr04xl")]
    asked = []

    async def stores(queries):
        asked.extend(queries)
        return list(found), {}

    async def checked(picks, options="", patient=False, quick=False, use_llm=True):
        for p in picks:
            p.verified = True
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "_store_search", stores)
    raw = "بنطلون جينز رجالي مقاس 36"
    out = asyncio.run(agent._outage_answer(raw, raw, None, ""))
    assert asked == ["pants jeans men"]
    assert sorted(r["price"] for r in out["results"]) == [349, 599]
    assert not any(r["alternative"] for r in out["results"])
    assert all(agent.UNSURE_SIZE_NOTE in (r["note"] or "") for r in out["results"])
    asked.clear()
    out = asyncio.run(agent._outage_answer("حاجة رجالي مقاس XL", "حاجة رجالي مقاس XL", None, ""))
    assert not asked and not any("SR04XL" in r["title"] for r in out["results"])
