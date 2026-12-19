"""An offer already on the shopper's screen (checked on its own page) stays in the final answer unless it was proven
wrong since (live 2026-12-02: "عايز تلاجة كويسة في حدود 20 الف" showed a Beko fridge, then "0 مناسب"; earbuds at
832 and 999 shown, then an answer without them; "عايزها نو فروست" answered with a Defrost fridge)."""
import asyncio
import json
import time

import pytest

from app import agent, db, llm, websearch
from app.models import Product


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield
    db.close()


async def _checked(picks, options="", patient=False, quick=False, use_llm=True, **kw):
    for p in picks:
        p.verified = True
    return picks, [], 0


async def _nothing_found(queries, seed=None, famous=None, want="", named=None):
    return [], {}


def _searching(monkeypatch, judge, found=_nothing_found):
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(agent, "_web_find", found)
    monkeypatch.setattr(agent, "_judge", judge)
    monkeypatch.setattr(agent, "checked_only", _checked)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    monkeypatch.setattr(llm, "available", lambda: True)

    async def no_widen(*a, **kw):
        return [], [], 0, 0

    async def no_rank(prompt, **kw):
        raise llm.LLMError(details="busy")
    monkeypatch.setattr(agent, "_widen", no_widen)
    monkeypatch.setattr(llm, "ask_json", no_rank)


def _index(rows, kind, section):
    db.save_catalog(rows, "EG", section)
    db.save_understood([(r["url"], json.dumps({"kind": kind, "brand": r["title"].split()[0]}), kind) for r in rows])


def test_a_judge_that_failed_never_takes_away_what_was_shown(monkeypatch):
    """The index's fridge was shown; the judge then failed (every model busy): it proves nothing, the fridge stays
    and the answer never says 0."""
    _index([{"url": "https://btech.com/beko-400", "store": "B.TECH", "title": "Beko No Frost Refrigerator 400L",
             "price": 17999}], "refrigerator", "fridges")
    shown = []

    async def busy_judge(products, plan, raw, minp, maxp, codes, web_queries, vkey, known=None, info=None, **kw):
        if info is not None:
            info["failed"] = True
        return list(products), [], "الموديلات المجانية مشغولة دلوقتي", None, []
    _searching(monkeypatch, busy_judge)
    token = agent.PARTIAL.set(shown.append)
    try:
        plan = {"action": "search", "request": "عايز تلاجة كويسة في حدود 20 الف", "simple": True,
                "product": {"kind": "refrigerator"}, "min_price": 14000, "max_price": 23000, "budget_ok": True,
                "web_queries": ["تلاجة 20 الف"]}
        out = asyncio.run(agent.run("عايز تلاجة كويسة في حدود 20 الف", plan=plan))
    finally:
        agent.PARTIAL.reset(token)
    assert shown and shown[0]["results"][0]["price"] == 17999
    assert [r["price"] for r in out["results"]] == [17999]


def test_a_full_answer_keeps_the_cheaper_offers_shown_first(monkeypatch):
    """Earbuds: our price pages' 832 and 999 were shown; the judge then kept four other offers. The answer is those
    four and the two already shown, not four without them."""
    at = time.time() - 3600
    for slug, name, price, store in [("anker-r50i", "Anker Soundcore R50i Earbuds", 832, "Amazon"),
                                     ("redmi-buds-6-active", "Xiaomi Redmi Buds 6 Active", 999, "Jumia")]:
        offer = {"title": name, "store": store, "url": f"https://{store.lower()}.com/{slug}", "price": price,
                 "old_price": None, "image": "https://img.eg/a.jpg", "checked_at": at}
        db.save_product_page(slug, "EG", name, "headphones", name.split()[0], [offer["url"]], [offer], at)
    web = [Product("Store" + str(i), t, pr, f"https://shop{i}.com/p/{i}") for i, (t, pr) in enumerate(
        [("Anker Soundcore R50i NC Earbuds", 1055), ("JBL Wave Beam Earbuds", 1299), ("Joyroom JR-TL11 Earbuds", 700),
         ("Soundpeats Air4 Lite Earbuds", 1400)])]
    shown = []

    async def found(queries, seed=None, famous=None, want="", named=None):
        return list(web), {}

    async def judge(products, plan, raw, minp, maxp, codes, web_queries, vkey, known=None, **kw):
        # (the price pages' offers shown first are judged too now: this judge keeps them)
        keep = [p for p in products if p.url.startswith(("https://shop", "https://amazon", "https://jumia"))]
        agent._note_refused([p for p in products if p not in keep])
        return list(products), keep, "", None, []
    _searching(monkeypatch, judge, found)
    token = agent.PARTIAL.set(shown.append)
    try:
        plan = {"action": "search", "request": "سماعة بلوتوث كويسة تحت 1500 جنيه", "simple": True,
                "product": {"kind": "earbuds"}, "max_price": 1500, "budget_ok": True,
                "web_queries": ["سماعة بلوتوث 1500"]}
        out = asyncio.run(agent.run("سماعة بلوتوث كويسة تحت 1500 جنيه", plan=plan))
    finally:
        agent.PARTIAL.reset(token)
    assert shown and {832, 999} <= {r["price"] for r in shown[0]["results"]}
    assert {832, 999, 700, 1055, 1299, 1400} <= {r["price"] for r in out["results"]}


