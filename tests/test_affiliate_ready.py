"""Ready for affiliate programs: Amazon links straight from our pages with the tag (its rules forbid our redirect),
the disclosure on every page with store links, a monthly traffic report on /admin, and the move to the site's own
domain (old onrender.com pages sent there, the API left where the app and the jobs call it)."""
import os
import time

import pytest
from fastapi.testclient import TestClient

from app import admin, affiliate, db, main


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    for name in ("DATABASE_URL", "ADMIN_PASSWORD", "AFFILIATE_TAGS", "AFFILIATE_DIRECT", "SITE_URL"):
        monkeypatch.delenv(name, raising=False)
    if os.getenv("TEST_DATABASE_URL"):
        pytest.skip("SQLite only")
    monkeypatch.setenv("SESSION_SECRET", "test-secret")
    admin._tries.clear()
    yield
    db.close()


TAGS = "amazon.eg: tag=sc-21; jumia.com.eg: https://ad.admitad.com/g/abc/?ulp={url}; noon.com: utm_source=x"


def test_amazon_opens_straight_with_the_tag_others_through_go(monkeypatch):
    monkeypatch.setenv("AFFILIATE_TAGS", TAGS)
    assert affiliate.direct_domains() == ["amazon.eg"]
    assert affiliate.direct_link("https://www.amazon.eg/dp/B0X?th=1") == "https://www.amazon.eg/dp/B0X?th=1&tag=sc-21"
    assert affiliate.direct_link("https://www.jumia.com.eg/p.html") is None   # a network link is a redirect anyway
    assert affiliate.direct_link("https://www.noon.com/x") is None
    assert affiliate.direct_link("not a url") is None
    assert TestClient(main.app).get("/api/config").json()["affiliate_direct"] == ["amazon.eg"]
    a = main._store_href("https://www.amazon.eg/dp/B0X", "deals")
    assert 'href="https://www.amazon.eg/dp/B0X?tag=sc-21"' in a and 'data-c="deals"' in a
    assert main._store_href("https://www.jumia.com.eg/p.html", "p").startswith('href="/go?src=p&amp;u=https%3A')
    monkeypatch.setenv("AFFILIATE_DIRECT", "")  # the owner can turn it off
    assert affiliate.direct_domains() == [] and affiliate.direct_link("https://www.amazon.eg/dp/B0X") is None


def test_no_code_no_direct_link_and_no_disclosure(monkeypatch):
    assert affiliate.direct_domains() == [] and affiliate.direct_link("https://www.amazon.eg/dp/B0X") is None
    assert main._store_href("https://www.amazon.eg/dp/B0X", "p").startswith('href="/go?')
    assert main._aff_note() == ""


def test_disclosure_on_our_pages_with_the_amazon_sentence(monkeypatch):
    monkeypatch.setenv("AFFILIATE_TAGS", "jumia.com.eg: https://ad.admitad.com/g/abc/?ulp={url}")
    assert "عمولة" in main._aff_note() and "Amazon" not in main._aff_note()
    monkeypatch.setenv("AFFILIATE_TAGS", TAGS)
    note = main._aff_note()
    assert "Amazon Associates" in note and "وقت الشراء" in note
    page = main._shell("deals", "https://x").replace("{TITLE}", "t")
    assert note in page and "a[data-c]" in page  # the click on a straight link is still counted


def test_index_page_knows_direct_links():
    page = (main.ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert "cfg.affiliate_direct" in page and "function directUrl" in page and 'id="affAmazon"' in page


def test_old_address_moves_to_the_own_domain(monkeypatch):
    c = TestClient(main.app, base_url="https://dealhunter-opk9.onrender.com")
    assert c.get("/about", follow_redirects=False).status_code == 200  # no own domain yet: nothing moves
    monkeypatch.setenv("SITE_URL", "https://scoutmm.com")
    r = c.get("/deals?q=a56", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "https://scoutmm.com/deals?q=a56"
    assert c.get("/", follow_redirects=False).headers["location"] == "https://scoutmm.com/"
    assert c.get("/api/config", follow_redirects=False).status_code == 200  # the phone app and the jobs
    assert c.get("/health", follow_redirects=False).status_code != 301
    # on the new address itself nothing is redirected
    assert TestClient(main.app, base_url="https://scoutmm.com").get("/about", follow_redirects=False).status_code == 200
    monkeypatch.setenv("SITE_URL", "https://dealhunter-opk9.onrender.com")  # still the old one: no loop
    assert c.get("/about", follow_redirects=False).status_code == 200


def test_monthly_traffic_report(monkeypatch):
    now = time.time()
    db.add_event("visit", "a", action="mobile", detail="facebook.com")
    db.add_event("visit", "b", action="desktop", detail="")
    db.add_event("turn", "a", action="search", request="a56")
    db.add_event("click", "a", store="amazon.eg", detail="https://www.amazon.eg/dp/1")
    db.add_event("click", "b", store="jumia.com.eg", detail="https://www.jumia.com.eg/1")
    db.add_event("click", "b", store="jumia.com.eg", detail="https://www.jumia.com.eg/2")
    r = db.traffic_report(6, 120)
    m = r["months"][0]
    assert m["month"] == time.strftime("%Y-%m", time.gmtime(now + 7200))
    assert (m["people"], m["visits"], m["searches"], m["clicks"], m["clickers"], m["mobile_share"]) == (2, 2, 1, 3, 2, 50)
    assert m["stores"][0] == {"store": "jumia.com.eg", "n": 2, "people": 1}
    assert r["last30"]["clicks"] == 3 and r["last30"]["people"] == 2
    assert len(r["months"]) == 1  # months nobody used are left out
    c = TestClient(main.app)
    assert c.get("/api/admin/traffic").status_code == 401
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("AFFILIATE_TAGS", TAGS)
    assert c.post("/api/admin/login", json={"password": "pw"}).status_code == 200
    j = c.get("/api/admin/traffic?tz=120").json()
    assert j["months"][0]["clicks"] == 3 and j["affiliate_direct"] == ["amazon.eg"] and j["site"].startswith("http")
    assert "trafficCard" in c.get("/admin").text


def test_month_edges_follow_the_viewer_clock():
    edges = db._month_starts(3, 120, time.time())
    assert len(edges) == 4 and edges == sorted(edges)
    for e in edges[:-1]:
        assert time.gmtime(e + 7200).tm_mday == 1 and time.gmtime(e + 7200).tm_hour == 0
