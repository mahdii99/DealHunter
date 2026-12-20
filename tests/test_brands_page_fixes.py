"""The local brands page and app tab, after mahdy's review (2026-12-14): a women's set no longer under the men's
filter, a summer/winter filter, more kinds, the brand's name under the picture, card-sized pictures, a way back to
the top, and no "search limit" message while only browsing."""
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import brands, db, llm, main

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    main._BRANDS_PAGE.clear()
    yield
    db.close()


def test_a_brand_that_marks_its_few_mens_products_doesnt_make_the_rest_mens():
    # live: Cazameeza writes "For Him" on 8 of its 69 products; its other sets, skirts and shawls went under "رجالي"
    rows = [{"gender": "men"}] * 8 + [{"gender": "women"}] + [{"gender": ""}] * 60
    rows = [dict(r) for r in rows]
    brands.fill_gender(rows)
    assert sum(r["gender"] == "men" for r in rows) == 8
    most = [dict(r) for r in [{"gender": "women"}] * 6 + [{"gender": ""}] * 3]
    brands.fill_gender(most)
    assert {r["gender"] for r in most} == {"women"}  # a brand that says "women" on most: the rest are too


@pytest.mark.parametrize("text, want", [
    ("Lovely Skirt", "women"), ("Tiger Bloom Dress", "women"), ("Velvet Isdal", "women"), ("Push-up bra", "women"),
    ("Oxford dress shirt", ""), ("Leather dress shoes", ""), ("Girls party dress", "kids"), ("Men Suit Blue", "men"),
    ("Basic Hoodie", ""),
])
def test_what_only_women_wear_is_womens_even_unsaid(text, want):
    assert brands.gender_of(text) == want


@pytest.mark.parametrize("title, ptype, want", [
    ("Velvet Isdal", "", "abaya"), ("Malhafa — Satin — Cream", "", "abaya"), ("Friends Printed PJs", "", "pajamas"),
    ("Baby Girl Romper", "", "jumpsuit"), ("Denim Jumpsuit", "", "jumpsuit"), ("Men Suit Blue", "", "suit"),
    ("Swimsuit navy", "", "swim"), ("Rebel Stitches Crewneck", "", "hoodie"), ("Half-Zip Pullover", "", "sweater"),
    ("Basic Half Collar", "", "sweater"), ("Esmeralda", "Women Winter Footwear", "shoes"), ("Siwa Slide", "", "shoes"),
    ("Momfit", "", "pants"), ("Wide-leg cotton", "", "pants"), ("Leather Card Holder", "", "bag"),
    ("Ocean Majesty", "Poncho", "jacket"), ("Kimono Tie Dye", "", "jacket"), ("Corset top", "", "tshirt"),
    ("Silk Tie", "", "accessory"), ("Tie Dye Tee", "", "tshirt"), ("Beach Sarong", "", "swim"),
    ("Adjustable Kettlebell", "KettleBell", ""),
])
def test_more_kinds_are_known(title, ptype, want):
    assert brands.kind_of(title, ptype) == want
    assert set(brands.KIND_NAMES) == set(brands.KIND_WORDS)  # every kind has words for the search box


@pytest.mark.parametrize("about, kind, want", [
    ("Classic knit Top season:winter", "sweater", "winter"), ("Tiger Bloom Dress season:summer", "dress", "summer"),
    ("Linen Shirt", "shirt", "summer"), ("Fleece Pants", "pants", "winter"), ("Basic Jeans", "jeans", ""),
    ("Oversized Tee", "tshirt", "summer"), ("Long Sleeve Tee", "tshirt", "winter"), ("Zip Hoodie", "hoodie", "winter"),
    ("Cargo Shorts", "shorts", "summer"), ("Leather bag", "bag", ""), ("بلوفر تريكو شتوي", "sweater", "winter"),
])
def test_the_season_comes_from_the_shops_words_then_the_fabric_then_the_kind(about, kind, want):
    assert brands.season_of(about, kind) == want


def test_a_shopify_product_gets_its_season_from_its_tags():
    rows = brands._shopify_rows([{"handle": "k", "title": "Classic knit", "product_type": "Top",
                                  "tags": ["season:winter"], "options": [{"name": "Size"}], "images": [],
                                  "variants": [{"option1": "M", "price": "500", "available": True}]}],
                                "https://x.com", "x.com", time.time())
    assert rows[0]["season"] == "winter" and rows[0]["kind"] == "sweater"


def _save():
    db.brand_add("mavin-wear.com", "MavinWear", "active", "owner", "shopify")
    now = time.time()
    rows = [{"url": f"https://mavin-wear.com/products/p{i}", "domain": "mavin-wear.com", "title": t, "kind": k,
             "gender": "men", "season": s, "price": 500 + i, "old_price": None,
             "image": "https://cdn.shopify.com/s/files/1/x.jpg?v=12", "sizes": "|M|", "all_sizes": "|M|", "seen_at": now}
            for i, (t, k, s) in enumerate([("Zip Hoodie", "hoodie", "winter"), ("Cargo Shorts", "shorts", "summer"),
                                           ("Slim Jeans", "jeans", "")])]
    db.brand_products_save("mavin-wear.com", rows, now - 1)


