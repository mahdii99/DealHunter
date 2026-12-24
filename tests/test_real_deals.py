"""The real deals section (mahdy 2026-12-11): only drops we saw ourselves on the same store page, the higher price
held for a week or more before it, never the store's crossed-out number; shoes and cosmetics first."""
import hashlib
import time

from app import deals, main

DAY = 86400


def _letters(title: str) -> str:
    """A stable page name with no digits (hash() changes every run, and a card's link with "400" in it failed a check
    that the store's 400 isn't shown)."""
    return hashlib.md5(title.encode()).hexdigest().translate(str.maketrans("0123456789", "ghijklmnop"))


def _deal(title, cat="phones", price=100, was=150, hist=None, **kw):
    return {"title": title, "store": "Jumia", "url": f"https://www.jumia.com.eg/{_letters(title)}.html", "image": None,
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
    # one confirmed tab (mahdy 2026-12-14: "real" and "measured" merged), the real ones first in it
    assert 'data-kdef="ok"' in html and html.count(main.SURE_TAB) == 1 and 'data-v="sure"' not in html
    assert "عروض حقيقية" not in html and "قسناه بنفسنا" not in html
    order = [html.index('data-u="' + d["url"]) for d in (shoe, lipstick, phone, claim)]
    assert order == sorted(order)  # shoes/cosmetics, then other real deals, then the rest
    card = html[html.index('data-u="' + lipstick["url"]):]
    card = card[:card.index("</div>")]
    # our own 250, not the store's 400
    assert "data-sure=1" in card and "<s>250 ج.م</s>" in card and "400" not in card and "-20%" in card
    claim_card = html[html.index('data-u="' + claim["url"]):]
    assert "data-sure" not in claim_card[:claim_card.index("</div>")]
    few = main._deals_html({"checked_at": now, "deals": [shoe, claim]}, "x")
    assert 'data-kdef="all"' in few and main.SURE_TAB in few


def test_shoes_and_cosmetics_get_more_places_on_the_deals_page():
    """mahdy 2026-12-11: more sneakers and cosmetics among all deals, not only the real ones."""
    from app import catalog
    assert "shoes" in catalog.CATEGORIES and deals.KIND_CATEGORY["shoes"] == "shoes"
    rows = ([_deal(f"Phone {i}", "phones", price=8000, was=10000) for i in range(6)]
            + [_deal(f"Lipstick {i}", "makeup", price=200, was=400) for i in range(6)]
            + [_deal(f"Nike Sneakers {i}", "shoes", price=1500, was=2500) for i in range(6)])
    first = [d["category"] for d in deals.shopper_order(rows)[:10]]
    assert first.count("makeup") == 4 and first.count("shoes") == 4 and first.count("phones") == 2


def test_app_gets_the_real_deals_first_with_our_own_before_price():
    """The phone app's deals tab matches /deals: the real (💯) deals first and counted as confirmed, with the price
    we saw ourselves, not the store's crossed-out one."""
    now = time.time()
    claim = _deal("Claimed TV", "tvs", price=8500, was=10000)
    lipstick = _deal("Maybelline Lipstick", "makeup", price=200, was=400, hist=_held(now, 250, then=200))
    got = main._deals_for_app([claim, lipstick])
    assert [d["title"] for d in got] == ["Maybelline Lipstick", "Claimed TV"]
    assert got[0]["proven"] and got[0]["sure"] and got[0]["was"] == 250 and got[0]["pct"] == 20
    assert not got[1]["proven"] and got[1]["sure"] is None


def _read(*prices, last_hours=5):
    """Readings a little under a day apart, the last one some hours ago."""
    now = time.time()
    return [[now - last_hours * 3600 - (len(prices) - 1 - i) * 22 * 3600, p] for i, p in enumerate(prices)]


def test_one_odd_reading_never_proves_a_discount():
    """Live 2026-12-24: a phone at 11,970 was shown (and could be sent in alerts) as a confirmed -80% from 61,000."""
    from app import interests, telegram
    now = time.time()
    phone = _deal("Infinix Smart 20", price=11970, was=61000, hist=_read(13970, 59970, 21970, 9970, 11970), kind="drop", real=True,
                  was_from="store", checked_at=now)
    assert deals.settled(phone) is None  # dearer than two days ago, and 61,000 was read once: no deal at all
    spike = _deal("Headphones", price=1699, was=4999, hist=_read(2000, 2000, 2000, 4999, 1699), was_from="store", checked_at=now)
    assert not deals.proven(phone) and not deals.proven(spike) and deals.settled(spike) is None
    assert not interests.good(phone, now) and telegram.picks([phone, spike], now) == []
    # the same small claim stays listed as the store's word, never as ours
    small = deals.settled(_deal("Kettle", price=850, was=1000, hist=_read(850, 1000, 850), was_from="store"))
    assert small["kind"] == "store" and not deals.proven(small)


def test_a_drop_is_measured_from_a_price_we_read_not_the_stores_claim():
    shoes = _deal("Reebok", price=1850, was=6179, hist=_read(4325, 4325, 1850), kind="drop", real=True, was_from="store")
    got = deals.settled(shoes)
    assert (got["was"], got["pct"], got["was_from"], got["kind"]) == (4325, 57, "ours", "drop") and deals.proven(got)
    # the store's own number stays when we saw the page ask it
    held = deals.settled(_deal("Shampoo", price=180, was=360, hist=_read(360, 360, 180), kind="drop", was_from="store"))
    assert (held["was"], held["pct"], held["was_from"]) == (360, 50, "store") and deals.proven(held)
    # a product we read once before today: only the store's claim, and too big a one to list unproven
    assert deals.settled(_deal("Nike", price=9000, was=22000, hist=_read(11800, 9000), kind="drop", was_from="store")) is None
    assert deals.settled(_deal("Nike", price=9000, was=11800, hist=_read(11800, 9000), kind="drop", was_from="ours")) is None


def test_two_readings_of_one_day_are_one_proof():
    now = time.time()
    d = _deal("Phone", price=8000, was=10000, hist=[[now - 30 * 3600, 10000], [now - 26 * 3600, 10100], [now, 8000]], kind="drop")
    assert not deals.proven(d)


def test_a_price_equal_to_todays_does_not_back_a_small_before_price():
    assert not deals.proven(_deal("Soap", price=950, was=1000, hist=_read(950, 950, 950)))


def test_the_history_sheet_says_the_same_as_the_real_deal_badge():
    """Live 2026-12-24: a perfume at 960 (1,520 for 25 days) was a 💯 real deal, and its price history said "its usual
    price", only because the drop was seen yesterday and not today."""
    from app import pricechart
    now = time.time()
    for ago in (0, 0.5, 1.4, 3, 6.5):
        hist = [[now - (ago + k) * DAY, 1520] for k in range(25, 0, -1)]
        hist += [[now - (ago - k) * DAY, 960] for k in range(int(ago) + 1)] if ago else []
        d = _deal("MUSC Oud Emarati", price=960, was=1520, hist=hist, kind="drop")
        points = [{"seen_at": t, "price": p} for t, p in hist]
        assert deals.sure(d, now) and pricechart.verdict(points, 960, 1520, now)["kind"] == "real", ago
    # today's price for longer than the higher one: its usual price, on the card and in the sheet
    hist = [[now - k * DAY, 1520 if k > 20 else 960] for k in range(28, -1, -1)]
    d = _deal("MUSC Oud Emarati", price=960, was=1520, hist=hist, kind="drop", was_from="ours")
    assert deals.settled(d, now) is None
    assert pricechart.verdict([{"seen_at": t, "price": p} for t, p in hist], 960, None, now)["kind"] == "usual"
    # cheaper than today since the higher price: no real deal, and the sheet says it was cheaper
    hist = _held(now, days=12, then=700)[:-1] + [[now, 800]]
    assert deals.sure(_deal("Phone", price=800, was=1000, hist=hist), now) is None
    assert pricechart.verdict([{"seen_at": t, "price": p} for t, p in hist], 800, 1000, now)["kind"] == "higher"


def test_a_whole_store_dropping_the_same_percent_with_little_history_is_its_own_claim():
    """Live 2026-12-24: 104 products of one store "dropped" 20% the day its pages were read right again (its crossed-out
    price had been read as the price)."""
    now = time.time()
    fake = [_deal(f"Fridge {i}", price=8000 + i * 80, was=10000 + i * 100, kind="drop", was_from="store", checked_at=now,
                  hist=_read(10000 + i * 100, 10000 + i * 100, 8000 + i * 80)) for i in range(10)]
    week = _deal("Washer", price=8000, was=10000, kind="drop", was_from="store", hist=_held(now, 10000, 10, 8000), checked_at=now)
    other = _deal("Phone", price=9000, was=10000, kind="drop", was_from="store", hist=_read(10000, 10000, 9000), checked_at=now)
    got = {d["title"]: d for d in deals.in_step([*fake, week, other], now)}
    assert len(got) == 12 and not any(deals.proven(got[d["title"]]) or got[d["title"]]["kind"] == "drop" for d in fake)
    assert deals.sure(got["Washer"], now) and deals.proven(got["Phone"])
    # a few of them alone prove nothing about the store, and a marked deal stays marked on the next read
    assert all(deals.proven(d) for d in deals.in_step(fake[:5], now))
    again = [s for d in got.values() if (s := deals.settled(d, now))]
    assert not any(deals.proven(d) for d in again if d["title"].startswith("Fridge"))


def test_a_price_that_is_the_usual_one_for_weeks_is_never_a_confirmed_discount():
    """Live 2026-12-24: cards labelled confirmed whose own price history said "its usual price" or "it was cheaper"."""
    from app import interests
    now = time.time()
    long_ago = [[now - k * DAY, 1540 if k <= 21 else 1800] for k in range(28, -1, -1)]
    spike = [[now - k * DAY, 1800 if k in (4, 5) else 1540] for k in range(20, -1, -1)]
    for hist in (long_ago, spike):
        d = _deal("Perfume", "perfumes", price=1540, was=1800, hist=hist, was_from="store", checked_at=now)
        got = deals.settled(d, now)
        assert got["kind"] == "store" and not deals.proven(got, now) and not interests.good(got, now)
        assert deals.settled({**d, "was": 1810 * 1.3, "hist": hist}, now) is None  # over 20%: not listed unproven


def test_every_measured_discount_comes_before_the_stores_claims():
    now = time.time()
    claim = _deal("Claim", price=850, was=1000)
    seen = _deal("Seen", price=900, was=1000, kind="drop", hist=_read(1000, 1000, 900))
    real = _deal("Real", price=800, was=1000, kind="drop", hist=_held(now))
    assert [d["title"] for d in deals.sure_first([claim, seen, claim, real])] == ["Real", "Seen", "Claim", "Claim"]
