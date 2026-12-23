"""Beauty and personal-care requests (perfume, makeup, skin and hair care, hair tools), the products many shoppers buy
online most. Live 2026-11-27 with no model: "برفان لانكوم لافي ايبل 100 مل", "سيروم فيتامين سي للبشرة" and
"روج ميبلين سوبر ستاي" found nothing (the words weren't understood), "شامبو بانتين 400 مل" showed a Kamena kids
shampoo, and "مكواة شعر فيليبس" showed Philips steam irons for clothes."""
import asyncio
import json

import pytest

from app import agent, catalog, db, llm, trust
from app.query import (copy_or_tester, english_words, is_accessory, is_beauty, kinds_in, names_brand, other_gender,
                       parse_query, shows_size, wanted_sizes)
from app.stores.shopify import parse_suggest

P = agent.Product


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield
    db.close()


def _why(eng: str, *titles: str) -> list:
    return [agent._why_not(P("X", t, 100, f"https://x/{i}"), eng) for i, t in enumerate(titles)]


def test_beauty_requests_understood_by_words():
    assert english_words("برفان لانكوم لافي ايبل 100 مل") == "perfume lancome la vie est belle 100 ml"
    assert english_words("شامبو بانتين 400 مل") == "shampoo pantene 400 ml"
    assert english_words("روج ميبلين سوبر ستاي") == "lipstick maybelline superstay"
    assert english_words("مكواة شعر فيليبس") == "hair straightener philips"
    assert english_words("سيروم فيتامين سي للبشرة الدهنية") == "serum vitamin c oily skin"
    assert english_words("شامبو هيد اند شولدرز ضد القشرة") == "shampoo head-shoulders anti dandruff"
    assert english_words("كريم لوريال 50 جرام") == "cream loreal 50 gram"
    assert wanted_sizes(english_words("perfume 100ml")) == [("100", "ml")]


def test_millilitres_are_mah_only_for_batteries():
    assert parse_query("برفان 100 مللي").must_have == ["100ml"]
    assert parse_query("باور بانك 10 الاف مللي").must_have == ["10000mah"]
    assert "ml" not in english_words("باور بانك انكر 10000 مللي")


def test_sizes_in_ml_and_grams():
    assert shows_size("Lancome La Vie Est Belle EDP 100ml", "100", "ml")
    assert shows_size("شامبو بانتين 400 مل", "400", "ml")
    assert not shows_size("Lancome La Vie Est Belle EDP 100ml", "10", "ml")
    assert not shows_size("Eyeliner 10 ملم", "10", "ml")  # millimetres
    assert shows_size("Nivea Creme 50 g", "50", "gram") and not shows_size("Phone 50GB", "50", "gram")


def test_kinds_of_beauty_products():
    assert kinds_in("Pantene Pro-V Conditioner 360ml") == {"hair conditioner"}
    assert kinds_in("Sharp Split Air Conditioner 1.5 HP") == {"air conditioner"}  # not hair conditioner
    assert kinds_in("Sokany Rotating Curly Hair Iron 32mm") == {"hair straightener"}  # not a clothes iron
    assert kinds_in("Philips Steam Iron 2000 Watt") == {"iron"}
    assert kinds_in("Lancome Idole Eau de Parfum 50ml") == {"perfume"}


def test_brands_written_with_accents_and_symbols():
    assert names_brand("L’Oréal Paris Revitalift Serum 30ml", "loreal")
    assert names_brand("Head & Shoulders Classic Clean Shampoo", "head-shoulders")
    assert names_brand("La Roche-Posay Effaclar Duo+", "la-roche-posay")
    assert not names_brand("Kamena Kids Shampoo 400 ml", "pantene")


def test_skin_care_is_not_a_phone_skin():
    assert not is_accessory("Vitamin C Serum for all skin types 30ml")
    assert not is_accessory("Maybelline Fit Me Full Cover Concealer")
    assert not is_accessory("Makeup brush kit 12 pcs")
    assert not is_accessory("BaByliss hair dryer with diffuser and stand")
    assert is_accessory("iPhone 15 skins sticker wrap")
    assert is_accessory("Phone case for Samsung A15")


