"""Buying guides (app/guides.py): written advice + only checked prices in the guide's band, thin guides hidden."""
from app import guides


def _item(slug, name, price, stores=1):
    return {"slug": slug, "name": name, "price": price, "store": "B.TECH", "stores": stores, "checked_at": 1}


INDEX = {"phones": {"items": [_item("a", "Samsung Galaxy A07 64GB", 5000), _item("b", "Oppo A6x 128GB", 7000, 3),
                              _item("c", "Honor X7d 256GB", 9500), _item("d", "Samsung Galaxy A56 256GB", 19000)]},
         "tvs": {"items": [_item("t1", "LG 32 inch Smart TV", 7000), _item("t2", "Samsung F6000 43 inch", 13000),
                           _item("t3", "Hisense 43Q5S 43 inch", 12000), _item("t4", "Samsung 65U8000 65 inch", 30000)]}}


def test_guide_takes_its_price_band_more_stores_first():
    got = guides.items_for(guides.get("best-phones-under-10000"), INDEX)
    assert [i["slug"] for i in got] == ["b", "a", "c"]  # sold in 3 stores first, then the cheaper


def test_guide_size_band_and_thin_guides_hidden():
    got = guides.items_for(guides.get("best-tv-32-to-43-inch"), INDEX)
    assert {i["slug"] for i in got} == {"t1", "t2", "t3"}
    shown = {g["slug"] for g, _ in guides.available(INDEX)}
    assert "best-phones-under-10000" in shown and "best-tv-32-to-43-inch" in shown
    assert "best-tv-50-inch-and-bigger" not in shown and "best-laptops-for-study" not in shown


def test_every_guide_has_advice_and_a_unique_address():
    slugs = [g["slug"] for g in guides.GUIDES]
    assert len(slugs) == len(set(slugs)) >= 10
    assert all(g["intro"] and len(g["points"]) >= 3 for g in guides.GUIDES)


def test_guide_pages_and_sitemap(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app import db, llm, main
    from tests.test_price_index import _tv
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._PRICE_INDEX.clear()
    try:
        _tv("samsung-55", "Samsung Crystal 55 Inch", "Samsung", 18000)
        _tv("lg-55", "LG UHD 55 Inch", "LG", 17000)
        _tv("tcl-65", "TCL P7 65 Inch", "TCL", 25000)
        _tv("samsung-43", "Samsung Crystal 43 Inch", "Samsung", 11000)
        c = TestClient(main.app, base_url="https://example.test")
        page = c.get("/guides/best-tv-50-inch-and-bigger")
        assert page.status_code == 200 and "4K على الأقل" in page.text and "17,000 ج.م" in page.text
        assert "/p/lg-55" in page.text and "/p/samsung-43" not in page.text and '"@type": "Article"' in page.text
        hub = c.get("/guides").text
        assert "/guides/best-tv-50-inch-and-bigger" in hub and "/guides/best-phones-under-10000" not in hub
        thin = c.get("/guides/best-laptops-for-study")  # no laptops yet: the advice, no made-up list
        assert thin.status_code == 200 and "مفيش منتجات كفاية" in thin.text
        assert c.get("/guides/nothing").status_code == 404
        sm = c.get("/sitemap.xml").text
        assert "/guides/best-tv-50-inch-and-bigger" in sm and "/guides/best-laptops-for-study" not in sm
        # the phone app's copy of the same guides
        main._PRICE_INDEX.clear()
        listed = c.get("/api/prices").json()["guides"]
        assert [g["slug"] for g in listed] == ["best-tv-50-inch-and-bigger"] and listed[0]["from"] == 17000
        g = c.get("/api/guides/best-tv-50-inch-and-bigger").json()
        assert g["points"][0]["title"] == "4K على الأقل" and {i["slug"] for i in g["items"]} == {"lg-55", "samsung-55", "tcl-65"}
    finally:
        main._PRICE_INDEX.clear()
        db.close()


def test_the_ramadan_guide_takes_each_kind_in_turn():
    def sec(name, *prices):
        return {"items": [{"slug": f"{name}-{p}", "name": name, "price": p, "stores": 1} for p in prices]}
    index = {"airfryers": sec("airfryer", 3000, 4000, 5000), "cookers": sec("cooker", 9000), "fridges": sec("fridge", 20000)}
    got = [i["slug"] for i in guides.items_for(guides.get("ramadan-kitchen"), index)]
    assert got == ["airfryer-3000", "cooker-9000", "fridge-20000", "airfryer-4000", "airfryer-5000"]
