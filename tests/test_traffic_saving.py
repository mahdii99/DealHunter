"""The free plan's outgoing traffic: what the price list sends, and the days it is saved (main._TRAFFIC)."""
import asyncio
import calendar
import time

import pytest
from fastapi.testclient import TestClient

from app import db, main

CHROME = "Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
GOOGLE = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "p.db")
    yield
    db.close()


def _rows(**changed):
    return [{"url": f"https://s.com/{i}", "store": "S", "title": f"Phone {i}", "price": 100.0 + i, "old_price": None,
             "image": f"https://s.com/{i}.jpg", "in_stock": True, **(changed if i == 1 else {})} for i in range(5)]


def test_a_product_that_did_not_change_is_only_marked_as_seen(store, monkeypatch):
    assert db.save_catalog(_rows(), "eg", "phones") == 5
    db.save_understood([(f"https://s.com/{i}", '{"brand": "x"}', "words") for i in range(5)])
    db._db.run("UPDATE catalog SET seen_at = 1, first_seen = 1")
    sent = []
    real = db._db.run_values
    monkeypatch.setattr(db._db, "run_values", lambda sql, rows, args=(): (sent.extend(rows), real(sql, rows, args)))
    assert db.save_catalog(_rows(price=90.0, image=""), "eg", "phones") == 5
    assert [r[0] for r in sent] == ["https://s.com/1"]  # only the product with a new price is sent whole
    rows = db._db.run("SELECT url, price, image, first_seen, seen_at, norm_at FROM catalog ORDER BY url")
    assert all(r[3] == 1 and r[4] > time.time() - 60 and r[5] for r in rows)
    assert rows[1][1:3] == (90.0, "https://s.com/1.jpg")  # an empty picture never replaces a good one
    assert [len(db.history(f"https://s.com/{i}")) for i in range(3)] == [1, 2, 1]  # same price within a day: once
    assert db.history("https://s.com/1")[-1]["price"] == 90.0 and db.history("https://s.com/1")[-1]["in_stock"] is True


def test_the_same_price_is_saved_again_after_a_day_and_a_new_title_is_read_again(store):
    db.save_catalog(_rows(), "eg", "phones")
    db.save_understood([(f"https://s.com/{i}", "{}", "") for i in range(5)])
    db._db.run("UPDATE prices SET seen_at = seen_at - 90000")
    db.save_catalog(_rows(title="Phone 1 Pro"), "eg", "phones")
    assert [len(db.history(f"https://s.com/{i}")) for i in range(5)] == [2] * 5
    assert [r["url"] for r in db.catalog_to_understand("eg", 10)] == ["https://s.com/1"]


def test_what_a_search_found_keeps_the_stores_own_section_and_trust(store):
    db.save_catalog(_rows(), "eg", "phones")
    found = [{**r, "trust": 70} for r in _rows()[:1]] + [{"url": "https://n.com/1", "store": "N", "title": "New", "price": 5,
                                                          "trust": 70}]
    db.save_catalog(found, "eg", db.FOUND, history=False)
    assert db._db.run("SELECT category, trust FROM catalog WHERE url = 'https://s.com/0'") == [("phones", None)]
    assert db._db.run("SELECT category, trust FROM catalog WHERE url = 'https://n.com/1'") == [("found", 70)]
    assert db.history("https://n.com/1") == []


def test_a_guess_is_saved_only_while_nothing_read_the_title(store):
    db.save_catalog(_rows(), "eg", "phones")
    db.save_understood([("https://s.com/0", '{"a": 1}', "llm")])
    db.save_guessed([("https://s.com/0", '{"g": 1}', "guess"), ("https://s.com/1", '{"g": 1}', "guess")])
    db.save_understood([("https://s.com/1", "{}", "")])  # a title the LLM skipped keeps the guess
    assert db._db.run("SELECT keywords FROM catalog WHERE url IN ('https://s.com/0', 'https://s.com/1') ORDER BY url") == [
        ("llm",), ("guess",)]


