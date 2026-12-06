"""Outside review 2026-12-03/04: "Samsung Galaxy A15 128GB" checked 39 products and showed 0 with two chips about
results that weren't there, while the free models were busy; "لابتوب تحت 20000 جنيه" showed a 197 EGP folding laptop
table as the cheapest checked laptop. The model, its storage, a checked price and stock are hard conditions; with no
exact match the answer says so and shows checked alternatives apart (the same model in another storage first); a
request with a budget never shows another kind of product or an accessory, in the previews or in the answer."""
import asyncio
import json

from app import agent, choices, db, llm, websearch
from app.models import Product
from app.query import english_words, is_accessory, why_not

A15 = "سامسونج جالاكسي A15 128 جيجا"


def _judge_off(monkeypatch):
    async def busy(prompt, **kw):
        raise llm.LLMError(details="every free model is resting (test)")
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", busy)
    monkeypatch.setattr(websearch, "available", lambda: True)

    async def no_widen(*a, **kw):
        return [], [], 0, 0
    monkeypatch.setattr(agent, "_widen", no_widen)


def test_another_storage_of_the_model_is_known_as_such():
    eng = english_words(A15)
    assert agent._storage_alternative("Samsung Galaxy A15 64GB 4GB RAM Black", eng) == "64GB"
    assert agent._storage_alternative("سامسونج جالاكسي A15، 256 جيجا، 8 جيجا رام", eng) == "256GB"
    assert agent._storage_alternative("Samsung Galaxy A15 128GB", eng) is None  # the one asked
    assert agent._storage_alternative("Samsung Galaxy A16 64GB", eng) is None  # another model
    assert agent._storage_alternative("Samsung Galaxy A15 64GB silicone case", eng) is None
    assert agent._storage_alternative("Samsung Galaxy A15 64GB", english_words("سامسونج A15")) is None  # none asked


def test_sold_out_storage_with_the_judge_off_shows_the_other_storage_apart(monkeypatch):
    """The reviewer's test: 128GB sold out, 64GB in stock, no model to judge."""
    _judge_off(monkeypatch)
    wanted = Product("B.TECH", "Samsung Galaxy A15 128GB 6GB RAM", 8999, "https://btech.com/en/a15-128")
    other_storage = Product("Jumia", "Samsung Galaxy A15 64GB 4GB RAM", 7499, "https://www.jumia.com.eg/a15-64.html")
    other_model = Product("Amazon.eg", "Samsung Galaxy A16 128GB", 9999, "https://www.amazon.eg/dp/B0A16A16A1")
    for p in (wanted, other_storage, other_model):
        p.trusted = True
    shown = []

    async def found(queries, seed=None, famous=None, want="", named=None):
        return [Product(**p.to_dict()) for p in (wanted, other_storage, other_model)], {}

    asked = []

    async def checked(picks, options="", patient=False, quick=False, use_llm=True, on_checked=None, **kw):
        asked.append((sorted(p.title for p in picks), options))
        live = [p for p in picks if "128GB" not in p.title or "A15" not in p.title]  # its page: sold out
        for p in live:
            p.verified = True
        return live, [], len(picks) - len(live)
    monkeypatch.setattr(agent, "_web_find", found)
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    token = agent.PARTIAL.set(shown.append)
    try:
        plan = {"action": "search", "request": A15, "simple": True, "model_codes": ["A15"],
                "pick_options": ["128GB"], "product": {"kind": "smartphone", "brand": "samsung", "model": "A15"},
                "web_queries": ["Samsung Galaxy A15 128GB"]}
        out = asyncio.run(agent.run(A15, plan=plan))
    finally:
        agent.PARTIAL.reset(token)
    titles = [r["title"] for r in out["results"]]
    assert "Samsung Galaxy A15 128GB 6GB RAM" not in titles  # sold out: never shown
    assert titles[0] == "Samsung Galaxy A15 64GB 4GB RAM"  # the nearest alternative first
    first = out["results"][0]
    assert first["alternative"] and first["other_size"] and not first["other_model"] and first["variant"] == "64GB"
    assert "64GB" in first["note"] and "128GB" in first["note"] and not first["best_deal"]
    assert all(r["alternative"] for r in out["results"])  # nothing reads as the 128GB asked for
    assert out["summary"].startswith("مفيش تطابق مؤكد للسعة اللي طلبتها")
    # another storage is checked for stock, not for the 128GB it isn't
    assert (["Samsung Galaxy A15 64GB 4GB RAM"], "") in asked
    assert not any(r["title"] == wanted.title for d in shown for r in d.get("results") or [])


def test_chips_about_results_go_when_the_answer_is_empty(monkeypatch):
    monkeypatch.setattr(choices, "backed", lambda need: 50)
    chips = ["قارن الرام", "أنهي أحسن؟", "سامسونج A16"]
    assert "قارن الرام" in choices.doable(chips, A15)
    assert choices.doable(chips, A15, empty=True) == ["سامسونج A16"]


