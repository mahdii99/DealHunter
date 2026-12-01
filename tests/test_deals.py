"""Today's deals (app/deals.py): real drops against our own history first, each one checked on its page."""
import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from app import agent, db, deals, llm


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield
    db.close()


def _seen(url, title, price, old=None, days_ago=0.0, store="Jumia"):
    rows = [{"url": url, "store": store, "title": title, "price": price, "old_price": old}]
    db.save_catalog(rows, "EG", "phones")
    if days_ago:  # move this reading back in time
        at = time.time() - days_ago * 86400
        db._db.run("UPDATE prices SET seen_at = ? WHERE url = ? AND price = ?", (at, url, price))


def test_a_real_drop_comes_before_a_store_discount_and_small_moves_are_ignored():
    _seen("https://j.eg/a", "Galaxy A56", 26000, days_ago=5)
    _seen("https://j.eg/a", "Galaxy A56", 23000)                       # -12% vs our history
    _seen("https://j.eg/b", "Redmi 15", 10000, days_ago=3)
    _seen("https://j.eg/b", "Redmi 15", 9800)                          # -2%: not a deal
    _seen("https://j.eg/c", "Honor X5c", 8250, old=11000)              # store says -25%
    _seen("https://j.eg/d", "Oppo A6", 6899, old=7499)                 # store says -8%, 600 pounds: too small
    got = deals.candidates()
    assert [(d["title"], d["kind"], d["pct"]) for d in got] == [("Galaxy A56", "drop", 12), ("Honor X5c", "store", 25)]
    assert got[0]["was"] == 26000


def test_only_deals_still_at_that_price_on_their_page_are_listed(monkeypatch):
    _seen("https://j.eg/a", "Galaxy A56", 26000, days_ago=5)
    _seen("https://j.eg/a", "Galaxy A56", 23000)
    _seen("https://j.eg/c", "Honor X5c", 8250, old=11000)
    _seen("https://j.eg/e", "Tecno Spark", 7000, old=9000)

    async def checked(picks, options="", patient=False, use_llm=True):
        out = []
        for p in picks:
            if "Tecno" in p.title:
                continue  # sold out on its page
            if "Honor" in p.title:
                p.price = 9500  # dearer now: no longer a deal
            p.verified = True
            out.append(p)
        return out, [], 1
    monkeypatch.setattr(agent, "checked_only", checked)
    got = asyncio.run(deals.build())
    assert [(d["title"], d["price"], d["pct"]) for d in got["deals"]] == [("Galaxy A56", 23000, 12)]
    assert deals.current()["deals"][0]["title"] == "Galaxy A56"


def test_deals_page_and_cron(monkeypatch):
    from app import main
    monkeypatch.setenv("CRON_SECRET", "s3")
    c = TestClient(main.app)
    assert "لسه مفيش عروض" in c.get("/deals").text
    assert c.post("/api/cron/deals").status_code == 403
    _seen("https://j.eg/a", "Galaxy A56", 26000, days_ago=5)
    _seen("https://j.eg/a", "Galaxy A56", 23000)

    async def checked(picks, options="", patient=False, use_llm=True):
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    assert c.post("/api/cron/deals", headers={"X-Cron-Secret": "s3"}).json()["deals"] == 1
    page = c.get("/deals").text
    assert "Galaxy A56" in page and "23,000 ج.م" in page and "أقل سعر شفناه" in page and "data-ts=" in page
    assert "/deals" in c.get("/sitemap.xml").text


def test_many_candidates_are_checked_a_batch_at_a_time(monkeypatch):
    for i in range(45):
        _seen(f"https://j.eg/p{i}", f"Phone {i}", 8000, old=10000)
    sizes = []

    async def checked(picks, options="", patient=False, use_llm=True):
        sizes.append(len(picks))
        for p in picks:
            p.verified = True
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(deals, "PER_CATEGORY", 100)
    got = asyncio.run(deals.build())
    # one store: a few of its pages at a time, each with its full time
    assert sum(sizes) == 45 and max(sizes) == deals.PER_STORE_BATCH and len(got["deals"]) == 45


