"""Phase B of the index-first plan: the price index grows from searches, the LLM understands its titles, and each
store's product page is read with a recipe the LLM learned once (no LLM call per page)."""
import asyncio
import json
import time

import pytest

from app import agent, catalog, db, llm, recipes


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield
    db.close()


def _page(price, sold=False, related=12999, title="Fresh FTM-8S 8KG"):
    return f"""<html><body><header><div class="cart">Cart</div></header>
<main><div id="product-main"><h1 class="product-title">{title}</h1>
<div class="price-box"><span class="price current-price">EGP {price:,}</span><del class="old-price">EGP 19,999</del></div>
<div class="installment">or {price // 12:,} EGP / month</div>
{'<div class="stock-msg out">Out of stock</div>' if sold else '<button class="btn add-to-cart" type="button">Add to cart</button>'}
</div>
<section class="related"><div class="card"><span class="price">EGP {related:,}</span>
<button class="btn add-to-cart">Add to cart</button></div></section></main></body></html>"""


PRICE_SEL = "div#product-main div.price-box span.price.current-price"
BUY_SEL = "div#product-main button.btn.add-to-cart"


def _llm(monkeypatch, calls, price_reads):
    """learn_page: picks the main price + buy button; read_price: reads the main price like the real model."""
    async def fake_ask(prompt, step="other", **kw):
        calls.append(step)
        if step == "learn_page":
            assert PRICE_SEL in prompt and "EGP 12,999" not in prompt.split("BUY AREA")[0]
            return {"price": PRICE_SEL, "buy": BUY_SEL, "sold_out": None}
        return {"same_product": True, "price": price_reads.pop(0), "currency": "EGP", "in_stock": True}
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)


def test_a_store_recipe_is_learned_confirmed_then_replaces_the_llm(monkeypatch):
    monkeypatch.setattr(recipes, "ENABLED", True)
    monkeypatch.setattr(agent.buybox, "read", lambda html, url: None)  # (this checks the recipes alone)
    monkeypatch.setattr(agent.pricemodel, "read", lambda html, url: None)
    calls = []
    prices = [15999, 15499, 14999, 13999, 16999]
    _llm(monkeypatch, calls, list(prices))
    url = "https://shop.example.com/p/{}"

    async def read(i, price):
        got = await agent._read_main_price(url.format(i), _page(price), "Fresh FTM-8S")
        await asyncio.gather(*agent._BACKGROUND)
        return got

    async def go():
        out = []
        for i, price in enumerate(prices):
            out.append(await read(i, price))
        return out
    got = asyncio.run(go())
    assert [p.price for p in got] == prices
    # 1st page: read + learned (the page leaves one choice: no LLM call to learn); 2nd, 3rd: read by the LLM and
    # the recipe agreed; then trusted: no LLM call
    assert calls == ["read_price", "read_price", "read_price"]
    row = db.get_recipe("shop.example.com")
    assert row["ok"] == 3 and row["uses"] == 2
    assert recipes.apply(json.loads(row["recipe"]), _page(12345)) == (12345, True)


def test_a_recipe_that_stops_working_is_learned_again(monkeypatch):
    monkeypatch.setattr(recipes, "ENABLED", True)
    monkeypatch.setattr(agent.pricemodel, "read", lambda html, url: None)
    db.save_recipe("shop.example.com", json.dumps({"price": "span.gone", "buy": BUY_SEL, "sold_out": None}))
    for _ in range(3):
        db.recipe_result("shop.example.com", True)
    calls = []
    _llm(monkeypatch, calls, [15999, 15999, 15999])

    async def go():
        for i in range(3):
            assert (await agent._read_main_price(f"https://shop.example.com/p/{i}", _page(15999), "t")).price == 15999
            await asyncio.gather(*agent._BACKGROUND)
    asyncio.run(go())
    # the recipe found nothing (twice on the first page): the LLM reads, then learns the store anew; the new
    # recipe is checked against the LLM again before it is trusted
    assert calls == ["read_price", "read_price", "read_price"]
    assert recipes.apply(json.loads(db.get_recipe("shop.example.com")["recipe"]), _page(12345)) == (12345, True)


