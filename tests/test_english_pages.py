"""English pages (/en ...): the same checked prices for searches in English, each naming its Arabic twin (hreflang)."""
import re
import time

import pytest
from fastapi.testclient import TestClient

from app import db, english, llm, main

from tests.test_price_index import _tv


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._PRICE_INDEX.clear()
    main._PRODUCTS_PAGE.clear()
    yield
    db.close()


def _no_arabic_words(html: str) -> list[str]:
    """Arabic words left in an English page's visible text (the Arabic switch link and the JS search folding aside)."""
    text = re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", html, flags=re.S)
    return [w for w in re.findall(r"[؀-ۿ]+", text) if w not in ("عربي", "كاتشنا")]


def test_english_price_pages_and_their_arabic_twins():
    _tv("samsung-55", "Samsung Crystal 55 Inch", "Samsung", 18000, then=20000)
    _tv("lg-55", "LG UHD 55 Inch", "LG", 17000, then=19000)
    _tv("tcl-55", "TCL P7 55 Inch", "TCL", 15000, then=16500)
    _tv("samsung-43", "Samsung Crystal 43 Inch", "Samsung", 11000)
    _tv("samsung-65", "Samsung Crystal 65 Inch", "Samsung", 30000)
    c = TestClient(main.app, base_url="https://example.test")
    c.get("/prices")  # (the index is made on first use)

    page = c.get("/en/p/lg-55").text
    assert '<html lang="en" dir="ltr"' in page and "<title>LG UHD 55 Inch price in Egypt today (checked on the store page)</title>" in page
    assert "EGP 17,000" in page and "Follow the price" in page
    assert '<link rel="canonical" href="https://example.test/en/p/lg-55">' in page
    assert '<link rel="alternate" hreflang="ar" href="https://example.test/p/lg-55">' in page
    assert '<link rel="alternate" hreflang="en" href="https://example.test/en/p/lg-55">' in page
    assert "/en/prices/tvs/55-inch" in page and not _no_arabic_words(page)
    arabic = c.get("/p/lg-55").text  # the Arabic page names its English twin and links it
    assert '<link rel="alternate" hreflang="en" href="https://example.test/en/p/lg-55">' in arabic
    assert 'href="/en/p/lg-55"' in arabic

    idx = c.get("/en/prices/tvs/55-inch").text
    assert "55-inch TVs prices in Egypt" in idx and "EGP 15,000" in idx and "Prices are going down" in idx
    assert idx.index("TCL P7") < idx.index("LG UHD") and not _no_arabic_words(idx)
    assert "Samsung TVs" in c.get("/en/prices/tvs/samsung").text
    gone = c.get("/en/prices/tvs/65-inch", follow_redirects=False)  # one product: no page, sent to its section
    assert gone.status_code == 302 and gone.headers["location"] == "https://example.test/en/prices/tvs"
    assert "/en/prices/tvs" in c.get("/en/prices").text
    shelf = c.get("/en/p").text
    assert "/en/p/tcl-55" in shelf and "TVs" in shelf and not _no_arabic_words(shelf)
    home = c.get("/en").text
    assert "Catchna" in home and 'action="/"' in home and "/en/prices/tvs" in home and not _no_arabic_words(home)
    assert c.get("/en/p/nothing-here").status_code == 404

    sm = c.get("/sitemap.xml").text
    for u in ("/en</loc>", "/en/p</loc>", "/en/p/lg-55</loc>", "/en/prices/tvs/55-inch</loc>", "/p/lg-55</loc>"):
        assert u in sm


def test_english_words_for_sizes_and_advice():
    assert english.size("55 بوصة") == "55-inch" and english.size("256 جيجا") == "256GB"
    assert english.label({"section": "phones", "facet": "brand", "value": "Samsung"}) == "Samsung mobile phones"
    assert english.advice({"kind": "wait", "change": -0.1, "days": 30, "at_low": 0}).startswith("Prices are going down")
    assert english.twin("p/x") == "en/p/x" and english.twin("coupons") is None


def test_english_deals_page(monkeypatch):
    now = time.time()
    got = {"checked_at": now, "deals": [
        {"url": "https://www.jumia.com.eg/tv-1", "store": "Jumia", "category": "tvs", "kind": "drop", "pct": 20,
         "title": "Samsung 55 Inch TV", "price": 16000, "was": 20000, "image": "", "checked_at": now, "real": True},
        {"url": "https://www.amazon.eg/dp/B1", "store": "Amazon.eg", "category": "phones", "kind": "store", "pct": 30,
         "title": "Realme 12 Pro", "price": 9000, "was": 13000, "image": "", "checked_at": now}]}
    async def now_deals():
        return got
    monkeypatch.setattr(main, "_deals_now", now_deals)
    monkeypatch.setattr(main, "_deals_later", lambda got: None)
    main._DEALS_PAGE_EN.clear()
    c = TestClient(main.app, base_url="https://example.test")
    html = c.get("/en/deals").text
    assert '<html lang="en" dir="ltr"' in html and "best deals in Egypt" in html
    assert "EGP 16,000" in html and "Samsung 55 Inch TV" in html and "Price history" in html
    assert '<link rel="alternate" hreflang="ar" href="https://example.test/deals">' in html
    assert not _no_arabic_words(html), _no_arabic_words(html)
    main._DEALS_PAGE.clear()
    arabic = c.get("/deals").text
    assert 'href="/en/deals"' in arabic and "16,000 ج.م" in arabic  # the Arabic page is unchanged, links English
    assert "/en/deals</loc>" in c.get("/sitemap.xml").text


def test_english_brands_page_and_its_arabic_twin():
    main._BRANDS_PAGE.clear()
    db.brand_add("mavin-wear.com", "Mavin", "active", "owner", "shopify")
    now = time.time()
    rows = [{"url": f"https://mavin-wear.com/products/p{i}", "domain": "mavin-wear.com", "title": t, "kind": k,
             "gender": "men", "price": p, "old_price": None, "image": "", "sizes": s, "all_sizes": s, "seen_at": now}
            for i, (t, k, p, s) in enumerate([("Zip Hoodie", "hoodie", 1200, "|M|L|"), ("Slim Jeans", "jeans", 900, "|32|")])]
    db.brand_products_save("mavin-wear.com", rows, now - 1)
    c = TestClient(main.app, base_url="https://example.test")
    page = c.get("/en/brands").text
    assert "Zip Hoodie" in page and "Slim Jeans" in page and "<i dir=\"auto\">M</i><i dir=\"auto\">L</i>" in page and "EGP 1,200" in page
    assert 'hreflang="ar" href="https://example.test/brands"' in page and 'lang="en"' in page
    assert not _no_arabic_words(page), _no_arabic_words(page)
    only = c.get("/en/brands", params={"kind": "jeans"}).text
    assert "Slim Jeans" in only and "Zip Hoodie" not in only
    assert "Zip Hoodie" in c.get("/en/brands", params={"q": "hoodie"}).text
    arabic = c.get("/brands").text  # the Arabic page stays Arabic and names its twin
    assert "1,200 ج.م" in arabic and 'hreflang="en" href="https://example.test/en/brands"' in arabic
    assert "/en/brands" in c.get("/sitemap.xml").text
