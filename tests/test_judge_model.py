"""The small learned judge (app/judgemodel.py): lessons from the LLM judge's verdicts, facts, shadow agreement."""
import asyncio
import json

import pytest

from app import agent, db, judgemodel, llm
from app.models import Product


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(judgemodel, "ENABLED", True)
    monkeypatch.setattr(judgemodel, "_weights", {})
    yield
    db.close()


CTX = judgemodel.context("موبايل سامسونج A56 256 جيجا", {"request": "Samsung Galaxy A56 256GB",
                                                          "requirements": ["256GB"], "avoid": ["used"]},
                         ["SM-A566"], [25999, 24999, 450, 26999])


def _cand(title, price, trust=70, link="/p/x"):
    return {"store": "s", "trusted": False, "trust": trust, "condition": "", "price": price, "discount": 0,
            "title": title, "link": link}


def test_facts_describe_any_offer_by_plain_signs():
    phone = judgemodel.facts(_cand("Samsung Galaxy A56 5G 256GB Black", 25999), CTX)
    case = judgemodel.facts(_cand("Silicone Case Cover for Samsung Galaxy A56", 450), CTX)
    other = judgemodel.facts(_cand("Samsung Galaxy A36 5G 256GB", 17999), CTX)
    used = judgemodel.facts(_cand("Samsung Galaxy A56 256GB used like new", 18000), CTX)
    assert phone["eng_share"] > 0.6 and phone["accessory"] == 0 and phone["other_model"] == 0
    assert case["accessory"] == 1 and case["far_below"] == 1
    assert other["other_model"] == 1
    assert used["used"] == 1


def test_shadow_counts_how_often_it_agrees_with_the_llm(monkeypatch):
    monkeypatch.setattr(judgemodel, "_weights", {"bias": 3.0, "accessory": -8.0, "other_model": -8.0})
    cands = [_cand("Samsung Galaxy A56 5G 256GB", 25999), _cand("Case for Samsung Galaxy A56", 450),
             _cand("Samsung Galaxy A36 256GB", 17999)]
    got = judgemodel.shadow(cands, CTX, [True, False, True])
    assert got == {"n": 3, "agree": 2, "sure": 3, "sure_agree": 2, "sure_no_but_fit": 1}


def test_every_llm_judge_call_becomes_lessons(monkeypatch):
    picks = [Product("B.TECH", "Samsung Galaxy A56 5G 256GB", 25999, "https://btech.com/p/a56", trust_score=90),
             Product("Shop", "Case for Samsung Galaxy A56", 450, "https://shop.example/p/case", trust_score=60)]

    async def fake_ask(prompt, step="other", **kw):
        line = next(x for x in prompt.splitlines() if "5G 256GB" in x and x[:1].isdigit())
        return {"matches": [{"id": int(line.split(".")[0]), "sure": True, "note": "ok"}], "summary": "s"}
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    plan = {"action": "search", "request": "Samsung Galaxy A56 256GB"}
    agent.new_search()
    asyncio.run(agent._judge(picks, plan, "سامسونج A56", None, None, [], []))
    rows = db.judge_examples()
    assert sorted((json.loads(r["candidate"])["title"], r["fit"]) for r in rows) == [
        ("Case for Samsung Galaxy A56", 0), ("Samsung Galaxy A56 5G 256GB", 1)]
    assert json.loads(rows[0]["context"])["raw"] == "سامسونج A56"
    assert agent.judge_shadow() == []  # no weights yet: nothing judged beside it
