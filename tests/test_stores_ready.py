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
    assert main._with_sponsored("<!--sp-->", []) == "<!--sp-->"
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
