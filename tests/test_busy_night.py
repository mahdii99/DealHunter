"""Every free model busy at night (live 2026-12-10: A56, a study laptop, a Toshiba 14 ft fridge gave 0-2 offers): the
answer with no model still gives the shopper enough checked offers."""
import asyncio
import json
import time

import pytest

from app import agent, db, llm
from app.models import Product


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield
    db.close()


def _page(slug, name, price, brand, category, hours_ago=1.0, store="Jumia"):
    at = time.time() - hours_ago * 3600
    offers = [{"title": name, "store": store, "url": f"https://{store.lower()}.com/{slug}", "price": price,
               "old_price": None, "image": "https://img.eg/a.jpg", "checked_at": at}]
    db.save_product_page(slug, "EG", name, category, brand, [o["url"] for o in offers], offers, at)


def test_the_judge_fallback_words_leave_the_budget_out():
    # "20" of "تحت 20 ألف" made every laptop "another model" (1 of 32 offers shown)
    assert agent._fallback_words("لابتوب للمذاكرة تحت 20 ألف", {}) == "laptop"
    laptop = Product(store="Jumia", title="Lenovo IdeaPad Slim 3 Laptop Core i5 16GB 512GB SSD", price=18500, url="u")
    assert agent._matches_request(laptop, agent._fallback_words("لابتوب للمذاكرة تحت 20 ألف", {}))
    # no kind in the shopper's words: the kind the planner understood
    assert "refrigerator" in agent._fallback_words("حاجة تحفظ الاكل في بيت صغير", {"product": {"kind": "refrigerator"}})


def test_price_pages_match_what_was_written_with_no_budget():
    _page("toshiba-338l", "Toshiba Refrigerator 338L GR-RT468WE Inverter", 19302, "Toshiba", "fridges")
    _page("toshiba-nosize", "Toshiba Refrigerator GR-RT500 Inverter Silver", 18000, "Toshiba", "fridges")
    _page("toshiba-14ft", "Toshiba No Frost Refrigerator 14 ft GR-EF40P", 21000, "Toshiba", "fridges",
          store="Amazon.eg")
    _page("toshiba-16ft", "Toshiba Refrigerator 16 ft GR-EF46", 25000, "Toshiba", "fridges")  # another size
    _page("sharp-14ft", "Sharp Refrigerator 14 ft", 17000, "Sharp", "fridges")  # another brand
    _page("toshiba-old", "Toshiba Refrigerator 14 ft GR-OLD", 15000, "Toshiba", "fridges", hours_ago=30)  # too old
    _page("samsung-a56-256", "Samsung Galaxy A56 5G 256GB", 25000, "Samsung", "phones")
    _page("samsung-a56-128", "Samsung Galaxy A56 5G 128GB", 22000, "Samsung", "phones")
    got = agent.pages_matching("refrigerator toshiba 14 ft")
    # 338 liters is about 14 ft; the one whose title gives no size comes last, marked to check the size
    assert [p.price for p in got] == [19302, 21000, 18000]
    assert got[2].alternative and got[2].note == agent.UNSURE_SIZE_NOTE and not got[0].alternative
    assert all(p.verified and p.checked_at for p in got)
    # no kind word: the model number names it, in any section
    assert [p.price for p in agent.pages_matching("samsung a56 256 gb")] == [25000]
    assert agent.pages_matching("toshiba") == []  # nothing to name what it is


