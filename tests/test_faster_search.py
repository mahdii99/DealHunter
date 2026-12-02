"""A search keeps the shopper waiting less (live 2026-12-02: first offers before 25 s in 3 of 10 searches, full
answers 34-108 s): pages opened once per search, the first results not held back by a slow store search, a slow
search service not holding back the planner."""
import asyncio
import time

import httpx
import pytest

from app import agent, websearch
from app.models import Product
from tests.test_catalog import _own_database, _stock, _web_and_llm  # noqa: F401 (its own database)


@pytest.fixture(autouse=True)
def _allowed(monkeypatch):
    async def allowed(client, url):
        return True
    monkeypatch.setattr(agent.fetchers, "robots_allows", allowed)


PAGE = ('<html><head><script type="application/ld+json">{"@type":"Product","name":"Samsung Galaxy A56",'
        '"offers":{"@type":"Offer","price":"18999","priceCurrency":"EGP"}}</script></head><body>'
        '<h1>Samsung Galaxy A56</h1></body></html>')


def test_a_page_this_search_just_opened_is_opened_and_parsed_once():
    calls = []

    async def handler(request):
        calls.append(str(request.url))
        await asyncio.sleep(0.1)
        return httpx.Response(200, text=PAGE)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            sem, url = asyncio.Semaphore(4), "https://shop.test/p/a56"
            both = await asyncio.gather(agent._fetch_page(c, sem, url), agent._fetch_page(c, sem, url))
            again = await agent._fetch_page(c, sem, url)
            both[0][0][0].price = 1  # each caller has its own offers: changing one doesn't change the others
            background = await agent._fetch_page(c, sem, url, patient=True)  # a background check opens it itself
            return both, again, background
    both, again, background = asyncio.run(go())
    assert len(calls) == 2
    assert both[1][0][0].price == again[0][0].price == background[0][0].price == 18999


def test_a_kept_page_is_opened_again_after_a_while(monkeypatch):
    calls = []
    monkeypatch.setattr(agent, "PAGE_REUSE_SECONDS", 0.05)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: calls.append(1) or httpx.Response(200, text=PAGE))) as c:
            await agent._fetch_page(c, asyncio.Semaphore(4), "https://shop.test/p/a56")
            await asyncio.sleep(0.1)
            await agent._fetch_page(c, asyncio.Semaphore(4), "https://shop.test/p/a56")
    asyncio.run(go())
    assert len(calls) == 2


def test_kept_pages_stay_under_their_memory_share(monkeypatch):
    monkeypatch.setattr(agent, "PAGE_REUSE_CHARS", 250)
    for i in range(5):
        agent._keep_page(f"https://shop.test/p/{i}", [], "x" * 100)
    assert list(agent._PAGES_KEPT) == ["https://shop.test/p/3", "https://shop.test/p/4"]


def test_a_slow_store_search_does_not_hold_back_the_first_results(monkeypatch):
    """With our price list's offers in hand, the big stores' own search gets FIRST_STORE_WAIT seconds; what it
    finds later is judged with the web's offers, not lost (and no extra judge call)."""
    _stock()
    prompts, partial = [], []
    _web_and_llm(monkeypatch, prompts)
    monkeypatch.setattr(agent, "FIRST_STORE_WAIT", 0.05)
    started = time.monotonic()

    async def slow_store_search(queries):
        await asyncio.sleep(0.5)
        return [Product("B.TECH", "Samsung Galaxy A56 5G 256GB", 18800, "https://btech.com/en/galaxy-a56.html")], {}
    monkeypatch.setattr(agent, "_store_search", slow_store_search)

    async def go():
        token = agent.PARTIAL.set(lambda d: partial.append(time.monotonic() - started))
        try:
            return await agent.run("سامسونج A56", plan={"action": "search", "request": "سامسونج A56", "simple": True,
                                                         "web_queries": ["Samsung Galaxy A56 price"]})
        finally:
            agent.PARTIAL.reset(token)
    out = asyncio.run(go())
    assert partial and partial[0] < 0.4  # the first results came before the store search ended
    assert len(prompts) == 2 and "[B.TECH]" not in prompts[0] and "[B.TECH]" in prompts[1]
    assert "B.TECH" in {r["store"] for r in out["results"]} and len(out["results"]) == 8


def test_a_slow_web_search_does_not_hold_back_the_planner(monkeypatch):
    monkeypatch.setattr(agent, "HITS_WAIT", 0.05)
    monkeypatch.setattr(websearch, "available", lambda: True)

    async def slow(client, words, **kw):
        await asyncio.sleep(1)
        return [{"url": "https://x.test", "title": "t"}]
    monkeypatch.setattr(websearch, "search", slow)
    t = time.monotonic()
    assert asyncio.run(agent.shopper_hits("ريلمي 12 برو")) == []
    assert time.monotonic() - t < 0.5


def test_answers_say_the_servers_memory_and_uptime():
    """The live check prints it: a search that runs the 512 MB server out of memory shows as a restart."""
    from app import main
    state = main.server_state()
    assert state["up_s"] >= 0 and state.get("rss_mb", 1) > 0


