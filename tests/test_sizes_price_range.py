"""The same model's storage sizes on its product page (like idealo's variants) and the price range filter on /p."""
import time

from app import priceindex


def test_same_model_sizes_only():
    def item(slug, name, price, brand="Samsung"):
        return {"slug": slug, "name": name, "brand": brand, "price": price}
    items = [item("a17-128", "Samsung Galaxy A17 128GB", 9000), item("a17-256", "Samsung Galaxy A17 256GB", 11000),
             item("a17-5g", "Samsung Galaxy A17 5G 256GB", 12000), item("x-1tb", "Samsung Galaxy A17 1TB", 30000)]
    index = {"phones": {"items": items}}
    page = {"slug": "a17-256", "name": "Samsung Galaxy A17 256GB", "brand": "Samsung", "category": "phones"}
    assert [i["slug"] for i in priceindex.sizes(index, page)] == ["a17-128", "a17-256", "x-1tb"]
    assert priceindex.sizes(index, page | {"slug": "a17-5g", "name": "Samsung Galaxy A17 5G 256GB"}) == []
    assert priceindex.sizes(index, page | {"name": "LG UHD 55 Inch"}) == []
    assert priceindex.sizes({}, page) == []


def test_pages_show_sizes_and_range(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app import db, llm, main
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._PRICE_INDEX.clear()
    now = time.time()
    try:
        for slug, name, price in (("samsung-galaxy-a17-128gb", "Samsung Galaxy A17 128GB", 9000),
                                  ("samsung-galaxy-a17-256gb", "Samsung Galaxy A17 256GB", 11000),
                                  ("oppo-a6x-128gb", "Oppo A6x 128GB", 8000)):
            url = f"https://www.jumia.com.eg/{slug}"
            db.save_product_page(slug, "EG", name, "phones", name.split()[0], [url], [
                {"title": name, "store": "Jumia", "url": url, "price": price, "old_price": None, "image": "",
                 "checked_at": now}], now)
        c = TestClient(main.app, base_url="https://example.test")
        c.get("/prices")
        page = c.get("/p/samsung-galaxy-a17-128gb").text
        assert 'class="vz" href="/p/samsung-galaxy-a17-256gb"' in page and "11,000" in page and 'class="vz on"' in page
        assert 'class="vz" href="/en/p/samsung-galaxy-a17-256gb"' in c.get("/en/p/samsung-galaxy-a17-128gb").text
        assert 'class="vzs"' not in c.get("/p/oppo-a6x-128gb").text
        assert [s["label"] for s in c.get("/api/products/samsung-galaxy-a17-128gb").json()["sizes"]] == ["128 جيجا", "256 جيجا"]
        for path in ("/p", "/en/p"):
            assert 'id="pmin"' in c.get(path).text and 'id="pmax"' in c.get(path).text
    finally:
        main._PRICE_INDEX.clear()


def test_product_page_makes_a_missing_index(tmp_path, monkeypatch):
    """After a deploy the memory is empty: the first product page has the index made for the next one."""
    from fastapi.testclient import TestClient

    from app import db, llm, main
    from tests.test_price_index import _tv
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for slug, name, brand, price in (("samsung-55", "Samsung Crystal 55 Inch", "Samsung", 18000),
                                     ("lg-55", "LG UHD 55 Inch", "LG", 17000), ("tcl-55", "TCL P7 55 Inch", "TCL", 15000)):
        _tv(slug, name, brand, price)
    main._PRICE_INDEX.clear()
    made = []
    monkeypatch.setattr(main, "_later", made.append)
    try:
        c = TestClient(main.app, base_url="https://example.test")
        assert "بدايل أرخص" not in c.get("/p/samsung-55").text
        c.get("/p/samsung-55")
        jobs = [j for j in made if j.__name__ == "_quiet"]
        assert len(jobs) == 1  # asked once, however many visitors come meanwhile
        import asyncio
        asyncio.run(jobs[0])
        assert "بدايل أرخص" in c.get("/p/samsung-55").text and "making" not in main._PRICE_INDEX
    finally:
        for j in made:
            j.close()
        main._PRICE_INDEX.clear()
