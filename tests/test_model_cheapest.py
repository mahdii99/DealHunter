"""mahdy 2026-12-23, on "أحسن موبايل من 20 لـ 40 ألف": a Galaxy A57 came sixth, under phones with slower chips, and a
model we show must be at its lowest price among the stores we read, never cheaper at another one without us saying so."""
import asyncio
import time

from app import agent
from app.models import Product


def P(price, title, store="Jumia", rank=None, **kw):
    p = Product(store, title, price, f"https://{store.lower()}.com/p/{abs(hash(title)) % 10**8}-{int(price)}")
    p.fit_rank, p.trusted, p.trust_score = rank, True, 100
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def test_one_phone_whatever_the_store_writes():
    same = [("OPPO Reno16F Dual SIM, 256GB, 8GB RAM, 5G", "Oppo Reno 16F 5G 256GB Black"),
            ("Samsung Galaxy A56 5G 256GB", "سامسونج جالكسي A56 ، سعة 256 جيجا بايت ، رام 12 جيجا"),
            ("Xiaomi Redmi Note 17 Pro Dual SIM 5G 12GB - 256GB - Sky Blue + Buds 8 Active", "Redmi Note 17 Pro 5G 512GB"),
            ("Samsung Galaxy A57 5G Android Smartphone, 256GB Storage", "Samsung Galaxy A57 , 128 GB , 8 GB")]
    same += [("Samsung Galaxy A57 5G", "Samsung Galaxy A57 5G Android Smartphone, 256GB Storage"),
             ("Realme هاتف realme 16 Pro ثنائي الشريحة، سعة تخزين 256 جيجابايت", "Realme 16 Pro 5G 256GB"),
             ("OPPO Reno15 F Dual SIM - 5G", "OPPO Reno 15f Dual SIM 5G 8GB - 256GB")]
    same += [("Xiaomi POCO X8 Pro 5G with (free gift Mi watch 5 active )", "Xiaomi شاومي بوكو X8 برو – شريحتين 5G")]
    other = [("Samsung Galaxy A57 256GB", "Samsung Galaxy A56 256GB"), ("Xiaomi 17T 256GB", "Xiaomi 17T Pro 256GB"),
             ("Redmi Note 17 Pro 256GB", "Redmi Note 17 Pro+ 256GB"), ("Redmi Note 17 256GB", "Redmi 17 256GB"),
             ("OPPO A6 5G 256GB", "OPPO A6 256GB 4G LTE"), ("Samsung Galaxy A57 256GB", "Case for Samsung Galaxy A57"),
             ("Lenovo IdeaPad 1 Laptop 8GB 256GB", "Lenovo IdeaPad 1 Laptop 16GB 512GB")]
    for a, b in same:
        assert agent._same_device(a, b), (a, b)
    assert agent._device_name("Honor 600 5G Dual SIM") == "Honor 600"
    other += [("Samsung Galaxy A57 5G", "Samsung 55 inch QLED Smart TV"), ("Samsung Galaxy A57 5G", "Samsung Galaxy A57 Cover")]
    for a, b in other:
        assert not agent._same_device(a, b), (a, b)


def run_lookup(monkeypatch, picks, rows, pages, found=(), lo=20000):
    def like(words, *a, **kw):
        return [r for r in rows if any(w in r["title"].lower() for w in words)]
    opened = []

    async def checked(offers, *a, **kw):
        opened.extend(p.url for p in offers)
        out = []
        for p in offers:
            if (now := pages.get(p.url)) is not None:
                p.price, p.verified = now, True
                out.append(p)
        return out, [], 0
    monkeypatch.setattr(agent.db, "catalog_like", like)
    monkeypatch.setattr(agent, "checked_only", checked)
    return asyncio.run(agent._cheapest_of_models(picks, list(found), lo)), opened


def row(price, title, store):
    p = P(price, title, store)
    return {"url": p.url, "store": store, "title": title, "price": price, "image": "", "old_price": None,
            "category": "phones", "trust": None, "seen_at": time.time()}


