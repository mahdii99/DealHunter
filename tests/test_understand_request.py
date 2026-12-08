"""Understanding what the shopper really needs (mahdy, 2026-12-02: "not the cheapest thing, what they actually need"):
a set of kinds is searched kind by kind and shown in turns, a need or a gift is shown best fit first, an alternative
is always the kind of product asked for, and with no model an open request is asked about, not searched raw."""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app import agent, db, llm, main, websearch
from app.models import Product


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield
    db.close()


def test_a_set_needs_two_kinds_or_more():
    assert agent.set_kinds({"kinds": ["Necktie", "pocket square", "necktie", "leather belt", "cufflinks", "socks"]}) \
        == ["necktie", "pocket square", "leather belt", "cufflinks"]
    assert agent.set_kinds({"kinds": ["car cover"]}) == []
    assert agent.set_kinds({"kinds": None}) == [] and agent.set_kinds({}) == []
    assert agent.fit_order({"kinds": ["tie", "belt"]}) and agent.fit_order({"need_based": True})
    assert not agent.fit_order({"product": {"kind": "smartphone", "model": "A15"}})


def _p(title, price, rank=None, kind=None, store="Amazon.eg"):
    return Product(store, title, price, f"https://{store.lower()}/{title.replace(' ', '-')}", fit_rank=rank, kind=kind)


def test_a_set_shows_its_kinds_in_turns_best_fit_first():
    picks = [_p("Silk tie navy", 450, 0, "necktie"), _p("Wool tie", 300, 1, "necktie"),
             _p("Leather belt", 700, 2, "leather belt"), _p("Pocket square", 150, 3, "pocket square"),
             _p("Tie clip", 90)]  # shown before the judge: no rank, after the ranked ones
    alt = _p("Bow tie", 80)
    alt.alternative = True
    got = [p.title for p in agent._show_order(picks + [alt])]
    assert got == ["Silk tie navy", "Leather belt", "Pocket square", "Wool tie", "Tie clip", "Bow tie"]
    # one product asked for, no ranks: cheapest first as always
    assert [p.price for p in agent._show_order([_p("a", 300), _p("b", 100)])] == [100, 300]


def _judge(monkeypatch, verdict, plan):
    async def fake_ask(prompt, **kw):
        fake_ask.prompt = prompt
        return verdict
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    items = [_p("Hyundai leather keychain", 175, store="Jumia"), _p("Rust paint for cars", 300, store="Jumia"),
             _p("Car cover sedan waterproof", 900, store="Jumia")]
    for p in items:
        p.trusted, p.trust_score = True, 100
    _, picks, *_ = asyncio.run(agent._judge(items, plan, "غطا عربية مرسيدس 82", None, None, [], []))
    return picks, fake_ask.prompt


def test_an_alternative_is_always_the_kind_asked_for(monkeypatch):
    plan = {"requirements": [], "product": {"kind": "car cover"}}
    picks, prompt = _judge(monkeypatch, {"matches": [], "alternatives": [
        {"id": 0, "note": "x"}, {"id": 1, "note": "x", "same_kind": False}, {"id": 2, "note": "x", "same_kind": True}]},
        plan)
    assert [p.title for p in picks] == ["Car cover sedan waterproof"] and picks[0].alternative
    assert "Another kind of product is never an alternative" in prompt


def test_a_need_keeps_the_judges_order_and_the_kinds(monkeypatch):
    plan = {"requirements": [], "need_based": True, "kinds": ["car cover", "keychain"]}
    picks, prompt = _judge(monkeypatch, {"matches": [
        {"id": 2, "sure": True, "kind": "Car Cover"}, {"id": 0, "sure": True, "kind": "keychain"}]}, plan)
    assert [(p.fit_rank, p.kind) for p in picks] == [(0, "car cover"), (1, "keychain")]
    assert 'SET of different kinds, or didn\'t say which of these kinds they want: ["car cover", "keychain"]' in prompt
    assert [p.price for p in agent._show_order(picks)] == [900, 175]  # best fit first, not cheapest


def test_a_set_is_searched_kind_by_kind(monkeypatch):
    searched = []

    async def fake_find(queries, seed=None, famous=None, **kw):
        searched.extend(queries)
        return [], {}

    async def fake_ask(prompt, **kw):
        raise AssertionError("no plan check for a set: " + prompt[:60])
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(agent, "_web_find", fake_find)
    plan = {"action": "search", "request": "اكسسوارات لبدلة كحلي", "kinds": ["necktie", "pocket square", "belt",
                                                                          "cufflinks"],
            "web_queries": ["كرافتة كحلي", "منديل جيب بدلة", "حزام جلد رجالي", "زراير قميص كبك"], "queries": ["tie"]}
    try:
        asyncio.run(agent.run("اكسسوارات لبدلة كحلي", plan=plan))
    except Exception:
        pass  # (what happens after the search isn't this test's business)
    assert "زراير قميص كبك" in searched  # all four kinds, not the usual cap of three