def test_what_live_searches_showed_is_left_out():
    assert _why("shampoo pantene 400 ml", "Kamena Kids Shampoo with Soft Scent - 400 ml",
                "Pantene Pro-V Shampoo Classic Care 400ml", "Pantene Shampoo 200ml") == ["brand", None, "size"]
    assert _why("hair straightener philips", "Philips 2000 Series Steam Iron , 2000 Watt",
                "Philips Hair Straightener BHS376 ThermoProtect") == ["kind", None]


def test_copies_testers_and_the_other_gender():
    eng = english_words("برفان لانكوم حريمي")
    assert _why(eng, "Lattafa perfume inspired by Lancome La Vie Est Belle", "Lancome Idole EDP Tester 50ml",
                "Lancome Hypnose Homme EDT for Men", "Lancome La Vie Est Belle EDP for Women 100ml") == \
        ["copy", "tester", "gender", None]
    assert copy_or_tester("Lancome Idole Tester", "perfume tester lancome") is None
    assert not other_gender("Dior Sauvage EDT for Men", "perfume dior men")
    assert not other_gender("Lattafa Oud unisex", "perfume women")


def test_store_titles_say_perfume_other_ways():
    # "Eau de Parfum" / "EDP" is the perfume the shopper wrote as "برفان"
    got = agent._fitting([P("Amazon.eg", "Lancome La Vie Est Belle Eau de Parfum 100ml", 5000, "https://a/1"),
                          P("Amazon.eg", "Lancome La Vie Est Belle EDP 50ml", 4000, "https://a/2")],
                         english_words("برفان لانكوم لافي ايبل"))
    assert len(got) == 2


def test_price_list_finds_beauty_products_by_their_arabic_words():
    db.save_catalog([
        {"url": "https://www.jumia.com.eg/lancome.html", "store": "Jumia", "price": 5200,
         "title": "Lancome La Vie Est Belle Eau De Parfum For Women - 100ml"},
        {"url": "https://www.jumia.com.eg/kamena.html", "store": "Jumia", "price": 74,
         "title": "Kamena Kids Shampoo with Soft Scent - 400 ml"},
        {"url": "https://www.jumia.com.eg/pantene.html", "store": "Jumia", "price": 150,
         "title": "Pantene Pro-V Shampoo Classic Care 400ml"},
    ], "EG", "perfumes")
    got = agent._shelf_offers("برفان لانكوم لافي ايبل 100 مل", "برفان لانكوم لافي ايبل 100 مل")
    assert [p.price for p in got] == [5200]
    got = [p for p in agent._shelf_offers("شامبو بانتين 400 مل", "شامبو بانتين 400 مل")
           if agent._why_not(p, english_words("شامبو بانتين 400 مل")) is None]
    assert [p.price for p in got] == [150]


def test_beauty_shops_searched_for_beauty_requests_only():
    assert is_beauty("perfume lancome") and is_beauty("hair dryer babyliss") and is_beauty("serum vitamin c")
    assert not is_beauty("tv samsung 55 inch") and not is_beauty("phone realme 12 pro")
    assert trust.is_known("https://sourcebeauty.com/products/x")
    assert "sourcebeauty.com" not in trust.FAMOUS_SITES  # not searched for phones


def test_shopify_search_answer_read_without_llm():
    text = json.dumps({"resources": {"results": {"products": [
        {"available": True, "title": "Glow Deep Serum", "vendor": "Beauty of Joseon", "price": "1020.00",
         "compare_at_price_max": "1200.00", "url": "/products/glow-deep-serum?_pos=1", "image": "https://cdn/x.png"},
        {"available": False, "title": "Sold out serum", "vendor": "X", "price": "300.00", "url": "/products/y"},
        {"title": "No price", "url": "/products/z", "price": ""}]}}})
    got = parse_suggest(text, "https://sourcebeauty.com/search/suggest.json?q=serum", "Source Beauty")
    assert [(p.title, p.price, p.old_price, p.url, p.in_stock) for p in got] == [
        ("Beauty of Joseon Glow Deep Serum", 1020.0, 1200.0, "https://sourcebeauty.com/products/glow-deep-serum", True),
        ("X Sold out serum", 300.0, None, "https://sourcebeauty.com/products/y", False)]
    assert parse_suggest("<html>", "https://x/search", "X") == []


def test_beauty_sections_in_our_price_list():
    for cat in ("perfumes", "makeup", "skincare", "haircare", "hair_tools"):
        assert cat in catalog.CATEGORIES and catalog.CATEGORIES[cat]["mixed"]


