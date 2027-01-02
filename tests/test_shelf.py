"""The shelf (app/shelf.py): the small stores' full lists searched before any store is opened."""
import asyncio
import gzip
import json
import pathlib
import time

import pytest

from app import agent, shelf
from app.models import Product

ITEMS = [
    ("https://softlink-eg.com/product/a/", "GIGABYTE RTX 5060 OC Low Profile 8G", 25999),
    ("https://softlink-eg.com/product/b/", "GIGABYTE RTX 5060 Ti EAGLE 8G", 31999),
    ("https://solidhardware.store/product/c/", "Palit GeForce RTX 5060 Dual 8GB", 28499),
    ("https://solidhardware.store/product/r/", "ASUS Dual RX 9060XT 16GB", 34999),
    ("https://elhodatell.com/product/d/", "IPhone 16 128GB", 58000),
    ("https://elhodatell.com/product/e/", "IPhone 16 Plus 128GB", 64000),
    ("https://elhodatell.com/product/f/", "iPhone 16 256 GB", 66000),
    ("https://elhodatell.com/product/g/", "Silicone Case for iPhone 16 128GB", 250),
    ("https://ahw.store/products/h", "Sony PlayStation 5 DualSense Wireless Controller", 5050),
    ("https://ahw.store/products/k", "Gaming PC with RTX 5060 and Ryzen 7", 95000),
    ("https://ahw.store/products/l", "Bundle RTX 5060 + power supply", 30500),
    ("https://weak.example/product/i/", "RTX 5060 8GB", 9000),
]


@pytest.fixture
def full(tmp_path, monkeypatch):
    path = str(tmp_path / "shelf.db")
    c = shelf.create(path)
    for d, score in (("softlink-eg.com", 75), ("solidhardware.store", 45), ("elhodatell.com", 50), ("ahw.store", 70),
                     ("weak.example", 10)):
        c.execute("INSERT INTO shops VALUES(?,?,?,?)", (d, score, "رقم تليفون مصري", "woo"))
        shelf.add(c, d, [Product(store="", title=t, price=p, url=u) for u, t, p in ITEMS if d in u])
    c.execute("INSERT INTO info VALUES('built', ?)", (str(time.time()),))
    c.commit()
    c.close()
    monkeypatch.setattr(shelf, "PATH", path)
    monkeypatch.setattr(shelf, "_state", {"looked": 0.0, "etag": "", "built": 0.0})
    return path


def prices(text, **kw):
    return [p.price for p in shelf.find(text, **kw)]


def test_every_word_and_the_same_version(full):
    assert prices("rtx 5060") == [25999, 28499, 30500, 95000]  # not the Ti, and not the shop we can't trust
    assert prices("RTX 5060 Ti") == [31999]
    assert prices("iphone 16 128gb") == [58000]        # not the Plus, not its case
    assert prices("iphone 16 256gb") == [66000]        # "256 GB" and "256gb" are one word
    assert prices("graphics card rtx 5060") == [25999, 28499, 30500, 95000]  # a kind word the titles don't say
    assert prices("rtx 5060", minp=26000, maxp=30000) == [28499]
    assert prices("rtx 5090") == []


def test_glued_model_names_found_either_way(full):
    assert prices("9060 xt") == prices("9060xt") == prices("rx 9060xt") == [34999]


def test_an_old_or_missing_file_is_not_used(full, monkeypatch):
    monkeypatch.setitem(shelf._state, "built", time.time() - 40 * 3600)
    assert prices("rtx 5060") == []
    monkeypatch.setitem(shelf._state, "built", 0.0)
    monkeypatch.setattr(shelf, "PATH", "/nowhere/shelf.db")
    assert prices("rtx 5060") == []


