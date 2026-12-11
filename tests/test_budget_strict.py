"""The shopper's budget, the way they mean it, on every path (audit 2026-12-02 evening): "تحت 1500" is 1500 at most
(1,545 was shown and called fitting), and "في حدود 30 ألف" allows only a little over 30,000, marked so (33,100 and
34,444 were shown as if in budget)."""
import asyncio
import json

from app import agent, db
from app.models import Product
from app.query import around_amount, budget_in, latest_budget


def P(price, title="Lenovo IdeaPad Slim 3 i5", store="Amazon.eg"):
    return Product(store, title, price, f"https://www.amazon.eg/dp/B0{int(price):08d}")


def test_around_allows_a_little_over_and_under_is_strict():
    assert budget_in("لابتوب لينوفو i5 في حدود 30 ألف")[:2] == (21000, 31500)
    assert budget_in("سماعة بلوتوث كويسة تحت 1500 جنيه")[:2] == (None, 1500)
    assert around_amount(21000, 31500) == 30000 and around_amount(10500, 15750) == 15000
    assert around_amount(None, 1500) is None and around_amount(9000, 12000) is None


def test_the_shoppers_own_words_win_over_the_planners_band():
    # live 2026-12-02: the planner read "تحت 1500" as about 1500, and 1,545 went through
    plan = {"min_price": 1050, "max_price": 1725, "budget_kind": "around"}
    assert agent.settle_budget(plan, "سماعة بلوتوث كويسة تحت 1500 جنيه") == (None, 1500)
    plan = {"min_price": 21000, "max_price": 34500, "budget_kind": "around"}
    assert agent.settle_budget(plan, "لابتوب لينوفو i5 في حدود 30 ألف") == (21000, 31500)
    # the newest budget replaces an older one in the chat, never mixes with it
    assert latest_budget("سماعة تحت 1500 جنيه | لا خليها فوق 1000 جنيه")[:2] == (1000, None)
    plan = {"max_price": 1500, "budget_kind": "under"}
    assert agent.settle_budget(plan, "سماعة تحت 1500 جنيه | لا خليها فوق 1000 جنيه") == (1000, None)
    # "أرخص من كده" stays the planner's (under the cheapest on screen)
    assert agent.settle_budget({"budget_kind": "cheaper"}, "تحت 1500 جنيه | أرخص من كده", [1200, 1300]) == (None, 1199)


def test_last_check_drops_over_budget_and_marks_a_bit_over():
    kept, over = agent._keep_budget([P(1545, "Anker R50i NC"), P(1055, "Anker R50i")], None, 1500)
    assert [p.price for p in kept] == [1055] and over == ["Anker R50i NC"]
    assert kept[0].above_budget is None
    kept, over = agent._keep_budget([P(34444), P(31000), P(29000), P(19999)], 21000, 31500)
    assert [p.price for p in kept] == [31000, 29000, 19999] and len(over) == 1  # a price that fell stays
    assert [p.above_budget for p in kept] == [30000, None, None]
    assert "أغلى شوية من ميزانيتك" in agent._budget_line(kept) and "30,000" in agent._budget_line(kept)
    assert agent._budget_line([P(29000)]) == ""


def test_outage_answer_marks_a_bit_over(monkeypatch):
    db.save_catalog([
        {"url": "https://www.jumia.com.eg/redmi-note-14.html", "store": "Jumia",
         "title": "Xiaomi Redmi Note 14 256GB 8GB", "price": 15499},
        {"url": "https://www.amazon.eg/dp/B0A56A56A5", "store": "Amazon.eg",
         "title": "Samsung Galaxy A26 5G 256GB", "price": 12500},
    ], "EG", "phones")
    db.save_understood([(u, json.dumps({"kind": "phone"}), "موبايل") for u in (
        "https://www.jumia.com.eg/redmi-note-14.html", "https://www.amazon.eg/dp/B0A56A56A5")])

    async def checked(picks, options="", patient=False, quick=False, use_llm=True, **kw):
        for p in picks:
            p.verified = True
        return picks, [], 0

    async def no_stores(queries):
        return [], {}
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "_store_search", no_stores)
    raw = "موبايل في حدود 15 ألف"
    out = asyncio.run(agent._outage_answer(raw, agent.plain_request([agent._without_budget(raw)]), None, ""))
    assert [(r["price"], r["above_budget"]) for r in out["results"]] == [(12500, None), (15499, 15000)]
    assert "أغلى شوية من ميزانيتك" in out["summary"]


def test_saved_answer_rechecked_drops_a_price_that_went_over(monkeypatch):
    async def checked(picks, options="", patient=False, quick=False, use_llm=True, **kw):
        for p in picks:
            p.verified = True
            p.price = 1545 if "NC" in p.title else p.price
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    payload = {"results": [P(1499, "Anker R50i NC").to_dict(), P(1055, "Anker R50i").to_dict()],
               "max_price": 1500, "min_price": None, "summary": "", "query": "سماعة تحت 1500 جنيه"}
    out = asyncio.run(agent.recheck(payload))
    assert [r["price"] for r in out["results"]] == [1055] and out["over_budget"] == ["Anker R50i NC"]


