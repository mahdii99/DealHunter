"""Promo codes (app/coupons.py): only from Admitad's feed or added by the owner, never shown once expired."""
import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, coupons, db, deals, llm, main


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    for name in ("DATABASE_URL", "AFFILIATE_TAGS", "ADMITAD_CLIENT_ID", "ADMITAD_CLIENT_SECRET", "ADMITAD_WEBSITE_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SESSION_SECRET", "test-secret")
    admin._tries.clear()
    yield
    db.close()


def _admin(monkeypatch) -> TestClient:
    monkeypatch.setenv("ADMIN_PASSWORD", "right-one")
    c = TestClient(main.app)
    assert c.post("/api/admin/login", json={"password": "right-one"}).status_code == 200
    return c


GOOD = {"store": "https://www.noon.com/egypt-ar/", "code": "SAVE10", "title": "10% على الإلكترونيات",
        "link": "https://www.noon.com/egypt-ar/", "where": "ArabClicks"}


def test_only_the_owner_adds_codes_and_the_page_shows_where_each_came_from(monkeypatch):
    anyone = TestClient(main.app)
    assert anyone.post("/api/admin/coupons", json=GOOD).status_code == 401
    c = _admin(monkeypatch)
    assert c.post("/api/admin/coupons", json={**GOOD, "link": "http://noon.com/x"}).status_code == 400
    assert c.post("/api/admin/coupons", json={**GOOD, "expires": "2020-01-01"}).status_code == 400
    assert c.post("/api/admin/coupons", json=GOOD).status_code == 200
    page = anyone.get("/coupons").text
    assert "SAVE10" in page and "نون" in page and "من ArabClicks" in page
    got = anyone.get("/api/coupons").json()["coupons"]
    assert got[0]["store"] == "noon.com" and got[0]["code"] == "SAVE10"
    cid = c.get("/api/admin/coupons").json()["coupons"][0]["id"]
    assert anyone.delete(f"/api/admin/coupons/{cid}").status_code == 401
    assert c.delete(f"/api/admin/coupons/{cid}").status_code == 200
    assert "SAVE10" not in anyone.get("/coupons").text


def test_an_expired_code_is_never_shown():
    db.add_coupon("EG", "noon.com", "OLD", "قديم", "https://noon.com", "owner:noon", time.time() - 60)
    db.add_coupon("EG", "noon.com", "NEW", "جديد", "https://noon.com", "owner:noon", time.time() + 3600)
    assert [c["code"] for c in coupons.current()] == ["NEW"]


def test_owner_links_carry_our_affiliate_code(monkeypatch):
    monkeypatch.setenv("AFFILIATE_TAGS", "amazon.eg: tag=me-21")
    db.add_coupon("EG", "amazon.eg", "X", "خصم", "https://www.amazon.eg/deals", "owner:amazon", None)
    assert coupons.current()[0]["link"].endswith("tag=me-21")


def test_admitad_feed_replaces_its_own_codes_and_skips_unusable_ones(monkeypatch):
    for k, v in (("ADMITAD_CLIENT_ID", "id"), ("ADMITAD_CLIENT_SECRET", "s"), ("ADMITAD_WEBSITE_ID", "42")):
        monkeypatch.setenv(k, v)
    db.add_coupon("EG", "noon.com", "MINE", "كود المالك", "https://noon.com", "owner:noon", None)
    db.replace_feed_coupons("EG", "admitad", [{"store": "noon.com", "code": "GONE", "title": "x", "link": "https://a"}])
    feed = [
        {"id": 1, "name": "Extra 15% off", "promocode": "NOON15", "discount": "15%", "date_end": "2099-01-01T00:00:00",
         "goto_link": "https://ad.admitad.com/g/1/", "campaign": {"site_url": "https://www.noon.com/egypt-en/"}},
        {"id": 2, "name": "Free delivery", "promocode": "NOT REQUIRED", "date_end": None,
         "goto_link": "https://ad.admitad.com/g/2/", "campaign": {"site_url": "https://www.jumia.com.eg"}},
        {"id": 3, "name": "Ended", "promocode": "OLD", "date_end": "2001-01-01T00:00:00",
         "goto_link": "https://ad.admitad.com/g/3/", "campaign": {"site_url": "https://noon.com"}},
    ]

    def answer(request: httpx.Request):
        if request.url.path == "/token/":
            assert request.headers["authorization"].startswith("Basic ")
            return httpx.Response(200, json={"access_token": "t"})
        assert request.url.path == "/coupons/website/42/" and request.url.params["region"] == "EG"
        return httpx.Response(200, json={"results": feed})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await coupons.read_admitad(client)
    got = asyncio.run(run())
    assert [(c["store"], c["code"]) for c in got] == [("noon.com", "NOON15"), ("jumia.com.eg", "")]
    assert "15%" in got[0]["title"]
    db.replace_feed_coupons("EG", "admitad", got)
    codes = {c["code"]: c for c in coupons.current()}
    assert set(codes) == {"MINE", "NOON15", ""}
    assert codes["NOON15"]["link"] == "https://ad.admitad.com/g/1/" and "Admitad" in codes["NOON15"]["from"]


