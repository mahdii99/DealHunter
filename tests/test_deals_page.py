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
        _deal("Samsung Galaxy A56"), _deal("LG 43 inch Smart TV", "tvs", 9000, 12000, hist=[[time.time() - d * DAY, 12000] for d in (9, 8)])]},
        "https://x.test")
    for bit in ('id="q"', 'id="sort"', 'id="store"', 'id="sub"', 'data-brand="samsung"',
                'data-price="9000"', 'data-save="3000"', "توفّر 3,000 ج.م", "-25%"):  # we saw it ask 12,000: proven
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
    assert 'class="wa" href="https://wa.me/" data-m="' in html and "+w.dataset.m+" in html
    assert 'data-m="بـ 9,000 ج.م' in html and "location.origin+location.pathname+'?q='" in html  # lands on our page
    assert html.count('<symbol id="wai"') == 1 and '<use href="#wai"/>' in html  # one icon for every card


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


def test_only_the_first_page_is_laid_out_before_the_script_runs():
    html = main._deals_html({"checked_at": time.time(), "deals": [_deal(f"Phone {i}") for i in range(50)]}, "x")
    assert html.count('<div class="deal" data-i=') == main.DEALS_FIRST_PAGE == 40
    assert html.count('<div class="deal" hidden data-i=') == 10 and "{HIDE}" not in html
    assert html.index('<symbol id="wai"') < html.index('id="grid"')  # never one of the grid's cards


def test_no_merge_leftovers_in_the_code():
    """A leftover merge marker in a page's script stops every button on it (live 2026-11-28)."""
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parent.parent
    for f in list((root / "app").rglob("*.py")) + list((root / "static").rglob("*.html")):
        assert not re.search(r"^(<<<<<<<|>>>>>>>|=======$)", f.read_text(encoding="utf-8"), re.M), f


def test_a_card_is_never_left_without_a_picture():
    html = main._deals_html({"checked_at": time.time(), "deals": [
        _deal("Carrier AC 1.5 HP", "acs", image="https://cdn.store.test/ac.jpg"), _deal("Dell Laptop", "laptops")]}, "x")
    # a picture that fails tries our copy (twice), then the product kind's icon; no picture at all: the icon at once
    assert 'onerror="picFail(this)"' in html and 'src="https://cdn.store.test/ac.jpg"' in html
    assert 'data-alt="/img?u=https%3A%2F%2Fcdn.store.test%2Fac.jpg /img?u=https%3A%2F%2Fcdn.store.test%2Fac.jpg&amp;r=1"' in html
    assert 'data-ph="❄️"' in html and '<span class="ph" aria-hidden="true">💻</span>' in html
    assert "function picFail" in html and "this.remove()" not in html