def test_a_recipe_never_says_in_stock_without_the_buy_button():
    recipe = {"price": PRICE_SEL, "buy": BUY_SEL, "sold_out": None}
    assert recipes.apply(recipe, _page(15999)) == (15999, True)
    assert recipes.apply(recipe, _page(15999, sold=True)) == (15999, None)  # -> the LLM reads it


def test_offers_a_search_checked_go_into_the_index():
    results = [
        {"url": "https://smallshop.com/p/1", "store": "smallshop.com", "title": "Fresh FTM-8S", "price": 15499,
         "verified": True, "trust_score": 70},
        {"url": "https://shady.com/p/1", "store": "shady.com", "title": "Fresh FTM-8S", "price": 9000,
         "verified": True, "trust_score": 20},
        {"url": "https://other.com/p/1", "store": "other.com", "title": "Fresh FTM-8S", "price": 15000,
         "verified": False, "trust_score": 90}]
    assert catalog.remember_found(results) == 1
    got = catalog.offers(["ftm-8s"])
    assert [(p.store, p.trusted, p.trust_score) for p in got] == [("smallshop.com", False, 70)]
    # a big store's page found again by a search stays a big store's page in its category
    db.save_catalog([{"url": "https://www.jumia.com.eg/fresh.html", "store": "Jumia", "title": "Fresh FTM-8S",
                      "price": 16000}], "EG", "washers")
    catalog.remember_found([{"url": "https://www.jumia.com.eg/fresh.html", "store": "Jumia", "title": "Fresh FTM-8S",
                             "price": 15800, "verified": True, "trusted": True}])
    row = next(r for r in db.catalog_like(["fresh"], "EG", time.time() - 60) if "jumia" in r["url"])
    assert row["category"] == "washers" and row["trust"] is None and row["price"] == 15800
    assert all(r["category"] != "found" for r in db.catalog_since("EG", 0))  # deals: big stores only


def test_the_llm_understands_titles_so_arabic_words_find_them(monkeypatch):
    db.save_catalog([{"url": f"https://www.amazon.eg/dp/{i}", "store": "Amazon.eg", "title": t, "price": 15000 + i}
                     for i, t in enumerate(["Fresh Top Load 8KG FTM-8S", "Samsung Galaxy A56 256GB"])], "EG", "x")

    async def fake_ask(prompt, step="", **kw):
        assert step == "understand"
        i = next(int(line.split(".")[0]) for line in prompt.splitlines() if "FTM-8S" in line and line[:1].isdigit())
        return {"items": [{"i": i, "brand": "Fresh", "model": "FTM-8S", "kind": "washing machine", "kind_ar": "غسالة",
                           "size": "8 kg", "specs": ["top load", "automatic"], "accessory": False}]}  # 1 skipped
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    got = asyncio.run(catalog.understand())
    assert got == {"understood": 1, "not_understood": 1, "asked": 2, "guessed": 0}
    assert [p.title for p in catalog.offers(["غسالة"])] == ["Fresh Top Load 8KG FTM-8S"]
    assert db.catalog_to_understand("EG", 10) == []  # the skipped one isn't asked again and again


def _understood_index():
    rows = [("https://www.jumia.com.eg/fresh-8.html", "Jumia", "Fresh Automatic Top Load Washer 8KG FTM-8S", 15999,
             {"brand": "Fresh", "kind": "washing machine", "kind_ar": "غسالة", "size": "8 kg"}),
            ("https://www.amazon.eg/dp/F8", "Amazon.eg", "Fresh washing machine 8 kilo top load", 15499,
             {"brand": "Fresh", "kind": "washing machine", "kind_ar": "غسالة", "size": "8 kg"}),
            ("https://www.amazon.eg/dp/F10", "Amazon.eg", "Fresh washing machine 10 KG", 17999,
             {"brand": "Fresh", "kind": "washing machine", "size": "10 kg"}),
            ("https://www.amazon.eg/dp/T8", "Amazon.eg", "Toshiba washing machine 8 KG", 14000,
             {"brand": "Toshiba", "kind": "washing machine", "size": "8 kg"}),
            ("https://www.amazon.eg/dp/COVER", "Amazon.eg", "Fresh 8 kg washing machine cover", 300,
             {"brand": "Fresh", "kind": "washing machine cover", "size": "8 kg", "accessory": True})]
    db.save_catalog([{"url": u, "store": s, "title": t, "price": p} for u, s, t, p, _ in rows], "EG", "washers")
    db.save_understood([(u, json.dumps(a), catalog._words(a)) for u, _, _, _, a in rows])