def test_a_page_every_caller_gave_up_on_is_stopped_not_parsed(monkeypatch):
    """Left running after the deadline, pages were still fetched and parsed while the search moved on (live
    2026-12-02: "pages" 30 s on the server's tenth of a CPU, health check missed, server restarted)."""
    parsed = []
    real = agent._parse_page
    monkeypatch.setattr(agent, "_parse_page", lambda url, r: parsed.append(url) or real(url, r))

    async def handler(request):
        await asyncio.sleep(0.3)
        return httpx.Response(200, text=PAGE)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            sem, url = asyncio.Semaphore(4), "https://shop.test/p/slow"
            got = await agent._within(0.05, [agent._fetch_page(c, sem, url), agent._fetch_page(c, sem, url)])
            await asyncio.sleep(0.5)
            return got
    got = asyncio.run(go())
    assert all(isinstance(g, TimeoutError) for g in got)
    assert parsed == [] and agent._PAGES_KEPT == {} and agent._PAGE_WAITERS == {}


def test_store_pages_are_parsed_a_few_at_a_time(monkeypatch):
    running, most = [0], [0]
    real = agent._parse_page

    def parse(url, r):
        running[0] += 1
        most[0] = max(most[0], running[0])
        time.sleep(0.05)
        running[0] -= 1
        return real(url, r)
    monkeypatch.setattr(agent, "_parse_page", parse)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=PAGE))) as c:
            sem = asyncio.Semaphore(20)
            await asyncio.gather(*(agent._fetch_page(c, sem, f"https://shop{i}.test/p/{i}") for i in range(8)))
    asyncio.run(go())
    assert most[0] <= agent.PARSE_PARALLEL


def _page(name: str, price: int) -> str:
    return ('<html><head><script type="application/ld+json">{"@type":"Product","name":"%s",'
            '"offers":{"@type":"Offer","price":"%d","priceCurrency":"EGP"}}</script></head><body>'
            '<h1>%s</h1><span>%d EGP</span></body></html>' % (name, price, name, price))


def test_each_offer_is_shown_as_soon_as_its_own_page_confirms_it(monkeypatch):
    """The checked offers used to come all together when the slowest page answered (live 2026-12-02: Samsung A56's
    Amazon and B.TECH offers judged at 18 s, on screen only with the answer at 65 s). Now each one is passed on as
    soon as its page confirmed it, and a page that came in time is checked even when others are still loading."""
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    monkeypatch.setattr(agent, "PAGE_REUSE_SECONDS", 0)
    delays = {"btech.com": 0.0, "www.amazon.eg": 0.5}

    async def fake_fetch(client, sem, url, timeout=0, even_slow=False, patient=False):
        key = url.split("/")[2]
        await asyncio.sleep(delays[key])
        html = _page("Samsung Galaxy A56", 18999 if key == "btech.com" else 19500)
        return agent._parse_page(url, httpx.Response(200, text=html, request=httpx.Request("GET", url)))
    monkeypatch.setattr(agent, "_fetch_page", fake_fetch)
    picks = [Product("Amazon.eg", "Samsung Galaxy A56", 19500, "https://www.amazon.eg/dp/B0DZHP3Q8M"),
             Product("B.TECH", "Samsung Galaxy A56", 18999, "https://btech.com/en/p/samsung-galaxy-a56-256gb-8gb")]
    seen: list[tuple[float, list[str]]] = []

    async def go():
        t = time.monotonic()
        out = await agent.checked_only(picks, on_checked=lambda done: seen.append(
            (time.monotonic() - t, [p.store for p in done])))
        return out, time.monotonic() - t
    (shown, unchecked, gone), took = asyncio.run(go())
    assert {p.store for p in shown} == {"Amazon.eg", "B.TECH"} and not unchecked and gone == 0
    assert [s for _, s in seen] == [["B.TECH"], ["B.TECH", "Amazon.eg"]]
    assert seen[0][0] < 0.3 < took  # B.TECH on screen before Amazon's page even arrived
    assert all(p.checked_at for p in shown)


def test_a_preview_never_shrinks_the_offers_on_screen():
    sent = []
    p = lambda n: Product("B.TECH", f"TV {n}", 1000 + n, f"https://btech.com/en/p/tv-{n}")

    def go():
        agent.SCREEN.set({"n": 0})
        token = agent.PARTIAL.set(sent.append)
        try:
            agent._preview([p(1), p(2)], {"request": "tv"}, "tv", "", "x")
            assert agent._preview([p(3)], {"request": "tv"}, "tv", "", "x") is False  # fewer: not sent
            agent._preview([p(1), p(2), p(3)], {"request": "tv"}, "tv", "", "x")
            agent._preview([p(4)], {"request": "tv"}, "tv", "", "x", grow=False)  # the round's own final word
        finally:
            agent.PARTIAL.reset(token)
    import contextvars
    contextvars.copy_context().run(go)
    assert [len(d["results"]) for d in sent] == [2, 3, 1]
