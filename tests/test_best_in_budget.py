"""mahdy 2026-12-23 ("أحسن موبايل من 20 لـ 40 ألف"): the answer led with "cheapest 17,777" (under the floor the
shopper wrote), a Galaxy A17 came first, "أحسن" was gone from the request, and nothing compared the good phones."""
import asyncio

from app import agent
from app.models import Product


def P(price, title, rank=None, store="B.TECH"):
    p = Product(store, title, price, f"https://btech.com/p/{abs(hash(title)) % 10**8}-{int(price)}")
    p.fit_rank = rank
    return p


def test_best_of_a_kind_is_read():
    for text in ("أحسن موبايل من 20 ل 40", "عايز افضل لابتوب للجرافيك", "ايه اقوى موبايل تحت 15 الف",
                 "best earbuds under 3000", "واحسن تلاجة"):
        assert agent.wants_best(text), text
    for text in ("أحسن سعر لايفون 15", "عايز افضل عرض على سامسونج A56", "best price iphone 15", "موبايل من 20 ل 40",
                 "ايفون 15 احسنلي"):
        assert not agent.wants_best(text), text


def test_best_request_ranks_the_strongest_first():
    plan = {"action": "search", "request": "موبايل في مصر", "product": {"kind": "smartphone"}, "preferences": []}
    agent._best_request(plan, "أحسن موبايل من 20 ل 40 الف")
    assert plan["need_based"] and plan["wants_best"]
    assert plan["preferences"][0] == agent.BEST_PREF
    assert plan["request"].startswith("أحسن")
    named = {"action": "search", "request": "ايفون 15", "product": {"kind": "smartphone", "model": "iPhone 15"}}
    agent._best_request(named, "أحسن ايفون 15")
    assert not named.get("wants_best")
    asked = {"action": "answer", "request": "x"}
    agent._best_request(asked, "أنهي أحسن؟")
    assert not asked.get("wants_best")


def test_stated_floor_is_kept():
    kept, _ = agent._keep_budget([P(17777, "Samsung A17"), P(19500, "Redmi Note 14"), P(25000, "Galaxy A56")],
                                 20000, 40000)
    assert [p.price for p in kept] == [19500, 25000]  # a little under stays, 11% under goes
    # a band we made round "في حدود X" keeps its wider slack
    kept, _ = agent._keep_budget([P(19999, "x"), P(29000, "y")], 21000, 31500)
    assert [p.price for p in kept] == [19999, 29000]


def test_ranked_list_leads_with_the_first_card():
    picks = [P(20125, "Samsung Galaxy A17 5G 8GB - 256GB - Black", rank=3),
             P(29999, "Samsung Galaxy A56 5G 8GB 256GB", rank=0),
             P(26500, "Xiaomi Poco X7 Pro 12GB 512GB", rank=1, store="Amazon")]
    lead = agent._honest_summary("", picks)
    assert lead.startswith(agent.RANKED_LEAD) and "Samsung Galaxy A56 5G 8GB 256GB" in lead and "29,999" in lead
    assert "أرخص سعر" not in lead
    # match_cards rebuilds it from the cards actually sent
    d = {"summary": lead + " كلام تاني.", "results": [p.to_dict() for p in picks[2:]]}
    out = agent.match_cards(d)["summary"]
    assert "Poco X7 Pro" in out and "Galaxy A56" not in out and out.endswith("كلام تاني.")
    assert "دلوقتي" not in lead  # (an offer of our price pages was checked hours ago: its card says when)
    old = lead.replace("بسعر اتأكدنا منه من صفحة المتجر", "وكل الأسعار اتأكدنا منها من صفحة المتجر دلوقتي")
    assert agent._LEAD.match(old)  # (answers saved before)
    # an unranked list keeps the cheapest line
    assert agent._honest_summary("", [P(100, "a"), P(90, "b")]).startswith("أرخص سعر")