def test_the_feed_is_off_without_keys(monkeypatch):
    async def no_sites(client=None):
        return {}
    monkeypatch.setattr(coupons, "read_store_sites", no_sites)
    assert asyncio.run(coupons.refresh()) == {"store_sites": {}, "admitad": "off"}


def test_deals_page_has_store_and_category_filters_and_a_verified_badge(monkeypatch):
    payload = {"checked_at": time.time(), "deals": [
        {"title": "Galaxy A56", "store": "Jumia", "url": "https://www.jumia.com.eg/a.html", "image": None,
         "price": 23000, "was": 26000, "pct": 12, "kind": "drop", "category": "phones",
         "hist": [[time.time() - d * 86400, 26000] for d in (3, 2)]},
        {"title": "LG TV", "store": "Amazon.eg", "url": "https://www.amazon.eg/dp/B1", "image": None,
         "price": 9000, "was": 12000, "pct": 25, "kind": "store", "category": "tvs"}]}
    monkeypatch.setattr(deals, "current", lambda: payload)
    page = TestClient(main.app).get("/deals").text
    assert 'id="store"' in page and 'value="amazon.eg"' in page and 'value="jumia.com.eg"' in page
    assert 'data-f="cat"' in page and "-12%" in page and "السعر متأكد منه" in page
    # the store's own claim isn't shown like our measured drop: no "-25%" badge, its old price faded and labelled
    assert "-25%" not in page and "المتجر بيقول خصم 25%" in page
    assert '<span class="claim"><s>12,000 ج.م</s> حسب المتجر</span>' in page  # faded, labelled the store's
    assert 'href="/coupons"' in page


STORE_HOME = ('<div><h3>Free Shipping on your First Order using a promo code</h3><div>Copied to clipboard!</div>'
              '<button data-code="FIRST">Use Code: FIRST</button></div><p>Use a promo code at checkout.</p>'
              '<p>Black Friday: 10% off laptops with code BF10. Ends Sunday</p><p>خصم 15% على الموبايلات بكود: MOB15</p>'
              '<p>Product code: AB12 colour</p><p>Enter the code sent to your phone</p>'
              '<a href="/pages/promo-codes">Promo Codes</a><a href="https://other.com/coupons">x</a>')


def test_codes_a_store_shows_on_its_own_page_are_read_with_what_they_give():
    got = {c["code"]: c["title"] for c in coupons.codes_on_page(STORE_HOME, "https://kimostore.net/")}
    assert got == {"FIRST": "Free Shipping on your First Order", "BF10": "Black Friday: 10% off laptops",
                   "MOB15": "خصم 15% على الموبايلات"}
    assert coupons.promo_pages(STORE_HOME, "https://kimostore.net/") == ["https://kimostore.net/pages/promo-codes"]
    assert coupons.codes_on_page("<p>Use a promo code at checkout to save</p>", "https://kimostore.net/") == []


def test_store_codes_are_replaced_each_run_and_shown_with_their_source(monkeypatch):
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.host == "kimostore.net" and request.url.path == "/":
            return httpx.Response(200, text=STORE_HOME)
        if request.url.path == "/pages/promo-codes":
            return httpx.Response(200, text="<p>Get EGP 200 off with code SAVE200</p>")
        return httpx.Response(403)
    from app import fetchers
    monkeypatch.setattr(fetchers, "_ROBOTS", {})
    monkeypatch.setattr(coupons, "STORE_HOMES", ["https://kimostore.net/", "https://www.jumia.com.eg/"])
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    got = asyncio.run(coupons.read_store_sites(client))
    assert set(got) == {"kimostore.net"} and {c["code"] for c in got["kimostore.net"]} == {"FIRST", "BF10", "MOB15", "SAVE200"}

    async def sites(client=None):
        return {"kimostore.net": [c for c in got["kimostore.net"] if c["code"] == "FIRST"]}
    monkeypatch.setattr(coupons, "read_store_sites", sites)
    db.replace_feed_coupons("EG", "site:kimostore.net", got["kimostore.net"])
    asyncio.run(coupons.refresh())  # the next run: the store took three codes down
    shown = coupons.current()
    assert [c["code"] for c in shown] == ["FIRST"] and "موقع المتجر نفسه" in shown[0]["from"]
    assert shown[0]["store_name"] == "كيمو ستور"
    assert "FIRST" in TestClient(main.app).get("/coupons").text


