"""A price page shows only offers of its own size, and one product has one address (live 2026-12-27: Dream 2000's
256GB iPhone 17 Pro at 89,900 was the 512GB page's cheapest; its 512GB iPhone 18 Pro Max the 256GB page's dearest;
OPPO Reno 16F had two pages, "reno-16f" and "reno16f")."""
import json
import time

from app import pages


def test_an_offer_naming_another_storage_is_not_this_page_s():
    assert pages.other_size("Apple iPhone 17 Pro - 12GB / 256GB / Cosmic Orange", "512GB")
    assert pages.other_size("Apple iphone 18 pro max - 512GB / Burgundy", "256GB")
    assert not pages.other_size("Apple iPhone 17 Pro - 512GB, 5G - Cosmic Orange", "512GB")
    assert not pages.other_size("Apple iPhone 17 Pro , 512 GB , 12 GB , 5G", "512GB")  # 12 GB is memory
    assert not pages.other_size("Apple iPhone 17 Pro Max 6.9 inch 5G", "256GB")  # names no storage: says nothing
    assert pages.other_size("iPhone 17 Pro Max 512GB", "1TB") and not pages.other_size("iPhone 17 Pro Max 1TB", "1TB")
    assert pages.other_size("Samsung Crystal 50 Inch 4K TV", "55 inch")


def test_the_page_drops_offers_of_another_size_at_once():
    now = time.time()
    page = {"slug": "apple-iphone-17-pro-512gb", "name": "Apple iPhone 17 Pro 512GB", "category": "phones",
            "offers": [{"title": "Apple iPhone 17 Pro - 12GB / 256GB / Cosmic Orange", "price": 89900, "checked_at": now},
                       {"title": "Apple iPhone 17 Pro - 512GB, 5G - Cosmic Orange", "price": 109990, "checked_at": now},
                       {"title": "Apple iPhone 17 Pro 512 GB Silver", "price": 109999, "checked_at": now}]}
    assert [o["price"] for o in pages.fresh_offers(page)] == [109990, 109999]


def _row(url, title, price, line, size, store="Jumia"):
    attrs = {"brand": "OPPO", "line": line, "size": size, "kind": "smartphone"}
    return {"url": url, "store": store, "title": title, "price": price, "category": "phones", "attrs": json.dumps(attrs)}


def test_a_row_read_as_another_size_leaves_the_group_and_spellings_share_one_page():
    rows = [_row("https://a/1", "OPPO Reno 16F 256GB", 29250, "Reno 16F", "256GB"),
            _row("https://b/2", "OPPO Reno16F 5G - 8GB RAM - 256GB", 27999, "Reno16F", "256GB", store="KAZA"),
            # its listing now shows another option than the one it was read as
            _row("https://c/3", "Oppo Reno 16F - 8GB / 128GB", 22000, "Reno 16F", "256GB", store="Dream 2000")]
    got = pages.groups(rows)
    assert len(got) == 1 and got[0]["slug"] == "oppo-reno-16f-256gb"
    assert sorted(r["price"] for r in got[0]["rows"]) == [27999, 29250]


def test_the_other_spelling_sends_to_the_kept_page():
    listed = [{"slug": "oppo-reno-16f-256gb"}, {"slug": "oppo-reno16f-256gb"}]
    assert pages.twin("oppo-reno16f-256gb", listed) == "oppo-reno-16f-256gb"
    assert pages.twin("oppo-reno-16f-256gb", listed) is None


def test_the_old_address_answers_301_and_leaves_the_lists(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import db, llm, main
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._PRICE_INDEX.clear()
    main._PRODUCTS_PAGE.clear()
    now = time.time()
    try:
        for slug, name, price in (("oppo-reno-16f-256gb", "OPPO Reno 16F 256GB", 29250),
                                  ("oppo-reno16f-256gb", "OPPO Reno16F 256GB", 27999)):
            url = f"https://www.jumia.com.eg/{slug}"
            db.save_product_page(slug, "EG", name, "phones", "OPPO", [url],
                                 [{"title": name, "store": "Jumia", "url": url, "price": price, "old_price": None,
                                   "image": "", "checked_at": now}], now)
        assert [p["slug"] for p in pages.listed()] == ["oppo-reno-16f-256gb"]
        c = TestClient(main.app, base_url="https://example.test", follow_redirects=False)
        r = c.get("/p/oppo-reno16f-256gb")
        assert r.status_code == 301 and r.headers["location"] == "/p/oppo-reno-16f-256gb"
        assert c.get("/en/p/oppo-reno16f-256gb").headers["location"] == "/en/p/oppo-reno-16f-256gb"
        assert c.get("/p/oppo-reno-16f-256gb").status_code == 200
    finally:
        db.close()
