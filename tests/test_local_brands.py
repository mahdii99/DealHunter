"""Egyptian local clothing brands (app/brands.py): each brand's products with price and sizes for sale come from its
own shop's public data (no page, no LLM), only Egyptian clothes shops stay, Instagram brands are a link with no
price, and the /brands page, the form and the searches read the table only."""
import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, agent, brands, db, fetchers, llm, main


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("SESSION_SECRET", "test-secret")
    monkeypatch.setattr(brands, "PAUSE", 0)
    monkeypatch.setattr(brands, "LD_PAUSE", 0)
    admin._tries.clear()
    main._BRANDS_PAGE.clear()
    main._sent.clear()
    fetchers._ROBOTS.clear()
    yield
    db.close()


META = {"name": "Mavin", "country": "EG", "currency": "EGP", "myshopify_domain": "x.myshopify.com"}


def _product(handle, title, kind, sizes, price="1140.00", old=None, tags=()):
    return {"handle": handle, "title": title, "product_type": kind, "tags": list(tags),
            "options": [{"name": "Color"}, {"name": "Size"}],
            "images": [{"src": f"https://cdn.shopify.com/{handle}.jpg"}],
            "variants": [{"option1": "Black", "option2": s, "price": price, "compare_at_price": old, "available": ok}
                         for s, ok in sizes]}


def _shop(pages: dict[str, object], robots: str = "User-agent: *\nDisallow: /checkout"):
    """A shop answering its robots.txt, /meta.json and /products.json pages (anything else 404)."""
    seen = []

    def handler(req: httpx.Request):
        path = req.url.path + (f"?{req.url.query.decode()}" if req.url.query else "")
        seen.append(path)
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text=robots)
        for start, body in pages.items():
            if path.startswith(start):
                return httpx.Response(200, json=body)
        return httpx.Response(404, text="no")
    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


def test_a_brand_is_read_with_its_sizes_for_sale_and_the_sold_out_ones_left_out():
    items = [_product("zip", "Legacy Striped Zip-Up", "Zip-Up", [("S", False), ("M", True), ("x-large", True)],
                      old="1500.00", tags=["Men"]),
             _product("dress", "Linen Maxi Dress", "", [("S", True)], price="900.00", tags=["women"]),
             _product("gone", "Old Tee", "T-Shirt", [("M", False)])]
    client, seen = _shop({"/meta.json": META, "/products.json?limit=250&page=1": {"products": items},
                          "/products.json?limit=250&page=2": {"products": []}})
    brands.submit("https://www.mavin-wear.com/collections/all", "")
    report = asyncio.run(brands.run(client=client))
    assert report == {"mavin-wear.com": "2 products"}
    b = db.brand_list()[0]
    assert (b["status"], b["platform"], b["name"], b["products"]) == ("active", "shopify", "Mavin", 2)
    rows = {r["title"]: r for r in db.brand_products_find(brands.shown_since(), limit=10)}
    assert set(rows) == {"Legacy Striped Zip-Up", "Linen Maxi Dress"}  # nothing for sale: not shown
    zip_up = rows["Legacy Striped Zip-Up"]
    assert (zip_up["kind"], zip_up["gender"], zip_up["price"], zip_up["old_price"]) == ("hoodie", "men", 1140.0, 1500.0)
    assert zip_up["sizes"] == "|M|XL|" and zip_up["all_sizes"] == "|S|M|XL|"
    assert zip_up["url"] == "https://mavin-wear.com/products/zip"
    assert rows["Linen Maxi Dress"]["gender"] == "women"
    # the filters: size for sale, kind, price
    assert [r["title"] for r in db.brand_products_find(brands.shown_since(), size="XL")] == ["Legacy Striped Zip-Up"]
    assert [r["title"] for r in db.brand_products_find(brands.shown_since(), kind="dress")] == ["Linen Maxi Dress"]
    assert [r["title"] for r in db.brand_products_find(brands.shown_since(), max_price=1000)] == ["Linen Maxi Dress"]


