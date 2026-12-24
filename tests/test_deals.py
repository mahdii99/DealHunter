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
    monkeypatch.setitem(deals._TRIED, "at", 0.0)
    yield
    db.close()


def _seen(url, title, price, old=None, days_ago=0.0, store="Jumia", held=True):
    rows = [{"url": url, "store": store, "title": title, "price": price, "old_price": old}]
    db.save_catalog(rows, "EG", "phones")
    if days_ago:  # move this reading back in time
        at = time.time() - days_ago * 86400
        db._db.run("UPDATE prices SET seen_at = ? WHERE url = ? AND price = ?", (at, url, price))
        if held:  # ...and it was read the day before too: a price that held, not one odd reading
            db._db.run("INSERT INTO prices (market, url, store, title, price, seen_at) VALUES ('EG', ?, ?, ?, ?, ?)",
                       (url, store, title, price, at - 86400))


def test_a_real_drop_comes_before_a_store_discount_and_small_moves_are_ignored():
    _seen("https://j.eg/a", "Galaxy A56", 26000, days_ago=5)
    _seen("https://j.eg/a", "Galaxy A56", 23000)                       # -12% vs our history
    _seen("https://j.eg/b", "Redmi 15", 10000, days_ago=3)
    _seen("https://j.eg/b", "Redmi 15", 9800)                          # -2%: not a deal
    _seen("https://j.eg/c", "Honor X5c", 8250, old=10000)              # store says -18%
    _seen("https://j.eg/d", "Oppo A6", 6899, old=7499)                 # store says -8%, 600 pounds: too small
    got = deals.candidates()
    assert [(d["title"], d["kind"], d["pct"]) for d in got] == [("Galaxy A56", "drop", 12), ("Honor X5c", "store", 18)]
    assert got[0]["was"] == 26000


