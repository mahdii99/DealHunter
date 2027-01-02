"""A wrong link opened by a person is a page that leads on, not {"detail": "Not Found"} (live 2027-01-02)."""
from fastapi.testclient import TestClient

from app import coupons, db, main, storepages

HTML = {"accept": "text/html,application/xhtml+xml"}


def test_a_person_gets_a_page_and_a_program_gets_json(tmp_path, monkeypatch):
    monkeypatch.setattr(main.agent, "VERIFY_PICKS", False)
    c = TestClient(main.app)
    r = c.get("/nope", headers=HTML)
    assert r.status_code == 404 and "الصفحة دي مش موجودة" in r.text and "noindex" in r.text and 'href="/deals"' in r.text
    r = c.get("/p/samsung-galaxy-z99-256gb", headers=HTML)
    assert r.status_code == 404 and "/?q=samsung%20galaxy%20z99%20256gb" in r.text
    r = c.get("/en/p/samsung-galaxy-z99", headers=HTML)
    assert r.status_code == 404 and "This page isn&#x27;t here" in r.text or "This page isn't here" in r.text
    assert 'href="/en/deals"' in r.text
    assert c.get("/p/Bad Slug!", headers=HTML).status_code == 404
    for path in ("/nope", "/p/nothing-here"):
        assert c.get(path).json()["detail"]
    assert c.get("/api/products/nothing-here", headers=HTML).headers["content-type"].startswith("application/json")
    assert "<script>alert" not in c.get("/p/<script>alert(1)", headers=HTML).text


def test_codes_anyone_can_use_come_before_one_banks(monkeypatch):
    rows = [{"id": i, "store": s, "code": code, "title": t, "link": f"https://{s}/", "source": "page:" + s, "expires_at": None,
             "added_at": 0} for i, (s, code, t) in enumerate([
                 ("amazon.eg", "NBEJAN300", "20% off NBE Visa Platinum Credit Cards"), ("jumia.com.eg", "OHJBF", "EGP 30 off Home"),
                 ("jumia.com.eg", "OBJBF", "EGP 30 off Beauty"), ("kimostore.net", "FIRST", "Free shipping")])]
    monkeypatch.setattr(db, "live_coupons", lambda m: rows)
    assert [c["code"] for c in coupons.current()] == ["OHJBF", "FIRST", "OBJBF", "NBEJAN300"]


def test_a_stores_address_is_its_name_not_its_country():
    assert storepages.slug_of("eg.feel22.com") == "feel22" and storepages.slug_of("jumia.com.eg") == "jumia"
    assert storepages.slug_of("www.btech.com") == "btech" and storepages.slug_of("store.eg") == "store"
