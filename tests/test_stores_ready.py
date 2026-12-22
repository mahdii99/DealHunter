"""Ready for stores and for bigger lists (ideas from European price sites): a free "add your store" form, paid spots
the owner runs from /admin (always marked "إعلان", never a price, never changing the page's order), and the
shopper's list priced at each product's cheapest checked store."""
import time

import pytest
from fastapi.testclient import TestClient

from app import admin, db, llm, main, shoplist, sponsored


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("AFFILIATE_TAGS", raising=False)
    monkeypatch.setenv("SESSION_SECRET", "test-secret")
    admin._tries.clear()
    sponsored._CACHE.clear()
    sponsored._IMAGES.clear()
    sponsored._VIEWS.clear()

    async def brand_picture(url, client=None):  # (no network in tests: the brand's picture read from its link)
        return "https://brandx.example/og.jpg"
    monkeypatch.setattr(sponsored, "find_picture", brand_picture)
    main._STORES.clear()
    main._PRICE_INDEX.clear()
    yield
    sponsored._CACHE.clear()
    main._STORES.clear()
    main._PRICE_INDEX.clear()
    db.close()


def _admin(monkeypatch) -> TestClient:
    monkeypatch.setenv("ADMIN_PASSWORD", "right-one")
    c = TestClient(main.app, base_url="https://example.test")
    assert c.post("/api/admin/login", json={"password": "right-one"}).status_code == 200
    return c


SPOT = {"store": "Brand X", "title": "تشكيلة الشتا", "note": "شحن مجاني", "url": "https://brandx.example/winter",
        "until": time.strftime("%Y-%m-%d", time.gmtime(time.time() + 5 * 86400))}


def test_paid_spots_only_from_the_owner_marked_and_ending(monkeypatch):
    anyone = TestClient(main.app, base_url="https://example.test")
    assert anyone.post("/api/admin/sponsored", json=SPOT).status_code == 401
    c = _admin(monkeypatch)
    assert c.post("/api/admin/sponsored", json={**SPOT, "url": "http://brandx.example"}).status_code == 400
    assert c.post("/api/admin/sponsored", json={**SPOT, "until": "2020-01-01"}).status_code == 400
    got = c.post("/api/admin/sponsored", json={**SPOT, "places": ["deals"]}).json()
    assert got["places"] == ["deals"]
    sponsored._CACHE.clear()
    assert [i["title"] for i in anyone.get("/api/sponsored?place=deals").json()["items"]] == ["تشكيلة الشتا"]
    assert anyone.get("/api/sponsored?place=stores").json()["items"] == []
    html = main._with_sponsored('<p class="lead">x</p><!--sp-->', sponsored.shown("deals"))
    assert "إعلان" in html and 'rel="sponsored noopener"' in html and "ج.م" not in html
    assert main._with_sponsored("<!--sp-->", []) == main.ADS_CONTACT  # no ad running: how to put one there
    # the link opens through /go at once (the owner added it), and an ended spot isn't shown
    assert anyone.get("/go?u=https://brandx.example/winter&src=sponsored", follow_redirects=False).status_code == 302
    assert sponsored.shown("deals", now=time.time() + 30 * 86400) == []
    assert c.delete(f"/api/admin/sponsored/{got['id']}").status_code == 200
    assert sponsored.items() == []


def test_store_sign_up_page_and_its_messages(monkeypatch):
    c = TestClient(main.app, base_url="https://example.test")
    page = c.get("/for-stores")
    assert page.status_code == 200 and "ببلاش" in page.text and 'kind:"store"' in page.text
    assert c.post("/api/feedback", json={"kind": "store", "message": "متجر: X\nالموقع: https://x.example",
                                        "contact": "0100"}).status_code == 200
    assert "/for-stores" in c.get("/sitemap.xml").text


def _page(slug, name, *offers):
    return {"slug": slug, "name": name, "category": "tvs",
            "offers": [{"title": name, "store": st, "url": f"https://{dom}/{slug}", "price": p, "image": "",
                        "checked_at": time.time()} for st, dom, p in offers]}


def test_list_takes_each_cheapest_store_and_stores_with_everything():
    got = shoplist.build([
        ("tv", _page("tv", "LG TV", ("B.TECH", "btech.com", 17000), ("Jumia", "www.jumia.com.eg", 16500))),
        ("fan", _page("fan", "Fan", ("B.TECH", "btech.com", 900), ("Jumia", "www.jumia.com.eg", 1000))),
        ("gone", None)], lambda p: p["offers"])
    assert got["total"] == 16500 + 900 and got["stores_needed"] == 2
    assert [i["best"]["store_name"] for i in got["items"]] == ["جوميا", "بي تك"]
    assert [s["total"] for s in got["one_store"]] == [17500, 17900] and got["one_store"][0]["store_name"] == "جوميا"
    assert got["missing"] == [{"slug": "gone", "name": ""}]


def test_list_api_and_button(monkeypatch):
    from tests.test_price_index import _tv
    _tv("lg-55", "LG UHD 55 Inch", "LG", 17000)
    c = TestClient(main.app, base_url="https://example.test")
    d = c.get("/api/list?s=lg-55,nothing,bad slug").json()
    assert d["total"] == 17000 and [m["slug"] for m in d["missing"]] == ["nothing"]
    assert "ضيف لقايمة مشترياتك" in c.get("/p/lg-55").text
    page = c.get("/list")
    assert page.status_code == 200 and "noindex" in page.text and "/api/list" in page.text