def test_only_deals_still_at_that_price_on_their_page_are_listed(monkeypatch):
    _seen("https://j.eg/a", "Galaxy A56", 26000, days_ago=5)
    _seen("https://j.eg/a", "Galaxy A56", 23000)
    _seen("https://j.eg/c", "Honor X5c", 8250, old=10000)
    _seen("https://j.eg/e", "Tecno Spark", 7000, old=8500)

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
    # the phone app reads the same list: each deal says if we measured it and its section's Arabic name
    api = c.get("/api/deals").json()["deals"]
    assert api[0]["proven"] is True and api[0]["category_name"] == deals.category_name("phones")
    assert api[0]["store_name"]  # the store filter's name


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
    _seen("https://a.eg/bag", "Shoe washing bag", 88, old=105)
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
    db.save_catalog([{"url": "https://j.eg/sock", "store": "Jumia", "title": "Socks", "price": 50, "old_price": 62}],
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
    _seen("https://b.eg/x", "Ariston Electric Water Heater 50 Liter", 4099, old=5000)
    _seen("https://b.eg/y", "Magic Pencil", 21.9, old=26)
    db._db.run("UPDATE catalog SET category = 'heaters' WHERE url LIKE 'https://a.eg/%'")
    db._db.run("UPDATE catalog SET category = 'home' WHERE url LIKE 'https://b.eg/%'")
    got = {d["title"]: d["category"] for d in deals.candidates()}
    assert got["Ariston Electric Water Heater 50 Liter"] == "heaters" and got["Magic Pencil"] == "home"


def test_a_list_made_before_the_rule_loses_its_unproven_huge_discounts():
    rows = [_deal("Le Bonheur Perfume 100ml", "perfumes", 1540, 5000, kind="store"),
            {**_deal("Kenwood Vacuum", "vacuums", 3000, 6200, kind="store"),
             "hist": [[time.time() - d * 86400, p] for d, p in ((3, 6100), (2, 6100), (1, 3000))]},
            _deal("Samsung S26", "phones", 43499, 49490, kind="store")]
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
    _seen("https://j.eg/c", "Honor X5c", 8250, old=10000)
    _seen("https://j.eg/b", "Redmi 15", 9800)
    whole = deals.candidates()
    real = db.history_chunks
    monkeypatch.setattr(db, "history_chunks", lambda urls, since: real(urls, since, size=1))
    assert deals.candidates() == whole
    assert [len(d["hist"]) for d in whole] == [3, 1]


def _list(rows, hours_ago=0.0):
    at = time.time() - hours_ago * 3600
    db.save_search(db.cache_key(deals.KEY, "EG"), "EG",
                   {"checked_at": at, "deals": [{**r, "checked_at": r.get("checked_at", at)} for r in rows]})
    db._db.run("UPDATE searches SET saved_at = ? WHERE key = ?", (at, db.cache_key(deals.KEY, "EG")))


def _shown_deal(i, price=8000, was=10000, **kw):
    return {"title": f"Phone {i}", "store": "Jumia", "url": f"https://j.eg/s{i}", "image": None, "price": price,
            "was": was, "pct": round((was - price) / was * 100), "kind": "store", "category": "phones", "hist": [], **kw}


def test_a_run_that_confirms_nothing_keeps_the_shown_deals(monkeypatch):
    _list([_shown_deal(i) for i in range(10)], hours_ago=3)
    _seen("https://j.eg/a", "Galaxy A56", 8000, old=10000)

    async def checked(picks, options="", patient=False, use_llm=True):
        return [], [{"url": p.url} for p in picks], 0  # the stores didn't answer (or the server restarted)
    monkeypatch.setattr(agent, "checked_only", checked)
    got = asyncio.run(deals.build())
    assert got["carried"] == 10  # their pages didn't answer: each keeps its last check (its card says when)
    assert len(deals.current()["deals"]) == 10
    assert all(time.time() - d["checked_at"] > 2 * 3600 for d in deals.current()["deals"])


def test_a_thin_run_keeps_the_shown_list_and_a_whole_one_replaces_it(monkeypatch):
    _list([_shown_deal(i) for i in range(20)], hours_ago=3)
    for i in range(20):  # the price list now prices the shown ones out of being deals
        _seen(f"https://j.eg/s{i}", f"Phone {i}", 9900)
    for i in range(3):
        _seen(f"https://j.eg/n{i}", f"New {i}", 8000, old=10000)

    async def checked(picks, options="", patient=False, use_llm=True):
        for p in picks:
            p.verified = True
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    asyncio.run(deals.build())  # 3 against 20 shown: a failed run, not the market
    assert len(deals.current()["deals"]) == 20
    for i in range(3, 8):
        _seen(f"https://j.eg/n{i}", f"New {i}", 8000, old=10000)
    asyncio.run(deals.build())  # 8 against 20: a real list
    assert sorted(d["title"] for d in deals.current()["deals"]) == [f"New {i}" for i in range(8)]


def test_an_old_list_is_still_shown_and_its_pages_are_checked_again(monkeypatch):
    _list([_shown_deal(1, price=8500), _shown_deal(2), _shown_deal(3), _shown_deal(4, price=9000)], hours_ago=16)  # the next run was skipped
    assert len(deals.current()["deals"]) == 4  # 16 hours old: still shown, each card says when it was checked

    async def checked(picks, options="", patient=False, use_llm=True):
        out, waiting = [], []
        for p in picks:
            if p.title == "Phone 1":
                p.price = 8100  # cheaper now
            elif p.title == "Phone 2":
                p.price = 9900  # dearer: not this deal any more
            elif p.title == "Phone 3":
                continue        # sold out
            if p.title == "Phone 4":
                waiting.append({"url": p.url})  # its page didn't answer: the last check stands
                continue
            p.verified = True
            out.append(p)
        return out, waiting, 1
    monkeypatch.setattr(agent, "checked_only", checked)
    got = asyncio.run(deals.refresh())
    assert got["saved"] and got["confirmed"] == 2 and got["dropped"] == 2
    shown = {d["title"]: d for d in deals.current()["deals"]}
    assert set(shown) == {"Phone 1", "Phone 4"}
    assert shown["Phone 1"]["price"] == 8100 and shown["Phone 1"]["pct"] == 19
    assert time.time() - shown["Phone 1"]["checked_at"] < 60 and time.time() - shown["Phone 4"]["checked_at"] > 15 * 3600
    assert asyncio.run(deals.refresh())["skipped"] == "fresh"


def test_a_refresh_that_confirms_nothing_changes_nothing_and_a_deal_too_old_goes(monkeypatch):
    _list([_shown_deal(1), _shown_deal(2, checked_at=time.time() - 40 * 3600)], hours_ago=10)

    async def checked(picks, options="", patient=False, use_llm=True):
        return [], [{"url": p.url} for p in picks], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    assert asyncio.run(deals.refresh())["saved"] is False
    assert asyncio.run(deals.refresh())["skipped"] == "tried lately"  # not again on the next visit
    assert [d["title"] for d in deals.current()["deals"]] == ["Phone 1"]  # unconfirmed for 40 hours: not shown


def test_the_refresh_cron_needs_the_secret(monkeypatch):
    from app import main
    monkeypatch.setenv("CRON_SECRET", "s3")
    c = TestClient(main.app)
    assert c.post("/api/cron/deals-refresh").status_code == 403
    assert c.post("/api/cron/deals-refresh", headers={"X-Cron-Secret": "s3"}).json() == {"skipped": "no list"}


def test_broad_sections_wait_while_the_main_categories_have_deals():
    rows = [_deal("Jolion Sushi Vinegar", "grocery", 150, 400), _deal("Gearbox Keychain", "auto", 120, 300),
            _deal("Samsung S26", "phones", 43499, 49490), _deal("Galaxy A56", "phones", 20000, 23000),
            _deal("LG 75 TV", "tvs", 36999, 40999)]
    got = [d["title"] for d in deals.shopper_order(rows)]
    assert got[:3] == ["Samsung S26", "LG 75 TV", "Galaxy A56"] and set(got[3:]) == {"Jolion Sushi Vinegar",
                                                                                   "Gearbox Keychain"}


def test_the_crossed_out_price_is_the_stores_own(monkeypatch):
    _seen("https://a.eg/tv", "Castle 65 Inch TV", 25894, old=25011, days_ago=5, store="Amazon.eg")
    _seen("https://a.eg/tv", "Castle 65 Inch TV", 20988, old=25011, store="Amazon.eg")   # -19% by our history
    _seen("https://j.eg/w", "Toshiba Washer 10kg", 20000, days_ago=5)
    _seen("https://j.eg/w", "Toshiba Washer 10kg", 17000)                                # no store "before" price

    async def checked(picks, options="", patient=False, use_llm=True):
        for p in picks:
            p.verified = True
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    got = {d["title"]: d for d in asyncio.run(deals.build())["deals"]}
    tv, washer = got["Castle 65 Inch TV"], got["Toshiba Washer 10kg"]
    assert (tv["was"], tv["pct"], tv["was_from"]) == (25011, 16, "store")
    assert (washer["was"], washer["was_from"]) == (20000, "ours")
    from app import main
    page = TestClient(main.app).get("/deals").text
    assert "<s>25,011 ج.م</s>" in page and "<s>20,000" not in page and "كان 20,000 ج.م عندنا" in page


def test_every_card_keeps_a_picture_we_saved_and_a_re_check_never_swaps_it_for_a_broken_one(monkeypatch):
    """Instinct, 2026-12-03..05: random /deals pictures went blank for about an hour, then came back. Each card's
    picture is now saved by us and shown from our copy; a picture that can't be had now leaves the one shown before."""
    import io
    import httpx
    from PIL import Image
    from app import main
    pic = io.BytesIO()
    Image.new("RGB", (300, 300), "red").save(pic, "JPEG")
    asked = []

    async def fake_get(url, headers=None):
        asked.append(url)
        if "broken" in url:  # the store refuses it, or it's an address that ran out
            return httpx.Response(403, request=httpx.Request("GET", url))
        return httpx.Response(200, content=pic.getvalue(), headers={"content-type": "image/jpeg"},
                              request=httpx.Request("GET", url))
    monkeypatch.setattr(main._img_client, "get", fake_get)
    monkeypatch.setattr(main, "IMG_RETRY_WAIT", 0)
    main._thumbs.clear()
    _list([_shown_deal(1, image="https://cdn.j.eg/1.jpg"), _shown_deal(2, image="https://cdn.j.eg/2.jpg")])
    got = asyncio.run(main.keep_deal_pictures())
    assert got["saved"] == 2
    before = deals._saved()
    assert all(d["pic"] for d in before["deals"])
    html = main._deals_html(deals.current(), "https://x.test")
    assert 'src="/img?u=https%3A%2F%2Fcdn.j.eg%2F1.jpg"' in html  # our copy first

    # a new run: card 1's page now gives an address the store refuses, card 2's a new one that works
    _list([_shown_deal(1, image="https://cdn.j.eg/broken-1.jpg"), _shown_deal(2, image="https://cdn.j.eg/2b.jpg")])
    got = asyncio.run(main.keep_deal_pictures(before))
    shown = {d["title"]: d for d in deals._saved()["deals"]}
    assert shown["Phone 1"]["image"] == "https://cdn.j.eg/1.jpg" and shown["Phone 1"]["pic"]  # the good one stays
    assert shown["Phone 2"]["image"] == "https://cdn.j.eg/2b.jpg" and got["older_kept"] == 1

    # memory lost (the free server slept): the copy comes from the database, the store isn't asked
    main._thumbs.clear()
    n = len(asked)
    r = TestClient(main.app).get("/img", params={"u": "https://cdn.j.eg/1.jpg"})
    assert r.status_code == 200 and len(asked) == n

    # a re-check of the prices keeps the saved picture even when the page now names another one
    _list(list(shown.values()), hours_ago=16)

    async def checked(picks, options="", patient=False, use_llm=True):
        for p in picks:
            p.verified, p.image = True, "https://cdn.j.eg/other.gif"
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    assert asyncio.run(deals.refresh())["saved"]
    assert {d["image"] for d in deals._saved()["deals"]} == {"https://cdn.j.eg/1.jpg", "https://cdn.j.eg/2b.jpg"}


def test_old_pictures_are_removed_from_the_database():
    db.save_picture("https://cdn.j.eg/old.jpg", b"x", "image/webp")
    db.save_picture("https://cdn.j.eg/new.jpg", b"y", "image/webp")
    db._db.run("UPDATE pictures SET used_at = ?", (time.time() - (db.PICTURE_DAYS + 1) * 86400,))
    db.pictures_used(["https://cdn.j.eg/new.jpg"])
    assert db.pictures_saved(["https://cdn.j.eg/old.jpg", "https://cdn.j.eg/new.jpg"]) == {"https://cdn.j.eg/new.jpg"}
    assert db.picture("https://cdn.j.eg/new.jpg") == (b"y", "image/webp")


def test_a_store_whose_pages_did_not_answer_stays_on_the_page(monkeypatch):
    """Live 2026-12-03..08: Kimo Store had 72 of 72 pages unanswered one run and 71 of 73 shown the next; Amazon 43
    then 262. A run replaced the whole list, so those stores vanished for half a day. Their last checked deals stay
    (until SHOW_HOURS); a deal whose page answered dearer or sold out, or that the price list no longer has as a
    deal, goes."""
    _list([_shown_deal(1), _shown_deal(2), _shown_deal(3), _shown_deal(4), _shown_deal(5, store="Kimo Store")],
          hours_ago=10)
    _seen("https://j.eg/s1", "Phone 1", 8000, old=10000)    # still a deal: its page answers below
    _seen("https://j.eg/s2", "Phone 2", 8000, old=10000)    # its page doesn't answer this run
    _seen("https://j.eg/s3", "Phone 3", 8000, old=10000)    # sold out now
    _seen("https://j.eg/s4", "Phone 4", 9900)               # the price list has it dearer: no longer a deal
    # Phone 5: its store's category pages weren't read in the last day: nothing new is known about it

    async def checked(picks, options="", patient=False, use_llm=True):
        out, waiting = [], []
        for p in picks:
            if p.title == "Phone 1":
                p.verified = True
                out.append(p)
            elif p.title == "Phone 2":
                waiting.append({"url": p.url, "store": p.store})
        return out, waiting, 1
    monkeypatch.setattr(agent, "checked_only", checked)
    got = asyncio.run(deals.build())
    shown = {d["title"]: d for d in deals.current()["deals"]}
    assert set(shown) == {"Phone 1", "Phone 2", "Phone 5"} and got["carried"] == 2
    assert time.time() - shown["Phone 2"]["checked_at"] > 9 * 3600  # its card says when it was last checked


def test_the_same_product_in_several_stores_is_one_card_at_the_cheapest_store():
    """mahdy 2026-12-08: a phone with a deal on Jumia and on Amazon shows Jumia's when Jumia is cheaper, even when
    Amazon's % off is bigger. Another model of the line (Pro / Pro Max) or another size stays its own card."""
    amazon = _shown_deal(1, price=15000, was=20000, store="Amazon.eg", pkey="samsung-galaxy-a17-5g-256gb",
                         title="Samsung Galaxy A17 5G 256GB")
    jumia = _shown_deal(2, price=14500, was=15500, pkey="samsung-galaxy-a17-5g-256gb",
                        title="سامسونج جالاكسي A17 5G 256 جيجا")
    other = _shown_deal(3, price=14000, was=16000, store="B.TECH", pkey="samsung-galaxy-a17-5g-128gb",
                        title="Samsung Galaxy A17 5G 128GB")
    pro = _shown_deal(4, price=50000, was=60000, store="Amazon.eg", title="Apple iPhone 16 Pro 256GB")
    pro_max = _shown_deal(5, price=60000, was=70000, title="Apple iPhone 16 Pro Max 256GB")
    same_name = _shown_deal(6, price=49000, was=55000, store="B.TECH", title="Apple iPhone 16 Pro 256GB - Black")
    got = deals.one_per_product([amazon, jumia, other, pro, pro_max, same_name])
    assert [d["title"] for d in got] == [jumia["title"], other["title"], pro_max["title"], same_name["title"]]


def test_one_card_per_product_is_quick_on_a_full_list():
    rows = [_shown_deal(i, price=1000 + i, title=f"Samsung Galaxy A{i} {64 << (i % 3)}GB", pkey=f"k{i}") for i in range(800)]
    t = time.monotonic()
    assert len(deals.one_per_product(rows)) == 800
    assert time.monotonic() - t < 2


def test_every_section_gets_some_of_a_stores_places(monkeypatch):
    """A store's PER_STORE places are taken by the sections in turn: the first sections took all 400 of Jumia's and
    the new shoes section (630 products read) got no candidate (live 2026-12-11)."""
    monkeypatch.setattr(deals, "PER_STORE", 4)
    for i in range(6):
        db.save_catalog([{"url": f"https://j.eg/p{i}", "store": "Jumia", "title": f"Phone {i}", "price": 8000,
                          "old_price": 10000}], "EG", "phones")
    for i in range(2):
        db.save_catalog([{"url": f"https://j.eg/s{i}", "store": "Jumia", "title": f"Running Shoes {i}", "price": 850,
                          "old_price": 1000}], "EG", "shoes")
    got = deals.candidates()
    assert sorted(d["category"] for d in got) == ["phones", "phones", "shoes", "shoes"]


def test_shoes_and_cosmetics_get_two_of_a_stores_places_a_turn(monkeypatch):
    monkeypatch.setattr(deals, "PER_STORE", 6)
    for cat, n in (("phones", 6), ("makeup", 6)):
        for i in range(n):
            db.save_catalog([{"url": f"https://j.eg/{cat}{i}", "store": "Jumia", "title": f"{cat} item {i}",
                              "price": 800, "old_price": 1000}], "EG", cat)
    got = [d["category"] for d in deals.candidates()]
    assert got.count("makeup") == 4 and got.count("phones") == 2


def test_a_busy_database_never_turns_the_deals_page_empty(monkeypatch):
    """mahdy 2026-12-14: /deals hung, then said there were no deals. The one database connection was held by a job:
    the page waited up to 90 s, then showed the empty list (and told browsers to keep it 10 minutes)."""
    from app import main
    monkeypatch.setenv("CRON_SECRET", "s3")
    monkeypatch.setattr(main, "DEALS_WAIT", 0.3)
    c = TestClient(main.app)
    _seen("https://j.eg/a", "Galaxy A56", 26000, days_ago=5)
    _seen("https://j.eg/a", "Galaxy A56", 23000)

    async def checked(picks, options="", patient=False, use_llm=True):
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    assert c.post("/api/cron/deals", headers={"X-Cron-Secret": "s3"}).json()["deals"] == 1
    first = c.get("/deals")
    assert "Galaxy A56" in first.text and "max-age=600" in first.headers["cache-control"]

    real = deals.current

    def busy():
        time.sleep(1)
        raise TimeoutError("price db busy for 90 s")
    monkeypatch.setattr(deals, "current", busy)
    deals.kept()["stale"] = True  # a newer list was saved, and the database is busy now: the kept list is shown
    started = time.time()
    page = c.get("/deals")
    assert "Galaxy A56" in page.text and "لسه مفيش عروض" not in page.text and time.time() - started < 3
    assert c.get("/api/deals").json()["deals"][0]["title"] == "Galaxy A56"

    deals.KEPT.clear()  # just restarted, nothing kept and the database busy: "come back in a moment", not "no deals"
    page = c.get("/deals")
    assert page.status_code == 503 and "لسه مفيش عروض" not in page.text and page.headers["cache-control"] == "no-store"
    assert 'http-equiv="refresh"' in page.text
    assert c.get("/api/deals").status_code == 503

    monkeypatch.setattr(deals, "current", real)
    main._DEALS_READ.clear()
    assert "Galaxy A56" in c.get("/deals").text  # the database answers again


def test_an_empty_deals_page_is_not_kept_by_browsers():
    from app import main
    page = TestClient(main.app).get("/deals")
    assert "لسه مفيش عروض" in page.text and page.headers["cache-control"] == "no-store"


def _claims(pairs, store="Shop", cat="phones"):
    return [{"url": f"https://x/{store}/{i}", "store": store, "category": cat, "price": p, "was": w, "kind": "store"}
            for i, (p, w) in enumerate(pairs)]


def test_before_prices_worked_out_from_todays_price_are_found():
    """Live 2026-12-23: a store's phones all "before" today's price x 1.2 rounded up to the next hundred."""
    made = _claims([(19490, 23400), (9590, 11600), (13770, 16600), (13990, 16800), (9990, 12000), (20990, 25200),
                    (12990, 15600), (16490, 19800), (36990, 44400), (14660, 18900)])
    assert deals.made_up_before(made) == {r["url"] for r in made[:9]}
    assert deals.made_up_before(made[:5]) == set()  # too few to tell


def test_a_real_whole_percent_sale_and_varied_discounts_are_left_alone():
    sale = _claims([(round(w * 0.8), w) for w in (1000, 2300, 4500, 5200, 6100, 7700, 8800, 9900, 12500)])
    varied = _claims([(19490, 21900), (9590, 11500), (13770, 15000), (13990, 17500), (9990, 11200), (20990, 24900),
                      (12990, 14900), (16490, 20500), (36990, 41900)], store="Other")
    assert deals.made_up_before(sale + varied) == set()


def test_a_made_up_before_price_is_no_candidate_unless_we_saw_it_asked():
    import time
    now = time.time()
    r = {"url": "u", "price": 19490, "old_price": 23400, "made_up": True, "store": "Shop", "category": "phones"}
    assert deals._candidate(r, [], now) is None
    assert deals._candidate({**r, "made_up": False}, [], now)["kind"] == "store"
    seen = [{"seen_at": now - d * 86400, "price": 23400} for d in (3, 5, 9, 12)]
    assert deals._candidate(r, seen, now) is not None


def test_a_single_earlier_reading_makes_no_candidate():
    _seen("https://j.eg/a", "Galaxy A56", 26000, days_ago=5, held=False)
    _seen("https://j.eg/a", "Galaxy A56", 23000)
    assert deals.candidates() == []