def test_cheap_accessories_found_by_a_category_search_go_under_accessories():
    for i in range(12):
        _seen(f"https://a.eg/w{i}", f"Washer {i}", 20000 + i * 100, old=25000 + i * 100)
    _seen("https://a.eg/bag", "Shoe washing bag", 88, old=142)
    db._db.run("UPDATE catalog SET category = 'washers'")
    got = {d["title"]: d["category"] for d in deals.candidates()}
    assert got["Shoe washing bag"] == "accessories" and got["Washer 0"] == "washers"
    assert deals.category_name("accessories") == "إكسسوارات"


def test_the_deals_check_makes_no_llm_call_and_covers_every_batch(monkeypatch):
    for i in range(80):
        _seen(f"https://j.eg/q{i}", f"Phone {i}", 8000, old=10000)
    calls = []

    async def checked(picks, options="", patient=False, use_llm=True):
        calls.append((len(picks), use_llm))
        return [], [{"url": p.url} for p in picks], 0  # no page could be read without the LLM
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(deals, "PER_CATEGORY", 100)
    got = asyncio.run(deals.build())
    # every call without the LLM; a store whose pages confirm nothing isn't asked for all 80 of them
    assert calls == [(4, False)] * 3 and got["unchecked"] == 80


def test_broad_sections_are_in_the_deals_too():
    db.save_catalog([{"url": "https://j.eg/sock", "store": "Jumia", "title": "Socks", "price": 50, "old_price": 100}],
                    "EG", "fashion")
    _seen("https://j.eg/p1", "Phone 1", 8000, old=10000)
    assert {d["title"] for d in deals.candidates()} == {"Phone 1", "Socks"}


def test_a_page_is_checked_without_the_llm_only_when_it_shows_the_listed_price(monkeypatch):
    monkeypatch.setattr(agent.recipes, "read", lambda url, html: None)
    shown = agent.Product(store="Jumia", title="A", price=8499, url="https://j.eg/a")
    other = agent.Product(store="Jumia", title="B", price=8499, url="https://j.eg/b")
    sized = agent.Product(store="Jumia", title="C", price=8499, url="https://j.eg/c")
    sold: set[int] = set()
    agent._check_without_llm([(shown, "<html><b>EGP 8,499</b></html>"), (other, "<html>EGP 9,100</html>")], sold, "")
    agent._check_without_llm([(sized, "<html>EGP 8,499</html>")], sold, "مقاس 42")
    assert shown.verified and not other.verified and not sized.verified and not sold


def test_a_trusted_recipe_reads_the_page_without_the_llm(monkeypatch):
    monkeypatch.setattr(agent.recipes, "read", lambda url, html: (8499.0, False) if "gone" in url else (8499.0, True))
    ok = agent.Product(store="Amazon", title="A", price=8499, url="https://a.eg/ok")
    gone = agent.Product(store="Amazon", title="B", price=8499, url="https://a.eg/gone")
    sold: set[int] = set()
    agent._check_without_llm([(ok, "<html>EGP 8,499</html>"), (gone, "<html>x</html>")], sold, "")
    assert ok.verified and not gone.verified and sold == {id(gone)}


def test_a_search_page_is_clear_without_the_llm_only_when_the_price_sits_by_the_product_name(monkeypatch):
    monkeypatch.setattr(agent.recipes, "read", lambda url, html: None)
    p = agent.Product(store="Jumia", title="Toshiba Washer 10 KG", price=17999, url="https://j.eg/w")
    far = "<html><h1>Toshiba Washer 10 KG</h1><p>EGP 19,500</p>" + "<p>menu item</p>" * 400 + \
          "<div>Related: Toshiba Washer 8 KG EGP 17,999</div></html>"
    near = "<html><h1>Toshiba Washer 10 KG</h1><p>EGP 17,999</p></html>"
    sold: set[int] = set()
    assert not agent._settled_without_llm(p, far, sold, "") and not p.verified  # the LLM reads this one
    assert not agent._settled_without_llm(p, near, sold, "مقاس 42")  # a size to check: the LLM reads it
    assert agent._settled_without_llm(p, near, sold, "") and p.verified and not sold


