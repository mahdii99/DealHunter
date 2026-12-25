"""Interests picked at sign-up and deal alerts for those sections (app/interests.py)."""
import time

import pytest

from app import accounts, db, interests, main
from tests.test_accounts import _accounts_in_tmp, _signed_in  # noqa: F401  (the same temporary database)

DAY = 86400


def _deal(url, title, category, price, was, kind="drop", store="B.TECH"):
    # "drop" = below a price we read ourselves on two days: a discount we measured
    seen = [[time.time() - d * DAY, was] for d in (3, 2)] if kind == "drop" else []
    return {"url": url, "title": title, "category": category, "price": price, "was": was, "kind": kind,
            "pct": round((was - price) / was * 100), "store": store, "checked_at": time.time(), "hist": seen}


ROWS = [
    _deal("https://s/a15", "Samsung Galaxy A15 128GB", "phones", 5000, 6000),
    _deal("https://s/a25", "Samsung Galaxy A25 256GB", "phones", 8000, 9500),
    _deal("https://s/dior", "Dior Sauvage 100ml", "perfumes", 4000, 5200),
    _deal("https://s/tv", "Samsung 55 inch Smart TV", "flash", 15000, 18000),
    _deal("https://s/claim", "Nike Air Max", "shoes", 3000, 6000, kind="store"),  # the store's word only
]


def test_groups_cover_only_real_sections_and_mixed_sections_go_by_title():
    from app import catalog
    known = set(catalog.CATEGORIES) | {"accessories"}
    for g in interests.INTEREST_GROUPS:
        assert set(g["cats"]) <= known, g["key"]
    assert interests.groups_of(ROWS[0]) == ["phones"]
    assert "electronics" in interests.groups_of(ROWS[3])  # a TV among the flash deals is for TV shoppers
    assert interests.clean(["shoes", "nope", "phones", "shoes"]) == ["phones", "shoes"]


def test_one_message_with_the_best_of_each_picked_section_in_turn():
    now = time.time()
    m = interests.message_for({"interests": ["phones", "perfumes"]}, ROWS, set(), now)
    assert m["deals"] == ["https://s/a15", "https://s/dior", "https://s/a25"]  # phones, perfumes, then phones again
    assert m["title"] == "3 عروض في موبايلات وتابلت وبرفانات"
    assert "5,000" in m["body"] and "17%" in m["body"] and "اتشيّكت" in m["body"]
    assert m["url"] == "/deals"


def test_store_claims_and_already_sent_deals_are_never_sent():
    now = time.time()
    assert interests.message_for({"interests": ["shoes"]}, ROWS, set(), now) is None  # unproven store discount
    m = interests.message_for({"interests": ["phones"]}, ROWS, {"https://s/a15"}, now)
    assert m["deals"] == ["https://s/a25"] and m["title"].endswith("في موبايلات وتابلت") and m["url"] == "/deals?cat=phones"
    assert interests.message_for({"interests": []}, ROWS, set(), now) is None


def test_a_price_checked_hours_ago_is_not_sent():
    now = time.time()
    old = [{**d, "checked_at": now - 5 * 3600} for d in ROWS]  # carried from an earlier run: its page didn't answer
    assert interests.message_for({"interests": ["phones"]}, old, set(), now) is None
    m = interests.message_for({"interests": ["phones"]}, [old[0], ROWS[1]], set(), now)
    assert m["deals"] == ["https://s/a25"]


def test_the_title_counts_only_the_sections_it_names():
    now = time.time()
    rows = [_deal(f"https://s/{c}", f"item {c}", c, 500, 700) for c in ("fashion", "sports", "gaming", "auto")]
    m = interests.message_for({"interests": ["fashion", "sports", "gaming", "auto"]}, rows, set(), now)
    assert len(m["deals"]) == 3 and m["title"].startswith("3 عروض في") and "العربيات" not in m["title"]


def test_frequency():
    now = time.time()
    assert interests.due({"deal_alerts": "instant"}, now - 60, now)
    assert not interests.due({}, now - 3600, now) and interests.due({}, now - DAY, now)  # daily by default
    assert not interests.due({"deal_alerts": "weekly"}, now - 3 * DAY, now)
    assert not interests.due({"deal_alerts": "off"}, None, now)