def test_pictures_fall_back_to_our_copy_then_an_icon_in_a_browser():
    """The real thing in Chromium: the store refuses, our copy fails once then works; another has no copy at all."""
    import pytest
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.skip("playwright not installed")
    import base64
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAIAAAD8GO2jAAAAKUlEQVR4nO3NMQEAAAjDsIF/z2ABPlIBzZ3pTgAAAAAAAAAAAAAAAPwYTqoBQXYSEOgAAAAASUVORK5CYII=")
    html = main._deals_html({"checked_at": time.time(), "deals": [
        _deal("Toshiba Washer", "washers", image="https://cdn.store.test/ok.jpg"),
        _deal("Carrier AC", "acs", image="https://cdn.store.test/gone.jpg"),
        _deal("Dell Laptop", "laptops", image="https://cdn.store.test/pixel.gif"),
        _deal("Hisense TV", "tvs", image="https://cdn.store.test/saved.jpg", pic=True)]}, "https://x.test")
    tries: dict[str, int] = {}

    def route(r):
        u = r.request.url
        if u.startswith("https://x.test/deals"):
            return r.fulfill(body=html, content_type="text/html; charset=utf-8")
        if "/img?u=" in u:
            key = u.split("u=")[1].split("&")[0]
            tries[key] = tries.get(key, 0) + 1
            if "ok.jpg" in key and tries[key] == 2:  # our server busy the first time (503), fine a moment later
                return r.fulfill(body=png, content_type="image/png")
            if "saved.jpg" in key:  # our saved copy: shown straight away, the store never asked
                return r.fulfill(body=png, content_type="image/png")
            return r.fulfill(status=503 if "ok.jpg" in key else 404, body="")
        if "pixel.gif" in u:  # loads, but it's a 1x1 placeholder
            return r.fulfill(body=base64.b64decode("R0lGODlhAQABAAAAACw="), content_type="image/gif")
        return r.fulfill(status=403, body="")  # the store's image server refuses
    with sync_playwright() as p:
        import os
        try:  # CHROMIUM_PATH: a browser already on the machine when Playwright's own isn't downloaded
            b = p.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH") or None)
        except Exception as e:
            pytest.skip(f"no browser: {type(e).__name__}")
        page = b.new_page()
        page.route("**/*", route)
        page.goto("https://x.test/deals")
        page.wait_for_function("document.querySelectorAll('.pic .ph').length >= 2", timeout=15000)
        page.wait_for_function("[...document.querySelectorAll('.pic img')].filter(i => i.complete && i.naturalWidth > 16).length >= 2",
                               timeout=15000)
        icons = page.eval_on_selector_all(".pic .ph", "els => els.map(e => e.textContent)")
        shown = page.eval_on_selector_all(".pic img", "els => els.map(e => e.getAttribute('src'))")
        b.close()
    assert sorted(icons) == sorted(["❄️", "💻"])
    assert len(shown) == 2 and all(u.startswith("/img") for u in shown)
    assert tries[next(k for k in tries if "saved.jpg" in k)] == 1 and any("ok.jpg" in u for u in shown)


def test_store_claims_are_not_shown_like_our_measured_discounts():
    """Reviewer 2026-12-06: 97% of the cards were a store's own "before" price shown with a big "-49%" badge and a
    crossed-out price we never saw. Now only what we measured gets the badge; the store's claim says it's theirs and
    sits on its own tab, and the page opens on our measured ones when there are enough of them."""
    now = time.time()
    ours = [_deal(f"Measured {i}", price=80, was=100, kind="drop", hist=[[now - 9 * DAY, 100], [now - 8 * DAY, 100]]) for i in range(main.MIN_PROVEN_SHOWN)]
    claim = _deal("Claimed Phone", price=8500, was=10000)  # -15%, a "before" price we never saw
    html = main._deals_html({"checked_at": now, "deals": ours + [claim]}, "x")
    card = html[html.index('data-u="' + claim["url"]):]
    card = card[:card.index('</div>')]
    assert 'data-k="store"' in card and 'class="pct"' not in card and "توفّر" not in card
    assert "المتجر بيقول خصم 15%" in card
    # its "before" price is shown crossed out only faded and labelled as the store's (mahdy 2026-12-09)
    assert '<span class="claim"><s>10,000 ج.م</s> حسب المتجر</span>' in card and card.count("<s>") == 1
    assert html.count('data-k="ok"') == main.MIN_PROVEN_SHOWN and html.count('class="pct"') == main.MIN_PROVEN_SHOWN
    assert 'data-kdef="ok"' in html and 'data-f="kind"' in html and "خصومات المتاجر" in html
    # too few measured ones: the page opens on all of them, not on one or two cards
    few = main._deals_html({"checked_at": now, "deals": ours[:2] + [claim]}, "x")
    assert 'data-kdef="all"' in few


def test_a_big_store_discount_we_never_saw_is_not_listed():
    from app import deals as d
    now = time.time()
    big = _deal("A37", price=25595, was=50000)  # -49% from a "before" price we never saw
    seen = _deal("A36", price=7000, was=10000, hist=[[now - 9 * DAY, 10000], [now - 8 * DAY, 10000], [now, 7000]])  # -30%, and we saw 10,000
    small = _deal("A17", price=8500, was=10000)  # -15%: the store's claim, listed as such
    assert [x["title"] for x in (big, seen, small) if d.settled(x)] == ["A36", "A17"]
    assert d.proven(seen) and not d.proven(small)