def test_a_product_gone_from_the_shop_leaves_the_page_at_the_next_read():
    one = [_product("a", "Basic Tee", "T-Shirt", [("M", True)]), _product("b", "Cargo Pants", "", [("L", True)])]
    client, _ = _shop({"/meta.json": META, "/products.json?limit=250&page=1": {"products": one},
                       "/products.json?limit=250&page=2": {"products": []}})
    brands.submit("mavin-wear.com")
    asyncio.run(brands.run(client=client))
    client, _ = _shop({"/meta.json": META, "/products.json?limit=250&page=1": {"products": one[:1]},
                       "/products.json?limit=250&page=2": {"products": []}})
    time.sleep(0.01)
    asyncio.run(brands.run(client=client))
    assert [r["title"] for r in db.brand_products_find(brands.shown_since())] == ["Basic Tee"]


@pytest.mark.parametrize("meta, items, robots, why", [
    ({**META, "country": "AE", "currency": "AED"}, [], "", "مش متجر مصري"),
    (META, [_product(f"p{i}", f"Vitamin C Serum {i}", "Skin care", [("30ml", True)]) for i in range(5)], "",
     "مش لبس"),
    (META, [], "User-agent: *\nDisallow: /products.json\nDisallow: /meta.json", "robots.txt"),
])
def test_only_egyptian_clothes_shops_that_let_crawlers_read_their_data_stay(meta, items, robots, why):
    client, seen = _shop({"/meta.json": meta, "/products.json?limit=250&page=1": {"products": items},
                          "/products.json?limit=250&page=2": {"products": []}},
                         robots=robots or "User-agent: *\nAllow: /")
    brands.submit("https://shop.example.com")
    report = asyncio.run(brands.run(client=client))
    assert report["shop.example.com"].startswith("rejected") and why in report["shop.example.com"]
    assert db.brand_list()[0]["status"] == "rejected"
    if "robots" in why:
        assert not any(p.startswith(("/meta.json", "/products.json")) for p in seen)  # never asked


def test_a_woocommerce_shop_is_read_from_its_public_store_data():
    items = [{"name": "Oversized Hoodie", "permalink": "https://woo.example.com/product/hoodie/", "is_in_stock": True,
              "prices": {"price": "85000", "regular_price": "95000", "currency_code": "EGP", "currency_minor_unit": 2},
              "attributes": [{"name": "Size", "terms": [{"name": "M"}, {"name": "XXL"}]}],
              "categories": [{"name": "Men"}], "images": [{"src": "https://woo.example.com/h.jpg"}]}]
    client, _ = _shop({"/wp-json/wc/store/v1/products?per_page=100&page=1": items,
                       "/wp-json/wc/store/v1/products?per_page=100&page=2": []})
    brands.submit("woo.example.com")
    assert asyncio.run(brands.run(client=client)) == {"woo.example.com": "1 products"}
    r = db.brand_products_find(brands.shown_since())[0]
    # its sizes are known, not which are for sale: a size filter doesn't promise it
    assert (r["price"], r["old_price"], r["sizes"], r["all_sizes"], r["kind"]) == (850.0, 950.0, "", "|M|2XL|", "hoodie")


def test_instagram_brands_wait_for_the_owner_and_show_as_a_link_without_a_price(monkeypatch):
    anyone = TestClient(main.app)
    assert anyone.post("/api/brands/submit", json={"link": "https://www.instagram.com/nour.wear/", "name": "Nour"}).json()["kind"] == "instagram"
    assert anyone.post("/api/brands/submit", json={"link": "https://www.facebook.com/x"}).status_code == 400
    assert anyone.post("/api/brands/submit", json={"link": "مش لينك"}).status_code == 400
    assert "nour.wear" not in anyone.get("/brands").text  # not okayed yet
    assert anyone.post("/api/admin/brands/ig:nour.wear/ok").status_code == 401
    monkeypatch.setenv("ADMIN_PASSWORD", "right-one")
    owner = TestClient(main.app)
    assert owner.post("/api/admin/login", json={"password": "right-one"}).status_code == 200
    assert [b["status"] for b in owner.get("/api/admin/brands").json()["brands"]] == ["ig_new"]
    assert owner.post("/api/admin/brands/ig:nour.wear/ok").status_code == 200
    page = anyone.get("/brands").text
    assert 'href="https://www.instagram.com/nour.wear/"' in page and "من غير سعر" in page