@pytest.mark.parametrize("text, open_", [
    ("اختي فرحها قرب وعايز اجيبلها هديه حلوه بس مش عارف اجيب ايه", True),
    ("رشحلي اكسسوارات لبدله كحلي", True),
    ("هدية لاخويا في حدود 2000", True),
    ("عايز ساعة هدية لاختي", False),  # names the product
    ("رشحلي موبايل في حدود 10 الاف", False),
    ("ثلاجة توشيبا 14 قدم", False),
    ("عايز غطا عربيه ينفع لعربيه مرسيدس موديل 82", False),
])
def test_an_open_request_names_no_product(text, open_):
    assert agent.open_request(text) is open_


def _no_model(monkeypatch):
    async def free_later():
        return 900.0

    async def no_model(*a, **kw):
        raise llm.LLMError(details="every model is resting")

    async def nothing(*a, **kw):
        return [], {}
    db.save_catalog([{"url": "https://www.jumia.com.eg/necklace.html", "store": "Jumia",
                      "title": "سلسله بنت ابوها هدية عيد الحب", "price": 200}], "EG", "gifts")
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "free_in", free_later)
    monkeypatch.setattr(llm, "ask_json", no_model)
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(agent, "_store_search", nothing)
    monkeypatch.setattr(main, "DAILY_LIMIT", 0)


def test_with_no_model_an_open_request_is_asked_about_not_searched_raw(monkeypatch):
    _no_model(monkeypatch)
    c = TestClient(main.app)
    gift = "اختي فرحها قرب وعايز اجيبلها هديه حلوه بس مش عارف اجيب ايه"
    d = c.post("/api/chat", json={"messages": [{"role": "user", "text": gift}]}).json()
    assert d["action"] == "ask" and d["outage"] and d["results"] == [] and d["options"] == []
    assert "اكتبلي نوع الحاجة" in d["question"] and "كمان 15 دقيقة" in d["question"]


def test_the_product_named_after_an_open_request_is_searched_alone(monkeypatch):
    _no_model(monkeypatch)
    seen = []

    async def rules(request, note):
        seen.append(request)
        return {"results": [], "summary": "", "candidates_checked": 0}
    monkeypatch.setattr(agent, "run_rules", rules)
    TestClient(main.app).post("/api/chat", json={"messages": [
        {"role": "user", "text": "اختي فرحها قرب وعايز اجيبلها هديه بس مش عارف اجيب ايه"},
        {"role": "assistant", "text": "اكتبلي نوع الحاجة"}, {"role": "user", "text": "برفان حريمي"}]})
    assert seen == ["برفان حريمي"]


def test_a_set_judged_by_no_model_still_shows_its_kinds(monkeypatch):
    async def busy(prompt, **kw):
        raise llm.LLMError(details="busy")
    monkeypatch.setattr(llm, "ask_json", busy)
    items = [_p("Classic Navy Silk Necktie for Men", 450), _p("Men Formal Leather Belt Black", 600),
             _p("Kitchen knife set", 300)]
    for p in items:
        p.trusted, p.trust_score = True, 100
    plan = {"requirements": [], "need_based": True, "kinds": ["necktie", "leather belt"],
            "suggested_products": ["Men formal leather belt (black)"]}
    _, picks, *_ = asyncio.run(agent._judge(items, plan, "اكسسوارات لبدلة كحلي", None, None, [],
                                            ["كرافتة رجالي كلاسيك", "حزام جلد رجالي"]))
    assert sorted(p.price for p in picks) == [450, 600] and all(p.unconfirmed for p in picks)


def test_a_sets_cheap_kind_is_not_taken_for_a_wrong_price():
    picks = [_p("Navy tie", 150, 0, "necktie"), _p("Silk tie", 180, 1, "necktie"),
             _p("Tie gift set with cufflinks", 1800, 2, "tie set"), _p("Leather belt", 600, 3, "belt")]
    groups: dict = {}
    for p in picks:
        groups.setdefault(p.kind, []).append(p)
    for g in groups.values():
        agent._flag_price_outliers(g)
    assert sum(len(g) for g in groups.values()) == 4
    whole = list(picks)
    agent._flag_price_outliers(whole, 1800)  # what one typical price for the whole set would do
    assert len(whole) < 4