def test_crawlers_wait_on_filter_pages_only_while_traffic_is_saved(monkeypatch):
    client = TestClient(main.app)
    crawl = {"user-agent": GOOGLE}
    assert "Disallow: /brands?" not in client.get("/robots.txt").text
    monkeypatch.setitem(main._TRAFFIC, "level", 1)
    r = client.get("/compare?s=a", headers=crawl)
    assert r.status_code == 503 and r.headers["retry-after"]
    assert client.get("/compare?s=a", headers={"user-agent": CHROME}).status_code != 503
    assert client.get("/compare?s=a", headers={"user-agent": "WhatsApp/2.23"}).status_code != 503  # a shared link's picture
    assert client.get("/about", headers={"user-agent": "AhrefsBot/7.0"}).status_code == 200
    monkeypatch.setitem(main._TRAFFIC, "level", 2)
    assert client.get("/about", headers={"user-agent": "AhrefsBot/7.0"}).status_code == 503
    assert client.get("/health", headers={"user-agent": "UptimeRobot/2.0"}).status_code == 200
    assert client.post("/api/cron/pages", headers={"user-agent": "curl/8"}).status_code == 403  # (our jobs get through)
    assert "Disallow: /brands?" in client.get("/robots.txt").text


def test_jobs_run_less_often_while_traffic_is_saved(monkeypatch):
    now = time.time()
    runs = {"prices": now - 20 * 3600, "deals": now - 8 * 3600, "pages": now - 3 * 3600, "watches": now - 7 * 3600}
    monkeypatch.setattr(main, "_JOB_STARTED", {})
    monkeypatch.setattr(main.catalog, "REFUSED", {})
    assert main.clock_due(runs, now) == ["prices", "deals", "pages", "watches"]
    assert asyncio.run(main._skip_to_save("pages")) is None
    monkeypatch.setitem(main._TRAFFIC, "level", 1)
    assert main.clock_due(runs, now) == []
    main._saving_windows()
    assert (main.catalog.FRESH_HOURS, main.pages.LIST_HOURS) == (36, 40)
    monkeypatch.setitem(main._TRAFFIC, "level", 2)
    assert main.clock_due(runs, now) == []
    monkeypatch.setattr(main.db, "last_job_runs", lambda mk: runs)
    assert asyncio.run(main._skip_to_save("pages"))["skipped"]
    assert asyncio.run(main._skip_to_save("prices"))["skipped"]
    monkeypatch.setattr(main.catalog, "FRESH_HOURS", 36)
    monkeypatch.setattr(main.pages, "LIST_HOURS", 40)
    main._saving_windows()
    assert main.catalog.FRESH_HOURS == main.pages.LIST_HOURS == 120
    monkeypatch.setitem(main._TRAFFIC, "level", 0)
    monkeypatch.setitem(main._TRAFFIC, "hard_until", now - 7 * 3600)
    main._saving_windows()
    assert (main.catalog.FRESH_HOURS, main.pages.LIST_HOURS) == (36, 40)
    monkeypatch.setitem(main._TRAFFIC, "level", 1)
    runs["pages"] = now - 4.5 * 3600
    assert asyncio.run(main._skip_to_save("pages")) is None


def test_kept_brand_pages_stay_small_and_old_ones_go(monkeypatch):
    monkeypatch.setattr(main, "_BRANDS_PAGE", {"facets": (time.time(), {}, [])})
    html = "<p>منتج 🟢</p>" * 20_000
    for i in range(main.BRANDS_PAGES_KEPT + 30):
        main._keep_brands_page(("k", i), html)
    assert len(main._BRANDS_PAGE) <= main.BRANDS_PAGES_KEPT + 1 and "facets" in main._BRANDS_PAGE
    assert main._kept_brands_page(("k", main.BRANDS_PAGES_KEPT + 29)) == html
    assert all(len(v[1]) < len(html) for k, v in main._BRANDS_PAGE.items() if k != "facets")
    monkeypatch.setattr(main, "BRANDS_PAGE_SECONDS", -1)  # every page is old by now
    assert main._kept_brands_page(("k", main.BRANDS_PAGES_KEPT + 29)) is None
    main._keep_brands_page(("new",), html)
    assert set(main._BRANDS_PAGE) == {"facets", ("new",)}


