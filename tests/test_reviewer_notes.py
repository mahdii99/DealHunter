"""Outside review 2026-12-15: a need search showed a keypad phone as the cheapest choice and gave a battery the cards
contradicted, an English request got an Arabic answer, a B.TECH card named White opened the blue headphones, and
counts read "3 عرض" / "5 مناسب"."""
import asyncio
import time
from pathlib import Path

import pytest

from app import agent, answer_lang, db, extract, llm
from app.models import Product
from app.utils import count_ar


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    answer_lang._SEEN.clear()
    yield
    db.close()


# ---- Arabic counts ----

def test_arabic_counts_take_the_form_of_their_number():
    assert count_ar(1, "عرض") == "عرض واحد"
    assert count_ar(2, "عرض") == "عرضين"
    assert count_ar(3, "عرض") == "3 عروض"
    assert count_ar(10, "منتج") == "10 منتجات"
    assert count_ar(11, "عرض") == "11 عرض"
    assert count_ar(5, "مناسب") == "5 مناسبين"
    assert count_ar(0, "عرض") == "0 عروض"


def test_the_page_and_the_app_count_in_arabic_the_same_way():
    page = Path("static/index.html").read_text(encoding="utf-8")
    assert "const nAr = " in page and "${d.count} مناسب`" not in page and "عرض، ولسه بنراجع" not in page
    app = Path("mobile/lib/screens/search.dart").read_text(encoding="utf-8")
    assert "countAr(" in app and "${arNum(all.length)} عرض" not in app


def test_googles_button_follows_the_page_language():
    page = Path("static/index.html").read_text(encoding="utf-8")
    start = page.index("function applyLang()")
    assert "drawGoogle()" in page[start:page.index("\n}", start)]
    assert "gsi/client?hl=" in page


# ---- the shopper's language ----

def test_english_answer_only_when_the_shopper_writes_english():
    assert answer_lang.wants_english("phone with a big battery under 10000")
    assert answer_lang.wants_english("jbl tune 520bt headphones", "en")  # the site in English
    assert not answer_lang.wants_english("iphone 15 pro max")  # a product's name alone: the site's Arabic
    assert not answer_lang.wants_english("موبايل ببطارية كبيرة", "en")  # Arabic words: Arabic
    assert not answer_lang.wants_english("samsung a55 under 20000", "ar")


def test_an_english_answer_has_every_line_in_english(monkeypatch):
    asked = []

    async def model(prompt, **kw):
        asked.append(kw.get("step"))
        lines = [ln.split(". ", 1)[1] for ln in prompt.splitlines() if ln[:1].isdigit() and ". " in ln]
        return {"t": [f"EN {i}" for i, _ in enumerate(lines, 1)]}
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", model)
    d = {"action": "search", "summary": "أرخص سعر اتأكدنا منه: 8,949 في Jumia.", "understood": "تمام، هدورلك.",
         "suggestions": ["أرخص منهم", "Samsung only"],
         "results": [{"title": "Realme C100i", "price": 8949, "url": "u", "note": "بطارية كبيرة."}]}
    out = asyncio.run(answer_lang.to_english(d))
    assert asked == ["english"]
    assert not any(answer_lang.ARABIC.search(x) for x in answer_lang._texts(out))
    assert out["suggestions"][1] == "Samsung only" and out["results"][0]["title"] == "Realme C100i"
    # the same lines again cost no model call
    asyncio.run(answer_lang.to_english(d))
    assert asked == ["english"]


def test_no_model_leaves_the_answer_as_it_was(monkeypatch):
    async def busy(prompt, **kw):
        raise llm.LLMError(details="busy")
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", busy)
    d = {"summary": "أرخص سعر", "results": []}
    assert asyncio.run(answer_lang.to_english(d))["summary"] == "أرخص سعر"


def test_previews_and_progress_show_no_arabic_to_an_english_shopper():
    d = answer_lang.without_arabic({"summary": "لسه بنراجع", "note": "دي أول عروض",
                                    "results": [{"title": "JBL", "price": 1, "url": "u", "note": "سماعة أصلية"}]})
    assert d["summary"] == "" and d["note"] == "" and d["results"][0]["note"] is None
    assert answer_lang.status("بفتح صفحة كل نتيجة (5)...").startswith("Opening")
    assert not answer_lang.ARABIC.search(answer_lang.status("أي سطر تاني"))


def test_the_page_and_the_more_stores_button_send_the_language():
    page = Path("static/index.html").read_text(encoding="utf-8")
    assert "run_id: run.id, lang}" in page and "currentRequest, lang, run_id: newId()}" in page


# ---- a card's name and its link ----

LISTING = """<html><body><script type="application/json">{"items": [
 {"name": "Jbl Tune 520BT Wireless On Ear Headphones , Black", "price": 3456, "sku": "blackSKU1"},
 {"name": "Jbl Tune 520BT Wireless On Ear Headphones , Blue", "price": 3456, "sku": "blueSKU22"},
 {"name": "Jbl Tune 520BT Wireless On Ear Headphones , White", "price": 2100, "sku": "whiteSKU3"}]}</script>
<a href="/en/p/jbl-black?sku=blackSKU1">Jbl Tune 520BT Wireless On Ear Headphones , Black</a>
<a href="/en/p/jbl-blue?sku=blueSKU22">Jbl Tune 520BT Wireless On Ear Headphones , Blue</a>
<a href="/en/p/jbl-white?sku=whiteSKU3">Jbl Tune 520BT Wireless On Ear Headphones , White</a>
</body></html>"""