def test_settings_save_interests_and_alerts_go_once(monkeypatch):
    c = _signed_in(monkeypatch)
    d = c.patch("/api/me", json={"market": "EG", "prefs": {"interests": ["perfumes", "hack"], "deal_alerts": "weekly",
                                                         "interests_asked": True}}).json()
    p = d["user"]["prefs"]
    assert p["interests"] == ["perfumes"] and p["deal_alerts"] == "weekly" and p["interests_asked"] is True
    assert c.patch("/api/me", json={"prefs": {"deal_alerts": "hourly"}}).json()["user"]["prefs"]["deal_alerts"] == "weekly"
    made = interests.make_all(ROWS)
    assert len(made) == 1 and made[0]["kind"] == "deal" and "Dior" in made[0]["body"]
    assert interests.make_all(ROWS) == []  # weekly: not again today (and Dior was already named)
    notes = c.get("/api/notifications").json()["notifications"]
    assert notes[0]["kind"] == "deal" and notes[0]["url"] == "/deals?cat=perfumes"
    c.delete("/api/me")
    assert accounts._db.run("SELECT COUNT(*) FROM interest_sent")[0][0] == 0  # deleting the account clears it


def test_interests_list_counts_todays_measured_deals(monkeypatch):
    async def now():
        return {"checked_at": 1, "deals": ROWS}
    monkeypatch.setattr(main, "_deals_now", now)
    main._INTEREST_COUNTS.clear()
    from fastapi.testclient import TestClient
    d = TestClient(main.app).get("/api/interests").json()
    by = {g["key"]: g["deals"] for g in d["groups"]}
    assert by["phones"] == 2 and by["perfumes"] == 1 and by["shoes"] == 0 and by["electronics"] == 1
    assert d["default"] == "daily" and "off" in d["frequencies"]


def test_site_and_app_have_an_icon_for_every_section():
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    site = (root / "static/index.html").read_text(encoding="utf-8")
    icons = site[site.index("const INT_ICONS"):site.index("};", site.index("const INT_ICONS"))]
    app = (root / "mobile/lib/screens/interests.dart").read_text(encoding="utf-8")
    for key in interests.GROUP_KEYS:
        assert re.search(rf"\b{key}:", icons), key
        assert f"'{key}':" in app, key
    assert list(interests.FREQUENCIES) == ["instant", "daily", "weekly", "off"]


def test_the_bell_gets_a_card_per_deal(monkeypatch):
    c = _signed_in(monkeypatch)
    c.patch("/api/me", json={"market": "EG", "prefs": {"interests": ["phones"]}})
    interests.make_all(ROWS)
    n = c.get("/api/notifications").json()["notifications"][0]
    assert [(d["url"], d["price"], d["was"], d["pct"]) for d in n["deals"]] == [
        ("https://s/a15", 5000, 6000, 17), ("https://s/a25", 8000, 9500, 16)]
    # the text (the phone's notification, older apps): the English name alone on its line
    assert "Samsung Galaxy A15 128GB" in n["body"].split("\n")


def test_deals_messages_saved_as_text_only_get_cards_too():
    body = ("• Apple iPhone 15, 6GB RAM, 5G - Blue: 55,000 ج.م بدل 57,999 ج.م (-5%) من Raya Shop\n"
            "• Kettle: 300 ج.م من B.TECH\nالأسعار اتشيّكت من صفحة المتجر من شوية وممكن تتغير، فبص على السعر قبل ما تطلب.")
    accounts.notify("g:1", "deal", "t", body, "/deals")
    accounts.notify("g:1", "welcome", "t", "أهلاً")
    hello, old = accounts.list_notifications("g:1")
    assert hello["deals"] == []
    assert old["deals"][0] == {"title": "Apple iPhone 15, 6GB RAM, 5G - Blue", "price": 55000, "was": 57999, "pct": 5,
                               "store": "Raya Shop"}
    assert old["deals"][1]["price"] == 300 and old["deals"][1]["was"] is None


def test_a_price_drop_is_a_card(monkeypatch):
    _signed_in(monkeypatch)
    accounts._db.run("INSERT INTO watches (user_id, url, title, store, image, market, first_price, price, wanted, created_at, "
                     "checked_at) SELECT id, 'https://s/a', 'Kettle', 'B.TECH', 'https://i/a.jpg', 'EG', 1000, 1000, '', 1, 1 FROM users")
    n = accounts.prices_seen([{"url": "https://s/a", "price": 900}])[0]
    card = accounts.list_notifications(n["user_id"])[0]["deals"][0]
    assert card == {"title": "Kettle", "price": 900, "was": 1000, "pct": 10, "store": "B.TECH", "url": "https://s/a",
                    "image": "https://i/a.jpg"}
