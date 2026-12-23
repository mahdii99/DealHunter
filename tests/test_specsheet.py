"""Spec sheets and spec filters from the stores' own words (app/specsheet.py)."""
import time

from fastapi.testclient import TestClient

from app import agent, db, llm, main, pages, priceindex, specsheet

PAGE = {"slug": "samsung-galaxy-a17-128gb", "name": "Samsung Galaxy A17 128GB", "brand": "Samsung", "category": "phones"}


def offer(title, price=10000, store="kimostore.net", **specs):
    return {"title": title, "store": store, "url": f"https://{store}/{abs(hash(title)) % 10**8}", "price": price,
            "checked_at": time.time(), "image": "", **({"specs": specs} if specs else {})}


def test_memory_as_each_store_writes_it():
    for title, ram in [("Galaxy A16 (128GB / 4GB Ram / 6.7 Inch / 4G LTE)", 4), ("Honor X7e - 6GB / 128GB / Orange", 6),
                       ("Oppo A6 , 128 GB , 6 GB , 4G , Dual-SIM", 6), ("Honor T10 4G Dual SIM 4G/64GB", 4),
                       ("Infinix Hot 60i, 6+6GB RAM, 128GB", 6), ("Apple iPhone 17 256GB, 5G", None),
                       ("Honor X9d 5G - 12 GB / 256GB", 12), ("Poco C85 256GB - 8GBRam - 4G", 8)]:
        assert specsheet._ram(title, "phones") == ram, title
    assert specsheet._ram("Laptop 8GB DDR4, 512GB NVMe SSD", "laptops") == 8
    assert specsheet._ram("Quadro T1000 4GB 512GB SSD", "laptops") is None  # the graphics card's


def test_price_specs_follow_the_cheapest_offer():
    s = specsheet.sheet(PAGE, [offer("A17 (128GB / 4GB Ram / 4G LTE)"), offer("A17 (128GB / 6GB Ram / 5G)", 12000)])
    v = specsheet.values(s, "phones")
    assert v["ram"] == "4 جيجا (وفيه عروض بـ 6)" and v["net"] == "4G (وفيه عروض 5G)" and v["size"] == "128 جيجا"
    assert "ram-4" in specsheet.tokens(s, "phones") and "ram-6" not in specsheet.tokens(s, "phones")
    assert specsheet.line(s, "phones") == "رام 4 جيجا · 4G"
    # the cheapest doesn't say and the others differ: nothing is said
    assert "ram" not in specsheet.sheet(PAGE, [offer("A17 128GB"), offer("A17 4GB/128GB"), offer("A17 6GB/128GB")])


def test_stores_that_disagree():
    a, b, c = (offer("A17 128GB", store=f"{x}.com", **sp) for x, sp in (
        ("a", {"battery": 5000, "panel": "LCD", "screen": 6.7}), ("b", {"battery": 4900, "panel": "IPS LCD", "screen": 6.75}),
        ("c", {"battery": 5000, "hz": 240.0})))
    s = specsheet.sheet(PAGE, [a, b])
    assert "battery" not in s and s["panel"] == "IPS LCD" and s["screen"] in (6.7, 6.75)
    s = specsheet.sheet(PAGE, [a, b, c])
    assert s["battery"] == 5000 and "hz" not in s  # 240 Hz is a phone's touch reading
    # one store's many listings are one voice
    assert "battery" not in specsheet.sheet(PAGE, [a, {**a, "url": a["url"] + "9"}, b])