def test_the_models_cheaper_offers_join_once_their_page_confirms_them(monkeypatch):
    picks = [P(31999, "Samsung Galaxy A57 5G 256GB 8GB", "Amazon"), P(38800, "Xiaomi 17T 5G 12GB / 256GB", "Dream")]
    rows = [row(29500, "Samsung Galaxy A57 Dual SIM 256GB 8GB 5G", "Raya"), row(29000, "Samsung Galaxy A57 256GB 5G", "Kimo"),
            row(33000, "Samsung Galaxy A57 256GB 5G", "Btech"), row(9000, "Samsung Galaxy A57 256GB", "Odd"),
            row(24000, "Samsung Galaxy A56 256GB 8GB", "Raya"), row(37000, "Xiaomi 17T Pro 512GB", "Raya")]
    web = [P(38000, "Xiaomi 17T 5G 256GB", "Shop")]
    pages = {rows[0]["url"]: 29500, rows[1]["url"]: 32500, web[0].url: 38000}  # (Kimo's page: dearer now)
    (add, twins), opened = run_lookup(monkeypatch, picks, rows, pages, web)
    assert set(opened) == {rows[0]["url"], rows[1]["url"], web[0].url}  # only this model's, cheaper and sane
    assert sorted(p.price for p in add) == [29500, 38000]
    assert rows[2]["url"] in {t.url for t in twins}  # (a dearer one still tells the specs)


def test_under_the_floor_only_the_very_same_phone(monkeypatch):
    picks = [P(21000, "Honor 600 Lite 256GB 8GB 5G")]
    rows = [row(18500, "Honor 600 Lite 5G 8GB 256GB", "Raya"), row(17000, "Honor 600 Lite 5G 6GB 128GB", "Kimo")]
    (add, _), opened = run_lookup(monkeypatch, picks, rows, {r["url"]: r["price"] for r in rows})
    assert opened == [rows[0]["url"]]
    kept, _ = agent._keep_budget(picks + add, 20000, 40000)
    assert [p.price for p in kept] == [21000, 18500]
    assert agent._keep_budget(add, 20000, 40000)[0] == []  # (alone under the floor: another class, as before)


def compare(monkeypatch, picks, answer, twins=None):
    async def ask(prompt, **kw):
        ask.prompt = prompt
        return answer
    monkeypatch.setattr(agent.llm, "ask_json", ask)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    return asyncio.run(agent.best_compare(picks, {"request": "أحسن موبايل"}, twins)), ask


def test_the_scores_order_the_models_not_the_list_they_came_in(monkeypatch):
    picks = [P(25899, "Xiaomi Redmi Note 17 Pro 5G 256GB", rank=0), P(31999, "Samsung Galaxy A57 5G 256GB", rank=1),
             P(29500, "Samsung Galaxy A57 256GB 5G Blue", "Raya", rank=None)]
    monkeypatch.setattr(agent, "_SPECS_KEPT", agent.OrderedDict(
        {p.url: ({"chip": "Snapdragon 6s Gen 4", "battery": 8340} if i == 0 else {"battery": 5000}) for i, p in enumerate(picks)}))
    got, ask = compare(monkeypatch, picks, {
        "scores": {"1": [80, 75, 75], "2": [45, 50, 70]}, "order": [2, 1],
        "rows": [["مناسب لـ", "بطارية", "تصوير"]]})
    assert "[chip not written, 5000 mAh]" in ask.prompt
    assert got["urls"] == [picks[2].url, picks[0].url]  # A57 first, at its cheapest store
    assert got["rows"] == [["مناسب لـ", "تصوير", "بطارية"]]  # each cell with its phone
    assert [p.price for p in agent._show_order(picks)] == [29500, 25899, 31999]
    # scores that don't cover the list: the order it gave
    got, _ = compare(monkeypatch, picks, {"scores": {"1": [80, 75, 75]}, "order": [2, 1], "rows": []})
    assert got["urls"][0] == picks[0].url