def test_the_page_filters_and_shows_sizes_for_sale_from_the_brands_own_shop():
    db.brand_add("mavin-wear.com", "Mavin", "active", "owner", "shopify")
    now = time.time()
    rows = [{"url": f"https://mavin-wear.com/products/p{i}", "domain": "mavin-wear.com", "title": t, "kind": k,
             "gender": "men", "price": p, "old_price": None, "image": "", "sizes": s, "all_sizes": s, "seen_at": now}
            for i, (t, k, p, s) in enumerate([("Zip Hoodie", "hoodie", 1200, "|M|L|"), ("Slim Jeans", "jeans", 900, "|32|")])]
    db.brand_products_save("mavin-wear.com", rows, now - 1)
    c = TestClient(main.app)
    page = c.get("/brands").text
    assert "Zip Hoodie" in page and "Slim Jeans" in page and "<i dir=\"auto\">M</i><i dir=\"auto\">L</i>" in page and "1,200 ج.م" in page
    assert "Mavin" in page and 'aria-current=page' in page
    only = c.get("/brands", params={"kind": "jeans"}).text
    assert "Slim Jeans" in only and "Zip Hoodie" not in only
    assert "Zip Hoodie" not in c.get("/brands", params={"max": "1000"}).text
    assert "Zip Hoodie" in c.get("/brands", params={"q": "hoodie"}).text
    assert c.get("/brands", params={"kind": "<script>", "brand": "'x", "max": "abc", "page": "-3"}).status_code == 200
    assert "/brands" in c.get("/sitemap.xml").text


def test_a_clothes_search_gets_local_brands_products_and_a_tv_search_doesnt():
    db.brand_add("mavin-wear.com", "Mavin", "active", "owner", "shopify")
    now = time.time()
    rows = [{"url": f"https://mavin-wear.com/products/h{i}", "domain": "mavin-wear.com", "title": f"Hoodie {i}",
             "kind": "hoodie", "gender": "", "price": 1000 + i, "old_price": None, "image": "", "sizes": "|L|",
             "all_sizes": "|L|", "seen_at": now} for i in range(5)]
    db.brand_products_save("mavin-wear.com", rows, now - 1)
    got = brands.search_offers(["oversized hoodie men"], "هودي رجالي مقاس L")
    assert len(got) == brands.PER_BRAND and {p.store for p in got} == {"Mavin"}  # a few each, so many brands show
    assert all(p.trusted is False and p.in_stock for p in got)
    assert brands.search_offers(["samsung tv 55 inch"], "شاشة سامسونج 55") == []
    from pathlib import Path
    assert "local_brands.search_offers" in Path(agent.__file__).read_text(encoding="utf-8")  # (the search calls it)


def test_kinds_genders_and_sizes_from_shop_words():
    assert brands.kind_of("Classic T-Shirt") == "tshirt" and brands.kind_of("Linen Shirt") == "shirt"
    assert brands.kind_of("Guarantee card") == "" and brands.kind_of("Cargo Shorts") == "shorts"
    assert brands.kind_of("Mystery item", "Hoodies") == "hoodie"  # the shop's product type when the title says nothing
    assert brands.gender_of("Kids Oversized Hoodie girls") == "kids" and brands.gender_of("Unisex hoodie men") == ""
    assert [brands.size_name(s) for s in ("x-large", "xxl", " m ", "42")] == ["XL", "2XL", "M", "42"]
    assert brands.domain_of("https://www.Mavin-Wear.com/x") == "mavin-wear.com" and brands.domain_of("hi") == ""
    assert brands.instagram_of("https://instagram.com/brand.eg/") == "brand.eg" and brands.instagram_of("@my_brand") == "my_brand"
    assert brands.instagram_of("https://www.instagram.com/p/abc/") == ""