def test_the_index_finds_what_the_shopper_asked_for_without_any_llm_call():
    _understood_index()
    plan = {"product": {"kind": "washing machine", "brand": "Fresh", "size": "8 kg"}}
    got = agent._index_offers(plan)
    assert [p.price for p in got] == [15499, 15999]  # not the 10 kg, not Toshiba, not the cover
    assert all(p.trusted for p in got)
    assert [p.price for p in agent._index_offers(plan, maxp=15600)] == [15499]
    assert [p.store for p in agent._index_offers({"product": {"kind": "washing machine", "model": "FTM-8S"}})] == ["Jumia"]
    assert agent._index_offers({"product": None}) == []


def test_the_index_offers_are_shown_first_unless_the_judged_ones_came_already(monkeypatch):
    _understood_index()
    sent = []

    async def checked(picks, options="", patient=False, quick=False, **kw):
        return [p for p in picks if p.price < 15600], [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    found = agent._index_offers({"product": {"kind": "washing machine", "brand": "Fresh", "size": "8 kg"}})

    async def go(judged):
        token = agent.PARTIAL.set(sent.append)
        try:
            return await agent._index_first(found, "", "غسالة فريش 8 كيلو", {"request": "غسالة فريش 8 كيلو"}, judged)
        finally:
            agent.PARTIAL.reset(token)
    shown = asyncio.run(go({}))
    assert [p.price for p in shown] == [15499] and sent[0]["results"][0]["price"] == 15499
    assert found[0].verified is None  # the judge later gets the offers as they were, not the checked copies
    sent.clear()
    asyncio.run(go({"sent": True}))
    assert sent == []


def test_the_same_first_message_is_planned_once_a_day(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main, websearch
    plans = []

    async def fake_plan(messages, current="", shown=None, price=(None, None), hits=None, hits_for=""):
        plans.append(messages[-1]["text"])
        return {"action": "search", "request": "غسالة فريش 8 كيلو", "reply": "هدورلك", "understood": "هدورلك",
                "suggestions": []}

    async def fake_run(q, plan=None, budget_text=None):
        return {"mode": "llm", "results": [], "request": q, "summary": ""}
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(websearch, "available", lambda: False)
    monkeypatch.setattr(agent, "plan_turn", fake_plan)
    monkeypatch.setattr(agent, "run", fake_run)
    c = TestClient(main.app)
    for text in ("غسالة فريش 8 كيلو", "غسالة  فريش 8 كيلو", "غسالة فريش 10 كيلو"):
        assert c.post("/api/chat", json={"messages": [{"role": "user", "text": text}]}).status_code == 200
    assert plans == ["غسالة فريش 8 كيلو", "غسالة فريش 10 كيلو"]
    # a follow-up in a chat is always planned (it depends on what came before)
    c.post("/api/chat", json={"messages": [{"role": "user", "text": "غسالة فريش 8 كيلو"},
                                           {"role": "assistant", "text": "x"}, {"role": "user", "text": "أرخص"}]})
    assert len(plans) == 3


def test_the_best_matching_products_come_first_however_big_the_index():
    """Live 2026-11-24: with 6000 products, "samsung" matched TVs and fridges too, and a newest-first cut of 300
    rows left 2 offers for "Samsung A56 256GB"."""
    db.save_catalog([{"url": "https://www.jumia.com.eg/a56.html", "store": "Jumia", "title": "Samsung Galaxy A56 256GB",
                      "price": 19000}], "EG", "phones")
    db.save_catalog([{"url": f"https://www.amazon.eg/dp/TV{i}", "store": "Amazon.eg", "title": f"Samsung Smart TV {i}",
                      "price": 9000 + i} for i in range(30)], "EG", "tvs")
    rows = db.catalog_like(["a56", "256gb", "samsung"], "EG", time.time() - 60, limit=5)
    assert rows[0]["title"] == "Samsung Galaxy A56 256GB"


def test_background_llm_work_waits_while_a_shopper_searches(monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: True)
    order = []

    async def fake(prompt, *a, **kw):
        order.append(prompt)
        return {}
    monkeypatch.setattr(llm, "_ask_json", fake)

    async def go():
        async def shopper():
            with llm.live():
                await asyncio.sleep(1.5)
                await llm.ask_json("shopper")

        async def cron():
            llm.background()
            await asyncio.sleep(0.1)
            await llm.ask_json("cron")
        await asyncio.gather(shopper(), cron())
    asyncio.run(go())
    assert order == ["shopper", "cron"]


def test_a_cut_off_answer_leaves_the_titles_for_the_next_run(monkeypatch):
    db.save_catalog([{"url": f"https://www.amazon.eg/dp/{i}", "store": "Amazon.eg", "title": f"Phone {i}",
                      "price": 1000 + i} for i in range(10)], "EG", "phones")

    async def fake_ask(prompt, step="", **kw):
        return {"items": [{"i": 0, "kind": "smartphone"}]}  # 1 of 10: the answer was cut
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    asyncio.run(catalog.understand())
    assert len(db.catalog_to_understand("EG", 50)) == 9


def test_titles_from_the_stores_sections_are_read_with_no_llm():
    g = catalog.guess_attrs
    a = g('Lenovo IdeaPad 1 15AMN7 Laptop - AMD Ryzen 5 7520U - 8GB RAM - 512GB SSD - 15.6" FHD', "laptops")
    assert (a["brand"], a["line"], a["kind"], a["size"], a["model"]) == ("Lenovo", "IdeaPad 1 15AMN7", "laptop",
                                                                         "512GB", "15AMN7")
    assert g("Apple iPhone 16 Pro Max 256GB", "phones")["line"] == "iPhone 16 Pro Max"
    assert g("Xiaomi Redmi Note 14 8GB 256GB", "phones")["line"] == "Redmi Note 14"
    assert g("Samsung Odyssey G5 27 inch Gaming Monitor", "laptops") is None  # another kind on a laptops page
    assert g("HP Laptop Bag 15.6", "laptops") is None  # an accessory
    assert g("Lenovo Laptop 15.6 inch", "laptops") is None  # no model line: not one product
    tv = g("Toshiba 55 Inch Smart TV 55C350", "tvs")  # size first, the maker's code last: the code is the model
    assert (tv["brand"], tv["line"], tv["size"], tv["kind"]) == ("Toshiba", "55C350", "55 inch", "tv")
    assert g("Toshiba 55 Inch Smart TV", "tvs") is None  # no code: left to the LLM


def test_cheap_laptops_the_llm_never_read_are_found_for_a_budget(monkeypatch):
    """Live 2026-12-10: the LLM read no title for days and Amazon answered 503, so "لابتوب للمذاكرة تحت 20 ألف"
    found 0-1 laptops while Jumia's laptops pages had many under 20,000."""
    rows = [{"url": "https://www.jumia.com.eg/lenovo-ideapad-1.html", "store": "Jumia", "price": 17999,
             "title": "Lenovo IdeaPad 1 15AMN7 Laptop - AMD Ryzen 5 7520U - 8GB RAM - 512GB SSD"},
            {"url": "https://www.jumia.com.eg/hp-250.html", "store": "Jumia", "price": 19500,
             "title": "HP 250 G10 Notebook Intel Core i5-1335U 8GB RAM 512GB SSD"},
            {"url": "https://www.jumia.com.eg/asus-tuf.html", "store": "Jumia", "price": 58000,
             "title": "ASUS TUF Gaming F16 Laptop Core i7 16GB RAM 1TB SSD"},
            {"url": "https://www.jumia.com.eg/bag.html", "store": "Jumia", "price": 450, "title": "HP Laptop Bag 15.6"}]
    db.save_catalog(rows, "EG", "laptops")

    async def busy(*a, **kw):
        raise llm.LLMError(details="daily budget used")
    monkeypatch.setattr(llm, "ask_json", busy)
    got = asyncio.run(catalog.understand())
    assert got["guessed"] == 3 and got["understood"] == 0
    plan = {"product": {"kind": "laptop"}, "need_based": True}
    assert [p.price for p in agent._index_offers(plan, maxp=20000)] == [17999, 19500]
    assert len(db.catalog_to_understand("EG", 10)) == 4  # the LLM still reads them when it can

    # the LLM's reading replaces the guess; a title it skipped keeps the guess
    async def reads(prompt, step="", **kw):
        n = {line.split(".")[0] for line in prompt.splitlines() if "IdeaPad" in line and line[:1].isdigit()}.pop()
        return {"items": [{"i": n, "brand": "Lenovo", "line": "IdeaPad 1", "kind": "laptop", "size": "512GB"}]
                + [{"i": str(i), "kind": "laptop", "brand": "x"} for i in range(4) if str(i) != n][:2]}
    monkeypatch.setattr(llm, "ask_json", reads)
    got = asyncio.run(catalog.understand())
    assert got["understood"] == 3 and got["not_understood"] == 1
    attrs = {r["url"]: json.loads(r["attrs"] or "{}") for r in db.catalog_since("EG", 0)}
    assert attrs["https://www.jumia.com.eg/lenovo-ideapad-1.html"]["line"] == "IdeaPad 1"
    assert not attrs["https://www.jumia.com.eg/lenovo-ideapad-1.html"].get("guessed")


def test_title_numbers_written_as_text_or_from_one_are_read(monkeypatch):
    db.save_catalog([{"url": f"https://www.amazon.eg/dp/{i}", "store": "Amazon.eg", "title": f"Thing {i}",
                      "price": 100 + i} for i in range(3)], "EG", "x")

    async def from_one(prompt, step="", **kw):
        return {"products": [{"i": f"{i}", "kind": "thing"} for i in (1, 2, 3)]}
    monkeypatch.setattr(llm, "ask_json", from_one)
    assert asyncio.run(catalog.understand())["understood"] == 3
    assert db.catalog_to_understand("EG", 10) == []


def test_with_every_model_busy_a_study_laptop_under_a_budget_still_finds_laptops(monkeypatch):
    """Live 2026-12-10 after #227: no planner, so no kind for the index, and "للمذاكرة" was a word the price list's
    titles had to have: 15 laptops in our list, 0 shown."""
    db.save_catalog([{"url": "https://www.jumia.com.eg/lenovo-ideapad-1.html", "store": "Jumia", "price": 17999,
                      "title": "Lenovo IdeaPad 1 15AMN7 Laptop - AMD Ryzen 5 7520U - 8GB RAM - 512GB SSD"},
                     {"url": "https://www.jumia.com.eg/asus-tuf.html", "store": "Jumia", "price": 58000,
                      "title": "ASUS TUF Gaming F16 Laptop Core i7 16GB RAM 1TB SSD"}], "EG", "laptops")
    db.save_guessed([(u, json.dumps(a), catalog._words(a)) for r in db.catalog_since("EG", 0)
                     if (a := catalog.guess_attrs(r["title"], r["category"])) for u in [r["url"]]])
    raw = "عايز لابتوب للمذاكرة تحت 20 ألف جنيه"
    plan = {"action": "search", "request": "لابتوب للمذاكرة", "simple": True}
    assert [p.price for p in agent._index_offers(plan, maxp=20000)] == [17999]
    assert [p.price for p in agent._shelf_offers(raw, "لابتوب للمذاكرة")] == [17999]
    assert agent.describes("للمذاكرة") and not agent.describes("للأطفال") and not agent.describes("للالعاب")


def test_a_budget_finds_the_cheap_ones_among_hundreds_of_dearer_newer_laptops():
    """Live 2026-12-10: the newest 300 laptops (the stores read last) were all dear; Jumia's renewed laptops under
    20,000, read first, never reached the budget check."""
    cheap = [{"url": "https://www.jumia.com.eg/elitebook.html", "store": "Jumia", "price": 9540,
              "title": "Renewed HP EliteBook 840 G3 Laptop - Intel Core i5-6300U - 8GB RAM - 256GB SSD"}]
    db.save_catalog(cheap, "EG", "laptops")
    time.sleep(0.01)
    db.save_catalog([{"url": f"https://www.compumarts.com/p/{i}", "store": "CompuMarts", "price": 50000 + i,
                      "title": f"ASUS TUF Gaming F{i} Laptop Core i7 16GB RAM 1TB SSD"} for i in range(320)],
                    "EG", "laptops")
    catalog.guess_unread("EG")
    got = agent._index_offers({"product": {"kind": "laptop"}}, maxp=20000)
    assert [p.price for p in got] == [9540]


def test_a_store_turning_us_away_now_leaves_its_places_to_one_that_opens(monkeypatch):
    """Live 2026-12-10: Amazon answered 503, yet 4 of the 5 study laptops picked were Amazon's (never checkable, so
    never shown): 1 result. Jumia's renewed laptops fill those places instead."""
    rows = [{"url": f"https://www.amazon.eg/dp/B0{i}", "store": "Amazon.eg", "price": 12000 + i,
             "title": f"HP EliteBook 8{i}0 G6 Laptop Intel Core i5 8GB 256GB"} for i in range(3)]
    rows += [{"url": f"https://www.jumia.com.eg/zbook-{i}.html", "store": "Jumia", "price": 15000 + i * 900,
              "title": f"Renewed HP ZBook Firefly 1{i} G8 Laptop i5 8GB 256GB"} for i in range(6)]
    db.save_catalog(rows, "EG", "laptops")
    catalog.guess_unread("EG")
    monkeypatch.setitem(agent._HOSTS, "amazon.eg", {"refusing_until": time.time() + 600})
    got = agent._index_offers({"product": {"kind": "laptop"}}, maxp=20000)
    assert {p.store for p in got} == {"Jumia"} and len(got) == 6
    monkeypatch.setitem(agent._HOSTS, "amazon.eg", {"refusing_until": 0.0})
    assert {p.store for p in agent._index_offers({"product": {"kind": "laptop"}}, maxp=20000)} == {"Jumia", "Amazon.eg"}


def test_two_of_the_planners_picks_dont_shut_out_the_other_offers_in_the_budget():
    rows = [{"url": f"https://www.jumia.com.eg/l{i}.html", "store": "Jumia", "price": 14000 + i * 500,
             "title": t} for i, t in enumerate(["Dell Latitude 7420 Laptop i5 16GB 256GB",
                                                "Dell Latitude 5420 Laptop i5 16GB 256GB",
                                                "Renewed HP ZBook Firefly 14 G8 Laptop i5 8GB 256GB",
                                                "Renewed HP EliteBook 840 G3 Laptop i5 8GB 256GB"])]
    db.save_catalog(rows, "EG", "laptops")
    catalog.guess_unread("EG")
    plan = {"product": {"kind": "laptop"}, "need_based": True,
            "suggested_products": ["Dell Latitude 7420", "Dell Latitude 5420", "Lenovo ThinkPad T14"]}
    got = [p.title.split(" Laptop")[0] for p in agent._index_offers(plan, maxp=20000)]
    assert got[:2] == ["Dell Latitude 7420", "Dell Latitude 5420"] and len(got) == 4


def test_the_planners_other_word_for_the_kind_finds_the_same_products():
    db.save_catalog([{"url": "https://www.jumia.com.eg/zbook.html", "store": "Jumia", "price": 18487,
                      "title": "Renewed HP ZBook Firefly 14 G8 Laptop i5 8GB 256GB"}], "EG", "laptops")
    catalog.guess_unread("EG")
    for kind in ("notebook", "business laptop", "laptop computer", "refurbished laptop"):
        assert [p.price for p in agent._index_offers({"product": {"kind": kind}}, maxp=20000)] == [18487], kind
    assert agent._index_offers({"product": {"kind": "laptop bag"}}, maxp=20000) == []


def test_renewed_laptops_whose_titles_name_no_kind_are_still_laptops():
    g = catalog.guess_attrs
    a = g("RENEWED Pre-owned hp EliteBook 630 G9 – Core i5-12th Gen -8GB RAM - 256GB SSD - 13.3 inch", "laptops")
    assert (a["brand"], a["line"], a["kind"]) == ("HP", "EliteBook 630 G9", "laptop")
    assert g("Dell OptiPlex 7010 Desktop Core i5 8GB", "laptops") is None  # a desktop on a computers page
    assert g("Lenovo ThinkCentre M70q Tiny Mini PC Core i5 8GB", "laptops") is None
    assert g("HP EliteBook 840 G3", "laptops") is None  # no kind, no specs: not sure


def test_best_phone_checks_the_top_of_the_budget_not_its_cheapest(monkeypatch):
    """Live 2026-12-23: "أحسن موبايل من 20 لـ 40 ألف" had a Poco X8 Pro at 39,990 in one answer and not in the next:
    the twelve places went to the cheapest phones of the budget."""
    cheap = [(f"Samsung Galaxy A{20 + i} 5G 256GB", 20100 + i * 100) for i in range(14)]
    strong = [("Xiaomi Poco X8 Pro 5G 512GB", 39990), ("Samsung Galaxy S26 FE 256GB", 39865), ("Xiaomi 17T 256GB", 38800)]
    dear_cheap = [("Samsung Galaxy A21 5G 512GB", 39000)]
    rows = [{"url": f"https://www.jumia.com.eg/p-{i}.html" if i % 2 else f"https://btech.com/p/{i}",
             "store": "Jumia" if i % 2 else "B.TECH", "title": t, "price": p}
            for i, (t, p) in enumerate(cheap + strong + dear_cheap)]
    db.save_catalog(rows, "EG", "phones")
    db.save_understood([(r["url"], json.dumps({"kind": "smartphone"}), "موبايل") for r in rows])
    plan = {"product": {"kind": "smartphone"}, "need_based": True, "min_price": 20000, "max_price": 40000}
    got = [p.price for p in agent._index_offers({**plan, "wants_best": True, "suggested_products": [
        "Samsung Galaxy A20", "Samsung Galaxy A21", "Samsung Galaxy A22", "Samsung Galaxy A23"]}, 20000, 40000)]
    assert got[:3] == [39990, 39865, 38800] and 39000 not in got  # (a dear storage of a cheap phone isn't the top)
    assert min(agent._index_offers(plan, 20000, 40000), key=lambda p: p.price).price == 20100  # other needs as before
    # more products than one read brings: the top of the budget is still there
    monkeypatch.setattr(agent, "INDEX_ROWS", 4)
    db.save_catalog([r for r in rows if r["price"] < 24000], "EG", "phones")  # (seen last)
    assert [p.price for p in agent._index_offers({**plan, "wants_best": True}, 20000, 40000)][:3] == [39990, 39865, 38800]


def test_the_price_pages_top_joins_whatever_the_planner_suggested():
    P = lambda price, title: agent.Product("Jumia", title, price, f"https://jumia.com.eg/{price}")
    names = [f"Samsung Galaxy A{n}" for n in (31, 32, 33, 34, 35, 36)]
    picks = [P(20000 + i, n + " 256GB") for i, n in enumerate(names)]
    shelf = [P(21000 + i, n + " 128GB") for i, n in enumerate(names)] + [
        P(39865, "Samsung Galaxy S26 FE 256GB"), P(38800, "Xiaomi 17T 256GB"), P(22000, "Realme C85 256GB")]
    plan = {"wants_best": True, "suggested_products": names}
    assert [p.price for p in agent._more_models(picks, shelf, plan)] == [39865, 38800, 22000]


def test_kitchen_appliances_are_read_by_their_code_and_sorted_from_mixed_pages():
    from app import pages
    fryer = catalog.guess_attrs("Philips Air Fryer, 7.2 Liters, 2000 Watt, Black - HD9285/93", "home")
    assert (fryer["line"], fryer["size"], pages.section("home", fryer)) == ("HD9285/93", "7.2L", "airfryers")
    stove = catalog.guess_attrs("Zanussi Gas Cooker 5 Burners 90 x 60 cm ZCG92686XA", "cookers")
    assert (stove["size"], pages.section("cookers", stove)) == ("90x60 cm", "cookers")
    assert catalog.guess_attrs("Tefal Rice Cooker 1.8L RK102E15", "cookers") is None
    assert pages.section("home", {"kind": "kettle"}) == "home"
    assert pages.section("cookers", {"kind": "cooker"}) == "cookers" and pages.section("cookers", {"kind": "rice cooker"}) is None
