"""Every visit to /deals and /brands (site and app) shows other things first (mahdy 2026-12-27): a returning shopper
used to see the same deals and brands in front each time. Every brand counted, each one's avatar gets its turn in
front, and a featured brand gets a little more room."""
import random
import time

import pytest
from fastapi.testclient import TestClient

from app import brands, db, llm, main


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._BRANDS_PAGE.clear()
    yield
    db.close()


def _shops(n_shops=50, per_shop=4):
    now = time.time()
    for s in range(n_shops):
        d = f"shop{s}.com"
        db.brand_add(d, f"Shop {s}", "active", "owner", "shopify")
        db.brand_products_save(d, [{"url": f"https://{d}/products/{i}", "domain": d, "title": f"Hoodie {s}-{i}",
                                    "kind": "hoodie", "gender": "", "price": 500 + i, "old_price": None,
                                    "image": f"https://{d}/{i}.jpg", "sizes": "|M|", "all_sizes": "|M|",
                                    "seen_at": now} for i in range(per_shop)], now - 1)


def test_each_order_shows_other_brands_first_and_its_pages_never_repeat():
    _shops()
    since = brands.shown_since()
    firsts = {tuple(r["domain"] for r in db.brand_products_find(since, limit=10, seed=s)) for s in range(1, 6)}
    assert len(firsts) > 1  # other brands in front in another visit
    one = db.brand_products_find(since, limit=10, seed=3)
    assert one == db.brand_products_find(since, limit=10, seed=3)  # the same order across one visit's pages
    first_round = db.brand_products_find(since, limit=50, seed=3)
    assert len({r["domain"] for r in first_round}) == 50  # still every brand in turn
    pages = [r["url"] for p in range(4) for r in db.brand_products_find(since, limit=50, skip=50 * p, seed=3)]
    assert len(pages) == len(set(pages)) == 200


def test_a_featured_brand_gets_two_turns_each_round():
    _shops(n_shops=10, per_shop=6)
    got = db.brand_products_find(brands.shown_since(), limit=12, seed=7, featured=("shop4.com",))
    assert sum(r["domain"] == "shop4.com" for r in got) >= 2
    assert sum(r["domain"] == "shop1.com" for r in got) <= 2


def test_the_page_counts_every_brand_and_shuffles_the_avatars(monkeypatch):
    _shops()
    monkeypatch.setattr(brands, "FEATURED", ("shop33.com",))
    c = TestClient(main.app)
    page = c.get("/brands")
    assert "<b>50</b> براند" in page.text  # was capped at 40 avatars, and the number counted the avatars
    assert "no-cache" in page.headers["cache-control"]  # never kept: the next visit gets a new order
    m = __import__("re").search(r'href="/brands\?seed=(\d+)&amp;page=2"', page.text)
    assert m  # the next page keeps this visit's order
    rows, facets, listed, f = main.asyncio.run(main._brands_find("", "", "", "", "", "", "new", 1, "", "", "5"))
    shops, *_ = main._brands_choices(facets, listed)
    orders = {tuple(b["v"] for b in main._brand_faces([], shops, facets, s)[:5]) for s in ("1", "2", "3", "4")}
    assert len(orders) > 1
    for s in ("1", "2", "3", "4", "9"):
        assert "shop33.com" in [b["v"] for b in main._brand_faces([], shops, facets, s)[:main.BRAND_FEATURED_FRONT]]
    api = c.get("/api/brands").json()
    assert api["seed"] and len(api["faces"]) == 50
    again = c.get(f"/api/brands?seed={api['seed']}&page=2").json()
    assert not {p["url"] for p in api["products"]} & {p["url"] for p in again["products"]}
    assert c.get("/api/brands?sort=cheap").json()["seed"] == ""  # a price order stays a price order


def _deal(n, **kw):
    return {"title": f"Thing {n}", "store": "Jumia", "url": f"https://www.jumia.com.eg/t{n}.html", "image": None,
            "price": 100, "was": 150, "pct": 33, "kind": "store", "category": "phones", "hist": [], **kw}


def test_the_deals_come_in_a_new_order_each_visit_strongest_up_front_more_often():
    parts = main._deals_parts({"checked_at": time.time(),
                               "deals": [_deal(n, real=n < 10) for n in range(60)]}, "x")
    first = []
    for s in range(200):
        html = main._deals_join(parts, random.Random(s))
        assert html.count('class="deal"') == 60 and "{I}" not in html and "{HIDE}" not in html
        first.append(html.split('data-u="', 1)[1].split('"', 1)[0])
    assert len(set(first)) > 3
    # the real ones (10 of 60) open the page more often than their share
    assert sum(u.split("/t")[1].split(".")[0] in {str(n) for n in range(10)} for u in first) >= 45  # 33 by share
    assert main._deals_html({"checked_at": time.time(), "deals": [_deal(1)]}, "x").count('data-i="0"') == 1


def test_the_apps_deals_come_shuffled_too():
    rows = [_deal(n) for n in range(30)]
    a = [d["url"] for d in main._deals_for_app(rows, random.Random(1))]
    b = [d["url"] for d in main._deals_for_app(rows, random.Random(2))]
    assert sorted(a) == sorted(b) and a != b