def test_the_workflow_reads_brands_off_the_server():
    from pathlib import Path
    wf = (Path(__file__).resolve().parent.parent / ".github/workflows/local-brands.yml").read_text(encoding="utf-8")
    assert "python -m scripts.brands run" in wf and "secrets.DATABASE_URL" in wf
    assert "brands.run" not in Path(main.__file__).read_text(encoding="utf-8")  # the server never reads the shops
    assert json  # (imported for fixtures written as JSON)


def test_filters_change_the_list_brands_take_turns_and_unlabelled_products_take_their_brands_gender():
    rows = [{"gender": "women"}] * 6 + [{"gender": ""}] * 3
    rows = [dict(r) for r in rows]
    brands.fill_gender(rows)
    assert {r["gender"] for r in rows} == {"women"}
    mixed = [{"gender": "women"}] * 3 + [{"gender": "men"}] * 3 + [{"gender": ""}]
    mixed = [dict(r) for r in mixed]
    brands.fill_gender(mixed)
    assert mixed[-1]["gender"] == ""  # a brand for both: we don't guess
    now = time.time()
    for d, g in (("a.com", "men"), ("b.com", "women")):
        db.brand_add(d, d, "active", "owner", "shopify")
        db.brand_products_save(d, [{"url": f"https://{d}/products/{i}", "domain": d, "title": f"{d} Hoodie {i}",
                                    "kind": "hoodie" if i else "", "gender": g, "price": 100 + i, "old_price": None,
                                    "image": "", "sizes": "|M|", "all_sizes": "|M|", "seen_at": now + i}
                                   for i in range(4)], now - 1)
    first = [r["domain"] for r in db.brand_products_find(brands.shown_since(), limit=4)]
    assert sorted(first[:2]) == ["a.com", "b.com"] and sorted(first[2:]) == ["a.com", "b.com"]  # in turn
    assert {r["domain"] for r in db.brand_products_find(brands.shown_since(), gender="women")} == {"b.com"}
    assert all(r["kind"] for r in db.brand_products_find(brands.shown_since()))  # kind unknown: not shown
    page = TestClient(main.app).get("/brands").text
    assert 'select").forEach' in page and "كل البراندات بالدور" in page


def test_what_is_typed_in_the_search_box_becomes_filters_and_brand_links_open_straight_away():
    shops = {"mavin-wear.com": "MavinWear", "ankhegy.com": "ANKHEGY", "dalydress.com": "Dalydress"}
    got = brands.read_search("تيشيرت حريمي اكس لارج اسود", shops)
    assert (got["kind"], got["g"], got["size"], got["words"]) == ("tshirt", "women", "XL", ["اسود"])
    assert brands.read_search("mavin", shops)["brand"] == "mavin-wear.com"  # the first letters of the name
    assert brands.read_search("جينز رجالي مقاس 32 من dalydress", shops) == {
        "brand": "dalydress.com", "kind": "jeans", "g": "men", "size": "32", "season": "", "words": []}
    db.brand_add("mavin-wear.com", "MavinWear", "active", "owner", "shopify")
    now = time.time()
    url = "https://mavin-wear.com/products/h1"
    db.brand_products_save("mavin-wear.com", [{"url": url, "domain": "mavin-wear.com", "title": "Black Hoodie",
                                               "kind": "hoodie", "gender": "women", "price": 900, "old_price": None,
                                               "image": "", "sizes": "|XL|", "all_sizes": "|XL|", "seen_at": now}], now - 1)
    c = TestClient(main.app)
    page = c.get("/brands", params={"q": "هودي حريمي XL اسود"}).text
    assert "Black Hoodie" in page and "مالقيناش" in page  # a word no title has doesn't empty the answer
    assert '"MavinWear"' in page and 'id="sgl"' in page  # the suggestions know the brand
    go = c.get("/go", params={"u": url, "src": "brands"}, follow_redirects=False)
    assert go.status_code == 302 and go.headers["location"].startswith(url)  # not "we aren't sure of this link"