def test_a_perfumes_other_editions_are_other_products():
    # live 2026-11-27 with a model: "برفان لانكوم لافي ايبل 100 مل" also showed its Intensément, L'Elixir, Iris
    # Absolu and a refill bottle
    eng = english_words("برفان لانكوم لافي ايبل 100 مل")
    assert _why(eng, "Lancome la vie est belle - perfumes for women - eau de parfum, 100 ml",
                "LANCOME LAVIE EST BELLE EDP REFILL 100ML", "Lancôme La Vie Est Belle Iris Absolu EDP For Her 100ml",
                "La Vie Est Belle L'Elixir Recharge For Her EDP 100ml",
                "Lancome la vie est belle intensement for women 100ml") == [None, "edition", "edition", "brand",
                                                                             "edition"]
    assert agent._why_not(P("X", "Lancome La Vie Est Belle Intensement EDP 100ml", 1, "u"),
                          english_words("برفان لانكوم لافي ايبل intense 100 مل")) is None


def test_perfume_lines_concentrations_and_far_off_prices():
    # live 2026-12-02: "ديور سوفاج 100 مل" mixed Sauvage EDT, EDP and "Eau Sauvage" (another perfume), and one shop
    # asked 19,200 where the others asked 7,000-9,000
    from app.query import concentration
    assert [concentration(t) for t in ("Dior Sauvage Eau de Toilette", "Sauvage EDP 100ml", "Sauvage Parfum 100ml",
                                       "Eau de Cologne", "Dior Sauvage 100ml", "او دو بارفان")] == \
        ["edt", "edp", "parfum", "edc", None, "edp"]
    plan = {"queries": ["Dior Sauvage 100ml"], "product": {"kind": "perfume", "brand": "Dior"}}
    offers = [P("Jumia", "Dior Sauvage Eau de Toilette 100ml", 7360, "https://j/1"),
              P("Amazon.eg", "Dior Sauvage EDP 100ml", 8900, "https://a/1"),
              P("Amazon.eg", "Dior Eau Sauvage EDT 100ml", 6100, "https://a/2"),
              P("Shop", "Dior Sauvage Elixir 100ml", 12000, "https://s/1"),
              P("Shop", "Dior Sauvage EDT 60ml", 5200, "https://s/2")]
    got, note = agent._perfume_line_up(offers, "ديور سوفاج 100 مل", plan)
    assert [(p.price, p.variant) for p in got] == [(7360, "EDT"), (8900, "EDP")]
    assert "EDP" in note and "EDT" in note
    got, note = agent._perfume_line_up(offers, "ديور سوفاج او دو تواليت 100 مل", plan)
    assert [p.price for p in got] == [7360] and note == ""
    # not a perfume: nothing changes
    phones = [P("X", "Samsung Galaxy A15 128GB", 6000, "https://x/1")]
    assert agent._perfume_line_up(phones, "سامسونج A15", {"product": {"kind": "smartphone"}}) == (phones, "")

    edt = [P(s, "Dior Sauvage Eau de Toilette 100ml", pr, f"https://{s}/x") for s, pr in
           (("a", 7360), ("b", 7600), ("c", 8100), ("d", 19200))]
    edp = P("e", "Dior Sauvage Eau de Parfum 100ml", 9800, "https://e/x")
    agent._flag_price_outliers(edt + [edp])
    assert "أعلى بكتير" in (edt[3].note or "") and not edt[3].best_deal
    assert not any("أعلى" in (p.note or "") for p in edt[:3] + [edp])  # the EDP isn't compared with the EDTs


def test_answers_saved_before_get_the_perfume_check_too(monkeypatch):
    # live 2026-12-02: the same request served from the day's saved answer still showed "Eau Sauvage"
    async def checked(picks, options="", patient=False, quick=False, use_llm=True):
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    rows = [P("Jumia", "Dior Sauvage - For Men - EDT - 100ml", 7360, "https://j/1").to_dict(),
            P("Amazon.eg", "Dior eau sauvage eau de parfum for men, 100 ml", 8950, "https://a/1").to_dict(),
            P("jmaloo.com", "Dior Sauvage Eau de Parfum 100ml", 19200, "https://m/1").to_dict()]
    out = asyncio.run(agent.recheck({"query": "ديور سوفاج 100 مل", "queries": ["Dior Sauvage 100ml"],
                                     "results": rows, "summary": "دي العروض."}))
    assert [(r["price"], r["variant"]) for r in out["results"]] == [(7360, "EDT"), (19200, "EDP")]
    assert "EDT" in out["summary"] and "EDP" in out["summary"]