def test_busy_models_answer_adds_checked_price_pages(monkeypatch):
    db.save_catalog([{"url": "https://www.amazon.eg/dp/B0TOSH14FT", "store": "Amazon.eg",
                      "title": "Toshiba Refrigerator 14 ft GR-EF40P No Frost", "price": 20500}], "EG", "fridges")
    db.save_understood([("https://www.amazon.eg/dp/B0TOSH14FT", json.dumps({"kind": "refrigerator"}), "ثلاجة توشيبا")])
    _page("toshiba-338l", "Toshiba Refrigerator 338L GR-RT468WE Inverter", 19302, "Toshiba", "fridges")
    _page("toshiba-14ft", "Toshiba No Frost Refrigerator 14 ft GR-EF40P", 21000, "Toshiba", "fridges")
    _page("toshiba-14ft-b", "Toshiba Refrigerator 14 ft GR-EF41 Silver", 22000, "Toshiba", "fridges", store="BTECH")

    async def page_wont_open(picks, options="", patient=False, quick=False, use_llm=True):
        return [], [{"store": p.store, "title": p.title, "url": p.url} for p in picks], 0  # Amazon at night

    async def no_stores(queries):
        return [], {}
    monkeypatch.setattr(agent, "checked_only", page_wont_open)
    monkeypatch.setattr(agent, "_store_search", no_stores)
    raw = "ثلاجة توشيبا 14 قدم"
    out = asyncio.run(agent._outage_answer(raw, agent.plain_request([raw]), 300, ""))
    assert sorted(r["price"] for r in out["results"]) == [19302, 21000, 22000]  # the Amazon one: page didn't open
    assert all(r["unconfirmed"] for r in out["results"])
    assert "صفحات الأسعار" in out["summary"] and "ميزانيتك" not in out["summary"]
    assert out["no_llm_funnel"]["price_pages"] == 3


def test_no_judge_reads_a_shoe_size_as_its_size_not_a_model():
    # live 2026-12-10: "جزمة رياضي رجالي مقاس 41" with no judge kept 1 of 42 shoes ("41" read as a model number)
    eng = agent._fallback_words("جزمة رياضي رجالي مقاس 41", {})
    assert eng == "shoes men"
    shoes = [Product(store="Amazon.eg", title=t, price=1500, url=str(i)) for i, t in enumerate(
        ["Adidas Mens Runfalcon 3.0 Running Shoes", "Nike Revolution 7 Men Road Running Shoes, Black",
         "Women Running Shoes Pink"])]
    assert [p.title for p in agent._fitting(shoes, eng) if agent._matches_request(p, eng)] == [shoes[0].title,
                                                                                              shoes[1].title]
    assert agent._fallback_words("موبايل سامسونج A56", {}) == agent.english_words("موبايل سامسونج A56")  # not clothes


def test_an_around_budget_with_few_offers_in_its_band_reaches_cheaper_ones():
    plan = {"budget_kind": "around"}
    offers = [Product(store="s", title="watch", price=x, url=str(x)) for x in (1200, 900, 800, 700, 300)]
    assert agent._around_floor(plan, offers, 1050, 1575) == 630 and plan["min_price"] == 630
    many = [Product(store="s", title="watch", price=x, url=str(x)) for x in (1100, 1200, 1300, 1400, 900)]
    assert agent._around_floor({"budget_kind": "around"}, many, 1050, 1575) == 1050  # enough in the band
    assert agent._around_floor({"budget_kind": "under"}, offers, 1050, 1575) == 1050  # only "around"
    assert agent._around_floor(plan, offers[:1], 1050, 1575) == 1050  # nothing cheaper found


def test_a_size_word_is_no_name_to_hear_in_titles():
    # live 2026-12-10: "مقاس" was "heard" as "mix" in two women's sneakers, the men's shoes went, 0 results
    assert "مقاس" not in agent.unknown_names("جزمة رياضي رجالي مقاس 43")
    shoes = [Product(store="s", title=t, price=900, url=str(i)) for i, t in enumerate(
        ["Starter Women Mix Chunky Sole Sneakers", "Adidas Mens Runfalcon Running Shoes"])]
    kept, _ = agent._heard_first(shoes, "جزمة ميكس رجالي", lambda p: agent._why_not(p, "shoes men") is None)
    assert [p.title for p in kept] == [p.title for p in shoes]  # "heard" only in a rejected offer: nobody dropped