@pytest.mark.parametrize("text,found", [
    ("rtx 5060", [25999, 28499]),
    ("عايز كارت شاشة rtx 5060", [25999, 28499]),
    ("ايفون 16 128 جيجا", [58000]),
    ("rtx 5060 تحت 27 الف", [25999]),
    ("playstation 5", []),            # its games and controllers have the same name: the planner decides
    ("ايه رأيك في rtx 5060؟", []),    # a question
    ("عايز كارت شاشة كويس", []),      # no model named
])
def test_instant_only_for_a_named_model(full, text, found):
    assert [p.price for p in agent.instant_offers(text)] == found


def test_the_search_gets_the_shelf_too(full):
    got = agent._shelf_finds({"suggested_products": ["iPhone 16"]}, "عايز حاجة كويسة", ["سعر RTX 5060 مصر"])
    assert [p.price for p in got] == [25999, 28499, 30500, 58000, 66000, 95000]


def test_instant_offers_are_shown_checked_and_stay_in_the_answer(full, monkeypatch):
    async def checked_only(picks, on_checked=None, **kw):
        assert kw["use_llm"] is False
        for p in picks:
            p.verified = True
        on_checked(picks[:1])
        on_checked(picks)
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked_only)

    async def go():
        sent = []
        agent.PARTIAL.set(sent.append)
        agent.start_instant("rtx 5060")
        state = agent.INSTANT.get()
        ledger = state["ledger"] = agent.Shown("rtx 5060")
        await state["task"]
        assert [r["price"] for r in sent[-1]["results"]] == [25999, 28499]
        assert {p.price for p in ledger.keep([])} == {25999, 28499}
        # a judge that turns the very model down doesn't take it off the screen; its page saying sold out does
        agent.SHOWN.set(ledger)
        offers = agent.instant_offers("rtx 5060")
        agent._note_refused(offers)
        assert {p.price for p in ledger.keep([])} == {25999, 28499}
        agent._note_gone(offers[:1])
        assert {p.price for p in ledger.keep([])} == {28499}
        agent.end_instant()
        assert agent.INSTANT.get() is None
    asyncio.run(go())


def test_nothing_is_shown_after_the_answer(full, monkeypatch):
    async def go():
        sent, wait = [], asyncio.Event()

        async def checked_only(picks, on_checked=None, **kw):
            try:
                await wait.wait()
            finally:
                on_checked(picks)
        monkeypatch.setattr(agent, "checked_only", checked_only)
        agent.PARTIAL.set(sent.append)
        agent.start_instant("rtx 5060")
        await asyncio.sleep(0.05)
        agent.end_instant()
        await asyncio.sleep(0.05)
        assert sent == []
    asyncio.run(go())


def test_refresh_takes_a_new_file_and_survives_a_broken_one(full, tmp_path, monkeypatch):
    packed = gzip.compress(pathlib.Path(full).read_bytes())
    answers = [(200, packed), (200, b"not a list"), (404, b"")]

    class Answer:
        def __init__(self, status, body):
            self.status_code, self.body, self.headers = status, body, {"etag": '"1"'}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_bytes(self, n):
            yield self.body
    monkeypatch.setattr(shelf.httpx, "stream", lambda *a, **kw: Answer(*answers.pop(0)))
    monkeypatch.setattr(shelf, "PATH", str(tmp_path / "new" / "shelf.db"))
    monkeypatch.setitem(shelf._state, "built", 0.0)
    assert shelf.refresh(force=True) is True
    assert prices("rtx 5060")[:2] == [25999, 28499]
    assert shelf.refresh(force=True) is False and shelf.refresh(force=True) is False
    assert prices("rtx 5060")[:2] == [25999, 28499]
    assert [f.name for f in (tmp_path / "new").iterdir()] == ["shelf.db"]


