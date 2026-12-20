"""Product pages (app/pages.py): one page per product, only offers checked on their store page, in the sitemap."""
import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import agent, db, llm, main, pages


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield
    db.close()


def _row(url, title, price, store, attrs, category="phones"):
    db.save_catalog([{"url": url, "store": store, "title": title, "price": price, "image": "https://img.eg/a.jpg"}],
                    "EG", category)
    db.save_understood([(url, json.dumps(attrs), "")])


A56 = {"brand": "Samsung", "line": "Galaxy A56", "size": "256 GB", "kind": "smartphone"}


def test_same_product_in_different_stores_is_one_page():
    assert pages.product_key(A56) == ("samsung-galaxy-a56-256gb", "Samsung Galaxy A56 256 GB")
    assert pages.product_key({**A56, "line": "Samsung Galaxy A56", "size": "256GB"})[0] == "samsung-galaxy-a56-256gb"
    assert pages.product_key({**A56, "accessory": True}) is None
    assert pages.product_key({"brand": "Samsung", "kind": "phone"}) is None
    assert pages.product_key({"brand": "سامسونج", "line": "جالاكسي"}) is None


def test_build_keeps_only_offers_checked_on_their_page(monkeypatch):
    _row("https://www.jumia.com.eg/a56", "Samsung Galaxy A56 256GB", 23000, "Jumia", A56)
    _row("https://www.amazon.eg/a56", "Samsung Galaxy A56 5G 256 GB", 22500, "Amazon.eg", {**A56, "size": "256GB"})
    _row("https://www.amazon.eg/a56-case", "Case for Galaxy A56", 200, "Amazon.eg", A56)  # far under: not this product
    _row("https://www.jumia.com.eg/other", "Phone case", 150, "Jumia", {**A56, "accessory": True})

    async def checked(picks, options="", patient=False, use_llm=True, **kw):
        assert {p.url for p in picks} == {"https://www.jumia.com.eg/a56", "https://www.amazon.eg/a56"}
        out = []
        for p in picks:
            if "amazon" in p.url:
                continue  # its page didn't show the price: never shown
            p.price, p.verified = 23100, True  # the page's price, not the listing's
            out.append(p)
        return out, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    got = asyncio.run(pages.build())
    assert got["with_offers"] == 1 and got["offers"] == 1
    page = pages.get("samsung-galaxy-a56-256gb")
    assert [(o["store"], o["price"]) for o in pages.fresh_offers(page)] == [("Jumia", 23100)]
    assert len(page["urls"]) == 2

    # a later run that confirms nothing keeps the last checked offers until they're too old
    async def none(picks, options="", patient=False, use_llm=True, **kw):
        return [], [], 0
    monkeypatch.setattr(agent, "checked_only", none)
    asyncio.run(pages.build())
    assert pages.fresh_offers(pages.get("samsung-galaxy-a56-256gb"))
    assert not pages.fresh_offers(pages.get("samsung-galaxy-a56-256gb"), now=time.time() + 27 * 3600)


def _page(offers):
    db.save_product_page("samsung-galaxy-a56-256gb", "EG", "Samsung Galaxy A56 256GB", "phones", "Samsung",
                         ["https://www.jumia.com.eg/a56"], offers, time.time())


def test_product_page_shows_checked_prices_json_ld_and_is_in_the_sitemap():
    now = time.time()
    _page([{"title": "Samsung Galaxy A56 256GB", "store": "Jumia", "url": "https://www.jumia.com.eg/a56",
            "price": 23100, "old_price": 26000, "image": "https://img.eg/a.jpg", "checked_at": now},
           {"title": "Galaxy A56 256", "store": "Amazon.eg", "url": "https://www.amazon.eg/a56",
            "price": 23900, "old_price": None, "image": "", "checked_at": now}])
    c = TestClient(main.app)
    html = c.get("/p/samsung-galaxy-a56-256gb").text
    assert "سعر Samsung Galaxy A56 256GB في مصر" in html
    assert "23,100 ج.م" in html and "تابع السعر" in html and "noindex" not in html
    ld = json.loads(html.split('<script type="application/ld+json">')[1].split("</script>")[0])
    assert ld["@type"] == "Product" and ld["offers"]["lowPrice"] == 23100 and ld["offers"]["offerCount"] == 2
    assert "/p/samsung-galaxy-a56-256gb" in c.get("/sitemap.xml").text
    assert "/p/samsung-galaxy-a56-256gb" in c.get("/p").text
    assert c.get("/p/nothing-here").status_code == 404
    assert c.get("/p/Bad Slug").status_code in (404, 422)


