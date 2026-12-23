"""An offer's colour and condition, read from its title: colours to choose from, second-hand goods apart from new ones."""
import json
import time

from fastapi.testclient import TestClient

from app import db, llm, main, pages, priceindex, specsheet


def test_the_colour_a_title_names():
    for title, colour in {
        "Realme C100x (128GB / 6GB Ram) - Deepblue Tides": "blue", "Galaxy A57 Awesome Graygreen": "green",
        "Xiaomi Redmi Note 17 - 256GB - Sky Teal + Free Redmi Buds 8 Active \"Black\"": "teal",
        "Huawei Nova 15 Max (256GB) + Free Huawei FreeBuds SE 2 - Golden Black": "black",
        "OPPO A7 Pro - Shine Titanium.": "grey", "iPhone 16 Pro Titanium Black": "black",
        "iPhone 18 Pro Max (Nano SIM + eSIM) 5G -  Burgundy": "red", "Hot 60i 6.6 Inches HD+ Display - Sleek Black": "black",
        "Lenovo IdeaPad, Copilot+ PC, Free DOS, Luna Grey, 83UR003YED": "grey", "موبايل سامسونج A16 أزرق": "blue",
        "HP Victus White Backlit Keyboard No OS": None, "Redmi Note 17 + Free Buds \"Black\"": None,
        "Infrared Sensor, 45W SUPERVOOC": None, "تكييف فريش 3 حصان بارد ديجيتال": None, "": None}.items():
        assert specsheet.colour(title) == colour, title


def test_colours_only_when_there_is_a_choice():
    offers = [{"title": "A16 Black", "price": 9000}, {"title": "A16 - Light Blue", "price": 8000}, {"title": "A16 Black", "price": 8500},
              {"title": "A16", "price": 7000}]
    assert [(c["key"], c["price"]) for c in specsheet.colours(offers)] == [("blue", 8000), ("black", 8500)]
    assert specsheet.colours(offers[:1] + offers[3:]) == []


def test_what_is_said_to_be_used():
    for title in ("RENEWED Pre-owned hp ZBook 17 G6 - Grade B", "iPhone 13 (Used)", "ايفون 13 مستعمل", "لابتوب ديل متجدد",
                  "MacBook Air M1 Open-Box", "ايفون 14 كسر زيرو"):
        assert pages.said_used(title), title
    for title in ("Samsung Galaxy A16 128GB", "Charger used for iPhone", "شاشة جديدة"):
        assert not pages.said_used(title), title


def test_used_goods_get_a_page_of_their_own():
    attrs = json.dumps({"brand": "Apple", "line": "iPhone 13", "size": "128GB"})
    rows = [{"title": t, "price": p, "store": s, "url": s, "category": "phones", "attrs": attrs}
            for t, p, s in (("Apple iPhone 13 128GB", 30000, "a"), ("Apple iPhone 13 128GB Used", 17000, "b"))]
    got = {g["slug"]: [r["store"] for r in g["rows"]] for g in pages.groups(rows)}
    assert got == {"apple-iphone-13-128gb": ["a"], "apple-iphone-13-128gb-used": ["b"]}


def test_a_model_that_is_a_bare_number_is_listed():
    for name, ok in {"Apple iPhone 16 128GB": True, "Xiaomi Redmi 15 256GB": True, "Apple iPhone 16 Single 128GB": True,
                     "Apple iPhone 16 Dual SIM 128GB": True, "Apple iPhone 128GB": False,
                     "Samsung Galaxy 8/128GB": False, "Samsung Galaxy A56 8/128GB": True}.items():
        line = pages._named_line({"name": name, "brand": name.split()[0]})
        assert pages.specific(line) == ok, (name, line)


def _offer(title, price, store="btech.com"):
    return {"title": title, "price": price, "store": store, "url": f"https://{store}/{price}", "image": "", "checked_at": time.time()}


def test_site_and_app(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for kept in (main._PRICE_INDEX, main._PRODUCTS_PAGE, priceindex.USED):
        kept.clear()
    new = [_offer("Apple iPhone 13 128GB Blue", 30000), _offer("Apple iPhone 13 128GB - Midnight", 31000),
           _offer("Renewed Apple iPhone 13 128GB", 16000)]  # (kept on the new page from before used pages)
    db.save_product_page("iphone-13", "EG", "Apple iPhone 13 128GB", "phones", "Apple", [], new, time.time())
    db.save_product_page("iphone-13-used", "EG", "Apple iPhone 13 128GB Used", "phones", "Apple", [],
                         [_offer("Apple iPhone 13 128GB Used", 17000)], time.time())
    for n in range(5):
        db.save_product_page(f"a{n}6", "EG", f"Samsung Galaxy A{n}6 128GB", "phones", "Samsung", [],
                             [_offer(f"Samsung Galaxy A{n}6 128GB Black", 9000 + n)], time.time())
    main._PRICE_INDEX.update(index=priceindex.build(pages.listed(), {}), at=time.time())
    items = main._PRICE_INDEX["index"]["phones"]["items"]
    assert "iphone-13-used" not in [i["slug"] for i in items]
    assert next(i["price"] for i in items if i["slug"] == "iphone-13") == 30000
    c = TestClient(main.app, base_url="https://example.test")
    page = c.get("/p/iphone-13").text
    assert "16,000" not in page and 'data-c="blue"' in page and "أسود" in page
    assert 'href="/p/iphone-13-used">المستعمل منه من 17,000' in page and "NewCondition" in page
    used = c.get("/en/p/iphone-13-used").text
    assert "Used or renewed" in used and 'href="/en/p/iphone-13">New from' in used and "UsedCondition" in used
    assert 'class="usd">مستعمل' in c.get("/p").text and 'class="usd">Used' in c.get("/en/p").text
    d = c.get("/api/products/iphone-13").json()
    assert [x["key"] for x in d["colours"]] == ["blue", "black"] and d["offers"][0]["colour"] == "blue"
    assert d["twin"] == {"slug": "iphone-13-used", "price": 17000} and not d["used"]
    d = c.get("/api/products/iphone-13-used").json()
    assert d["used"] and d["twin"]["slug"] == "iphone-13" and d["colours"] == []