def test_another_stores_page_gives_the_missing_chip(monkeypatch):
    picks = [P(31999, "Samsung Galaxy A57 5G 256GB", "Amazon"), P(25899, "Xiaomi Redmi Note 17 Pro 5G 256GB")]
    twin = P(33000, "Samsung Galaxy A57 256GB 5G", "Btech")
    kept = agent.OrderedDict({picks[0].url: {"battery": 5000}, picks[1].url: {"chip": "Snapdragon 6s Gen 4"}})
    monkeypatch.setattr(agent, "_SPECS_KEPT", kept)
    opened = []

    async def page(client, sem, url, *a, **kw):
        opened.append(url)
        return [], "<html><body>Processor: Exynos 1680</body></html>"
    monkeypatch.setattr(agent, "_fetch_page", page)
    specs = asyncio.run(agent._model_specs([[picks[0]], [picks[1]]], [twin]))
    assert opened == [twin.url] and specs[0] == {"chip": "Exynos 1680", "battery": 5000}


def test_price_pages_give_the_dearest_models_each_at_its_cheapest(monkeypatch):
    from app import pages
    offers = [("Samsung Galaxy A57 256GB", 32000), ("Samsung Galaxy A57 128GB", 28000), ("Xiaomi 17T 256GB", 38800),
              ("Oppo A6 256GB", 21000)]
    rows = [{"category": "phones", "name": n, "brand": n.split()[0], "offers": [
        {"store": "Jumia", "title": n, "price": p, "url": f"https://jumia.com.eg/{i}"}]} for i, (n, p) in enumerate(offers)]
    monkeypatch.setattr(pages, "listed", lambda: rows)
    monkeypatch.setattr(pages, "distinct", lambda r: r)
    monkeypatch.setattr(pages, "fresh_offers", lambda page: page["offers"])
    got = agent.budget_shelf({"product": {"kind": "smartphone"}, "need_based": True, "wants_best": True}, "موبايل", 20000, 40000)
    assert [p.price for p in got] == [38800, 28000, 21000, 32000]


def test_a_phone_its_title_names_keeps_its_place(monkeypatch):
    """Live 2026-12-23: the Galaxy A57 the comparison put third was the 25th card, "check the model"."""
    picks = [P(38800, "Xiaomi 17T 5G 256GB", rank=0), P(31999, "Samsung Galaxy A57 5G Android Smartphone, 256GB", rank=1),
             P(25099, "Honor X9d 5G 256GB", rank=2)]
    picks[1].unconfirmed = True
    got, _ = compare(monkeypatch, picks, {"scores": {"1": [90, 90, 90], "2": [70, 80, 70], "3": [50, 50, 70]}, "rows": [["x", "a", "b", "c"]]})
    assert [p.price for p in agent._show_order(picks)] == [38800, 31999, 25099]
    assert got["names"] == ["Xiaomi 17T", "Samsung Galaxy A57", "Honor X9d"]
    assert agent._short_name("Xiaomi POCO X8 Pro 5G with (free gift)") == "Xiaomi POCO X8 Pro 5G"


def test_a_range_written_with_repeated_words_stays_a_range():
    """Live 2026-12-23, every model busy: "من 20 الف ل 40 الف جنيه" became "20 الف ل 40", read as 14,000-21,000, and
    six 14,000 phones were shown."""
    from app.query import budget_in
    raw = agent.plain_request(["رشحلي احسن موبايل من 20 الف ل 40 الف جنيه"])
    assert budget_in(raw)[:2] == (20000, 40000) and raw.startswith("رشحلي احسن موبايل")
    assert budget_in("موبايل 20 الف ل 40 الف")[:2] == (20000, 40000)
    assert budget_in("ايفون 15 ل 20 الف")[:2] == (14000, 21000)  # (15 is the model)
    assert budget_in("باور 20000 ل 30000 مللي")[2] == []
    assert budget_in("من الف لالفين سماعة")[:2] == (1000, 2000)  # ("سماعة" isn't "سم")
    later = agent.plain_request(["موبايل في حدود 15 الف", "لا تحت 20 الف"])
    assert budget_in(later)[:2] == (None, 20000) and later.startswith("موبايل")  # the newest budget only