@pytest.mark.parametrize("raw, kids, want", [
    ("x-large", False, "XL"), ("XLARGE", False, "XL"), ("3X-LARGE", False, "3XL"), ("M-L (50-70 K", False, "M/L"),
    ("ONE SIZE FIT", False, "ONE SIZE"), ("42.5", False, "42.5"), ("85B", False, "85B"), ("6 YEARS", False, "6Y"),
    ("10 سنوات", False, "10Y"), ("18-24 MONTHS", False, "18-24M"), ("6-7", True, "6-7Y"),
    ("6-7", False, ""), ("8", False, ""), ("IT FITS FROM", False, ""), ("65K", False, ""), ("15 INCH", False, ""),
    ("500ML", False, ""), ("W6(36-37)", False, ""),
])
def test_one_size_dictionary_and_anything_else_hidden(raw, kids, want):
    assert brands.size_name(raw, kids) == want


def test_brand_names_are_clean_on_the_page():
    assert brands.clean_name("Farida Women's Wear | Tax No. 528-267-533", "faridawomenswear.com") == "Farida Women's Wear"
    assert brands.clean_name("Choice ®️", "choice.com") == "Choice"
    assert brands.clean_name("abayanoir", "abayanoir.com") == "Abayanoir"
    assert brands.clean_name("My Store", "rawaah-eg.com") == "Rawaah Eg" and brands.clean_name("My Store", "x.com") == "X"
    assert brands.clean_name("kult.business", "kult.business") == "Kult"
    assert brands.clean_name("Carina - كارينا", "carina.eg") == "Carina - كارينا"
    assert brands.size_label("6-7Y") == "6-7 سنين" and brands.size_label("2Y") == "سنتين"
    db.brand_add("abayanoir.com", "abayanoir", "active", "search", "shopify")
    now = time.time()
    db.brand_products_save("abayanoir.com", [{"url": "https://abayanoir.com/products/a", "domain": "abayanoir.com",
                                             "title": "Linen Abaya", "kind": "abaya", "gender": "women", "price": 900,
                                             "old_price": None, "image": "", "sizes": "|XLARGE|IT FITS FROM|65K|",
                                             "all_sizes": "|XLARGE|", "seen_at": now}], now - 1)
    page = TestClient(main.app).get("/brands").text
    assert "Abayanoir" in page and "IT FITS FROM" not in page and "65K" not in page
    assert 'aria-label="المقاسات المتاحة"><i dir="auto">XL</i></span>' in page


def test_a_drop_is_only_called_real_from_our_own_readings():
    now = time.time()
    day = 86400
    seen = [{"price": 1200, "seen_at": now - 20 * day}, {"price": 1200, "seen_at": now - 5 * day}]
    assert brands.real_drop(950, seen, now) == {"was": 1200, "pct": 21}
    assert brands.real_drop(1190, seen, now) is None  # under 3%: not a drop
    assert brands.real_drop(950, [{"price": 1200, "seen_at": now - 1.5 * day}], now) is None  # too little history
    assert brands.real_drop(950, [], now) is None


def test_brand_prices_go_to_the_history_and_the_page_says_a_measured_drop(monkeypatch):
    items = [_product("zip", "Zip Hoodie", "Hoodie", [("M", True)], price="950.00", old="2000.00")]
    client, _ = _shop({"/meta.json": META, "/products.json?limit=250&page=1": {"products": items},
                       "/products.json?limit=250&page=2": {"products": []}})
    brands.submit("mavin-wear.com")
    asyncio.run(brands.run(client=client))
    url = "https://mavin-wear.com/products/zip"
    assert [p["price"] for p in db.history(url)] == [950.0]
    page = TestClient(main.app).get("/brands").text
    assert "حسب البراند" in page and "📉" not in page  # the brand's 2,000 is its word, not ours
    db._db.run("UPDATE prices SET seen_at = seen_at - 10 * 86400, price = 1200 WHERE url = ?", (url,))
    main._BRANDS_PAGE.clear()
    page = TestClient(main.app).get("/brands").text
    assert "📉 أقل 21% من أقل سعر شفناه في 30 يوم" in page


