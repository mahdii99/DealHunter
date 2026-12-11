"""The real deals section (mahdy 2026-12-11): only drops we saw ourselves on the same store page, the higher price
held for a week or more before it, never the store's crossed-out number; shoes and cosmetics first."""
import time

from app import deals, main

DAY = 86400


def _deal(title, cat="phones", price=100, was=150, hist=None, **kw):
    return {"title": title, "store": "Jumia", "url": f"https://www.jumia.com.eg/{abs(hash(title))}.html", "image": None,
            "price": price, "was": was, "pct": round((was - price) / was * 100), "kind": "store", "category": cat,
            "hist": hist or [], **kw}


def _held(now, price=1000, days=10, then=800, dropped_days_ago=1):
    """A page read once a day at `price` for `days` days, then at `then`."""
    start = now - (days + dropped_days_ago) * DAY
    return [[start + k * DAY, price] for k in range(days)] + [[now - dropped_days_ago * DAY, then], [now, then]]


def test_a_drop_we_saw_on_the_page_for_a_week_is_sure_and_uses_our_lowest_price():
    now = time.time()
    hist = _held(now)
    hist[3][1] = 950  # the lowest we saw before the drop: that's the "before" price, not the store's 1,500
    got = deals.sure(_deal("Nike Air Max", price=800, was=1500, hist=hist), now)
    assert got and got["was"] == 950 and got["pct"] == 16 and got["seen"] == 10


def test_not_sure_without_enough_of_our_own_readings():
    now = time.time()
    assert deals.sure(_deal("A", price=800, hist=_held(now, days=3)), now) is None  # 3 days only
    assert deals.sure(_deal("B", price=800, hist=[[now - 20 * DAY, 1000], [now - 9 * DAY, 1000]]), now) is None  # 2 reads
    assert deals.sure(_deal("C", price=800, was=1500), now) is None  # the store's word alone
    assert deals.sure(_deal("D", price=980, hist=_held(now, then=980)), now) is None  # 2%: no deal
    assert deals.sure(_deal("E", price=800, hist=_held(now, dropped_days_ago=10)), now) is None  # its usual price now


def test_a_price_raised_before_the_sale_is_not_a_real_deal():
    """1,000 -> 1,400 for a few days -> "sale" 1,000: back to its usual price, nothing real."""
    now = time.time()
    hist = [[now - (20 - k) * DAY, 1000] for k in range(12)] + [[now - (8 - k) * DAY, 1400] for k in range(6)]
    assert deals.sure(_deal("Perfume", price=1000, was=1400, hist=hist + [[now, 1000]]), now) is None


def test_a_drop_some_days_ago_is_a_candidate_for_the_list():
    now = time.time()
    row = {"title": "Adidas Sneakers", "store": "Jumia", "url": "u", "price": 800, "old_price": None,
           "category": "fashion"}
    points = [{"seen_at": t, "price": p} for t, p in _held(now, dropped_days_ago=3)]
    got = deals._candidate(row, points, now)
    assert got and got["kind"] == "drop" and got["was"] == 1000 and got.get("sure")


def test_page_opens_on_real_deals_shoes_and_cosmetics_first():
    now = time.time()
    phone = _deal("Samsung Galaxy A56", price=8000, was=12000, hist=_held(now, 9000, then=8000))
    shoe = _deal("Puma Men Running Shoes", "fashion", price=800, hist=_held(now))
    lipstick = _deal("Maybelline Lipstick", "makeup", price=200, was=400, hist=_held(now, 250, then=200))
    claim = _deal("Claimed TV", "tvs", price=8500, was=10000)
    many = [_deal(f"Perfume {i}", "perfumes", price=800, hist=_held(now)) for i in range(main.MIN_SURE_SHOWN)]
    html = main._deals_html({"checked_at": now, "deals": [phone, claim, shoe, lipstick] + many}, "x")
    assert 'data-kdef="sure"' in html and "💯 عروض حقيقية" in html
    order = [html.index('data-u="' + d["url"]) for d in (shoe, lipstick, phone, claim)]
    assert order == sorted(order)  # shoes/cosmetics, then other real deals, then the rest
    card = html[html.index('data-u="' + lipstick["url"]):]
    card = card[:card.index("</div>")]
    # our own 250, not the store's 400
    assert "data-sure=1" in card and "<s>250 ج.م</s>" in card and "400" not in card and "-20%" in card
    claim_card = html[html.index('data-u="' + claim["url"]):]
    assert "data-sure" not in claim_card[:claim_card.index("</div>")]
    few = main._deals_html({"checked_at": now, "deals": [shoe, claim]}, "x")
    assert 'data-kdef="all"' in few and "💯 عروض حقيقية" in few


def test_shoes_and_cosmetics_get_more_places_on_the_deals_page():
    """mahdy 2026-12-11: more sneakers and cosmetics among all deals, not only the real ones."""
    from app import catalog
    assert "shoes" in catalog.CATEGORIES and deals.KIND_CATEGORY["shoes"] == "shoes"
    rows = ([_deal(f"Phone {i}", "phones", price=8000, was=10000) for i in range(6)]
            + [_deal(f"Lipstick {i}", "makeup", price=200, was=400) for i in range(6)]
            + [_deal(f"Nike Sneakers {i}", "shoes", price=1500, was=2500) for i in range(6)])
    first = [d["category"] for d in deals.shopper_order(rows)[:10]]
    assert first.count("makeup") == 4 and first.count("shoes") == 4 and first.count("phones") == 2