def test_perfume_with_no_concentration_named_shows_the_main_one_first():
    # live 2026-12-02 evening: "ديور سوفاج 100 مل" listed an EDP at 11,300 among the EDTs as if the same bottle,
    # one offer named no concentration, and Jumia's "Dior Sauvage - EDT" sits at an /eau-sauvage-edt-... link
    plan = {"queries": ["Dior Sauvage 100ml"], "product": {"kind": "perfume", "brand": "Dior"}}
    offers = [P("Jumia", "Dior Sauvage - For  Men - EDT - 100ml", 7360,
                "https://www.jumia.com.eg/ar/eau-sauvage-edt-for-men-100ml-dior-mpg41781.html"),
              P("Amazon.eg", "Dior sauvage f068524009 eau de toilette for men (100ml)", 8180, "https://www.amazon.eg/dp/B0177IZKUC"),
              P("Amazon.eg", "Sauvage by Dior for Men 100ml", 9480, "https://www.amazon.eg/dp/B08YLCRW1Z"),
              P("Amazon.eg", "Dior Sauvage EDT for Men 100ml", 9985, "https://www.amazon.eg/dp/B0923585ML"),
              P("Amazon.eg", "Sauvage by dior for men - edp 100 ml", 11300, "https://www.amazon.eg/dp/B079TQS99Q"),
              P("Bloom Pharmacy", "Dior Sauvage EDT For Men - 100ml", 11555,
                "https://www.bloompharmacy.com/products/dior-sauvage-edt-for-men-100ml")]
    for p in offers:
        p.best_deal = True
    got, note = agent._perfume_line_up(offers, "ديور سوفاج 100 مل", plan)
    assert len(got) == 6
    edp = got[4]
    assert edp.alternative and edp.other_version and not edp.best_deal and "EDP مش EDT" in edp.note
    assert not any(p.alternative for p in got[:4] + got[5:])
    assert not got[2].best_deal and "مش مكتوب فيه النوع" in got[2].note  # names no concentration
    assert not got[0].best_deal and "رابط" in got[0].note  # the link says "Eau Sauvage"
    assert got[1].best_deal and got[3].best_deal and not got[1].note
    assert "الـ EDT" in note and "الـ EDP" in note and "او دو بارفان" in note
    # the order: every EDT (cheapest first, the one whose link names Eau Sauvage last), then the EDP below them
    assert [p.price for p in agent._show_order(got)] == [8180, 9480, 9985, 11555, 7360, 11300]  # (the link's other bottle after the sure ones)
    # served again (a saved answer): same answer, notes not doubled
    again, note2 = agent._perfume_line_up(got, "ديور سوفاج 100 مل", plan)
    assert note2 == note and again[4].alternative and again[0].note.count("رابط") == 1
    # the shopper then names the EDP: it stays, and the offer naming none says so; every EDT goes
    fresh = [P(p.store, p.title, p.price, p.url) for p in offers]
    edp_only, _ = agent._perfume_line_up(fresh, "ديور سوفاج او دو بارفان 100 مل", plan)
    assert [p.price for p in edp_only] == [9480, 11300]
    assert "EDP ولا نوع تاني" in edp_only[0].note and not edp_only[1].alternative
    # the "more stores" search counts the offers already shown when choosing the main one
    more = [P("X", "Dior Sauvage EDP 100ml", 10500, "https://x/1")]
    more_got, _ = agent._perfume_line_up(more, "ديور سوفاج 100 مل", plan, shown=got)
    assert more_got[0].alternative and more_got[0].other_version