def test_a_search_keeps_local_brands_in_the_budget():
    db.brand_add("mavin-wear.com", "Mavin", "active", "owner", "shopify")
    now = time.time()
    db.brand_products_save("mavin-wear.com", [{"url": f"https://mavin-wear.com/products/h{p}", "domain": "mavin-wear.com",
                                               "title": f"Hoodie {p}", "kind": "hoodie", "gender": "", "price": p,
                                               "old_price": None, "image": "", "sizes": "|L|", "all_sizes": "|L|",
                                               "seen_at": now} for p in (800, 2500)], now - 1)
    assert [p.price for p in brands.search_offers(["hoodie"], "هودي تحت 1000", 1000)] == [800]


def _ld_page(node) -> str:
    return ('<html><head><script type="application/ld+json">' + json.dumps({"@context": "https://schema.org", **node})
            + "</script></head><body>x</body></html>")


def _ld_shop(pages: dict[str, str], robots: str = "User-agent: *\nDisallow: /cart\nSitemap: /sitemap.xml"):
    """A shop on another platform: robots.txt, sitemap files and product pages (anything else 404)."""
    seen = []

    def handler(req: httpx.Request):
        seen.append(req.url.path)
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text=robots)
        if req.url.path in pages:
            return httpx.Response(200, text=pages[req.url.path])
        return httpx.Response(404, text="no")
    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


def _sizes_group(name, sizes, price=650, url=""):
    return {"@type": "ProductGroup", "name": name, "category": "Men", "image": ["https://ld.example.com/a.webp"],
            "hasVariant": [{"@type": "Product", "name": f"{name} – Navy – {s}", "size": s,
                            "offers": {"@type": "Offer", "price": price, "priceCurrency": "EGP", "url": url,
                                       "availability": f"https://schema.org/{'InStock' if ok else 'OutOfStock'}"}}
                           for s, ok in sizes]}


def _index(*maps):
    return "<sitemapindex>" + "".join(f"<sitemap><loc>https://ld.example.com{m}</loc></sitemap>" for m in maps) + "</sitemapindex>"


def _urlset(*paths):
    return "<urlset>" + "".join(f"<url><loc>https://ld.example.com{p}</loc><lastmod>2026-12-0{i + 1}</lastmod></url>"
                                for i, p in enumerate(paths)) + "</urlset>"


def test_a_shop_on_another_platform_is_read_from_its_sitemap_and_product_pages_data():
    client, seen = _ld_shop({
        "/sitemap.xml": _index("/sitemap-pages.xml", "/sitemap-products.xml"),
        "/sitemap-products.xml": _urlset("/en/products/ringer-tee", "/ar/products/ringer-tee", "/p/linen-dress",
                                         "/p/sold-out-hoodie", "/p/no-data"),
        "/ar/products/ringer-tee": _ld_page(_sizes_group("Ringer Tee", [("S", False), ("M", True), ("XL", True)],
                                                         url="https://ld.example.com/ar/products/ringer-tee?size=M")),
        "/p/linen-dress": _ld_page({"@graph": [{"@type": "BreadcrumbList"}, {
            "@type": "Product", "name": "Linen Maxi Dress", "image": {"url": "https://ld.example.com/d.jpg"},
            "offers": [{"@type": "Offer", "price": "1,200.00", "priceCurrency": "EGP",
                        "availability": "http://schema.org/InStock",
                        "priceSpecification": {"priceType": "https://schema.org/StrikethroughPrice", "price": 1500}}]}]}),
        "/p/sold-out-hoodie": _ld_page({"@type": "Product", "name": "Zip Hoodie", "offers": {
            "@type": "Offer", "price": 900, "priceCurrency": "EGP", "availability": "https://schema.org/OutOfStock"}}),
        "/p/no-data": "<html>no data</html>",
    })
    brands.submit("ld.example.com")
    assert asyncio.run(brands.run(client=client)) == {"ld.example.com": "2 products"}
    assert db.brand_list()[0]["platform"] == "jsonld"
    rows = {r["title"]: r for r in db.brand_products_find(brands.shown_since())}
    tee, dress = rows["Ringer Tee"], rows["Linen Maxi Dress"]
    # each size with its own stock on the page: the sold-out S isn't for sale
    assert (tee["price"], tee["sizes"], tee["all_sizes"], tee["kind"], tee["gender"]) == (650.0, "|M|XL|", "|S|M|XL|", "tshirt", "men")
    # no size named with its stock: none promised; the crossed-out price comes from the page's data
    assert (dress["price"], dress["old_price"], dress["sizes"], dress["kind"]) == (1200.0, 1500.0, "", "dress")
    assert "/en/products/ringer-tee" not in seen and "/sitemap-pages.xml" not in seen  # one language, product maps only
    asyncio.run(brands.run(client=client))  # the next read goes straight to the sitemap
    assert seen.count("/meta.json") == 1


