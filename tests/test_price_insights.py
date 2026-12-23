"""Ideas from the European price-comparison sites (2026-12-23): wild placeholder prices dropped, a low / usual / high
verdict on today's cheapest price (Google Shopping's price insights), cheaper alternatives on product pages."""
import time

from app import pages, pricechart

DAY = 86400


def _o(price, store="s"):
    return {"price": price, "store": store, "url": f"https://{store}.example/{price}", "checked_at": time.time()}


def test_wild_prices_are_left_out():
    offers = [_o(11449, "kimo"), _o(12000, "amazon"), _o(12146, "btech"), _o(12990, "dream"), _o(100000, "jumia")]
    assert [o["store"] for o in pages.sane(offers)] == ["kimo", "amazon", "btech", "dream"]
    assert pages.sane([_o(100), _o(1000)]) == [_o(100), _o(1000)] or len(pages.sane([_o(100), _o(1000)])) == 2  # 2: unknown
    assert len(pages.sane([_o(5000), _o(5200), _o(1500)])) == 2  # far under the middle too
    page = {"offers": offers}
    assert all(o["price"] < 50000 for o in pages.fresh_offers(page))


def _hist(prices, now):
    """one point a day, oldest first, ending yesterday"""
    return [{"price": p, "seen_at": now - (len(prices) - n) * DAY} for n, p in enumerate(prices)]


def test_market_verdict():
    now = time.time()
    a = _hist([10000] * 10 + [9500] * 10 + [10000] * 10, now)
    b = _hist([10500] * 30, now)
    assert pricechart.market([a, b], 9000, now)["kind"] == "lowest"
    assert pricechart.market([a, b], 10000, now)["kind"] == "usual"
    high = pricechart.market([a, b], 11500, now)
    assert high["kind"] == "high" and "أعلى من المعتاد" in pricechart.market_text(high)
    assert "higher than usual" in pricechart.market_text(high, en=True)
    assert pricechart.market([_hist([10000] * 3, now)], 9000, now) is None  # under a week: we don't know yet
    pts = pricechart.market([a, b], 9000, now)["points"]
    assert len(pts) == 30 and pts[-1] == {"price": 9000, "seen_at": now}  # the line ends at today's price
    flat = pricechart.market_text(pricechart.market([_hist([16000] * 30, now)], 17000, now))
    assert "كان 16,000" in flat and "بين" not in flat  # one price all along isn't a range


def test_product_page_box_and_cheaper(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app import db, llm, main
    from tests.test_price_index import _tv
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._PRICE_INDEX.clear()
    try:
        _tv("samsung-55", "Samsung Crystal 55 Inch", "Samsung", 18000, then=21000)
        _tv("lg-55", "LG UHD 55 Inch", "LG", 17000)
        _tv("tcl-55", "TCL P7 55 Inch", "TCL", 15000)
        c = TestClient(main.app, base_url="https://example.test")
        c.get("/prices")  # makes the price index
        page = c.get("/p/samsung-55").text
        assert "بدايل أرخص" in page and "/p/lg-55" in page and "/p/tcl-55" in page
        assert 'class="mkt lowest"' in page and "أقل سعر شفناه" in page
        en = c.get("/en/p/samsung-55").text
        assert "Cheaper alternatives" in en and "/en/p/lg-55" in en and "lowest we" in en
        api = c.get("/api/products/samsung-55").json()
        assert [i["slug"] for i in api["cheaper"]] == ["lg-55", "tcl-55"]
        assert api["market"]["kind"] == "lowest" and api["market"]["text"] and "points" not in api["market"]
        assert c.get("/api/products/tcl-55").json()["cheaper"] == []
    finally:
        main._PRICE_INDEX.clear()
