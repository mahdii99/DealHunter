"""What the answer says matches the cards it shows, and a budget with no exact model finds products of every price
(live 2026-12-06: "لابتوب للمذاكرة تحت 20 ألف" -> "0 مناسب" under "لقينا لك لابتوب Asus Vivobook"; "أرخص سعر
17,999" over a 20,999 card; "سعر 1227" on a card of 1,499; Oraimo promised over Anker and Hama; no laptop under
51,000 on /p)."""
from app import agent, catalog, pages


def card(title, price, store="B.TECH", **kw):
    return {"title": title, "price": price, "store": store, "url": f"https://{store.lower()}/{title.replace(' ', '-')}",
            **kw}


def test_a_price_without_a_currency_word_is_still_a_price_but_a_size_is_not():
    assert agent._money_amounts("أرخص سعر 17,999 في B.TECH") == [17999]
    assert agent._money_amounts("سعر 1227") == [1227]
    assert agent._money_amounts("بسعر 999") == [999]
    assert agent._money_amounts("بـ 128 جيجا") == []
    assert agent._money_amounts("بطارية 5,000 مللي") == []
    assert agent._money_amounts("شاشة 55 بوصة") == []


def test_the_cheapest_price_line_is_made_from_the_cards_sent():
    d = {"results": [card("Beko No Frost 18 ft", 20999)],
         "summary": "أرخص سعر اتأكدنا منه من صفحة المتجر دلوقتي: 17,999 في B.TECH. كلها نو فروست."}
    out = agent.match_cards(d)
    assert "20,999" in out["summary"] and "17,999" not in out["summary"]
    assert out["summary"].endswith("كلها نو فروست.")


def test_a_cards_note_never_names_another_price_than_its_own():
    d = {"results": [card("Anker Soundcore R50i NC", 1499, note="صوت حلو وعزل ضوضاء، سعر 1227")]}
    out = agent.match_cards(d)
    assert "1227" not in (out["results"][0]["note"] or "")
    assert "عزل ضوضاء" in out["results"][0]["note"]
    keep = {"results": [card("Anker R50i", 824, note="بـ 824 بس، بطارية 5,000 مللي")]}
    assert agent.match_cards(keep)["results"][0]["note"] == "بـ 824 بس، بطارية 5,000 مللي"


def test_no_brand_the_cards_dont_have_and_no_find_without_a_card():
    shown = {"request": "سماعة بلوتوث تحت 1500", "results": [card("Anker Soundcore R50i", 824), card("Hama Freedom", 799)],
             "summary": "اخترتلك سماعات Oraimo كويسة. Anker R50i اختيار ممتاز."}
    assert agent.match_cards(shown)["summary"] == "Anker R50i اختيار ممتاز."
    empty = {"request": "لابتوب للمذاكرة تحت 20 ألف", "results": [],
             "understood": "لقينا لك لابتوب Asus Vivobook من تو بي بسعر مناسب.",
             "summary": "مالقيناش عرض مناسب لطلبك في ميزانيتك (تحت 20,000 جنيه). لقيتلك لابتوب من تو بي."}
    out = agent.match_cards(empty)
    assert out["understood"] == ""
    assert out["summary"].startswith("مالقيناش") and "تو بي" not in out["summary"]
    asked = {"request": "لابتوب لينوفو تحت 20 ألف", "results": [], "understood": "بدور على لابتوب لينوفو للمذاكرة."}
    assert agent.match_cards(asked)["understood"] == asked["understood"]


def _group(slug, price, stores=1, category="laptops"):
    return {"slug": slug, "category": category, "stores": stores, "rows": [{"price": price}]}


def test_every_price_band_of_a_section_gets_pages_not_only_the_dear_products_many_stores_sell():
    dear = [_group(f"dear-{i}", 50000 + i * 1000, stores=3) for i in range(30)]
    cheap = [_group(f"cheap-{i}", 12000 + i * 500) for i in range(10)]
    ranked = dear + cheap  # (rank order: most stores first)
    picked = pages.spread(ranked, 20)
    assert len(picked) == 20
    assert sum(g["slug"].startswith("cheap") for g in picked) >= pages.PER_BAND


def test_a_budget_asks_the_store_search_that_filters_by_price():
    eg = ["https://www.amazon.eg/s?k={q}&language=en_AE", "https://btech.com/en/s?q={q}"]
    urls = agent._budget_urls(eg, "laptop", None, 20000)
    assert urls == ["https://www.amazon.eg/s?k=laptop&language=en_AE&rh=p_36%3A0-2000000"]
    assert agent._budget_urls(eg, "laptop", None, None) == []
    assert agent._open_budget({"product": {"kind": "laptop"}})
    assert not agent._open_budget({"product": {"kind": "phone", "model": "Galaxy A15"}})


def test_the_cheapest_band_keeps_its_cheapest_product_even_when_dearer_ones_have_more_stores():
    # the cheapest fifth runs 13,999-33,000: by stores alone its pages were the 33,000 ones many stores sell
    band = [_group(f"mid-{i}", 33000 + i, stores=3) for i in range(4)] + [_group("celeron", 13999)]
    dear = [_group(f"dear-{i}", 60000 + i * 1000, stores=2) for i in range(20)]
    picked = {g["slug"] for g in pages.spread(band + dear, 12)}
    assert "celeron" in picked and "mid-0" in picked


def test_btech_laptops_are_read_cheapest_first_too_page_by_page():
    addrs = catalog.CATEGORIES["laptops"]["stores"]["btech.com"]
    assert any("sort=price_asc" in a and "{n}" in a for a in addrs)


def test_used_laptops_in_the_budget_are_said_plainly_not_as_no_match():
    from app.models import Product
    picks = [Product(store="Jumia", title="Lenovo ThinkPad T14s Core i5 16GB (Renewed)", price=17500, url="https://x/1"),
             Product(store="Laptop Masr", title="HP EliteBook 840 G6 used i5 8GB", price=13400, url="https://x/2")]
    agent._label_doubtful(picks, "لابتوب للجامعة في حدود 18 ألف")
    assert [p.condition for p in picks] == ["refurbished", "used"] and all(p.alternative for p in picks)
    text = agent._honest_summary("", picks)
    assert "مفيش تطابق" not in text and text.startswith("مالقيناش جديد") and "13,400" in text
    assert agent._LEAD.match(text)
    new = Product(store="B.TECH", title="Asus E410MA Celeron N4020 4GB 256GB SSD", price=13999, url="https://x/3")
    agent._label_doubtful([new], "لابتوب للجامعة")
    assert new.condition is None and not new.alternative


def test_a_docking_station_is_no_laptop_page():
    from app.query import is_accessory
    assert is_accessory("Baseus 17-in-1 USB C Docking Station for laptop")
    assert not is_accessory("Lenovo IdeaPad 1 Laptop Celeron N4020 4GB 256GB")


def test_bands_follow_price_ratio_so_a_student_budget_gets_its_own_pages():
    # live 2026-12-11: 348 laptops, the cheapest fifth by count ran 13,450-39,999 and its pages were 33,000+
    cheap = [_group(f"cheap-{i}", 13000 + i * 1000) for i in range(8)]
    rest = [_group(f"mid-{i}", 40000 + i * 300, stores=2) for i in range(300)]
    dear = [_group(f"dear-{i}", 150000 + i * 5000, stores=2) for i in range(40)]
    picked = pages.spread(rest + dear + cheap, 30)
    assert sum(g["slug"].startswith("cheap") for g in picked) >= 3