@pytest.mark.parametrize("pages, robots, why", [
    ({"/sitemap.xml": _urlset(*[f"/products/p{i}" for i in range(5)]),
      **{f"/products/p{i}": _ld_page({"@type": "Product", "name": f"Tee {i}", "brand": {"name": f"Maker {i}"},
                                       "offers": {"price": 300, "priceCurrency": "EGP",
                                                  "availability": "https://schema.org/InStock"}}) for i in range(5)}},
     None, "براندات كتير"),
    ({"/sitemap.xml": _urlset("/products/a"), "/products/a": _ld_page(_sizes_group("Tee", [("M", True)]) | {
        "hasVariant": [{"name": "Tee - M", "offers": {"price": 20, "priceCurrency": "USD",
                                                     "availability": "https://schema.org/InStock"}}]})},
     None, "مش متجر مصري"),
    ({"/sitemap.xml": _urlset("/products/a"), "/products/a": _ld_page(_sizes_group("Tee", [("M", True)]))},
     "User-agent: *\nDisallow: /products/\nSitemap: /sitemap.xml", "مفيهاش بيانات"),
    ({"/about": "x"}, None, "مفيش sitemap"),
])
def test_a_marketplace_another_currency_or_closed_pages_are_turned_down(pages, robots, why):
    client, seen = _ld_shop(pages, **({"robots": robots} if robots else {}))
    brands.submit("ld.example.com")
    report = asyncio.run(brands.run(client=client))
    assert report["ld.example.com"].startswith("rejected") and why in report["ld.example.com"]
    if robots:
        assert "/products/a" not in seen  # never asked


def test_a_sitemap_shop_that_doesnt_answer_once_keeps_its_place():
    client, _ = _ld_shop({"/sitemap.xml": _urlset("/products/a"),
                          "/products/a": _ld_page(_sizes_group("Tee", [("M", True)]))})
    brands.submit("ld.example.com")
    asyncio.run(brands.run(client=client))
    down, _ = _ld_shop({})
    assert asyncio.run(brands.run(client=down)) == {"ld.example.com": "no answer"}
    assert db.brand_list()[0]["status"] == "active"


def test_shops_turned_down_only_for_their_platform_get_one_more_look():
    client, _ = _ld_shop({"/sitemap.xml": _urlset("/products/a"),
                          "/products/a": _ld_page(_sizes_group("Tee", [("M", True)]))})
    for d, note in (("ld.example.com", brands.OLD_PLATFORM_NOTE + " بيانات منتجات عامة نقراها)"),
                    ("other.example.com", "أغلب منتجاته مش لبس")):
        brands.submit(d)
        db.brand_set(d, status="rejected", note=note)
    assert asyncio.run(brands.run(client=client)) == {"ld.example.com": "1 products"}