def test_search_answer_keeps_to_the_budget_after_each_page_check(monkeypatch):
    """Live 2026-12-02: "سماعة بلوتوث كويسة تحت 1500 جنيه" showed 1,545 (its page moved from 1,499) as fitting."""
    from app import llm, websearch

    async def fake_find(queries, seed=None, famous=None, want="", named=None):
        return [Product("B.TECH", "Anker Soundcore R50i NC Earbuds", 1499, "https://btech.com/r50i-nc"),
                Product("Cairo Volt", "Anker Soundcore R50i Earbuds", 1055, "https://cairovolt.com/r50i")], {}

    async def fake_ask(prompt, **kw):
        return {"matches": [{"id": i, "sure": True} for i in range(prompt.count("| Anker"))], "summary": "s"}

    async def checked(picks, options="", patient=False, quick=False, use_llm=True, **kw):
        for p in picks:
            p.verified = True
            p.price = 1545 if "NC" in p.title else p.price
        return picks, [], 0
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(agent, "_web_find", fake_find)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    raw = "سماعة بلوتوث كويسة تحت 1500 جنيه"
    plan = {"action": "search", "request": raw, "simple": True, "min_price": 1050, "max_price": 1725,
            "budget_kind": "around", "web_queries": ["سعر سماعة بلوتوث انكر"]}
    out = asyncio.run(agent.run(raw, plan=plan))
    assert (out["min_price"], out["max_price"]) == (None, 1500)
    assert [r["price"] for r in out["results"]] == [1055]


def test_a_resolution_is_not_a_budget():
    """Live 2026-12-02: "شاشة LG 55 4K" was searched at 2,800-4,200 EGP (4K read as 4,000)."""
    from app.query import without_budget
    for text in ("شاشة LG 55 4K", "كاميرا 8k", "شاشة سامسونج 65 بوصة 8K", "شاشة 2K للجيمنج"):
        assert budget_in(text) == (None, None, []), text
    assert without_budget("شاشة LG 55 4K").lower().endswith("4k")
    assert agent.settle_budget({"min_price": 2800, "max_price": 4200, "budget_kind": "around"}, "شاشة LG 55 4K") \
        == (None, None)
    # a real budget next to it still counts, and "15k" or "5k جنيه" are money
    assert budget_in("شاشة 4k تحت 20 الف")[:2] == (None, 20000)
    assert budget_in("شاشة 4K 15k")[:2] == (10500, 15750)
    assert budget_in("موبايل 5k جنيه")[:2] == (3500, 5250)
    assert budget_in("تحت 4k")[:2] == (None, 4000)


def test_saved_answer_that_lost_its_offers_is_searched_again(monkeypatch):
    """Live 2026-12-11: running shoes in 43, 2 offers saved; checked again while Amazon turned the server away, 0
    offers and no words were shown. A thin recheck searches again; sold-out drops don't count."""
    two = {"results": [P(1679, "Activ running shoes").to_dict(), P(2064, "Activ FOO running").to_dict()],
           "sold_out_dropped": 0}
    assert agent.recheck_lost(two, {"results": [], "sold_out_dropped": 0})
    assert not agent.recheck_lost(two, {"results": [], "sold_out_dropped": 2})  # sold out: the answer stands
    assert not agent.recheck_lost(two, {"results": two["results"], "sold_out_dropped": 0})
    six = {"results": [P(100 + i, f"Shoe {i}").to_dict() for i in range(6)], "sold_out_dropped": 0}
    assert not agent.recheck_lost(six, {"results": six["results"][:4], "sold_out_dropped": 0})  # still enough
    assert agent.recheck_lost(six, {"results": six["results"][:3], "sold_out_dropped": 0})

    async def unchecked(picks, options="", patient=False, quick=False, use_llm=True, **kw):
        return [], [p.title for p in picks], 0
    monkeypatch.setattr(agent, "checked_only", unchecked)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    out = asyncio.run(agent.recheck({**two, "summary": "أرخص سعر اتأكدنا منه: 1,679", "query": "جزمة جري مقاس 43"}))
    assert out["results"] == [] and out["summary"].strip()


def test_offer_whose_page_did_not_confirm_the_size_is_not_the_best_deal():
    sure, unsure = P(399, "Now Shoes sneakers 43"), P(684, "Grinta sneakers 43EU")
    sure.option, sure.option_ok = "مقاس 43", True
    unsure.option, unsure.option_ok, unsure.best_deal = "مقاس 43", None, True
    agent._ordered([sure, unsure], "مقاس 43")
    assert not unsure.best_deal
    alone = P(684, "Grinta sneakers 43EU")
    alone.option, alone.best_deal = "مقاس 43", True  # nothing confirmed: the judge's pick stands
    agent._ordered([alone], "مقاس 43")
    assert alone.best_deal


def test_thin_recheck_runs_a_new_search(monkeypatch):
    from app import llm, main
    saved = {"results": [P(1679, "Activ running shoes").to_dict()], "summary": "s"}

    def cached(*a, **k):
        return saved

    async def thin(hit):
        return {**hit, "results": [], "sold_out_dropped": 0}

    async def fresh(q, mk, key, plan, budget_text):
        return {"results": [P(1, "new").to_dict()] * 4, "cached": False}
    monkeypatch.setattr(main, "DEMO", False)
    monkeypatch.setattr(db, "cached_search", cached)
    monkeypatch.setattr(agent, "recheck", thin)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(main, "_search_now", fresh)
    out = asyncio.run(main._search("جزمة جري مقاس 43"))
    assert out["cached"] is False and len(out["results"]) == 4