def test_a_page_without_a_recent_check_shows_no_price_and_is_not_listed():
    old = time.time() - 30 * 3600
    _page([{"title": "Samsung Galaxy A56 256GB", "store": "Jumia", "url": "https://www.jumia.com.eg/a56",
            "price": 23100, "old_price": None, "image": "", "checked_at": old}])
    c = TestClient(main.app)
    html = c.get("/p/samsung-galaxy-a56-256gb").text
    assert "23,100" not in html and "noindex" in html and "application/ld+json" not in html
    assert "/p/samsung-galaxy-a56-256gb" not in c.get("/sitemap.xml").text


def test_pages_cron_needs_the_secret(monkeypatch):
    c = TestClient(main.app)
    assert c.post("/api/cron/pages").status_code == 403
    monkeypatch.setenv("CRON_SECRET", "s3")

    async def none(picks, options="", patient=False, use_llm=True, **kw):
        return [], [], 0
    monkeypatch.setattr(agent, "checked_only", none)
    assert c.post("/api/cron/pages", headers={"X-Cron-Secret": "s3"}).json()["products"] == 0


def test_product_page_shows_price_history_and_links_through_go():
    now = time.time()
    url = "https://www.jumia.com.eg/a56"
    for price, days in ((26000, 20), (25500, 10), (23100, 0)):
        db.record_prices([{"url": url, "store": "Jumia", "title": "Galaxy A56", "price": price}], "EG")
        db._db.run("UPDATE prices SET seen_at = ? WHERE url = ? AND price = ?", (now - days * 86400, url, price))
    _page([{"title": "Samsung Galaxy A56 256GB", "store": "Jumia", "url": url, "price": 23100, "old_price": None,
            "image": "", "checked_at": now}])
    html = TestClient(main.app).get("/p/samsung-galaxy-a56-256gb").text
    assert '<div class="hist"><svg' in html
    assert "/go?src=p&amp;u=https%3A%2F%2Fwww.jumia.com.eg%2Fa56" in html


def _listed(slug, name, price, old=None, stores=("Jumia",), category="phones", image="https://img.eg/a.jpg"):
    now = time.time()
    offers = [{"title": name, "store": st, "url": f"https://{st.lower()}.com/{slug}/{i}", "price": price + i * 100,
               "old_price": old if i == 0 else None, "image": image, "checked_at": now} for i, st in enumerate(stores)]
    db.save_product_page(slug, "EG", name, category, "", [o["url"] for o in offers], offers, now)


def test_the_list_hides_the_same_phone_written_twice():
    _listed("infinix-hot-60i-128gb", "Infinix HOT 60i 128GB", 9999)
    _listed("infinix-hot-60i-128gb-6gb", "Infinix HOT 60i 128GB 6GB", 9999)
    _listed("xiaomi-redmi-a7-pro-128gb", "Xiaomi Redmi A7 Pro 128GB", 8650)
    _listed("xiaomi-redmi-a7-pro-128g-rom", "Xiaomi REDMI A7 Pro 128G ROM", 8700)
    _listed("oppo-a6-128gb", "OPPO A6 128GB", 12399)
    _listed("oppo-a6-128gb-6gb", "OPPO A6 128GB/6GB", 15370)  # another price: may be another model, stays
    slugs = {p["slug"] for p in pages.distinct(pages.listed())}
    assert slugs == {"infinix-hot-60i-128gb-6gb", "xiaomi-redmi-a7-pro-128gb", "oppo-a6-128gb", "oppo-a6-128gb-6gb"}


