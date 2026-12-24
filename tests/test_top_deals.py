"""The home page's strip of the strongest confirmed discounts (Instinct 2026-12-24): only what /deals counts as
confirmed, never a store's claim, stores and sections mixed, nothing when too few."""
import asyncio
import hashlib
import json
import time

from app import deals, main

DAY = 86400


def _deal(title, store="jumia.com.eg", cat="phones", price=800, was=1000, hist=None, **kw):
    page = hashlib.md5(title.encode()).hexdigest().translate(str.maketrans("0123456789", "ghijklmnop"))
    return {"title": title, "store": store, "url": f"https://www.{store}/{page}.html", "image": None, "price": price,
            "was": was, "pct": round((was - price) / was * 100), "kind": "store", "category": cat, "hist": hist or [], **kw}


def _held(now, before=1000, then=800, days=10):
    """Read once a day at `before` for `days` days, dropped to `then` yesterday: a real (sure) deal."""
    start = now - (days + 1) * DAY
    return [[start + k * DAY, before] for k in range(days)] + [[now - DAY, then], [now, then]]


def _real(title, now, **kw):
    price, before = kw.pop("price", 800), kw.pop("before", 1000)
    return _deal(title, price=price, was=kw.pop("was", 1500), hist=_held(now, before, price), **kw)


def test_only_confirmed_deals_and_our_own_before_price():
    now = time.time()
    rows = [_real(f"Phone {k}", now, store=s, cat=c)
            for k, (s, c) in enumerate([("jumia.com.eg", "phones"), ("btech.com", "tvs"), ("amazon.eg", "shoes"),
                                        ("raya.com", "laptops")])]
    claim = _deal("Store says 60% off", store="noon.com", cat="perfumes", price=400, was=1000)  # never measured
    got = deals.top(rows + [claim], now)
    assert len(got) == 4 and claim["title"] not in [d["title"] for d in got]
    assert all(d["was"] == 1000 and d["pct"] == 20 for d in got)  # the price we saw, not the store's 1,500


def test_too_few_confirmed_deals_show_no_strip():
    now = time.time()
    rows = [_real(f"Phone {k}", now, store=f"shop{k}.com", cat=c) for k, c in enumerate(["phones", "tvs", "shoes"])]
    assert deals.top(rows, now) == []


def test_small_savings_and_tiny_drops_stay_out():
    now = time.time()
    rows = [_real("Pencil", now, price=20, before=40, store="a.com"),  # 50% but saves 20 pounds
            _real("TV", now, price=9500, before=10000, store="b.com", cat="tvs")]  # 5%
    assert deals.top(rows, now, least=1) == []


def test_one_store_or_section_never_fills_the_strip():
    now = time.time()
    rows = [_real(f"Jumia phone {k}", now, price=500, before=1000) for k in range(10)]  # the strongest, all one store
    rows += [_real(f"Other {k}", now, store=f"shop{k}.com", cat=c)
             for k, c in enumerate(["tvs", "shoes", "laptops", "perfumes", "fridges", "washers"])]
    got = deals.top(rows, now)
    assert len(got) == deals.TOP_SHOWN
    stores = [main.coupons.domain_of(d["url"]) for d in got]
    assert stores.count("jumia.com.eg") <= deals.TOP_PER_STORE
    assert max(stores.count(s) for s in stores) <= deals.TOP_PER_STORE
    assert got[0]["title"].startswith("Jumia phone")  # strongest first


def test_api_gives_the_strip_with_app_fields(monkeypatch):
    now = time.time()
    rows = [_real(f"Phone {k}", now, store=f"shop{k}.com", cat=c)
            for k, c in enumerate(["phones", "tvs", "shoes", "laptops", "perfumes"])]

    async def got():
        return {"checked_at": now, "deals": rows}
    monkeypatch.setattr(main, "_deals_now", got)
    monkeypatch.setattr(main, "_deals_later", lambda g: None)
    main._TOP_DEALS.clear()
    body = json.loads(asyncio.run(main.top_deals_api()).body)
    assert len(body["deals"]) == 5 and "hist" not in body["deals"][0]
    d = body["deals"][0]
    assert d["proven"] and d["sure"] and d["store_name"] and d["category_name"] and "store_en" in d


def test_api_with_no_list_yet_is_empty(monkeypatch):
    async def none():
        return None
    monkeypatch.setattr(main, "_deals_now", none)
    assert json.loads(asyncio.run(main.top_deals_api()).body) == {"deals": []}


def test_home_page_asks_for_the_strip_after_it_shows():
    page = (main.ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="top"' in page and "/api/deals/top" in page and "requestIdleCallback" in page
    assert page.count("topTitle:") == 2  # Arabic and English