def test_best_compare(monkeypatch):
    picks = [P(29999, "Samsung Galaxy A56 5G 8GB 256GB", rank=0),
             P(28999, "Samsung Galaxy A56 5G 8GB 256GB Grey", rank=1, store="Amazon"),
             P(26500, "Xiaomi Poco X7 Pro 12GB 512GB", rank=2),
             P(17000, "Copy phone", rank=3)]
    picks[3].suspect = True
    asked = []

    async def fake_ask(prompt, **kw):
        asked.append(prompt)
        return {"rows": [["المعالج", "Exynos 1580", "Dimensity 8400"], ["السعر", "29999 جنيه", "26500 جنيه"],
                         ["الكاميرا", "50MP OIS"]], "pick": "لو بتلعب خد Poco X7 Pro"}
    monkeypatch.setattr(agent.llm, "ask_json", fake_ask)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    got = asyncio.run(agent.best_compare(picks, {"request": "أحسن موبايل"}))
    assert got["urls"] == [picks[1].url, picks[2].url]  # one column per model (its cheapest), no doubtful offer
    assert got["rows"] == [["المعالج", "Exynos 1580", "Dimensity 8400"], ["الكاميرا", "50MP OIS", "؟"]]  # no prices
    assert "Poco" in got["pick"] and "Copy" not in asked[0]
    assert asyncio.run(agent.best_compare(picks[:2], {})) is None  # one model: nothing to compare


def test_compare_from_the_cards_when_no_model_answers(monkeypatch):
    picks = [P(24769, "Xiaomi Redmi Note 15 Pro , 256 GB , 12 GB , 5G , Dual-SIM - Black", rank=0),
             P(25999, "Samsung Galaxy A56 5G 8GB RAM 1TB", rank=1)]
    picks[0].note = "قيمة عالية في الفئة دي"

    async def fail(prompt, **kw):
        raise TimeoutError
    monkeypatch.setattr(agent.llm, "ask_json", fail)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    got = asyncio.run(agent.best_compare(picks, {}))
    assert got["rows"][0] == ["الرام والمساحة", "8 جيجا رام / 1 تيرا", "12 جيجا رام / 256 جيجا"]
    assert got["rows"][1] == ["ليه يناسبك", "؟", "قيمة عالية في الفئة دي"] and got["pick"] == ""

    async def other_shape(prompt, **kw):
        return {"table": {"rows": [{"name": "المعالج", "cells": ["Snapdragon 7s Gen 4", "Exynos 1580"]}]}}
    monkeypatch.setattr(agent.llm, "ask_json", other_shape)
    assert asyncio.run(agent.best_compare(picks, {}))["rows"] == [["المعالج", "Snapdragon 7s Gen 4", "Exynos 1580"]]


def test_one_column_per_model_and_each_named_model_searched(monkeypatch):
    picks = [P(25999, "Samsung جالاكسي A56 – 8 جيجابايت رام – 256 جيجابايت", rank=0),
             P(32223, "سامسونج جالكسي A56 ، سعة 256 جيجا بايت ، رام 12", rank=1),
             P(24769, "Xiaomi Redmi Note 15 Pro , 256 GB , 12 GB , 5G", rank=2)]

    async def fake_ask(prompt, **kw):
        return {"rows": [["المعالج", "Exynos 1580", "Dimensity 7400"]]}
    monkeypatch.setattr(agent.llm, "ask_json", fake_ask)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    got = asyncio.run(agent.best_compare(picks, {}))
    assert got["urls"] == [picks[0].url, picks[2].url]
    plan = {"action": "search", "request": "موبايل", "product": {"kind": "smartphone"},
            "web_queries": ["سعر سامسونج A56 في مصر"],
            "suggested_products": ["Samsung Galaxy A56 5G", "Xiaomi Poco X7 Pro", "Honor 200"]}
    agent._best_request(plan, "رشحلي احسن موبايل من 20 الف لحد 40 الف")
    assert "Xiaomi Poco X7 Pro" in plan["web_queries"]  # (up to MAX_WEB_QUERIES)