def test_the_list_is_a_shelf_with_pictures_cheapest_store_and_a_link_to_compare():
    _listed("samsung-galaxy-a56-256gb", "Samsung Galaxy A56 256GB", 23100, old=26000, stores=("Jumia", "Amazon"))
    _listed("lg-nano-50", "LG NANO 50 inch", 19700, category="tvs", image="")
    html = TestClient(main.app).get("/p").text
    assert 'href="/p/samsung-galaxy-a56-256gb"' in html and 'src="https://img.eg/a.jpg"' in html
    assert "23,100 ج.م" in html and "-11%" in html and "قارن 2 متاجر" in html
    assert "📺" in html  # no picture: the section's sign, not an empty box
    assert html.index("موبايلات") < html.index("شاشات") and 'id="pq"' in html


def test_a_bare_series_is_not_a_product():
    assert pages.product_key({"brand": "Samsung", "line": "Galaxy", "size": "128GB"}) is None
    assert pages.product_key({"brand": "Xiaomi", "line": "Xiaomi REDMI", "size": "64GB"}) is None
    assert pages.product_key({"brand": "Apple", "line": "MacBook Air", "size": "256GB"})
    assert pages.product_key({"brand": "Honor", "line": "Play20A", "size": "128GB"})
    # pages saved before this rule leave the list (and the sitemap) at once
    _listed("samsung-galaxy-128gb", "Samsung Galaxy 128GB", 10599)
    _listed("infinix-smart-64gb", "Infinix Smart 64GB", 6899)
    _listed("honor-x7e-128gb-6gb", "Honor X7e 128GB 6GB", 11111)
    _listed("lg-nano", "LG NANO 4K UHD AI Smart TV 50 inch", 19700, category="tvs")
    assert {p["slug"] for p in pages.listed()} == {"honor-x7e-128gb-6gb", "lg-nano"}


def test_a_monitor_read_from_laptop_pages_is_no_laptop_and_processors_are_other_products(monkeypatch):
    lap = {"brand": "Lenovo", "line": "IdeaPad Slim 3", "size": "512GB", "kind": "laptop"}
    _row("https://btech.com/i5", "Lenovo IdeaPad Slim 3 Intel Core i5-12450H 8GB RAM 512GB SSD", 25000, "B.TECH", lap,
         "laptops")
    _row("https://www.jumia.com.eg/i5", "Lenovo IdeaPad Slim 3 Core i5 12450H 8GB 512GB", 25500, "Jumia",
         {**lap, "specs": ["8GB RAM"]}, "laptops")
    _row("https://btech.com/i7", "Lenovo IdeaPad Slim 3 Core i7-13620H 16GB RAM 512GB SSD", 36000, "B.TECH", lap,
         "laptops")
    _row("https://btech.com/tuf", "ASUS TUF Gaming VG27 27 inch Monitor", 9000, "B.TECH",
         {"brand": "ASUS", "line": "TUF Gaming VG27", "size": "27 inch", "kind": "gaming monitor"}, "laptops")
    _row("https://btech.com/s24", "Samsung Galaxy S24 256GB", 40000, "B.TECH",
         {"brand": "Samsung", "line": "Galaxy S24", "size": "256GB", "kind": "smartphone"}, "laptops")
    got = {g["slug"]: g for g in pages.groups(db.catalog_since("EG", 0))}
    assert set(got) == {"lenovo-ideapad-slim-3-i5-8gb-ram-512gb", "lenovo-ideapad-slim-3-i7-16gb-ram-512gb",
                        "samsung-galaxy-s24-256gb"}
    assert len(got["lenovo-ideapad-slim-3-i5-8gb-ram-512gb"]["rows"]) == 2
    assert got["lenovo-ideapad-slim-3-i5-8gb-ram-512gb"]["name"] == "Lenovo IdeaPad Slim 3 Core i5 8GB RAM 512GB"
    assert got["samsung-galaxy-s24-256gb"]["category"] == "phones"  # its own section, not the store page's
    # phones keep one page however a store writes the memory (stores differ in naming it)
    assert pages.product_key(A56, "Samsung Galaxy A56 5G 8GB RAM 256GB", "phones")[0] == "samsung-galaxy-a56-256gb"


