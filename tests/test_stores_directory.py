"""Store pages (/stores, app/storepages.py): each store's checked deals and where it was the cheapest, from our own
checks only (the shop pages every European price comparison site has, with measured facts instead of ratings)."""
import time

from app import storepages


def _page(slug, name, *offers):
    now = time.time()
    return {"slug": slug, "name": name, "category": "tvs", "checked_at": now,
            "offers": [{"title": name, "store": st, "url": f"https://{dom}/{slug}", "price": price, "image": "",
                        "checked_at": now} for st, dom, price in offers]}


def _fresh(page):
    return page["offers"]


LISTED = [
    _page("lg-55", "LG 55 Inch", ("B.TECH", "btech.com", 17000), ("Jumia", "www.jumia.com.eg", 18000)),
    _page("tcl-65", "TCL 65 Inch", ("Jumia", "www.jumia.com.eg", 25000), ("B.TECH", "btech.com", 26000)),
    _page("sam-43", "Samsung 43 Inch", ("B.TECH", "btech.com", 11000), ("Jumia", "www.jumia.com.eg", 11000)),
    _page("hisense-50", "Hisense 50 Inch", ("B.TECH", "btech.com", 14000)),
    _page("tiny", "Shop TV", ("Tiny", "tinyshop.com", 9000)),
]
DEALS = [
    {"title": "LG 55 Inch", "url": "https://btech.com/lg-55", "store": "B.TECH", "price": 17000, "was": 19000,
     "pct": 11, "kind": "drop", "checked_at": time.time()},
    {"title": "Fan", "url": "https://btech.com/fan", "store": "B.TECH", "price": 900, "was": 1200, "pct": 25,
     "kind": "store", "hist": [[time.time() - 86400 * d, 1200] for d in (5, 4)], "checked_at": time.time()},
    {"title": "Iron", "url": "https://btech.com/iron", "store": "B.TECH", "price": 800, "was": 1000, "pct": 20,
     "kind": "store", "hist": [], "checked_at": time.time()},
]


def test_store_numbers_come_from_our_checks():
    got = storepages.build(LISTED, DEALS, _fresh)
    assert list(got)[:2] == ["btech", "jumia"] and "tinyshop" not in got  # a store with one product gets no page
    b = got["btech"]
    assert (b["products"], b["compared"], b["cheapest"]) == (4, 3, 1)  # a tie (sam-43) is nobody's win
    assert (b["drops"], b["claims"], b["backed"]) == (1, 2, 1)  # the fan's "before" price was seen, the iron's not
    assert [i["slug"] for i in b["cheapest_items"]] == ["lg-55"] and b["cheapest_items"][0]["next"] == 18000
    assert got["jumia"]["cheapest"] == 1 and got["jumia"]["domain"] == "jumia.com.eg"
    facts = " ".join(storepages.facts(b))
    assert "4 منتجات" in facts and "كان الأرخص في 1 من 3 منتجات" in facts and "في 1 منهم" in facts


def test_slugs():
    assert storepages.slug_of("www.jumia.com.eg") == "jumia"
    assert storepages.slug_of("dreamstores-eg.com") == "dreamstores-eg"


def test_store_pages_routes_and_sitemap(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app import db, llm, main
    from tests.test_price_index import _tv
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._PRICE_INDEX.clear()
    main._STORES.clear()
    try:
        _tv("samsung-55", "Samsung Crystal 55 Inch", "Samsung", 18000)
        _tv("lg-55", "LG UHD 55 Inch", "LG", 17000)
        _tv("tcl-65", "TCL P7 65 Inch", "TCL", 25000)
        c = TestClient(main.app, base_url="https://example.test")
        hub = c.get("/stores")
        assert hub.status_code == 200 and "/stores/jumia" in hub.text and "جوميا" in hub.text
        page = c.get("/stores/jumia")
        assert page.status_code == 200 and "عروض جوميا" in page.text and "BreadcrumbList" in page.text
        gone = c.get("/stores/nothing", follow_redirects=False)  # not followed now: to the stores list, not a 404
        assert gone.status_code == 302 and gone.headers["location"] == "https://example.test/stores"
        assert "/stores/jumia" in c.get("/sitemap.xml").text
        api = c.get("/api/stores/jumia").json()
        assert api["products"] == 3 and api["name"] == "جوميا" and api["facts"]
        assert c.get("/api/stores").json()["stores"][0]["slug"] == "jumia"
    finally:
        main._PRICE_INDEX.clear()
        main._STORES.clear()


def test_store_category_pages_and_english(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app import db, llm, main
    from tests.test_price_index import _tv
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._PRICE_INDEX.clear()
    main._STORES.clear()
    try:
        _tv("samsung-55", "Samsung Crystal 55 Inch", "Samsung", 18000)
        _tv("lg-55", "LG UHD 55 Inch", "LG", 17000)
        _tv("tcl-65", "TCL P7 65 Inch", "TCL", 25000)
        c = TestClient(main.app, base_url="https://example.test")
        page = c.get("/stores/jumia/tvs")
        assert page.status_code == 200 and "عروض جوميا على" in page.text and "/stores/jumia" in page.text
        gone = c.get("/stores/jumia/fridges", follow_redirects=False)  # no fridges followed there: no thin page
        assert gone.status_code == 302 and gone.headers["location"] == "https://example.test/stores/jumia"
        assert "/stores/jumia/tvs" in c.get("/stores/jumia").text
        en = c.get("/en/stores/jumia/tvs")
        assert en.status_code == 200 and "Jumia deals on TVs" in en.text and 'hreflang="ar"' in en.text
        assert c.get("/en/stores").status_code == 200 and 'hreflang="en"' in c.get("/stores").text
        sm = c.get("/sitemap.xml").text
        assert "/stores/jumia/tvs" in sm and "/en/stores/jumia" in sm
        assert c.get("/api/stores/jumia").json()["categories"][0]["key"] == "tvs"
    finally:
        main._PRICE_INDEX.clear()
        main._STORES.clear()
