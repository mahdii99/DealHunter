"""What leaves the database stays small (Supabase free plan: 5 GB egress a month, 500 MB database): memory for the
price list and product pages, only the rows a page needs, old repeated readings thinned. Same answers as before."""
import time

import pytest

from app import db


@pytest.fixture(autouse=True)
def _own_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.close()
    yield
    db.close()


def _list(n, **kw):
    return [{"url": f"https://shop.example/{i}", "price": 100 + i, "title": f"Phone {i}", "store": "shop", **kw}
            for i in range(n)]


def test_price_list_from_memory_sees_every_change():
    db.save_catalog(_list(5), "eg", "phones", history=False)
    first = db.catalog_since("eg", time.time() - 26 * 3600)
    assert len(first) == 5
    db.save_catalog([{"url": "https://shop.example/1", "price": 90, "title": "Phone 1", "store": "shop"},
                     {"url": "https://shop.example/new", "price": 50, "title": "New", "store": "shop"}], "eg", "phones",
                    history=False)
    db.save_guessed([("https://shop.example/2", '{"brand": "x"}', "x")])
    db.save_understood([("https://shop.example/3", '{"brand": "y"}', "y")])
    got = {r["url"]: r for r in db.catalog_since("eg", time.time() - 26 * 3600)}
    assert len(got) == 6 and got["https://shop.example/1"]["price"] == 90
    assert got["https://shop.example/2"]["attrs"] == '{"brand": "x"}'
    assert got["https://shop.example/3"]["attrs"] == '{"brand": "y"}'
    db._forget_memory()
    fresh = {r["url"]: r for r in db.catalog_since("eg", time.time() - 26 * 3600)}
    assert fresh == got


def test_product_pages_memory_follows_saves():
    now = time.time()
    db.save_product_page("a-1", "eg", "A 1", "phones", "A", ["u"], [{"price": 1, "url": "u"}], now)
    assert [p["slug"] for p in db.product_pages("eg", now - 6 * 3600)] == ["a-1"]
    db.save_product_page("b-2", "eg", "B 2", "phones", "B", ["v"], [{"price": 2, "url": "v"}], now + 1)
    db.save_product_page("a-1", "eg", "A one", "phones", "A", ["u"], [], now + 2)  # no offer: keeps the last good one
    mem = db.product_pages("eg", now - 6 * 3600)
    db._forget_memory()
    assert mem == db.product_pages("eg", now - 6 * 3600)
    assert [p["slug"] for p in mem] == ["b-2", "a-1"] and mem[1]["name"] == "A one" and mem[1]["offers"]


def test_last_prices_and_histories_unchanged():
    now = time.time()
    rows = [("eg", "u", "s", "t", p, None, 1, now - d * 86400) for d, p in ((5, 10.0), (3, 12.0), (1, 11.0))]
    db._db.run_many("INSERT INTO prices (market, url, store, title, price, old_price, in_stock, seen_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    assert db._last_prices(["u", "none"]) == {"u": (11.0, now - 86400)}
    assert [p["price"] for p in db.histories(["u"], now - 4 * 86400)["u"]] == [10.0, 12.0, 11.0]


def test_thin_prices_keeps_every_price_change():
    now = time.time()
    seq = [10, 10, 10, 12, 12, 10, 10]
    rows = [("eg", "u", "s", "t", float(p), None, 1, now - (60 - k) * 86400) for k, p in enumerate(seq)]
    rows += [("eg", "u", "s", "t", 10.0, None, 1, now - k * 86400) for k in (3, 2)]  # recent repeats stay
    db._db.run_many("INSERT INTO prices (market, url, store, title, price, old_price, in_stock, seen_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    assert db.thin_prices(batch=2) == 4
    left = [(round((now - p["seen_at"]) / 86400), p["price"]) for p in db.history("u")]
    assert left == [(60, 10.0), (57, 12.0), (55, 10.0), (3, 10.0), (2, 10.0)]


def test_brand_pages_read_only_their_own_rows():
    now = time.time()
    for d in ("a.example", "b.example"):
        db.brand_products_save(d, [{"url": f"https://{d}/{i}", "domain": d, "title": f"Shirt {i}", "kind": "tshirt",
                                    "gender": "", "price": 100 + i, "old_price": None, "image": "",
                                    "sizes": "|M|" if i % 2 else "|S|M|", "all_sizes": "|S|M|", "seen_at": now - i}
                                   for i in range(30)], now - 100)
    for order in ("new", "cheap"):
        every = db.brand_products_find(now - 3600, limit=100, order=order)
        assert [r["url"] for r in db.brand_products_find(now - 3600, limit=11, skip=20, order=order)] == \
            [r["url"] for r in every[20:31]]
    assert db.brand_facets(now - 3600)["sizes"] == {"S": 30, "M": 60}


def test_memory_kept_across_a_reconnect_to_the_same_database(tmp_path, monkeypatch):
    db.save_catalog(_list(3), "eg", "phones", history=False)
    db.catalog_since("eg", time.time() - 26 * 3600)
    db.close()  # the pooler dropped the connection
    db._db.run("SELECT 1")
    assert db._CATALOG_MEM
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "other.db")  # another database: nothing kept from the first
    db._db.run("SELECT 1")
    assert not db._CATALOG_MEM