def test_an_old_check_is_not_shown_and_an_opened_page_is_checked_again(monkeypatch):
    old = time.time() - 3 * 3600
    _page([{"title": "Samsung Galaxy A56 256GB", "store": "Jumia", "url": "https://www.jumia.com.eg/a56",
            "price": 24399, "old_price": 26000, "image": "", "checked_at": old}])
    assert pages.fresh_offers(pages.get("samsung-galaxy-a56-256gb"), now=old + 7 * 3600) == []
    seen = {}

    async def checked(picks, options="", patient=False, use_llm=True, **kw):
        seen.update(kw, use_llm=use_llm)
        for p in picks:
            p.price, p.old_price, p.verified = 25999, None, True  # the page says another price now
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    html = TestClient(main.app, headers={"user-agent": "Mozilla/5.0 (Linux; Android 14) Chrome/131"}).get("/p/samsung-galaxy-a56-256gb").text  # a person: waits for the check
    assert "25,999 ج.م" in html and "24,399" not in html
    assert seen == {"quick": True, "take_moved": True, "use_llm": False}
    assert pages.fresh_offers(pages.get("samsung-galaxy-a56-256gb"))[0]["price"] == 25999

    # checked a few minutes ago: shown as it is, no store page opened
    async def boom(*a, **kw):
        raise AssertionError("opened again")
    monkeypatch.setattr(agent, "checked_only", boom)
    assert "25,999" in TestClient(main.app).get("/p/samsung-galaxy-a56-256gb").text


def test_the_page_price_moved_is_taken_for_product_pages_only():
    from app.models import Product
    p = Product(store="Amazon.eg", title="Galaxy A56", price=24399, url="https://www.amazon.eg/dp/B1", old_price=27000)
    assert agent._take_moved(p, 25999) and p.price == 25999 and p.old_price is None
    q = Product(store="Amazon.eg", title="Galaxy A56", price=24399, url="https://www.amazon.eg/dp/B2")
    assert not agent._take_moved(q, 2400) and q.price == 24399  # a tenth: another item on the page, not taken


def test_page_needs_a_real_model_name():
    """No product page for a no-name brand, an Arabic-only brand or a line of only sizes / plain kind words: its address
    would be numbers ('fresh-329-329') and it would gather different products at different prices."""
    assert pages.product_key({"brand": "Fresh", "line": "ثلاجة 329 لتر مقبض دفن", "size": "329 لتر"}) is None
    assert pages.product_key({"brand": "لافينير", "line": "فريزر افقي 270 لتر", "size": "270 L"}) is None
    assert pages.product_key({"brand": "GENERIC", "line": "Blue Spectrum"}) is None
    assert pages.product_key({"brand": "LG", "line": "65 inch Smart TV", "size": "65 inch"}) is None
    assert pages.product_key({"brand": "Tornado", "line": "Air Conditioner", "size": "3HP"}) is None
    assert pages.product_key({"brand": "Carrier", "line": "X-Cool", "size": "2.25HP"})[0] == "carrier-x-cool-2-25hp"
    assert pages.product_key({"brand": "Samsung", "line": "F6000", "size": "43 inch"})[0] == "samsung-f6000-43-inch"
    assert pages.named_page({"brand": "Fresh", "name": "Fresh ثلاجة 329 لتر مقبض دفن 329 لتر"}) is False
    assert pages.named_page({"brand": "Samsung", "name": "Samsung Galaxy A56 256GB"}) is True