def test_the_memory_report_names_the_biggest_caches(monkeypatch):
    from app import utils
    monkeypatch.setattr(main, "_BRANDS_PAGE", {i: (0.0, "x" * 100_000) for i in range(100)})
    got = utils.biggest_kept(50)
    assert 9 < got["main._BRANDS_PAGE"] < 11
    main._memory_report()


def test_visits_and_searches_never_make_a_job_look_done(store, monkeypatch):
    """Live 2026-12-27/28: a visit checks its own page again, so the pages job was never due and most product pages
    lost their offers."""
    monkeypatch.setattr(main, "_JOB_STARTED", {})
    mk = main.market.current().code
    old = time.time() - 9 * 3600
    db.set_setting(db.PAGES_BUILT + mk, {"at": old})
    db.set_setting(db.PRICES_READ + mk, {"at": old})
    db.save_product_page("p", mk, "P", "phones", "", ["https://s.com/1"], [{"url": "https://s.com/1", "price": 1}],
                         time.time())
    db.save_catalog(_rows(), mk, "phones")
    runs = db.last_job_runs(mk)
    assert runs["pages"] == old and runs["prices"] == old
    assert "pages" in main.clock_due(runs)


def test_search_engines_get_some_pages_while_traffic_is_saved(monkeypatch):
    """Google may drop an address that answers 503 for days: it gets light pages up to a number an hour."""
    monkeypatch.setitem(main._TRAFFIC, "level", 2)
    monkeypatch.setattr(main, "_ENGINE_SERVED", {"hour": 0, "pages": 0, "heavy": {}})
    monkeypatch.setattr(main, "SAVING_ENGINE_PAGES", 3)
    client = TestClient(main.app)

    def ask(path, agent=GOOGLE):
        return client.get(path, headers={"user-agent": agent}).status_code
    assert ask("/deals") != 503 or main._ENGINE_SERVED["heavy"].get("/deals")  # (no list in this test's database)
    assert "/deals" in main._ENGINE_SERVED["heavy"]
    before = main._ENGINE_SERVED["pages"]
    ask("/deals")  # a heavy page: once a day
    assert main._ENGINE_SERVED["pages"] == before == 1
    assert ask("/about?x=1") == 503
    assert [ask("/about") for _ in range(3)] == [200, 200, 503]
    monkeypatch.setitem(main._ENGINE_SERVED, "hour", 1)  # the next hour
    assert ask("/about") == 200 and ask("/about", "AhrefsBot/7.0") == 503
    monkeypatch.setitem(main._TRAFFIC, "level", 0)  # a new month: all of it ends by itself
    assert ask("/about", "AhrefsBot/7.0") == 200


def _at(day, hour=0, month=1):
    return calendar.timegm((2027, month, day, hour, 0, 0))


def test_the_saving_level_follows_the_months_pace():
    assert main.traffic_level(0, _at(1)) == main.traffic_level(290, _at(1, 2)) == 0
    assert main.traffic_level(2200, _at(16)) == 0      # an even month
    assert main.traffic_level(2900, _at(16)) == 1      # ahead of it
    assert main.traffic_level(4100, _at(16)) == 2      # 16 days left, 1 GB
    assert main.traffic_level(5000, _at(30)) == 2      # (December's last days)
    edge = next(mb for mb in range(2000, 3000) if main.traffic_level(mb, _at(16)))
    assert main.traffic_level(edge - 30, _at(16), 1) == 1 and main.traffic_level(edge - 90, _at(16), 1) == 0