def test_build_reads_a_shop_and_keeps_the_last_list_when_it_fails(tmp_path, monkeypatch):
    from scripts import build_shelf
    items = [{"name": f"Mouse M{i}", "permalink": f"https://s.eg/product/m{i}/", "is_in_stock": True,
              "is_purchasable": True, "prices": {"price": "500", "currency_minor_unit": 0, "currency_code": "EGP"}}
             for i in range(30)]
    up = [True]

    class R:
        def __init__(self, text, status=200):
            self.text, self.status_code, self.url = text, status, "https://s.eg/"

        def json(self):
            return json.loads(self.text)

    async def get(client, url):
        if not up[0]:
            return None
        return R("") if url.endswith("robots.txt") else R(json.dumps(items)) if "wc/store" in url else R("<html></html>")
    monkeypatch.setattr(build_shelf, "_get", get)
    out = str(tmp_path / "shelf.db.gz")
    assert asyncio.run(build_shelf.build(out, ["s.eg"])) == 30
    up[0] = False
    assert asyncio.run(build_shelf.build(out, ["s.eg"])) == 30  # it didn't answer: yesterday's list stays
    monkeypatch.setattr(build_shelf, "KEEP_HOURS", 0)
    assert asyncio.run(build_shelf.build(out, ["s.eg"])) == 0


def test_build_reads_the_category_pages_of_a_shop_without_public_data(tmp_path, monkeypatch):
    """2027-01-02: El Ghazawy, Aghezty and Aman publish no product data: every page of each category is read until one
    brings nothing new (El Ghazawy answers any page number with its last page), and robots.txt is kept."""
    from scripts import build_shelf
    asked = []

    class R:
        status_code = 200

        def __init__(self, text, url):
            self.text, self.url = text, url

    def page(numbers):
        return "<html><body>" + "".join(
            f'<div><a href="/en/product/{i}/washing-machine-{i}"><img alt="Sharp Washing Machine number {i}" src="/{i}.jpg">'
            f'<h4>{i},999 EGP</h4></a></div>' for i in numbers) + "</body></html>"

    async def get(client, url):
        asked.append(url)
        if url.endswith("robots.txt"):
            return R("User-agent: *\nDisallow: /en/closed", url)
        if "page=" in url:
            return R(page(range(10, 15) if url.endswith("page=1") else range(15, 19)), url)
        return R(page(range(20, 24)) if "/one/" in url else "<html></html>", url)
    monkeypatch.setattr(build_shelf, "_get", get)
    monkeypatch.setattr(build_shelf, "PAUSE", 0)
    monkeypatch.setattr(shelf, "PAGES", {"p.eg": ["https://p.eg/en/wash?page={n}", "https://p.eg/en/closed?page={n}",
                                                   "https://p.eg/en/one/"]})
    got = asyncio.run(build_shelf.read_shop(None, "p.eg"))
    assert got["kind"] == "pages" and sorted(p.price for p in got["products"]) == [
        i * 1000 + 999 for i in [*range(10, 19), *range(20, 24)]]
    assert [u for u in asked if "/en/" in u] == ["https://p.eg/en/wash?page=1", "https://p.eg/en/wash?page=2",
                                                  "https://p.eg/en/wash?page=3", "https://p.eg/en/one/"]


def test_a_category_that_does_not_answer_is_reported_and_the_rest_are_read(monkeypatch, capsys):
    from scripts import build_shelf

    class R:
        def __init__(self, url, status=200):
            self.url, self.status_code = url, status
            self.text = "" if "page" not in url else "<title>Are you human?</title>" if "/wall" in url else "".join(
                f'<div><a href="/en/product/{i}/washing-machine-{i}"><img alt="Sharp Washing Machine number {i}">'
                f'<h4>{i},999 EGP</h4></a></div>' for i in range(10, 15))

    async def get(client, url):
        return None if "/tvs" in url else R(url, 404 if "/gone" in url else 200)
    monkeypatch.setattr(build_shelf, "_get", get)
    monkeypatch.setattr(build_shelf, "PAUSE", 0)
    monkeypatch.setattr(shelf, "PAGES", {"p.eg": [f"https://p.eg/en/{s}?page={{n}}" for s in ("tvs", "gone", "wall", "wash")]})
    got = asyncio.run(build_shelf.read_shop(None, "p.eg"))
    assert len(got["products"]) == 5
    said = capsys.readouterr().out
    assert ("3 pages not read: no answer https://p.eg/en/tvs?page=1; 404 https://p.eg/en/gone?page=1; "
            "no products in 29 chars (Are you human?) https://p.eg/en/wall?page=1") in said