def test_a_laptop_table_is_never_a_laptop():
    eng = english_words("لابتوب تحت 20000 جنيه")
    for title in ("Folding Laptop Table Adjustable Bed Desk", "ترابيزة لابتوب قابلة للطي", "Laptop Desk Tray"):
        assert is_accessory(title) and why_not(title, eng) == "accessory"
    assert why_not("Lenovo IdeaPad Slim 3 Core i5 Laptop 15.6 inch", eng) is None
    assert not is_accessory("Fresh Table Top Refrigerator 90 Liter")  # a fridge's kind, not furniture
    assert not is_accessory("Samsung 55 inch Smart TV with table stand")


def test_our_index_never_reads_a_laptop_table_as_a_laptop():
    rows = [{"url": "https://www.jumia.com.eg/laptop-table.html", "store": "Jumia",
             "title": "Folding Laptop Table Adjustable", "price": 197},
            {"url": "https://www.jumia.com.eg/ideapad.html", "store": "Jumia",
             "title": "Lenovo IdeaPad Slim 3 Core i5 Laptop", "price": 18999}]
    db.save_catalog(rows, "EG", "laptops")
    db.save_understood([(rows[0]["url"], json.dumps({"kind": "laptop table"}), "ترابيزة لابتوب"),
                        (rows[1]["url"], json.dumps({"kind": "laptop", "brand": "lenovo"}), "لابتوب")])
    got = agent._index_offers({"product": {"kind": "laptop"}}, None, 20000)
    assert [p.title for p in got] == ["Lenovo IdeaPad Slim 3 Core i5 Laptop"]


def test_laptop_under_budget_with_only_a_table_and_a_dear_laptop(monkeypatch):
    """The reviewer's test: candidates are a 197 EGP laptop table and a laptop over the budget, no model to judge.
    The answer says there's no laptop in the budget; the table is never shown, in a preview or in the answer."""
    _judge_off(monkeypatch)
    raw = "لابتوب تحت 20000 جنيه"
    table = Product("Jumia", "Folding Laptop Table Adjustable", 197, "https://www.jumia.com.eg/laptop-table-2.html")
    dear = Product("B.TECH", "Lenovo IdeaPad Slim 5 Core i7 Laptop", 25999, "https://btech.com/en/ideapad-5")
    shown = []

    async def found(queries, seed=None, famous=None, want="", named=None):
        return [Product(**p.to_dict()) for p in (table, dear)], {}

    async def checked(picks, options="", patient=False, quick=False, use_llm=True, on_checked=None, **kw):
        for p in picks:
            p.verified = True
        if on_checked:
            on_checked(list(picks))
        return list(picks), [], 0
    monkeypatch.setattr(agent, "_web_find", found)
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    # whatever let the table through to the first offers (live: our index read it as a "laptop")
    monkeypatch.setattr(agent, "_index_offers", lambda plan, minp=None, maxp=None: [Product(**table.to_dict())])
    monkeypatch.setattr(agent, "_catalog_offers", lambda queries, codes, plan=None: [])
    token = agent.PARTIAL.set(shown.append)
    try:
        plan = {"action": "search", "request": raw, "simple": True, "product": {"kind": "laptop"},
                "max_price": 20000, "budget_kind": "under", "web_queries": ["لابتوب"]}
        out = asyncio.run(agent.run(raw, plan=plan))
    finally:
        agent.PARTIAL.reset(token)
    assert out["results"] == []
    assert out["max_price"] == 20000
    assert out["summary"].startswith("مالقيناش عرض مناسب لطلبك في ميزانيتك (لحد 20,000 ج.م)")
    assert not any("Table" in r["title"] for d in shown for r in d.get("results") or [])


def test_a_preview_never_shows_another_kind_or_an_accessory(monkeypatch):
    seen = agent.Shown(english_words("لابتوب تحت 20000"), **agent._kind_gate({"product": {"kind": "laptop"}},
                                                                           "لابتوب تحت 20000"))
    data = seen.note({"results": [
        {"title": "Folding Laptop Table", "price": 197, "url": "https://x.example/table"},
        {"title": "Samsung 55 inch Smart TV", "price": 15000, "url": "https://x.example/tv"},
        {"title": "HP 15 Core i5 Laptop", "price": 19000, "url": "https://x.example/hp"}]})
    assert [r["title"] for r in data["results"]] == ["HP 15 Core i5 Laptop"]
    # a request for the accessory itself, and a set of kinds the judge reads, aren't gated that way
    assert not agent.Shown("", **agent._kind_gate({}, "ترابيزة لابتوب")).unfit("Folding Laptop Table")
    assert agent._kind_gate({"kinds": ["tie", "cufflinks"]}, "اكسسوارات لبدلة") == {"kinds": set(), "parts_ok": True}