def test_each_colour_gets_its_own_link_on_a_listing():
    got = {p.title.rsplit(" ", 1)[-1]: p.url for p in extract.extract_products(LISTING, "B.TECH", "https://btech.com/en/s?q=jbl")}
    assert got["White"].endswith("jbl-white?sku=whiteSKU3") and got["Blue"].endswith("jbl-blue?sku=blueSKU22")


def test_names_alike_and_no_address_give_no_link_rather_than_another_colours():
    anchors = [("/a", "jbl tune 520bt wireless on ear headphones , black and more"),
               ("/b", "jbl tune 520bt wireless on ear headphones , blue and more")]
    assert extract._own_anchor(anchors, "Jbl Tune 520BT Wireless On Ear Headphones , White", []) is None
    assert extract._own_anchor(anchors[:1], "Jbl Tune 520BT Wireless On Ear Headphones , White", []) == "/a"


def test_colours_a_name_gives():
    assert agent._colors_named("Jbl Tune 520BT , White") == {"white"}
    assert agent._colors_named("سماعة لون أسود") == {"black"}
    assert agent._colors_named("Galaxy A56 256GB") == set()


# ---- the answer's words match the cards ----

def test_a_battery_the_cards_contradict_is_not_said():
    title = "Realme C100i Dual SIM 4GB 64GB 5000mAh - Dawn Purple"
    d = {"results": [{"title": title, "price": 8949, "url": "u", "note": "بطارية 7000 مللي أمبير، اختيار ممتاز."}],
         "summary": "اخترتلك Realme C100i ببطارية 7000 مللي أمبير.",
         "suggested_products": ["Realme C100i (7000 mAh)", "Xiaomi Redmi 14C (6000 mAh)"]}
    out = agent.match_cards(d)
    assert "7000" not in (out["results"][0]["note"] or "") and "7000" not in out.get("summary", "")
    assert out["suggested_products"] == ["Realme C100i", "Xiaomi Redmi 14C (6000 mAh)"]


def test_a_spec_no_card_gives_stays():
    d = {"results": [{"title": "realme C100i 64GB Dawn Purple", "price": 8949, "url": "u",
                      "note": "بطارية 7000 مللي أمبير."}], "summary": "Realme C100i ببطارية 7000 مللي أمبير."}
    out = agent.match_cards(d)
    assert "7000" in out["results"][0]["note"] and "7000" in out["summary"]


# ---- a need isn't the cheapest of the kind ----

def _page(slug, name, price):
    at = time.time() - 3600
    offers = [{"title": name, "store": "Jumia", "url": f"https://jumia.com/{slug}", "price": price, "old_price": None,
               "image": "https://img.eg/a.jpg", "checked_at": at}]
    db.save_product_page(slug, "EG", name, "phones", name.split()[0], [o["url"] for o in offers], offers, at)


def test_a_need_shows_the_planners_picks_from_the_price_pages_not_the_cheapest():
    _page("nokia-105", "Nokia 105 Mobile dual sim", 1599)
    _page("realme-c100i", "Realme C100i 64GB", 8949)
    _page("tecno-spark-go-3", "Tecno Spark Go 3 64GB", 6799)
    plan = {"need_based": True, "product": {"kind": "smartphone"}, "max_price": 10000,
            "suggested_products": ["Realme C100i (7000 mAh)"]}
    shelf = agent.budget_shelf(plan, "موبايل ببطارية كبيرة تحت 10000", None, 10000)
    assert {p.title for p in shelf} >= {"Nokia 105 Mobile dual sim", "Realme C100i 64GB"}
    assert [p.title for p in agent.shelf_firsts(shelf, plan)] == ["Realme C100i 64GB"]
    # no pick of the planner's on our pages: what's worth the money in the budget, never a 1,599 phone
    no_picks = {**plan, "suggested_products": []}
    assert [p.title for p in agent.shelf_firsts(shelf, no_picks)] == ["Tecno Spark Go 3 64GB", "Realme C100i 64GB"]
    # a kind and a budget only (no need): all of them
    assert len(agent.shelf_firsts(shelf, {"product": {"kind": "smartphone"}})) == 3


def test_the_shelf_ranker_never_pads_a_need_with_what_it_left_out(monkeypatch):
    shelf = [Product(store="J", title=t, price=pr, url=f"u{i}") for i, (t, pr) in
             enumerate([("Nokia 105", 1599), ("Realme C100i", 8949), ("Tecno Spark Go 3", 6799)])]

    async def ranker(prompt, **kw):
        return {"order": [2], "why": {"2": "بطارية كبيرة"}}
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", ranker)
    assert [p.title for p in asyncio.run(agent.rank_shelf(shelf, "phone big battery", need=True))] == ["Realme C100i"]
    assert len(asyncio.run(agent.rank_shelf(shelf, "موبايل تحت 10000"))) == 3