def test_a_month_like_december_lasts_with_the_saving():
    """December's pace (200 MB a day, a day of 693) ends under the limit; a saving day takes at most 90 MB."""
    mb = level = 0
    for h in range(31 * 24):
        mb += (200 if level == 0 else 90 if level == 1 else 75) / 24 + (500 / 24 if 20 * 24 <= h < 21 * 24 else 0)
        level = main.traffic_level(mb, _at(1) + h * 3600, level)
    assert 4500 < mb < main.TRAFFIC_MONTH_MB


def test_what_was_sent_is_counted_over_restarts_and_months(store, monkeypatch):
    sent = [10.0]
    monkeypatch.setattr(main, "billed_mb", lambda: sent[0])
    main._count_traffic(_at(5))
    sent[0] = 30.0
    main._count_traffic(_at(5, 1))
    assert main._TRAFFIC["mb"] == 30
    main._TRAFFIC.update(level=0, mb=0.0, month="", seen=0.0)  # the server started again
    sent[0] = 4.0
    main._count_traffic(_at(5, 2))
    assert main._TRAFFIC["mb"] == db.get_setting(main.TRAFFIC_KEY + "2027-01")["mb"] == 34
    sent[0] = 4000.0
    main._count_traffic(_at(6))
    assert main.saving_traffic() == 2
    sent[0] = 4001.0
    main._count_traffic(_at(1, 0, 2))  # February
    assert main._TRAFFIC["mb"] == 1 and main.saving_traffic() == 0


def test_pages_are_counted_as_the_edge_packs_them(monkeypatch):
    monkeypatch.setattr(main, "_PLAIN_SENT", [0])
    monkeypatch.setattr(main, "net_mb", lambda: {"net_out_mb": 100.0, "net_in_mb": 0.0})
    monkeypatch.setattr(main, "_STARTED", time.monotonic())
    size = len(TestClient(main.app).get("/about").content)
    assert abs(main._PLAIN_SENT[0] - size) < 5_000 and size > 1_000
    main._PLAIN_SENT[0] = 50_000_000
    assert 64 < main.billed_mb() < 66


def test_link_checkers_and_previews_get_only_what_they_need():
    client = TestClient(main.app)
    page = client.get("/about", headers={"user-agent": CHROME})
    r = client.head("/about", headers={"user-agent": CHROME})
    assert r.status_code == 200 and not r.content and r.headers["content-type"] == page.headers["content-type"]
    assert client.head("/no-such-page").status_code == 404
    assert client.head("/go?u=x").status_code == 405  # (would count as a click)
    r = client.get("/about", headers={"user-agent": "facebookexternalhit/1.1"})
    assert r.status_code == 200 and "og:title" in r.text and "<title>" in r.text
    assert r.text.endswith("</head><body></body></html>") and len(r.content) < len(page.content)
    assert client.get("/robots.txt", headers={"user-agent": "WhatsApp/2"}).text == client.get("/robots.txt").text
    assert client.get("/health", headers={"user-agent": "WhatsApp/2"}).json() == {"ok": True}


def test_one_address_walking_the_filter_pages_waits(monkeypatch):
    monkeypatch.setattr(main, "FILTER_PAGES_AN_HOUR", 3)
    monkeypatch.setattr(main, "_FILTER_PAGES", {"hour": 0})
    client = TestClient(main.app)

    def ask(path, agent=CHROME, ip="5.5.5.5"):
        return client.get(path, headers={"user-agent": agent, "x-forwarded-for": ip}).status_code
    assert [ask(f"/compare?s={i}") == 429 for i in range(5)] == [False] * 3 + [True] * 2
    assert ask("/compare?s=9", GOOGLE) != 429 and ask("/compare?s=9", ip="6.6.6.6") != 429 and ask("/about") == 200