# ---- the shelf's stores on the price pages (2027-01-02) ----
def _shelf_file(tmp_path, monkeypatch, items):
    import time as _t
    path = str(tmp_path / "s.db")
    c = shelf.create(path)
    for dom in {d for d, *_ in items}:
        c.execute("INSERT INTO shops VALUES(?,?,?,?)", (dom, 100, "", "woo"))
    for dom, title, price in items:
        shelf.add(c, dom, [Product(store=dom, title=title, price=price, url=f"https://{dom}/p/{abs(hash(title))}")])
    c.execute("INSERT INTO info VALUES('built', ?)", (str(_t.time()),))
    c.commit()
    c.close()
    monkeypatch.setattr(shelf, "PATH", path)
    monkeypatch.setattr(shelf, "_state", {"looked": 0.0, "etag": "", "built": 0.0})


def _group(slug, name, cat, title, price, size=""):
    return {"slug": slug, "name": name, "brand": name.split()[0], "category": cat, "size": size, "stores": 1,
            "rows": [{"store": "Big", "title": title, "price": price, "url": "https://big/1", "image": ""}]}


def test_a_price_page_gets_the_shelfs_stores_of_the_very_same_product(tmp_path, monkeypatch):
    from app import pages
    _shelf_file(tmp_path, monkeypatch, [
        ("wazen.eg", "iPhone 16 128GB", 58500), ("kimostore.net", "iPhone 16 Pro 128GB", 60000),
        ("ahw.store", "iPhone 16 256GB", 59000), ("softlink-eg.com", "Used iPhone 16 128GB", 45000),
        ("elghazawy.com", "LG 401L No Frost Refrigerator GTF-402SBAN Silver", 30000),
        ("aghezty.com", "LG Refrigerator, 450 L, Silver - GTF452SVAN", 31000)])
    phone = _group("apple-iphone-16-128gb", "Apple iPhone 16 128GB", "phones", "Apple iPhone 16 128GB Black", 60799, "128GB")
    assert [p.price for p in pages.shelf_offers(phone)] == [58500]
    fridge = _group("lg-gtf402sban", "LG GTF402SBAN 401L", "fridges", "LG Refrigerator No Frost 401L - GTF402SBAN", 33000, "401L")
    got = pages.with_shelf([fridge])[0]
    assert [r["price"] for r in got["rows"]] == [30000, 33000] and got["shelf"] == 1


def test_a_4g_phone_page_never_takes_the_5g_one(tmp_path, monkeypatch):
    from app import pages
    _shelf_file(tmp_path, monkeypatch, [("wazen.eg", "Samsung Galaxy A17 5G 128GB 6GB RAM", 13000),
                                        ("ahw.store", "Samsung Galaxy A17 4G 128GB 6GB RAM", 12500)])
    g = _group("samsung-galaxy-a17-128gb", "Samsung Galaxy A17 128GB", "phones", "Samsung Galaxy A17 LTE 128GB", 13500, "128GB")
    assert [p.price for p in pages.shelf_offers(g)] == [12500]
    g["rows"][0]["title"] = "Samsung Galaxy A17 128GB"  # (it doesn't say which, and the shops sell both)
    assert pages.shelf_offers(g) == []


