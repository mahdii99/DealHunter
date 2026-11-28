"""The deals page a shopper browses: a price bar every card shows, filters inside a category, and a search box."""
import time

from app import deals, main

DAY = 86400


def _deal(title, cat="phones", price=100, was=150, hist=None, **kw):
    return {"title": title, "store": "Jumia", "url": f"https://www.jumia.com.eg/{abs(hash(title))}.html", "image": None,
            "price": price, "was": was, "pct": round((was - price) / was * 100), "kind": "store", "category": cat,
            "hist": hist or [], **kw}


def test_cards_are_simple_and_the_price_history_opens_on_a_tap():
    now = time.time()
    html = main._deals_html({"checked_at": now, "deals": [
        _deal("A", price=90, was=150, hist=[[now - 20 * DAY, 120], [now, 90]], real=True), _deal("B")]}, "x")
    assert html.count('class="hbtn"') == 2  # every product, even one we only started following
    assert 'id="hs"' in html and "/api/history?url=" in html and "✓ خصم حقيقي" in html
    assert 'class="meter"' not in html and 'id="off"' not in html and 'id="min"' not in html


def test_brand_and_kind_come_from_the_title_with_no_llm():
    rows = [_deal("Xiaomi Redmi Note 14 Smartphone"), _deal("Apple iPhone 16 Pro 256GB"),
            _deal("Fabyo Men Winter Jacket", "fashion"), _deal("Fabyo Kids Jacket", "fashion"),
            _deal("Tornado Washing Machine 7 kg", "washers"), _deal("Nice Thing", brand="Acme", kind_ar="هدية")]
    got = deals.facets(rows)
    assert [f["brand_name"] for f in got] == ["Xiaomi", "Apple", "Fabyo", "Fabyo", "Tornado", "Acme"]
    assert got[0]["kind_name"] == "موبايلات" and got[4]["kind_name"] == "غسالات" and got[5]["kind_name"] == "هدية"


def test_search_finds_english_titles_by_the_arabic_words_shoppers_type():
    d = _deal("Samsung Galaxy A56 5G Smartphone")
    q = deals.search_text(d, deals.facets([d])[0], "موبايلات")
    assert "سامسونج" in q and "موبايل" in q and "ايفون" not in q  # an iPhone word never finds a Samsung
    w = _deal("Tornado Washing Machine 7 kg", "washers")
    assert "غساله" in deals.search_text(w, deals.facets([w])[0], "غسالات")


def test_page_has_search_sort_and_store_filters():
    html = main._deals_html({"checked_at": time.time(), "deals": [
        _deal("Samsung Galaxy A56"), _deal("LG 43 inch Smart TV", "tvs", 9000, 12000)]}, "https://x.test")
    for bit in ('id="q"', 'id="sort"', 'id="store"', 'id="sub"', 'data-brand="samsung"',
                'data-price="9000"', 'data-save="3000"', "توفّر 3,000 ج.م"):
        assert bit in html, bit
    empty = main._deals_html({"checked_at": None, "deals": []}, "https://x.test")
    assert 'id="q"' not in empty and "لسه مفيش عروض" in empty


def test_chart_has_a_date_every_few_days_and_draws_a_single_price():
    from app import pricechart
    now = time.time()
    month = [{"price": p, "seen_at": now - d * DAY} for d, p in ((28, 120), (14, 110), (2, 90))]
    svg = pricechart.svg(month, days=30, now=now)
    assert svg.count('class="gd vt"') >= 5 and "النهارده" in svg  # a line every 5 days
    week = pricechart.svg([{"price": 50, "seen_at": now - 5 * DAY}, {"price": 45, "seen_at": now - DAY}], now=now)
    assert week.count('class="gd vt"') >= 4  # every day for a short history
    one = pricechart.svg([{"price": 100, "seen_at": now - 60}], now=now)
    assert one.startswith("<svg") and "النهارده" in one
    assert pricechart.svg([{"price": 100, "seen_at": now - 60}], now=now, compact=True) == ""


def test_history_api_ends_at_the_price_shown_now(monkeypatch):
    from fastapi.testclient import TestClient
    got = TestClient(main.app).get("/api/history", params={"url": "https://j.eg/none", "price": 4099}).json()
    assert got["points"] == [] and got["svg"].startswith("<svg")


def test_each_deal_can_be_followed_and_shared_on_whatsapp():
    html = main._deals_html({"checked_at": time.time(), "deals": [_deal("Samsung Galaxy A56 5G", price=9000, was=12000)]},
                            "https://x.test")
    assert 'id="hfollow"' in html and "/api/watches" in html and 'data-s="Jumia"' in html
    assert 'class="wa" href="https://wa.me/?text=' in html
    assert "https%3A//x.test/deals%3Fq%3DSamsung%2520Galaxy" in html  # the friend lands on our deals page


def test_a_price_that_went_down_today_is_marked_new():
    now = time.time()
    assert main._dropped_today(_deal("A", price=90, hist=[[now - 9 * DAY, 120], [now - 3600, 90]]), now)
    assert main._dropped_today(_deal("B", price=90, hist=[[now - 9 * DAY, 120]]), now)  # cheaper at today's check
    assert not main._dropped_today(_deal("C", price=90, hist=[[now - 9 * DAY, 120], [now - 5 * DAY, 90]]), now)
    assert not main._dropped_today(_deal("D", price=90), now)
    html = main._deals_html({"checked_at": now, "deals": [
        _deal("A", price=90, hist=[[now - 9 * DAY, 120], [now - 3600, 90]]), _deal("C")]}, "x")
    assert html.count("data-new=1") == 1 and "📉 نزل النهارده" in html and 'id="newbtn"' in html


def test_the_page_shows_deals_a_page_at_a_time():
    html = main._deals_html({"checked_at": time.time(), "deals": [_deal(f"Phone {i}") for i in range(3)]}, "x")
    assert 'id="moredeals"' in html and "PAGE=40" in html


def test_no_merge_leftovers_in_the_code():
    """A leftover merge marker in a page's script stops every button on it (live 2026-11-28)."""
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parent.parent
    for f in list((root / "app").rglob("*.py")) + list((root / "static").rglob("*.html")):
        assert not re.search(r"^(<<<<<<<|>>>>>>>|=======$)", f.read_text(encoding="utf-8"), re.M), f
