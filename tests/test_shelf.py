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