def test_every_model_busy_still_brings_the_strong_class(monkeypatch):
    from app import pages
    names = [("Xiaomi 17T 5G 256GB", 38800), ("Samsung Galaxy A57 256GB", 32000), ("Oppo A6 256GB", 21000)]
    rows = [{"category": "phones", "name": n, "brand": n.split()[0], "offers": [
        {"store": "Jumia", "title": n, "price": p, "url": f"https://jumia.com.eg/{i}"}]} for i, (n, p) in enumerate(names)]
    monkeypatch.setattr(pages, "listed", lambda: rows)
    monkeypatch.setattr(pages, "distinct", lambda r: r)
    monkeypatch.setattr(pages, "fresh_offers", lambda page: page["offers"])
    monkeypatch.setattr(agent, "_SPECS_KEPT", agent.OrderedDict({f"https://jumia.com.eg/{i}": {
        "chip": c, "battery": 5000} for i, c in enumerate(("Dimensity 8500 Ultra", "Exynos 1680", "Dimensity 6300"))}))
    cheaper = P(30000, "Samsung Galaxy A57 5G 256GB", "Raya")

    async def stores(queries, *a, **kw):
        return [cheaper], {}

    async def checked(offers, *a, **kw):
        for p in offers:
            p.verified = True
        return offers, [], 0
    monkeypatch.setattr(agent, "_store_search", stores)
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent.llm, "available", lambda: False)
    raw = agent.plain_request(["احسن موبايل من 20 الف ل 40 الف"])
    out = asyncio.run(agent._outage_answer(raw, agent.plain_request([agent._without_budget(raw)]), None, ""))
    assert [r["price"] for r in out["results"]] == [38800, 30000, 21000, 32000]
    assert out["compare"]["rows"][0] == ["المعالج", "Dimensity 8500 Ultra", "Exynos 1680", "Dimensity 6300"]
    assert "أعلى فئة" in out["summary"] and "مقدرتش أقارن" not in out["summary"]


def test_the_top_of_our_price_pages_always_joins():
    from app import devicespecs
    picks = [P(25000 + i, f"{n} 256GB 5G", rank=i) for i, n in enumerate(
        ("Samsung Galaxy A56", "Honor X9d", "Oppo Reno 15f", "Realme 16 Pro", "Honor 600", "Samsung Galaxy A37", "Oppo A6"))]
    shelf = [P(39000 - i, f"{n} 256GB") for i, n in enumerate(
        ("Xiaomi Poco X8 Pro", "Xiaomi 17T", "Honor 600", "Samsung Galaxy A57", "Tecno Camon 40 Pro"))]
    assert [p.price for p in agent._more_models(picks, shelf, {})] == [39000, 38999, 38997]
    assert devicespecs.read("Back Camera: Dual rear camera 200+12 MP Front Camera: 50 MP")["camera"] == 200


def test_other_products_only_by_their_own_code():
    same = [("HP 15-fd0231ne Laptop Intel Core i5 8GB 512GB", "HP 15-fd0231ne i5 13th 8GB RAM 512GB SSD Silver"),
            ("Toshiba GR-RT624WE-PMN fridge 463L", "ثلاجة توشيبا GR-RT624WE-PMN نوفروست"),
            ("Samsung 55 inch UA55DU7000UXEG TV", "Samsung UA55DU7000UXEG 55 Inch 4K")]
    for a, b in same:
        assert agent._same_product(a, b, devices=False), (a, b)
    other = [("Lenovo IdeaPad Slim 3 Core i5 16GB 512GB", "Lenovo IdeaPad Slim 3 Core i3 8GB 256GB"),
             ("RENEWED HP 15-fd0231ne i5", "HP 15-fd0231ne i5"),
             ("HP 15-fd0231ne i5 8GB 512GB", "HP 15-fd0231ne i5 16GB 512GB")]
    for a, b in other:
        assert not agent._same_product(a, b, devices=False) and not agent._same_product(a, b), (a, b)
    assert agent._is_device_request({"product": {"kind": "smartphone"}}, "موبايل")
    assert not agent._is_device_request({"product": {"kind": "phone case"}}, "جراب موبايل")