def test_arabic_names_we_dont_know_are_heard_in_the_titles():
    # live 2026-12-02: with every model resting, "برفان بلو دي شانيل 100 مل" showed Chance and No. 5 ("بلو" unknown)
    from app.query import heard_name, unknown_names
    assert unknown_names("برفان بلو دي شانيل 100 مل") == ["بلو"]
    assert unknown_names("عايز ديور سوفاج 100 ملي") == ["سوفاج"]
    assert "الف" not in unknown_names("تلاجة في حدود 20 الف")
    assert [heard_name(t, a) for t, a in (("Dior Sauvage EDT", "سوفاج"), ("Bleu de Chanel EDP", "بلو"),
                                          ("Versace Eros EDT", "اروس"), ("Gucci Bloom EDP", "بلوم"),
                                          ("Lancome La Vie Est Belle", "لافي"), ("Dior Eau Sauvage", "سوفاج"),
                                          ("Chance by Chanel", "بلو"), ("Dior Homme Intense", "سوفاج"))] == \
        ["sauvage", "bleu", "eros", "bloom", "la vie", "sauvage", None, None]
    offers = [P("a", "Chanel Chance EDT 100ml", 9728, "https://a/1"),
              P("b", "Bleu de Chanel Eau de Parfum 100ml", 11000, "https://b/1"),
              P("c", "Chanel No. 5 EDP 100ml", 9928, "https://c/1")]
    got, heard = agent._heard_first(offers, "برفان بلو دي شانيل 100 مل")
    assert [p.store for p in got] == ["b"] and heard == ["bleu"]
    # a word no title says changes nothing
    assert agent._heard_first(offers, "برفان شانيل حلو اوي")[0] == offers
    # no plan (no model): the heard name tells "Sauvage" from "Eau Sauvage"
    dior = [P("a", "Dior Sauvage EDT 100ml", 7000, "https://a/2"), P("b", "Dior Eau Sauvage EDT 100ml", 6000, "https://b/2")]
    got, _ = agent._perfume_line_up(dior, "ديور سوفاج 100 مل")
    assert [p.store for p in got] == ["a"]


def test_judge_refusing_every_offer_of_the_named_product_keeps_them_to_check():
    # live 2026-12-02 20:30: "برفان ديور سوفاج 100 ملي" showed Sauvage 100 ml offers, then the judge (or its verdict
    # kept from an earlier search) refused everything and the answer was 0
    plan = {"request": "ديور سوفاج 100 مل", "product": {"kind": "perfume", "brand": "Dior", "model": "Sauvage"}}
    pool = [P("Amazon.eg", "Dior sauvage eau de toilette for men (100ml)", 8180, "https://a/1"),
            P("Jumia", "Dior Sauvage - For Men - EDT - 100ml", 7360, "https://j/1"),
            P("Amazon.eg", "Dior Eau Sauvage EDT 100ml", 6000, "https://a/2"),
            P("Shop", "Dior Sauvage Elixir 60ml", 6500, "https://s/1"),
            P("Shop", "Dior Homme Intense 100ml", 7000, "https://s/2")]
    got = agent._named_product_offers(pool, plan, "برفان ديور سوفاج 100 ملي")
    assert [p.price for p in got] == [7360, 8180]
    assert all(p.unconfirmed and not p.best_deal and "اتأكد" in p.note for p in got)
    # the planner gave no English name: the Arabic name heard in the titles does
    assert [p.price for p in agent._named_product_offers(pool, {}, "برفان ديور سوفاج 100 ملي")] == [7360, 8180]
    # a vague request (no brand, or no product name) keeps the judge's choice
    assert agent._named_product_offers(pool, {}, "برفان رجالي حلو") == []
    assert agent._named_product_offers(pool, {"product": {"brand": "Dior"}}, "برفان ديور") == []

    async def refuse_all(*a, **k):
        return {"matches": [], "summary": "مفيش"}
    import asyncio as aio
    fresh = [P(p.store, p.title, p.price, p.url) for p in pool]
    orig = agent.llm.ask_json
    agent.llm.ask_json = refuse_all
    try:
        _, picks, _, _, _ = aio.run(agent._judge(fresh, plan, "برفان ديور سوفاج 100 ملي", None, None, [], []))
    finally:
        agent.llm.ask_json = orig
    assert [p.price for p in picks] == [7360, 8180]


def test_perfume_testers_go_unless_asked_for():
    # live 2026-12-02: "Sauvage Dior Men's perfume, 100ML (Tester)" kept by the judge, first as the cheapest
    offers = [P("El Ghazawy", "Sauvage Dior Men's perfume, 100ML (Tester)", 7150, "https://g/1"),
              P("Amazon.eg", "Dior sauvage eau de toilette for men (100ml)", 8180, "https://a/1")]
    got, _ = agent._perfume_line_up(offers, "برفان ديور سوفاج 100 ملي")
    assert [p.price for p in got] == [8180]
    fresh = [P(p.store, p.title, p.price, p.url) for p in offers]
    got, _ = agent._perfume_line_up(fresh, "برفان ديور سوفاج تستر 100 ملي")
    assert [p.price for p in got] == [7150, 8180]