def test_every_store_gets_its_turn_in_the_checks():
    from app import deals as deals_mod
    found = [{"store": "Jumia", "n": i} for i in range(5)] + [{"store": "B.TECH", "n": 0}, {"store": "B.TECH", "n": 1}]
    got = deals_mod.fair_share(found)
    assert [(d["store"], d["n"]) for d in got[:4]] == [("Jumia", 0), ("B.TECH", 0), ("Jumia", 1), ("B.TECH", 1)]
    assert len(got) == 7


def test_a_bare_picture_path_is_not_joined_to_the_page_address():
    from app.extract import extract_products
    html = ('<script type="application/json">{"products": [{"name": "Fresh Microwave 20 Liter", "price": 3599,'
            ' "url": "https://btech.com/en/p/fresh-microwave", "thumbnail_url": "b/a/5/b/x.jpg"}]}</script>')
    got = extract_products(html, "B.TECH", "https://btech.com/en/c/small-home-appliances")
    assert got and got[0].image is None
    got = extract_products(html, "B.TECH", "https://btech.com/en/c/x", image_base="https://media.btech.com/catalogs")
    assert got[0].image == "https://media.btech.com/catalogs/b/a/5/b/x.jpg"


def test_a_smaller_store_gets_places_in_a_category_the_big_stores_fill(monkeypatch):
    monkeypatch.setattr(deals, "PER_CATEGORY", 4)
    for i in range(6):  # the big store's real drops come first in the order, and would take every place
        _seen(f"https://j.eg/p{i}", f"Phone {i}", 10000, days_ago=5)
        _seen(f"https://j.eg/p{i}", f"Phone {i}", 8000)
    _seen("https://kimo.eg/x", "Kimo Phone", 8000, old=10000, store="Kimo Store")
    _seen("https://kimo.eg/x2", "Kimo Phone", 8000, old=10000, store="Kimo Store")  # the same one under another link
    got = deals.candidates()
    assert len(got) == 4 and sum(d["store"] == "Kimo Store" for d in got) == 1


def test_a_deal_picture_is_served_over_https():
    assert deals._secure("http://sourcebeauty.com/cdn/shop/files/x.png") == "https://sourcebeauty.com/cdn/shop/files/x.png"
    assert deals._secure("https://media.btech.com/x.jpg") == "https://media.btech.com/x.jpg"
    assert deals._secure("") is None


def _deal(title, cat, price, was, store="Jumia", kind="drop"):
    return {"title": title, "category": cat, "price": price, "was": was, "store": store, "kind": kind,
            "pct": round((was - price) / was * 100), "url": f"https://s.eg/{abs(hash(title))}"}


def test_the_page_goes_through_the_categories_shoppers_want_first():
    rows = [_deal("Baby Cardigan", "fashion", 609, 999), _deal("Magic Pencil", "home", 21.9, 24.99),
            _deal("Eveready Batteries", "flash", 85, 110), _deal("Samsung S26", "phones", 43499, 49490),
            _deal("LG 75 TV", "tvs", 36999, 40999), _deal("Infinix Smart 10", "phones", 7899, 8599),
            _deal("Fleece Jacket", "fashion", 599, 939)]
    got = [d["title"] for d in deals.shopper_order(rows)]
    assert got[:2] == ["Samsung S26", "LG 75 TV"]         # phones, then TVs, before anything else
    assert got.index("Baby Cardigan") > got.index("LG 75 TV")
    assert set(got[-2:]) == {"Eveready Batteries", "Magic Pencil"}  # saves under 100 pounds: after every other deal


def test_one_card_per_product_colour_and_brand_written_twice():
    rows = [_deal("Infinix Smart 10 128GB/4GB Mobile Phone- TWILIGHT Gold", "phones", 7899, 8599),
            _deal("Infinix Smart 10 128GB/4GB Mobile Phone - Sleek Black", "phones", 7899, 8599),
            _deal("Ariston Electric Water Heater , 50 Liter White", "heaters", 4339, 4800, store="B.TECH"),
            _deal("Ariston Electric Water Heater , 80 Liter White", "heaters", 4339, 4800, store="B.TECH"),
            _deal("Activ Front Double Zipper Pockets Girls Backpack - Rose", "fashion", 299, 399),
            _deal("Activ Self Pattern Backpack with Front Pocket - Black", "fashion", 299, 399)]
    assert len(deals.one_per_product(rows)) == 5  # the two colours are one; 50 and 80 liter aren't
    assert deals.tidy_title("L'Oreal Paris eal Paris Infaillible 24H Foundation") == "L'Oreal Paris Infaillible 24H Foundation"
    assert deals.tidy_title("Eveready Eveready Black C Alkaline Batteries") == "Eveready Black C Alkaline Batteries"
    assert deals.tidy_title("Samsung Galaxy A56 5G") == "Samsung Galaxy A56 5G"