def test_conditions_the_shopper_named_keep_the_same_memory():
    picks = [P(15000, "Samsung Galaxy A26 5G 256GB 8GB")]
    twins = [P(12000, "Samsung Galaxy A26 5G 128GB 6GB", "Raya"), P(14000, "Samsung Galaxy A26 5G 8GB 256GB", "Kimo")]
    assert [p.price for p in agent._cheaper_twins(picks, twins, 10000)] == [12000, 14000]
    assert [p.price for p in agent._cheaper_twins(picks, twins, 10000, strict=True)] == [14000]


def test_a_phones_dear_tail_waits_and_comes_back_when_needed():
    picks = [P(26000 + i, f"Samsung Galaxy A56 256GB 5G color {i}") for i in range(6)] + [P(30000, "Honor X9d 256GB 5G")]
    check, spare = agent._spares([], picks)
    assert [p.price for p in check] == [26000, 26001, 26002, 30000] and [p.price for p in spare] == [26003, 26004, 26005]
    assert agent._spares_needed(spare, [picks[-1]] * 9) == spare  # no A56 confirmed: its others are checked
    assert agent._spares_needed(spare, [picks[0]] + [picks[-1]] * 9) == []
    assert agent._spares_needed(spare, [picks[0]]) == spare  # a short answer: every offer counts


def test_a_plain_budget_search_opens_the_cheaper_offer_with_the_results(monkeypatch):
    """mahdy 2026-12-23: "موبايل في حدود 15 ألف" too shows each phone at its lowest price; one round of page checks."""
    from app import llm, websearch
    a26, a17 = P(15000, "Samsung Galaxy A26 5G 256GB 8GB"), P(12500, "Samsung Galaxy A17 5G 256GB 8GB", "Btech")
    c85 = P(13000, "Realme C85 256GB 8GB", "Kimo")
    rows = [row(13900, "Samsung Galaxy A26 Dual SIM 5G 8GB 256GB", "Raya"), row(11000, "Samsung Galaxy A17 5G 256GB", "Odd")]
    rounds = []

    async def checked(offers, options="", *a, **kw):
        rounds.append(sorted(int(p.price) for p in offers))
        for p in offers:
            p.verified = p.store != "Odd"
        return [p for p in offers if p.verified], [{"store": p.store, "title": p.title, "url": p.url} for p in offers
                                                   if not p.verified], 0

    async def found(queries, seed=None, famous=None, want="", named=None):
        return [a26, a17, c85], {}

    async def nothing(*a, **kw):
        return [], {}

    async def judge(products, plan, raw, *a, **kw):
        for i, p in enumerate((a26, a17, c85)):
            p.fit_rank = i
        return products, [a26, a17, c85], "", None, []

    async def busy(prompt, **kw):
        raise llm.LLMError(details="busy")
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(agent.db, "catalog_like", lambda words, *a, **kw: [
        r for r in rows if "a26" in words and any(w in r["title"].lower() for w in words)])
    monkeypatch.setattr(agent, "_index_offers", lambda *a: [])
    monkeypatch.setattr(agent, "_catalog_offers", lambda *a: [])
    monkeypatch.setattr(agent, "budget_shelf", lambda *a: [])
    monkeypatch.setattr(agent, "_web_find", found)
    monkeypatch.setattr(agent, "_store_search", nothing)
    monkeypatch.setattr(agent, "_judge", judge)
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    monkeypatch.setattr(agent, "MIN_RESULTS", 2)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", busy)
    plan = {"action": "search", "request": "موبايل في حدود 15 الف", "simple": True, "need_based": True,
            "product": {"kind": "smartphone"}, "min_price": 10500, "max_price": 15750, "budget_ok": True,
            "web_queries": ["موبايل 15 الف"]}
    out = asyncio.run(agent.run("موبايل في حدود 15 الف", plan=plan))
    assert rounds == [[11000, 12500, 13000, 13900, 15000]]  # one round; the unconfirmed one isn't asked twice
    assert [(r["price"], r["store"]) for r in out["results"]] == [
        (13900, "Raya"), (12500, "Btech"), (13000, "Kimo"), (15000, "Jumia")]
    assert not any(u["store"] == "Odd" for u in out["unchecked"])