def test_an_appliance_is_its_makers_code_in_every_store():
    from app import catalog, pages
    a = pages.product_key({"brand": "LG", "line": "No Frost"}, "LG Refrigerator, No Frost, 450 L - GTF452SVAN", "fridges")
    b = pages.product_key({"brand": "lg"}, "ثلاجة إل جي 450 لتر GTF-452SVAN", "fridges")
    assert a[0] == b[0] == "lg-gtf452svan" and a[1] == "LG GTF452SVAN 450L"
    for title in ("LG 1.5HP Split AC R410A 220V", "Toshiba Washing Machine 8KG 1400RPM", "TV 3840x2160 HDR10 65inch",
                  "Haier Cool-12 AC"):
        assert catalog.model_code(title) is None
    assert catalog.guess_attrs("Lenovo L24 24 inch شاشة كمبيوتر L24E410AB", "tvs") is None
    assert catalog.guess_attrs("Samsung Twins Refrigerator RB34C671ES9 RR39", "fridges") is None
    assert catalog.guess_attrs("Aura Split AC 5 HP Cool Heat AGE-36HP-DN", "acs")["size"] == "5HP"


def test_the_job_keeps_daily_readings_and_only_real_drops_reach_the_deals(tmp_path, monkeypatch):
    import sqlite3
    import time as _t

    from app import deals
    from scripts import build_shelf
    _shelf_file(tmp_path, monkeypatch, [("wazen.eg", "LG Refrigerator 450L GTF452SVAN", 30000), ("wazen.eg", "Sharp Refrigerator 385L SJ48C", 20000),
                                        ("wazen.eg", "Wall clock A55", 300)])
    now, packed = _t.time(), str(tmp_path / "readings.db.gz")

    def run(days_ago, prices):
        c = sqlite3.connect(shelf.PATH)
        for word, price in prices.items():
            c.execute("UPDATE items SET price=?, old_price=? WHERE title LIKE ?", (price, 90000, f"%{word}%"))
        c.execute("DELETE FROM deals")
        c.execute("INSERT OR REPLACE INTO info VALUES('read:wazen.eg', ?)", (str(now - days_ago * 86400),))
        c.commit()
        c.close()
        return build_shelf.record(shelf.PATH, packed)

    assert run(10, {"LG": 34000, "Sharp": 20000, "clock": 500}) == (3, 0)
    for d in (8, 5, 2):  # a shop's crossed-out 90,000 is never a drop
        assert run(d, {})[1] == 0
    assert run(2, {"LG": 30000})[1] == 1 and run(0, {"clock": 300})[1] == 1  # (the clock is no kind the page has a section for)
    got = [d for d in deals._shelf_deals(set()) if d["kind"] == "drop"]
    assert [(d["category"], d["price"], d["was"], d["pct"], d["sure"]) for d in got] == [("fridges", 30000, 34000, 12, True)]
    assert deals._shelf_deals({"wazen.eg"}) == []  # a store the price list reads itself is judged there


def test_the_smaller_stores_own_discounts_follow_the_pages_rules():
    from app import deals
    now = 1_800_000_000.0
    def row(title, price, old, store="aghezty.com"):
        return {"store": store, "title": title, "price": price, "old_price": old, "url": f"https://{store}/{title[-4:]}"}
    rows = [row("LG Refrigerator 450L AAA1", 30000, 36000), row("LG Refrigerator 450L AAA2", 30000, 60000),  # 50%: too much to believe
            row("LG Refrigerator 450L AAA3", 30000, 31000), row("Sharp Refrigerator 385L AAA4", 30000, 36000),
            row("Wall clock AAA5", 300, 360)]
    flat = [[now - d * 86400, 30000] for d in range(20, 0, -1)]  # we read it for 20 days: it never asked 36,000
    got = deals.shelf_deals(rows, {rows[3]["url"]: flat}, now)
    assert [(d["url"][-4:], d["kind"], d["pct"]) for d in got] == [("AAA1", "store", 17)]
    assert deals._shelf_category("MEMO CX12 Mobile Phone Cooler Magnetic") is None
    assert deals._shelf_category("Samsung Galaxy A56 5G 256GB Smartphone") == "phones"