def test_shown_offers_proven_wrong_since_are_not_kept():
    seen = agent.Shown()
    token = agent.SHOWN.set(seen)
    try:
        offers = [{"store": "Jumia", "title": f"Phone {i}", "price": 1000.0 + i, "url": f"https://jumia.com.eg/p{i}.html"}
                  for i in range(4)]
        seen.note({"results": offers})
        agent._note_gone([Product(**offers[0])])     # its page, opened again: sold out
        agent._note_refused([Product(**offers[1])])  # the judge read it and turned it down
        kept = seen.keep([Product(**offers[2])], maxp=1002.5)  # already in the answer / over the budget
        assert [p.title for p in kept] == []
        assert [p.title for p in seen.keep([])] == ["Phone 2", "Phone 3"]
    finally:
        agent.SHOWN.reset(token)


def test_a_title_that_says_it_lacks_what_was_asked_is_never_shown(monkeypatch):
    """"عايزها نو فروست" after a fridge search: a Defrost fridge is neither shown first nor in the answer."""
    seen = agent.Shown(agent.english_words("تلاجة نو فروست في حدود 20 الف"))
    data = seen.note({"results": [
        {"store": "B.TECH", "title": "Beko Defrost Refrigerator 400L", "price": 17999.0, "url": "https://btech.com/d"},
        {"store": "B.TECH", "title": "Sharp No Frost Refrigerator 385L", "price": 18999.0, "url": "https://btech.com/n"}]})
    assert [r["title"] for r in data["results"]] == ["Sharp No Frost Refrigerator 385L"] and data["count"] == 1

    web = [Product("B.TECH", "Beko Defrost Refrigerator 400L", 17999, "https://btech.com/d"),
           Product("B.TECH", "Sharp NoFrost Refrigerator 385L", 18999, "https://btech.com/n")]

    async def found(queries, seed=None, famous=None, want="", named=None):
        return list(web), {}

    async def judge(products, plan, raw, minp, maxp, codes, web_queries, vkey, known=None, **kw):
        return list(products), list(products), "", None, []
    _searching(monkeypatch, judge, found)
    plan = {"action": "search", "request": "تلاجة نو فروست في حدود 20 الف", "simple": True,
            "product": {"kind": "refrigerator"}, "min_price": 14000, "max_price": 23000, "budget_ok": True,
            "requirements": ["نو فروست"], "web_queries": ["تلاجة نو فروست"]}
    out = asyncio.run(agent.run("عايزها نو فروست", plan=plan))
    assert [r["title"] for r in out["results"]] == ["Sharp NoFrost Refrigerator 385L"]


def test_the_price_lists_close_choices_are_the_answer_when_no_store_has_a_match(monkeypatch):
    """Live 2026-12-10, "لابتوب للمذاكرة تحت 20 ألف": the first judge named Jumia's renewed laptops as the closest
    choices (no new laptop under 20,000), they were held back until the web was searched, the web had no match, and
    the answer was 0 results."""
    _index([{"url": "https://www.jumia.com.eg/elitebook.html", "store": "Jumia", "price": 9540,
             "title": "Renewed HP EliteBook 840 G3 Laptop i5 8GB 256GB"}], "laptop", "laptops")

    async def judge(products, plan, raw, minp, maxp, codes, web_queries, vkey, known=None, info=None, **kw):
        picks = []
        for p in products:
            if "Renewed" in p.title and not known:
                p.alternative = True
                picks.append(p)
        return list(products), picks, "", None, []
    _searching(monkeypatch, judge)
    plan = {"action": "search", "request": "لابتوب للمذاكرة تحت 20 ألف", "simple": True,
            "product": {"kind": "laptop"}, "max_price": 20000, "budget_ok": True, "web_queries": ["لابتوب 20 الف"]}
    out = asyncio.run(agent.run("لابتوب للمذاكرة تحت 20 ألف", plan=plan))
    assert [(r["price"], r.get("alternative")) for r in out["results"]] == [(9540, True)]