def test_codes_printed_on_product_pages_are_noted_and_kept_a_day(monkeypatch):
    coupons._NOTED.clear()
    page = ('<div>Promotions</div><div>EGP 19,599</div><p>Use code: OHJBF : Get EGP 30 OFF on all Home items</p>'
            '<p>Free delivery on Jumia Express items</p>')
    coupons.note_page(page, "https://www.jumia.com.eg/midea-ac.html")
    coupons.note_page("<p>no codes here</p>", "https://www.jumia.com.eg/other.html")
    assert coupons.save_noted() == {"jumia.com.eg": 1}
    shown = coupons.current()
    assert [(c["code"], c["title"], c["store_name"]) for c in shown] == [("OHJBF", "Get EGP 30 OFF on all Home items", "جوميا")]
    assert "صفحات منتجات المتجر" in shown[0]["from"]
    coupons.note_page(page.replace("OHJBF", "NEW20"), "https://www.jumia.com.eg/fan.html")
    coupons.save_noted()  # the next run's code joins; yesterday's stays until it's a day and a bit old
    assert {c["code"] for c in coupons.current()} == {"OHJBF", "NEW20"}
    html = TestClient(main.app).get("/coupons").text
    assert "أكواد خصم شغالة من جوميا" in html and "نون وأمازون" not in html


def test_a_page_message_is_no_offer_and_bank_codes_say_whose_cards():
    page = ("<p>Promo code: 400DECABC is saved to your account</p>"
            "<p>10% off up to EGP 400 with NBE credit cards, use code NBE10</p>"
            "<p>Get EGP 400 off with code: 400DECAAIB</p><p>Save 50 EGP on Home items with code HOME50</p>")
    got = {c["code"]: c["title"] for c in coupons.codes_on_page(page, "https://www.amazon.eg/")}
    assert "400DECABC" not in got and set(got) == {"NBE10", "400DECAAIB", "HOME50"}
    assert coupons.bank_of("NBE10", got["NBE10"]) == "البنك الأهلي"
    assert coupons.bank_of("400DECAAIB", got["400DECAAIB"]) == "البنك العربي الأفريقي"
    assert coupons.bank_of("400DECABC", "EGP 400 off") == "بنك ABC"
    assert coupons.bank_of("HOME50", got["HOME50"]) is None and coupons.bank_of("FIRST", "Free Shipping") is None
    assert coupons.bank_of("FABULOUS", "Free shipping") is None


def test_coupons_page_hides_old_message_titles_and_marks_bank_codes():
    db.replace_feed_coupons("EG", "page:amazon.eg", [
        {"store": "amazon.eg", "code": "400DECABC", "title": "is saved to your account", "link": "https://www.amazon.eg/",
         "expires_at": time.time() + 3600},
        {"store": "amazon.eg", "code": "NBE10", "title": "10% off with NBE credit cards", "link": "https://www.amazon.eg/",
         "expires_at": time.time() + 3600}])
    assert [c["code"] for c in coupons.current()] == ["NBE10"]
    html = TestClient(main.app).get("/coupons").text
    assert "is saved to your account" not in html and "الكود ده لكروت البنك الأهلي بس" in html


def test_the_same_code_from_two_sources_is_shown_once_and_small_print_is_no_offer():
    # live 2026-12-07: AAIB25 listed twice (store site + product pages), a cairovolt row titled with the page footer
    later = time.time() + 3600
    db.replace_feed_coupons("EG", "site:amazon.eg", [
        {"store": "amazon.eg", "code": "AAIB25", "title": "25% off with AAIB cards", "link": "https://www.amazon.eg/",
         "expires_at": later}])
    db.replace_feed_coupons("EG", "page:amazon.eg", [
        {"store": "www.amazon.eg", "code": "aaib25", "title": "25% off with AAIB cards", "link": "https://www.amazon.eg/",
         "expires_at": later}])
    db.replace_feed_coupons("EG", "site:cairovolt.com", [
        {"store": "cairovolt.com", "code": "VOLT10", "title": "راجع الشروط والأحكام قبل استخدام كود الخصم",
         "link": "https://cairovolt.com/", "expires_at": later}])
    assert [c["code"].upper() for c in coupons.current()] == ["AAIB25"]
    page = "<footer>راجع الشروط والأحكام لكل خصم. كود: VOLT10</footer>"
    assert coupons.codes_on_page(page, "https://cairovolt.com/") == []