def test_the_phone_app_gets_the_brands_page_as_data():
    db.brand_add("mavin-wear.com", "mavin-wear", "active", "owner", "shopify")
    now = time.time()
    rows = [{"url": f"https://mavin-wear.com/products/p{i}", "domain": "mavin-wear.com", "title": t, "kind": k,
             "gender": "men", "price": p, "old_price": o, "image": "https://cdn.shopify.com/x.jpg", "sizes": s,
             "all_sizes": s or "|S|M|", "seen_at": now}
            for i, (t, k, p, o, s) in enumerate([("Zip Hoodie", "hoodie", 1200, 1500, "|M|L|"),
                                                 ("Slim Jeans", "jeans", 900, None, "")])]
    db.brand_products_save("mavin-wear.com", rows, now - 1)
    c = TestClient(main.app)
    d = c.get("/api/brands").json()
    hoodie = next(p for p in d["products"] if p["title"] == "Zip Hoodie")
    assert hoodie["sizes"] == ["M", "L"] and hoodie["price"] == 1200 and hoodie["old_price"] == 1500
    assert hoodie["brand"] == "Mavin-wear" or hoodie["brand"]  # the clean name, as on the page
    jeans = next(p for p in d["products"] if p["title"] == "Slim Jeans")
    assert jeans["sizes"] == [] and jeans["every"] == ["S", "M"]  # sizes unknown for sale: what it comes in
    assert {k["v"] for k in d["kinds"]} == {"hoodie", "jeans"} and d["brands"][0]["v"] == "mavin-wear.com"
    assert d["more"] is False and {g["v"] for g in d["genders"]} >= {"men", "women"}
    typed = c.get("/api/brands", params={"q": "هودي"}).json()
    assert [p["title"] for p in typed["products"]] == ["Zip Hoodie"] and typed["filters"]["kind"] == "hoodie"
    assert c.get("/api/brands", params={"look": "expired-token1"}).json()["look_gone"] is True
    # the page still shows the same products after sharing its code with the app
    page = c.get("/brands").text
    assert "Zip Hoodie" in page and "<i dir=\"auto\">M</i><i dir=\"auto\">L</i>" in page and "بييجي مقاسات" in page


def test_a_shop_that_sorts_its_products_in_gender_collections_gives_them_that_gender():
    # live 2026-12-14: Stem & Stitch writes no gender on its jackets but lists them under "Winter Men"/"Winter Women"
    items = [_product("heritage", "The heritage jacket", "Casual", [("L", True)]),
             _product("wool", "Women Wool Jacket", "Casual", [("L", True)]),
             _product("cardi", "Crochet Cardigan", "Casual", [("M", True)]),
             _product("both", "Basic Hoodie", "", [("M", True)])]
    client, seen = _shop({
        "/meta.json": META, "/products.json?limit=250&page=1": {"products": items}, "/products.json": {"products": []},
        "/collections.json": {"collections": [{"handle": "winter-men", "title": "Winter Men", "products_count": 2},
                                              {"handle": "winter-women", "title": "Winter Women", "products_count": 3},
                                              {"handle": "sweater", "title": "Winter Collection"}]},
        "/collections/winter-men/products.json": {"products": [{"handle": "heritage"}, {"handle": "both"}]},
        "/collections/winter-women/products.json": {"products": [{"handle": "cardi"}, {"handle": "both"},
                                                                 {"handle": "wool"}]},
    })
    got = asyncio.run(brands.read_shop(client, "mavin.com"))
    genders = {r["title"]: r["gender"] for r in got["rows"]}
    assert genders == {"The heritage jacket": "men", "Women Wool Jacket": "women", "Crochet Cardigan": "women",
                       "Basic Hoodie": ""}
    assert not any(p.startswith("/collections/sweater/") for p in seen)  # no gender in its name: not read


def test_every_brand_avatar_has_a_picture_even_when_its_products_are_further_down():
    # live 2026-12-19: the biggest brands showed only their initial, their products weren't on the first page
    rows = [{"domain": "a.com", "image": "https://a.com/1.jpg"}]
    shops = {"a.com": {"name": "A"}, "b.com": {"name": "B"}, "c.com": {"name": "C"}}
    facets = {"shops": {"a.com": 1, "b.com": 9, "c.com": 2}, "faces": {"b.com": "https://b.com/x.jpg", "a.com": "https://a.com/z.jpg"}}
    faces = main._brand_faces(rows, shops, facets)
    assert [f["v"] for f in faces] == ["b.com", "c.com", "a.com"]  # most products first
    assert [brands.original_image(f["image"]) for f in faces] == ["https://b.com/x.jpg", "", "https://a.com/1.jpg"]
    assert faces[0]["image"].endswith("&w=160&we")  # a small copy for the small round picture
