"""Price pages that beat other price sites in the search result itself (reviewer 2026-12-21): "checked on the store
page" in the title and description, a link to today's deals on every price page, every store's cheapest products get
a page (the Egyptian chains other sites don't read), and Raya Shop in our price list."""
import time

import pytest
from fastapi.testclient import TestClient

from app import catalog, coupons, db, deals, english, llm, main, market, pages

from tests.test_price_index import _tv


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._PRICE_INDEX.clear()
    main._PRODUCTS_PAGE.clear()
    monkeypatch.setitem(deals.KEPT, market.current().code, {"got": {"deals": [
        {"category": "tvs", "checked_at": time.time()}, {"category": "tvs", "checked_at": time.time()},
        {"category": "phones", "checked_at": time.time()}]}, "at": time.time(), "stale": False})
    yield
    db.close()


def _tvs():
    _tv("samsung-55", "Samsung Crystal 55 Inch", "Samsung", 18000)
    _tv("lg-55", "LG UHD 55 Inch", "LG", 17000)
    _tv("tcl-55", "TCL P7 55 Inch", "TCL", 15000)


def test_product_page_says_checked_on_the_store_page_in_title_and_description_and_links_the_deals():
    _tvs()
    c = TestClient(main.app, base_url="https://example.test")
    page = c.get("/p/lg-55").text
    assert "<title>سعر LG UHD 55 Inch في مصر النهارده (متأكد من صفحة المتجر)</title>" in page
    assert '<meta name="description" content="✓ السعر متأكد من صفحة المتجر. سعر LG UHD 55 Inch' in page
    assert 'href="/deals?cat=tvs"' in page and "عرضين على شاشات النهارده" in page
    en = c.get("/en/p/lg-55").text
    assert '<meta name="description" content="✓ Price checked on the store page.' in en
    assert 'href="/en/deals?cat=tvs"' in en and "2 deals on tvs today" in en


def test_a_page_with_no_checked_price_never_claims_one():
    _tv("old-55", "Old Brand 55 Inch", "Old", 9000, checked=time.time() - 30 * 3600)
    page = TestClient(main.app, base_url="https://example.test").get("/p/old-55").text
    assert "متأكد من صفحة المتجر" not in page.split("</title>")[0] and "| Catchna</title>" in page
    assert 'href="/deals"' in page  # (no deals of an unknown kind: the whole deals page)


def test_a_long_name_keeps_the_whole_title_short_enough_for_google():
    long = "Samsung Crystal UHD 4K Smart LED TV 55 Inch With Built In Receiver"
    assert main._price_title(long, True) == f"سعر {long} في مصر النهارده | Catchna"
    assert len(main._price_title("LG 55", True)) <= main.TITLE_MAX
    # live 2026-12-21: a usual phone name was too long with "النهارده", so the claim never showed
    assert main._price_title("Samsung Galaxy A07s 64GB", True) == "سعر Samsung Galaxy A07s 64GB في مصر النهارده (متأكد من صفحة المتجر)"
    mid = "Xiaomi Redmi Note 14 Pro Plus 5G 512GB"
    assert main._price_title(mid, True) == f"سعر {mid} في مصر (متأكد من صفحة المتجر)"


def test_price_index_pages_say_it_too_and_link_the_deals():
    _tvs()
    c = TestClient(main.app, base_url="https://example.test")
    c.get("/prices")
    idx = c.get("/prices/tvs/55-inch").text
    assert "(متأكد من صفحة المتجر)</title>" in idx and 'content="✓ الأسعار متأكدة من صفحة المتجر.' in idx
    assert 'href="/deals?cat=tvs"' in idx
    assert 'href="/en/deals?cat=tvs"' in c.get("/en/prices/tvs/55-inch").text


def _g(slug, *offers, stores=None):
    rows = [{"store": s, "price": p} for s, p in offers]
    return {"slug": slug, "category": "tvs", "stores": stores or len({s for s, _ in offers}), "rows": rows}


def test_every_store_gets_pages_for_the_products_it_sells_cheapest():
    # ranked by stores, the marketplaces' products filled the pages; B.TECH's cheaper offers never got one
    ranked = [_g(f"amazon-{i}", ("Amazon", 10000 + i), ("Jumia", 11000 + i), ("B.TECH", 12000 + i)) for i in range(30)]
    ranked += [_g(f"btech-{i}", ("B.TECH", 9000 + i), ("Amazon", 9500 + i)) for i in range(6)]
    ranked += [_g("raya-only", ("Raya Shop", 5000))]  # one store: "cheapest" means nothing
    picked = {g["slug"] for g in pages.spread(ranked, 10)}
    assert sum(s.startswith("btech-") for s in picked) == pages.STORE_CHEAPEST
    assert pages.cheapest_per_store(ranked).count("raya-only") == 0
    assert len(picked) == 10


def test_raya_shop_is_in_the_price_list_with_its_name():
    for kind in ("phones", "tvs", "washers", "fridges", "acs", "laptops"):
        addrs = catalog.CATEGORIES[kind]["stores"]["rayashop.com"]
        addrs = [addrs] if isinstance(addrs, str) else addrs
        assert addrs and all(a.startswith("https://www.rayashop.com/en/") and "?p=" not in a for a in addrs)
    assert coupons.store_name("rayashop.com") == "راية شوب" and english.STORE_EN["rayashop.com"] == "Raya Shop"