def test_searches_read_a_stores_page_for_codes_once_in_a_while(monkeypatch):
    from app import coupons
    read = []
    monkeypatch.setattr(coupons, "_NOTED_AT", {})
    monkeypatch.setattr(coupons, "codes_on_page", lambda page, url: read.append(url) or [])
    for i in range(3):
        coupons.note_page("use code: ABC10", f"https://btech.com/{i}", often=False)
    assert len(read) == 1
    coupons.note_page("use code: ABC10", "https://btech.com/9")  # (a background check reads every page)
    assert len(read) == 2


def test_a_bare_number_in_a_suggested_name_is_not_any_titles_memory():
    """Live 2026-12-23: with "OnePlus 12" suggested, every phone with 12GB was one model."""
    names = ["Samsung Galaxy S23 FE (120Hz)", "iPhone 15 (128GB)", "OnePlus 12 (Snapdragon 8 Gen 2)", "Xiaomi 17"]
    for title in ("Honor X9d Dual SIM 5G 12GB - 256GB", "Xiaomi 17T Dual Sim - 5G - 12GB / 256GB / Black",
                  "Samsung Galaxy A15 5G 128GB", "Xiaomi Redmi Note 17 Pro 5G 12 GB"):
        assert not any(agent._is_product(title, n) for n in names), title
    assert agent._is_product("OnePlus 12 5G 12GB 256GB", "OnePlus 12") and agent._is_product("Apple iPhone15 128GB", "iPhone 15")
    assert agent._is_product("ايفون 15 128 جيجا", "iPhone 15")
    assert agent._is_product("TCL 55 Inch 4K TV", "TCL 55 inch") and agent._is_product("OnePlus Nord 12 GB", "OnePlus Nord 12GB")
    plan = {"suggested_products": names}
    a, b = P(25099, "Honor X9d Dual SIM 5G 12GB - 256GB"), P(38800, "Xiaomi 17T Dual Sim - 5G - 12GB / 256GB")
    assert not agent._model_keys(a, plan) & agent._model_keys(b, plan)


def test_conditions_true_of_every_offer_dont_hide_the_cheaper_one():
    plan = {"request": "عاوز احسن موبايل من 20 الف ل 40 الف", "requirements": ["price between 20000 and 40000 EGP", "well-known brand"]}
    assert not agent._asks_memory("", plan)
    assert agent._asks_memory("", {"request": "موبايل 256 جيجا"}) and agent._asks_memory("", {"requirements": ["8GB RAM"]})
    assert agent._asks_memory("أسود", plan)


def test_the_first_round_leaves_a_phones_dear_offers_to_the_answer(monkeypatch):
    """Live 2026-12-23: eight Galaxy A56 pages opened in a 94 s search for the best phone."""
    a56 = [P(25500 + i, f"Samsung Galaxy A56 256GB 5G color {i}") for i in range(6)]
    t17, opened = P(38800, "Xiaomi 17T 256GB 5G"), []

    async def judge(products, *a, **kw):
        return products, list(products), "", None, []

    async def checked(picks, options="", **kw):
        opened.append([p.price for p in picks])
        return list(picks), [], 0
    monkeypatch.setattr(agent, "_judge", judge)
    monkeypatch.setattr(agent, "checked_only", checked)
    plan = {"need_based": True, "product": {"kind": "smartphone"}, "request": "أحسن موبايل",
            "min_price": 20000, "max_price": 40000}

    def first(plan):
        return asyncio.run(agent._first_results(a56 + [t17], plan, "أحسن موبايل", 20000, 40000, [], [], "", ""))
    got = first({**plan, "wants_best": True})
    assert opened[-1] == [25500, 25501, 38800] and [p.price for p in got["later"]] == [25502, 25503, 25504, 25505]
    first(plan)
    assert opened[-1] == [25500, 25501, 25502, 38800]