def test_other_sections():
    tv = specsheet.sheet({"name": "LG 65 Inch", "category": "tvs"}, [offer("LG 65 Inch Smart TV , 4K UHD LED Built-In Receiver")])
    assert specsheet.values(tv, "tvs") == {"size": "65 بوصة", "screen": "LED", "res": "4K", "features": "سمارت، ريسيفر داخلي"}
    ac = specsheet.sheet({"name": "Carrier 2.25 HP", "category": "acs"}, [offer("تكييف كاريير 2.25 حصان بارد ساخن انفرتر ديجيتال")])
    assert specsheet.values(ac, "acs", True)["features"] == "Cooling and heating, Inverter"
    mac = specsheet.sheet({"name": "Apple MacBook Pro M4 Max 36GB", "category": "laptops"}, [offer("MacBook Pro M4 Max 16.2-inch 36GB RAM 1TB")])
    assert mac["cpu"] == "Apple M4 Max" and mac["ram"] == 36 and "size" not in mac
    asus = specsheet.sheet({"name": "Asus Vivobook Go 15 Ryzen 3 8GB RAM 256 GB SSD", "category": "laptops"},
                           [offer("Asus Vivobook ,AMD Ryzen 3 7320U 15.6 Inch ,256 GB SSD ,8 GB")])
    assert (asus["ram"], asus["cpu"], asus["screen"]) == (8, "Ryzen 3", 15.6)
    assert priceindex.size_of("KOSPET Smart Watch 1.43 inch") is None  # was "43 inch"
    watch = specsheet.sheet({"name": "Watch 1.43 inch", "category": "smartwatches"}, [offer("Smart Watch AMOLED, 1.43 Inch")])
    assert specsheet.values(watch, "smartwatches") == {"screen": "1.43 بوصة"}


def test_filters_offer_real_choices_only():
    sheets = [{"ram": 4, "net": "4G", "size": ("128gb", "128 جيجا")}, {"ram": 8, "net": "5G", "size": ("128gb", "128 جيجا")},
              {"ram": 8, "net": "5G", "battery": 6000, "size": ("256gb", "256 جيجا")}, {}]
    f = {x["key"]: x["options"] for x in specsheet.facets(sheets, "phones")}
    assert [(o["v"], o["n"]) for o in f["ram"]] == [("ram-4", 3), ("ram-8", 2)]  # ram-6 keeps the same as ram-8
    assert [(o["v"], o["n"]) for o in f["net"]] == [("net-5g", 2), ("net-4g", 1)]
    assert "battery" not in f  # one of four states it
    assert specsheet.facets([{}, {}], "headphones") == []


def test_offer_keeps_its_pages_specs(monkeypatch):
    monkeypatch.setattr(agent, "_SPECS_KEPT", agent.OrderedDict({"https://x/1": {"battery": 5000}}))
    p = agent.Product(store="x", title="A17 128GB", price=1, url="https://x/1")
    assert pages._offer(p, 1.0)["specs"] == {"battery": 5000}
    assert "specs" not in pages._offer(agent.Product(store="x", title="A17 128GB", price=1, url="https://x/2"), 1.0)


def test_site_and_app(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._PRICE_INDEX.clear()
    main._PRODUCTS_PAGE.clear()
    rows = [("a17-4", "Samsung Galaxy A17 128GB", "Galaxy A17 4GB / 128GB 4G", {"battery": 5000, "chip": "Helio G99"}),
            ("a57-12", "Samsung Galaxy A57 256GB", "Galaxy A57 12GB / 256GB 5G", {"battery": 5000, "chip": "Exynos 1680"}),
            ("c100-8", "Realme C100 256GB", "Realme C100 8GB / 256GB 4G", {"battery": 8000})]
    c = TestClient(main.app, base_url="https://example.test")
    try:
        for n, (slug, name, title, sp) in enumerate(rows):
            db.save_product_page(slug, "EG", name, "phones", name.split()[0], [], [offer(title, 9000 + n, **sp)], time.time())
        page = c.get("/p").text
        assert 'data-f="ram"' in page and 'data-s="' in page and "رام 12 جيجا · 5000 مللي أمبير · 5G" in page
        english = c.get("/en/p").text
        assert "8 GB or more" in english and "product's page in the store itself" not in english  # broke the script
        got = c.get("/p/c100-8").text
        assert "<h2>المواصفات</h2>" in got and "8000 مللي أمبير" in got and '"additionalProperty"' in got
        assert "Specifications" in c.get("/en/p/c100-8").text
        assert {"label": "البطارية", "value": "8000 مللي أمبير"} in c.get("/api/products/c100-8").json()["specs"]
        group = c.get("/api/prices/phones").json()
        assert any(f["key"] == "battery" for f in group["filters"])
        assert "net-5g" in next(i for i in group["items"] if i["slug"] == "a57-12")["tags"]
        assert 'href="/p#phones"' in c.get("/prices/phones").text
        assert c.get("/api/compare?s=a17-4,a57-12").json()["items"][0]["specs"]["chip"] == "Helio G99"
    finally:
        main._PRICE_INDEX.clear()
        main._PRODUCTS_PAGE.clear()
