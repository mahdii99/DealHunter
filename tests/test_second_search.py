"""Outside review 2026-12-07: a second search in the same chat ("حلة ضغط 6 لتر" after "دمبل 10 كيلو") searched the
old product again when no model read the chat; with the models busy the answer said "0 fit" for offers no model
looked at; and a preview said "0 matches" for 4 offers that turned into 10 matches in the answer."""
import asyncio

from app import agent, db, main
from app.models import Product
from app.query import another_product
from tests.test_model_and_budget_kind import _judge_off


def test_another_product_is_searched_alone_an_addition_is_not():
    assert another_product("حلة ضغط 6 لتر", "دمبل 10 كيلو")
    assert another_product("دمبل 10 كيلو", "حلة ضغط 6 لتر")
    assert another_product("ثلاجة", "غسالة توشيبا")
    assert another_product("تيشيرت رجالي قطن أسود مقاس L", "Samsung Galaxy A17 5G")
    for added, earlier in [("بس يكون خفيف", "دمبل 10 كيلو"), ("اللون الاسود", "موبايل سامسونج"),
                           ("مقاس اكبر شوية", "تيشيرت قطن"), ("مش بيسيب لمعان", "كريم مرطب للبشرة الدهنية"),
                           ("غسالة 7 كيلو", "غسالة توشيبا"), ("سامسونج بس", "ثلاجة"), ("11 و 13", "غسالة"),
                           ("وبيكون ضمان سنتين", "ثلاجة"), ("نو فروست", "ثلاجة 16 قدم"), ("عايزه لون تاني", "جاكيت")]:
        assert not another_product(added, earlier), added


def test_a_preview_with_only_alternatives_gives_no_verdict_yet():
    alt = Product("Amazon", "Samsung Galaxy A16 128GB", 9000, "https://amazon.eg/a16", alternative=True, other_model=True)
    lead = agent._honest_summary("", [alt], pending=True)
    assert lead.startswith("لسه بنراجع") and "مفيش تطابق" not in lead
    assert agent._honest_summary("", [alt]).startswith("مفيش تطابق مؤكد")
    # the lead is made again from the cards actually sent, and stays a preview's
    d = agent.match_cards({"summary": lead, "results": [alt.to_dict()]})
    assert d["summary"].startswith("لسه بنراجع")


def test_judge_busy_with_nothing_picked_says_we_could_not_review(monkeypatch):
    _judge_off(monkeypatch)
    raw = "حلة ضغط 6 لتر"
    odd = Product("Jumia", "Kitchen Item 22", 500, "https://www.jumia.com.eg/odd.html")

    async def found(queries, seed=None, famous=None, want="", named=None):
        return [Product(**odd.to_dict())], {}

    async def checked(picks, options="", patient=False, quick=False, use_llm=True, on_checked=None, **kw):
        return list(picks), [], 0
    monkeypatch.setattr(agent, "_web_find", found)
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "_index_offers", lambda plan, minp=None, maxp=None: [])
    monkeypatch.setattr(agent, "_catalog_offers", lambda queries, codes, plan=None: [])
    plan = {"action": "search", "request": raw, "simple": True, "web_queries": [raw]}
    out = asyncio.run(agent.run(raw, plan=plan))
    assert out["results"] == []
    assert out["review_failed"]
    assert out["summary"] == agent.REVIEW_FAILED


def test_no_review_now_shows_the_same_request_answered_before(monkeypatch):
    before = {"results": [{"title": "Tefal Pressure Cooker 6L", "price": 2500, "store": "B.TECH",
                           "url": "https://btech.com/tefal"}], "summary": "old"}
    monkeypatch.setattr(main, "DEMO", False)
    monkeypatch.setattr(db, "cached_search_at", lambda key, age: (1_700_000_000.0, before))

    async def recheck(payload):
        return {**payload, "results": payload["results"]}
    monkeypatch.setattr(agent, "recheck", recheck)
    failed = {"results": [], "review_failed": True, "summary": agent.REVIEW_FAILED, "suggestions": ["x"]}
    out = asyncio.run(main._older_answer(failed, "eg:key"))
    assert out["older_from"] == 1_700_000_000.0 and out["results"][0]["store"] == "B.TECH"
    assert out["summary"].startswith(agent.REVIEW_FAILED) and agent.OLDER_NOTE in out["summary"]
    assert out["suggestions"] == []
    # a reviewed answer, or one with offers, is left as it is
    ok = {"results": [{"title": "a"}], "review_failed": True}
    assert asyncio.run(main._older_answer(ok, "eg:key")) is ok
    assert asyncio.run(main._older_answer({"results": []}, "eg:key")) == {"results": []}

    # nothing saved before (or its offers gone now): the honest "couldn't review" answer stays
    monkeypatch.setattr(db, "cached_search_at", lambda key, age: None)
    assert asyncio.run(main._older_answer(failed, "eg:key")) is failed