def test_the_season_filter_keeps_what_is_worn_all_year_on_the_page_and_in_the_app():
    _save()
    c = TestClient(main.app)
    titles = {p["title"] for p in c.get("/api/brands", params={"season": "winter"}).json()["products"]}
    assert titles == {"Zip Hoodie", "Slim Jeans"}
    typed = c.get("/api/brands", params={"q": "صيفي"}).json()
    assert {p["title"] for p in typed["products"]} == {"Cargo Shorts", "Slim Jeans"}
    assert typed["filters"]["season"] == "summer" and {s["v"] for s in typed["seasons"]} == {"summer", "winter"}
    page = c.get("/brands", params={"season": "summer"}).text
    assert 'name="season"' in page and "Cargo Shorts" in page and "Zip Hoodie" not in page


def test_the_brand_name_is_under_the_picture_and_pictures_are_card_sized():
    _save()
    c = TestClient(main.app)
    d = c.get("/api/brands").json()
    assert all(p["image"] == "https://cdn.shopify.com/s/files/1/x.jpg?v=12&width=480" for p in d["products"])
    page = c.get("/brands").text
    card = page[page.index('<div class="deal bc">'):]
    assert card.index('class="pic"') < card.index('class="bn"') < card.index('class="t"')
    assert 'id="totop"' in page and "width=480" in page
    assert brands.small_image("https://shop.com/cdn/shop/files/a.jpg?v=1&width=3000") == \
        "https://shop.com/cdn/shop/files/a.jpg?v=1&width=480"
    small = brands.small_image("https://shop.com/wp-content/a b.jpg?x=1&y=2")
    assert small == "https://wsrv.nl/?url=https%3A%2F%2Fshop.com%2Fwp-content%2Fa%20b.jpg%3Fx%3D1%26y%3D2&w=480&we"
    assert brands.original_image(small) == "https://shop.com/wp-content/a b.jpg?x=1&y=2"
    assert brands.original_image("https://shop.com/a.jpg") == "https://shop.com/a.jpg"
    assert brands.small_image("") == ""


def test_the_app_tab_has_the_same_and_doesnt_call_browsing_a_search_limit():
    api = (ROOT / "mobile/lib/api.dart").read_text(encoding="utf-8")
    bare = re.search(r"if \(status == 429\) return '([^']*)'", api).group(1)
    assert "البحث" not in bare  # the real daily limit always comes with the server's own Arabic words
    tab = (ROOT / "mobile/lib/screens/brands.dart").read_text(encoding="utf-8")
    assert "_pick('season'" in tab and "resizeToAvoidBottomInset: false" in tab and "ارجع لفوق" in tab
    # shop's card-sized picture first, then our copy; brand name on the picture
    assert "_try == 0 ? u : imgUrl(u)" in tab and "p['brand'].toString()" in tab
    assert "cacheWidth" in (ROOT / "mobile/lib/widgets/common.dart").read_text(encoding="utf-8")


def test_a_brand_that_never_writes_a_gender_still_shows_under_the_gender_filter():
    # live: Stem & Stitch writes "women" on a few products only, and showed nothing under "حريمي" or "رجالي"
    now = time.time()
    shops = {"stem.com": ["women", "", ""], "mixed.com": ["men", ""], "sure.com": ["women"]}
    for d, genders in shops.items():
        db.brand_add(d, d, "active", "owner", "shopify")
        db.brand_products_save(d, [{"url": f"https://{d}/products/{i}", "domain": d, "title": f"Jacket {i}",
                                    "kind": "jacket", "gender": g, "price": 100, "old_price": None, "image": "",
                                    "sizes": "|M|", "all_sizes": "|M|", "seen_at": now} for i, g in enumerate(genders)],
                               now - 1)
    women = db.brand_products_find(brands.shown_since(), gender="women")
    assert {r["url"] for r in women} == {"https://stem.com/products/0", "https://stem.com/products/1",
                                         "https://stem.com/products/2", "https://sure.com/products/0"}
    assert [r["gender"] for r in women] == ["women", "women", "", ""]  # the sure ones first
    men = {r["url"] for r in db.brand_products_find(brands.shown_since(), gender="men", order="cheap")}
    # mixed.com writes "men" only: its unmarked one too; stem.com writes "women": its unmarked ones stay out
    assert men == {"https://mixed.com/products/0", "https://mixed.com/products/1"}


def test_a_season_filter_shows_that_seasons_products_first_and_no_test_products():
    _save()
    now = time.time()
    db.brand_products_save("other.com", [{"url": "https://other.com/products/t", "domain": "other.com",
                                          "title": "Test orders", "kind": "tshirt", "gender": "", "season": "",
                                          "price": 1, "old_price": None, "image": "", "sizes": "", "all_sizes": "",
                                          "seen_at": now}], now - 1)
    got = [r["title"] for r in db.brand_products_find(brands.shown_since(), season="winter", order="cheap")]
    assert got == ["Zip Hoodie", "Slim Jeans"]
    assert brands.season_of("Asymmetric Long-Sleeve Top", "tshirt") == "winter"


def test_brand_queries_carry_no_bare_percent_sign():
    # Postgres's driver reads a % in the query text as a placeholder: the whole page came back empty (live 2026-12-14)
    src = (ROOT / "app/db.py").read_text(encoding="utf-8")
    assert not re.search(r"LIKE '[^']*%", src)
