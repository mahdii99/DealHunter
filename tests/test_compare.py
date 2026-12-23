"""Products side by side (/compare, /api/compare), like Geizhals' compare list."""
from app import compare


def test_specs_from_names_only():
    page = {"name": "Samsung Galaxy A16 128GB", "category": "phones"}
    got = compare.specs(page, [{"title": "Samsung Galaxy A16 Dual SIM (128GB / 4GB Ram / 6.7 Inch / 4G LTE)"}])
    assert got == {"size": "128 جيجا", "ram": "4 جيجا", "screen": "6.7 بوصة", "net": "4G"}
    assert compare.specs({"name": "LG UHD 55 Inch", "category": "tvs"}, []) == {"size": "55 بوصة"}
    assert compare.specs({"name": "Some Phone", "category": "phones"}, [{"title": "Some Phone 128GB/256GB"}]) == {}


def test_compare_page_and_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app import db, llm, main
    from tests.test_price_index import _tv
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._PRICE_INDEX.clear()
    try:
        _tv("samsung-55", "Samsung Crystal 55 Inch", "Samsung", 18000, then=21000)
        _tv("lg-55", "LG UHD 55 Inch", "LG", 17000)
        _tv("tcl-55", "TCL P7 55 Inch", "TCL", 15000)
        c = TestClient(main.app, base_url="https://example.test")
        api = c.get("/api/compare?s=samsung-55,lg-55,nothing,lg-55").json()
        assert [i["slug"] for i in api["items"]] == ["samsung-55", "lg-55"]
        assert api["items"][1]["cheapest"] and not api["items"][0]["cheapest"]
        assert api["items"][0]["market"]["kind"] == "lowest" and api["items"][0]["specs"]["size"] == "55 بوصة"
        page = c.get("/compare?s=samsung-55,lg-55,tcl-55")
        assert page.status_code == 200 and "noindex" in page.text and "الأرخص هنا" in page.text
        assert "/p/tcl-55" in page.text and "55 بوصة" in page.text and "/go?src=compare" in page.text
        assert 'id="cmpnone"' in c.get("/compare").text
        c.get("/prices")
        product = c.get("/p/samsung-55").text
        assert 'data-cmp="samsung-55"' in product and "/compare?s=samsung-55,lg-55" in product
    finally:
        main._PRICE_INDEX.clear()