def test_big_savings_count_and_huge_unproven_discounts_dont():
    _seen("https://j.eg/s", "Samsung S26", 45000, old=49490)       # -9%, 4,490 pounds: a deal
    _seen("https://j.eg/r", "Redmi A7", 7599, old=7999)            # -5%, 400 pounds: not
    _seen("https://j.eg/ac", "LG Hero AC", 29999, old=100000)      # -70% we never saw it sell at: not
    got = {d["title"]: d["pct"] for d in deals.candidates()}
    assert got == {"Samsung S26": 9}


def test_a_heater_in_a_broad_section_is_shown_with_the_heaters():
    for i in range(10):
        _seen(f"https://a.eg/h{i}", f"Water Heater {i}", 4000 + i * 100, old=5000 + i * 100)
    _seen("https://b.eg/x", "Ariston Electric Water Heater 50 Liter", 4099, old=5200)
    _seen("https://b.eg/y", "Magic Pencil", 21.9, old=30)
    db._db.run("UPDATE catalog SET category = 'heaters' WHERE url LIKE 'https://a.eg/%'")
    db._db.run("UPDATE catalog SET category = 'home' WHERE url LIKE 'https://b.eg/%'")
    got = {d["title"]: d["category"] for d in deals.candidates()}
    assert got["Ariston Electric Water Heater 50 Liter"] == "heaters" and got["Magic Pencil"] == "home"


def test_a_list_made_before_the_rule_loses_its_unproven_huge_discounts():
    rows = [_deal("Le Bonheur Perfume 100ml", "perfumes", 1540, 5000, kind="store"),
            {**_deal("Kenwood Vacuum", "vacuums", 3000, 6200, kind="store"), "hist": [[1, 6100], [2, 3000]]},
            _deal("Samsung S26", "phones", 43499, 49490)]
    db.save_search(db.cache_key(deals.KEY, "EG"), "EG", {"checked_at": time.time(), "deals": rows})
    assert [d["title"] for d in deals.current()["deals"]] == ["Samsung S26", "Kenwood Vacuum"]


def test_a_batch_mixes_stores_a_few_pages_each(monkeypatch):
    for store in ("Jumia", "Kimo Store", "B.TECH", "Bloom Pharmacy", "Amazon.eg", "Cairo Sales", "Dream Stores", "Tradeline"):
        for i in range(5):
            _seen(f"https://{store[:4].lower()}.eg/p{i}", f"{store} Phone {i}", 8000, old=10000, store=store)
    batches = []

    async def checked(picks, options="", patient=False, use_llm=True):
        batches.append([p.store for p in picks])
        for p in picks:
            p.verified = True
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    got = asyncio.run(deals.build())
    assert len(batches[0]) == deals.BATCH and max(batches[0].count(s) for s in set(batches[0])) <= deals.PER_STORE_BATCH
    assert len(got["deals"]) == 40


def test_history_is_read_a_chunk_at_a_time_and_only_picked_deals_get_a_chart(monkeypatch):
    # the whole price list's 30 days at once took the free server's memory (restarted mid-run): chunks give the same
    _seen("https://j.eg/a", "Galaxy A56", 26000, days_ago=5)
    _seen("https://j.eg/a", "Galaxy A56", 23000)
    _seen("https://j.eg/c", "Honor X5c", 8250, old=11000)
    _seen("https://j.eg/b", "Redmi 15", 9800)
    whole = deals.candidates()
    real = db.history_chunks
    monkeypatch.setattr(db, "history_chunks", lambda urls, since: real(urls, since, size=1))
    assert deals.candidates() == whole
    assert [len(d["hist"]) for d in whole] == [2, 1]