def test_paid_spot_optional_words_own_picture_places_and_edit(monkeypatch):
    """mahdy 2026-12-22: no picture -> the brand's own; a photo from the phone/computer; pick the pages (and top or
    bottom); title and small line optional; edit after it went up; pause; views and clicks counted."""
    import base64
    c, anyone = _admin(monkeypatch), TestClient(main.app, base_url="https://example.test")
    bare = {"store": "Brand X", "url": "https://brandx.example/winter", "until": SPOT["until"]}
    got = c.post("/api/admin/sponsored", json=bare).json()  # no title, no line, no picture
    assert got["title"] == "" and got["image"] == "https://brandx.example/og.jpg" and got["image_from"] == "auto"
    sponsored._CACHE.clear()
    html = main._with_sponsored("<!--sp--><ul></ul><!--spb-->", sponsored.shown("deals"))
    assert "<b dir=\"auto\">Brand X</b>" in html and "og.jpg" in html and f"src=sp-{got['id']}" in html
    # a photo picked on the phone (the admin page sends it shrunk, as a data: URL)
    jpeg = b"\xff\xd8\xff\xe0" + b"0" * 200
    photo = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()
    assert c.post("/api/admin/sponsored", json={**bare, "upload": "data:image/jpeg;base64,aGVsbG8="}).status_code == 400
    edit = {**bare, "title": "تشكيلة الشتا", "note": "شحن مجاني", "upload": photo, "places": ["coupons", "product"],
            "spot": "bottom"}
    r = c.put(f"/api/admin/sponsored/{got['id']}", json=edit)
    assert r.status_code == 200, r.text
    item = r.json()
    assert item["image"].startswith(f"/sp-img/{got['id']}?v=") and item["image_from"] == "upload"
    assert item["places"] == ["coupons", "product"] and item["spot"] == "bottom" and item["title"] == "تشكيلة الشتا"
    sponsored._IMAGES.clear()
    pic = anyone.get(item["image"])
    assert pic.status_code == 200 and pic.content == jpeg and "immutable" in pic.headers["cache-control"]
    sponsored._CACHE.clear()
    assert anyone.get("/api/sponsored?place=deals").json()["items"] == []
    shown = anyone.get("/api/sponsored?place=coupons").json()["items"]
    assert shown[0]["spot"] == "bottom" and shown[0]["src"] == f"sp-{got['id']}"
    html = main._with_sponsored("<!--sp--><ul></ul><!--spb-->", sponsored.shown("product"))
    assert html.index("<ul></ul>") < html.index("تشكيلة الشتا")  # in the bottom box
    # editing again without a new photo keeps it; a picture link replaces it
    assert c.put(f"/api/admin/sponsored/{got['id']}", json={**edit, "upload": "", "image": item["image"]}).json()["image"] == item["image"]
    item = c.put(f"/api/admin/sponsored/{got['id']}", json={**edit, "upload": "", "image": "https://cdn.example/a.png"}).json()
    assert item["image"] == "https://cdn.example/a.png" and sponsored.image(got["id"]) is None
    assert c.put(f"/api/admin/sponsored/{got['id']}", json={**edit, "places": []}).status_code == 400
    assert c.put("/api/admin/sponsored/00000000", json=edit).status_code == 404
    assert anyone.put(f"/api/admin/sponsored/{got['id']}", json=edit).status_code == 401
    # paused, or not started yet: not shown
    assert c.post(f"/api/admin/sponsored/{got['id']}/pause", json={"paused": True}).json()["paused"] is True
    sponsored._CACHE.clear()
    assert sponsored.shown("coupons") == []
    c.post(f"/api/admin/sponsored/{got['id']}/pause", json={"paused": False})
    later = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 2 * 86400))
    assert c.put(f"/api/admin/sponsored/{got['id']}", json={**edit, "upload": "", "start": later}).status_code == 200
    sponsored._CACHE.clear()
    assert sponsored.shown("coupons") == [] and sponsored.shown("coupons", now=time.time() + 3 * 86400)
    assert c.put(f"/api/admin/sponsored/{got['id']}", json={**edit, "upload": "", "start": "2099-01-01"}).status_code == 400
    c.put(f"/api/admin/sponsored/{got['id']}", json={**edit, "upload": ""})
    sponsored._CACHE.clear()
    # seen and clicked: counted for the owner
    sponsored.seen(sponsored.shown("coupons"))
    anyone.get(f"/go?u=https://brandx.example/winter&src=sp-{got['id']}", follow_redirects=False)
    time.sleep(0.2)
    row = next(i for i in c.get("/api/admin/sponsored").json()["items"] if i["id"] == got["id"])
    assert row["views"] == 2 and row["clicks"] in (0, 1)  # (the app call counted one too)


def test_ads_place_says_how_to_advertise_and_no_long_disclaimer():
    """mahdy 2026-12-22: drop "مش من ترتيبنا ولا أسعارنا المتأكدة"; after the ads (or in their place when none is
    running), how to reach us for an ad."""
    html = main._with_sponsored("<!--sp--><ul></ul><!--spb-->", [])
    assert main.ADS_EMAIL in html and "wa.me/201099936985" in html and html.endswith("<ul></ul><!--spb-->")
    spot = {"id": "abcd1234", "store": "Brand X", "url": "https://brandx.example/", "spot": "top"}
    html = main._with_sponsored("<!--sp--><ul></ul>", [spot])
    assert "مش من ترتيبنا" not in html and "إعلان" in html and html.index("Brand X") < html.index(main.ADS_EMAIL)
    html = main._with_sponsored("<!--sp--><ul></ul><!--spb-->", [{**spot, "spot": "bottom"}])
    assert html.index(main.ADS_EMAIL) < html.index("<ul>") < html.index("Brand X")