def test_dr_dawood_and_feel22_are_read_and_searched():
    """mahdy 2026-12-22: Dr.Dawood (cosmetics shop with low prices) on the deals page and in beauty searches, Feel22
    too: their sale collections in the price list, their search in beauty requests, named, not in the famous group."""
    beauty = catalog.CATEGORIES["beauty"]["stores"]
    assert any("drdawoodstore.com/collections/on-sale" in u for u in beauty["drdawoodstore.com"])
    assert "feel22.com/collections/clearance" in beauty["eg.feel22.com"]
    assert {"drdawoodstore.com", "eg.feel22.com"} <= set(catalog.STORES)
    searches = " ".join(agent.BEAUTY_SEARCHES["EG"])
    assert "drdawoodstore.com/search/suggest.json" in searches and "eg.feel22.com/search/suggest.json" in searches
    assert trust.store_name("https://drdawoodstore.com/products/x") == "Dr.Dawood"
    assert trust.store_name("https://eg.feel22.com/products/x") == "Feel22"
    assert "drdawoodstore.com" not in trust.FAMOUS_SITES and "feel22.com" not in trust.FAMOUS_SITES


def test_dream2000_is_read_and_searched_for_electronics():
    """mahdy 2026-12-22: Dream 2000 (electronics, good offers): its English collections in the price list, its
    Shopify search in electronics requests only."""
    assert "dream2000.com/en/collections/mobiles" in catalog.CATEGORIES["phones"]["stores"]["dream2000.com"]
    assert "dream2000.com" in catalog.STORES
    assert trust.store_name("https://dream2000.com/en/products/galaxy-a17") == "Dream 2000"
    assert agent.is_electronics("Samsung Galaxy A17") and agent.is_electronics("Sharp refrigerator")
    assert not agent.is_electronics("Dior Sauvage perfume")


def test_pinkngreens_is_read_and_searched():
    """mahdy 2026-12-23: Pinkngreens (cosmetics) on the deals page and in beauty searches."""
    assert "pinkngreens.com/collections/skin-care" in catalog.CATEGORIES["skincare"]["stores"]["pinkngreens.com"]
    assert any("pinkngreens.com/search/suggest.json" in u for u in agent.BEAUTY_SEARCHES["EG"])
    assert trust.store_name("https://www.pinkngreens.com/products/x") == "Pinkngreens"
    assert "pinkngreens.com" not in trust.FAMOUS_SITES


def test_kaza_is_read_lightly():
    """2026-12-23: KAZA (cheapest Galaxy A16 on Google Shopping Egypt) in the price list, a few pages read once each."""
    phones = catalog.CATEGORIES["phones"]["stores"]["kaza.com.eg"]
    assert isinstance(phones, list) and len(phones) <= 3 and not any("{n}" in u for u in phones)
    assert trust.store_name("https://kaza.com.eg/en/x.html") == "KAZA"


def test_stores_of_december_are_read_lightly():
    """2026-12-23: El Ghazawy, XPRS, ENNAP and AlFouad: each address read once a run (Render's bandwidth), and every
    store of the price list is read by some job of the scrape workflow."""
    from pathlib import Path
    new = {"elghazawy.com": "El Ghazawy", "myxprs.com": "XPRS", "ennap.com": "ENNAP", "alfouadpharmacies.com": "AlFouad Pharmacies"}
    pages = []
    for conf in catalog.CATEGORIES.values():
        for d in new.keys() & conf["stores"].keys():
            addrs = conf["stores"][d]
            pages += [addrs] if isinstance(addrs, str) else addrs
    assert 0 < len(pages) <= 10 and not any("{n}" in u for u in pages)
    assert {d: trust.store_name(f"https://{d}/x") for d in new} == new
    assert "alfouadpharmacies.com" not in trust.FAMOUS_SITES
    workflow = (Path(__file__).parent.parent / ".github/workflows/scrape-prices.yml").read_text(encoding="utf-8")
    assert [d for d in catalog.STORES if d not in workflow] == []