def test_comparison_orders_the_list_strongest_first(monkeypatch):
    picks = [P(22048, "Samsung Galaxy A35 , 128 GB , 8 GB , 5G", rank=0),
             P(22500, "Samsung Galaxy A35 , 256 GB , 8 GB , 5G", rank=1),
             P(24769, "Xiaomi Redmi Note 15 Pro , 256 GB , 12 GB , 5G", rank=2),
             P(38800, "Xiaomi 17T Dual Sim 5G 12GB / 256GB", rank=3)]

    async def fake_ask(prompt, **kw):
        assert kw.get("prefer") == "strong" and "\n1. Xiaomi 17T" in prompt
        return {"order": [2, 1, 3], "rows": [["المعالج", "Dimensity 7400", "Dimensity 8500", "Exynos 1380"]],
                "pick": "خد 17T لو عايز الأقوى"}
    monkeypatch.setattr(agent.llm, "ask_json", fake_ask)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    got = asyncio.run(agent.best_compare(picks, {}))
    assert got["urls"] == [picks[2].url, picks[3].url, picks[0].url]
    assert got["rows"] == [["المعالج", "Dimensity 7400", "Dimensity 8500", "Exynos 1380"]]
    ordered = agent._show_order(picks)
    assert [p.price for p in ordered] == [24769, 38800, 22048, 22500]  # the model's order, one offer of each first
    assert "Redmi Note 15 Pro" in agent._honest_summary("", ordered)


def test_the_judges_omissions_dont_hide_strong_phones():
    """Live 2026-12-23: a Xiaomi 17T first in one answer and turned down by the judge in the next, same request."""
    from app import agent
    plan = {"wants_best": True, "product": {"kind": "smartphone"}, "max_price": 40000, "min_price": 20000}
    for raw in ("عايز أحسن موبايل من 20 لـ 40 ألف جنيه", "أحسن موبايل للتصوير من 20 ل 40 ألف", "best phone from 20000 to 40000"):
        assert agent._best_class({**plan, "request": raw}, raw) == 24000, raw
    for raw in ("أحسن موبايل مش سامسونج من 20 ل 40 الف", "احسن موبايل 5G من 20 ل 40 الف", "احسن موبايل ببطارية كبيرة تحت 40 الف"):
        assert agent._best_class({**plan, "request": raw}, raw) is None, raw
    raw = "أحسن موبايل من 20 ل 40 ألف"
    assert agent._best_class({**plan, "request": raw, "wants_best": False}, raw) is None
    assert agent._best_class({**plan, "request": raw, "product": {"kind": "laptop"}}, "أحسن لابتوب من 20 ل 40 ألف") is None

    def P(price, title, **kw):
        return agent.Product("Jumia", title, price, f"https://www.jumia.com.eg/p-{price}.html", **{"trusted": True, **kw})
    t17, low = P(38800, "Xiaomi 17T 5G 256GB"), P(20500, "Oppo A6 256GB")
    case, used = P(25000, "Silicone case for Samsung Galaxy S26"), P(30000, "Samsung Galaxy S23 256GB", condition="used")
    odd = P(31000, "Samsung Galaxy A57 256GB", trusted=False, trust_score=60)
    token = agent.SHOWN.set(agent.Shown("", {"phone"}, False, best_from=24000))
    try:
        agent._note_refused([t17, low, case, used, odd])
        assert agent._vid(t17) not in agent.SHOWN.get().refused
        assert {agent._vid(p) for p in (low, case, used, odd)} <= agent.SHOWN.get().refused
        agent.SHOWN.get().changed("")
        agent._note_refused([t17])
        assert agent._vid(t17) in agent.SHOWN.get().refused
    finally:
        agent.SHOWN.reset(token)
