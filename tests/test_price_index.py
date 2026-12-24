"""Price index pages (app/priceindex.py): per section, brand and size, from checked prices and their history."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import db, llm, main, priceindex


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._PRICE_INDEX.clear()
    main._PRODUCTS_PAGE.clear()
    yield
    db.close()


DAY = 86400


def _tv(slug, name, brand, price, then=None, checked=None):
    now = time.time()
    url = f"https://www.jumia.com.eg/{slug}"
    db.save_product_page(slug, "EG", name, "tvs", brand, [url],
                         [{"title": name, "store": "Jumia", "url": url, "price": price, "old_price": None,
                           "image": "", "checked_at": checked or now}], now)
    if then:
        db.record_prices([{"url": url, "store": "Jumia", "title": name, "price": then}], "EG")
        db._db.run("UPDATE prices SET seen_at = ? WHERE url = ?", (now - 40 * DAY, url))
    return url


def test_sizes_are_read_with_their_units():
    assert priceindex.size_of("Samsung Crystal UHD 55 Inch") == ("55-inch", "55 بوصة")
    assert priceindex.size_of('LG 43" Smart TV') == ("43-inch", "43 بوصة")
    assert priceindex.size_of("Samsung Galaxy A56 5G 256GB") == ("256gb", "256 جيجا")
    assert priceindex.size_of("Redmi A7 Pro 128G ROM") == ("128gb", "128 جيجا")
    assert priceindex.size_of("Lenovo IdeaPad 16GB RAM 512GB") == ("512gb", "512 جيجا")
    assert priceindex.size_of("Fresh washer 8 kg") == ("8kg", "8 كيلو")
    assert priceindex.size_of("Carrier 1.5 HP split") == ("1-5-hp", "1.5 حصان")
    assert priceindex.size_of("Galaxy A16 8GB") is None


def test_trend_needs_enough_history_and_is_honest():
    now = time.time()
    assert priceindex.product_trend([{"price": 100, "in_stock": True, "seen_at": now - 3 * DAY}], now) is None
    t = priceindex.product_trend([{"price": 100, "in_stock": True, "seen_at": now - 40 * DAY},
                                  {"price": 90, "in_stock": True, "seen_at": now - 5 * DAY}], now)
    assert t["then"] == 100 and t["low"] == 90 and t["days"] == 30
    items = [{"change": -0.1, "at_low": True, "days": 30}] * 2
    assert priceindex.advice(items) is None  # too few products with a history
    assert priceindex.advice(items * 2)["kind"] == "wait"
    assert priceindex.advice([{"change": 0.08, "at_low": False, "days": 30}] * 3)["kind"] == "buy"
    assert priceindex.advice([{"change": 0.0, "at_low": True, "days": 20}] * 3)["kind"] == "buy"
    assert priceindex.advice([{"change": 0.01, "at_low": False, "days": 20}] * 3)["kind"] == "steady"


def test_index_pages_from_checked_prices_with_trend_json_ld_and_sitemap():
    _tv("samsung-55", "Samsung Crystal 55 Inch", "Samsung", 18000, then=20000)
    _tv("lg-55", "LG UHD 55 Inch", "LG", 17000, then=19000)
    _tv("tcl-55", "TCL P7 55 Inch", "TCL", 15000, then=16500)
    _tv("samsung-65", "Samsung Crystal 65 Inch", "Samsung", 30000, then=31000)
    _tv("samsung-43", "Samsung Crystal 43 Inch", "Samsung", 11000)
    _tv("old-55", "Sharp 55 Inch", "Sharp", 9000, checked=time.time() - 30 * 3600)  # not checked lately: never counted
    c = TestClient(main.app)
    html = c.get("/prices/tvs/55-inch").text
    assert "أسعار شاشات 55 بوصة في مصر" in html
    assert "15,000 ج.م" in html and "9,000" not in html
    assert "متوسط السعر" in html and "16,667 ج.م" in html
    assert "▼" in html and "الأسعار نازلة" in html  # every 55" TV is ~10% under its price 40 days ago
    assert html.index("TCL P7") < html.index("LG UHD") < html.index("Samsung Crystal 55")
    lds = [json.loads(x.split("</script>")[0]) for x in html.split('<script type="application/ld+json">')[1:]]
    il = next(x for ld in lds for x in (ld if isinstance(ld, list) else [ld]) if x["@type"] == "ItemList")
    assert il["numberOfItems"] == 3 and il["itemListElement"][0]["item"]["offers"]["lowPrice"] == 15000
    samsung = c.get("/prices/tvs/samsung").text
    assert "أسعار شاشات سامسونج في مصر" in samsung and "30,000" in samsung
    sec = c.get("/prices/tvs").text
    assert "/prices/tvs/55-inch" in sec and "/prices/tvs/samsung" in sec
    gone = c.get("/prices/tvs/65-inch", follow_redirects=False)  # one product: no page, sent to its section
    assert gone.status_code == 302 and gone.headers["location"].endswith("/prices/tvs")
    assert c.get("/prices/fridges/lg", follow_redirects=False).headers["location"].endswith("/prices")
    assert c.get("/prices/tvs/Bad!").status_code in (404, 422)
    sm = c.get("/sitemap.xml").text
    assert "/prices/tvs/55-inch" in sm and "/prices/tvs/samsung" in sm and "/prices/tvs/65-inch" not in sm
    assert "/prices/tvs" in c.get("/p").text
    assert "/prices/tvs/55-inch" in c.get("/p/lg-55").text
    assert "/prices/tvs" in c.get("/prices").text


def test_no_trend_without_history():
    for n, b in enumerate(["Samsung", "LG", "TCL"]):
        _tv(f"tv-{n}", f"{b} Smart X{n} 50 Inch", b, 10000 + n * 1000)
    html = TestClient(main.app).get("/prices/tvs").text
    assert "لسه بنجمع" in html and "الأسعار نازلة" not in html and "الأسعار طالعة" not in html


def test_the_phone_app_gets_the_same_price_pages_as_json():
    """mahdy 2026-12-21: every service of the site in the app: /p, /prices and /guides as JSON for its own screens."""
    _tv("samsung-55", "Samsung Crystal 55 Inch", "Samsung", 18000, then=20000)
    _tv("lg-55", "LG UHD 55 Inch", "LG", 17000, then=19000)
    _tv("tcl-55", "TCL P7 55 Inch", "TCL", 15000, then=16500)
    _tv("old-55", "Sharp 55 Inch", "Sharp", 9000, checked=time.time() - 30 * 3600)
    c = TestClient(main.app)
    home = c.get("/api/prices").json()
    tvs = next(s for s in home["sections"] if s["path"] == "tvs")
    assert tvs["count"] == 3 and tvs["low"] == 15000 and tvs["label"] == "شاشات"
    assert [g["path"] for g in tvs["children"]["size"]] == ["tvs/55-inch"]
    assert isinstance(home["guides"], list)
    size = c.get("/api/prices/tvs/55-inch").json()
    assert [i["slug"] for i in size["items"]] == ["tcl-55", "lg-55", "samsung-55"]  # cheapest first, old check gone
    assert size["items"][0]["store_name"] and size["advice"]["kind"] == "wait"
    assert c.get("/api/prices/tvs/90-inch").status_code == 404
    p = c.get("/api/products/lg-55").json()
    assert p["name"] == "LG UHD 55 Inch" and p["category_name"] == "شاشات"
    o = p["offers"][0]
    assert o["price"] == 17000 and o["url"].endswith("/lg-55") and [h["price"] for h in o["history"]] == [19000]
    assert c.get("/api/products/no-such-thing").status_code == 404
    assert c.get("/api/guides/no-such-guide").status_code == 404


def test_database_not_answering_is_a_503_never_a_404(monkeypatch):
    """A database that doesn't answer for a minute made every price, store and product page answer 404, and Google
    dropped them as "Not found (404)" (Search Console, 2026-12-24): it's a 503 "try again" instead."""
    _tv("lg-55", "LG UHD 55 Inch", "LG", 17000)
    main._PRICE_INDEX.clear()
    main._STORES.clear()

    def down(*a, **k):
        raise ConnectionError("database away")
    monkeypatch.setattr(main.pages, "listed", down)
    monkeypatch.setattr(main.pages, "get", down)
    try:
        c = TestClient(main.app)
        for url in ("/prices/tvs", "/en/prices/tvs/lg", "/stores/jumia", "/en/stores/jumia/tvs", "/p/lg-55",
                    "/en/p/lg-55", "/sitemap.xml"):
            r = c.get(url, follow_redirects=False)
            assert r.status_code == 503 and r.headers["retry-after"] == "120", url
    finally:
        main._PRICE_INDEX.clear()
        main._STORES.clear()
