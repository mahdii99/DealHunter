"""Amazon turns the server's address away in waves (live 2026-12-10: the evening price-list runs got a 503 for every
category, product pages a robot check, and 20 minutes later the same pages opened for our crawler name). A page
refused with "come back later" is asked once more after a pause, and a store that refused a whole run is read again
by the server's clock an hour later, not only at the next twice-a-day run. Never past a robot check: only later."""
import asyncio
import time

import httpx
import pytest

from app import agent, catalog, db, llm
from tests.test_catalog import AMAZON

CHALLENGE = ("<html><head><title>Amazon.eg</title></head><body><form action='/errors/validateCaptcha'>"
             "Type the characters you see in this image</form></body></html>")
PAGE = ('<html><script type="application/ld+json">{"@type":"Product","name":"Phone X","offers":{"@type":"Offer",'
        '"price":"100","priceCurrency":"EGP"}}</script></html>')


@pytest.fixture(autouse=True)
def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    async def allowed(client, url):
        return True
    monkeypatch.setattr(catalog.fetchers, "robots_allows", allowed)
    monkeypatch.setattr(catalog, "PAUSE", 0)
    monkeypatch.setattr(catalog, "REFUSED_WAITS", (0.0, 0.0))
    monkeypatch.setattr(catalog, "REFUSED", {})
    monkeypatch.setattr(agent, "REFUSED_RETRY_WAIT", 0)
    agent._HOSTS.clear()
    yield
    agent._HOSTS.clear()
    db.close()


def _scrape(handler, stores=("amazon.eg",), categories=("phones", "tvs")):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return asyncio.run(catalog.scrape(list(stores), list(categories), pages=1, client=client))


def test_a_category_page_refused_once_is_read_after_a_pause():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(503, text=CHALLENGE) if len(calls) == 1 else httpx.Response(200, text=AMAZON)
    report = _scrape(handler, categories=("phones",))
    assert report["amazon.eg phones"]["products"] == 2 and "error" not in report["amazon.eg phones"]
    assert len(calls) == 2 and catalog.REFUSED == {}


def test_a_store_refusing_the_whole_run_is_left_alone_and_asked_again_later():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(503, text=CHALLENGE)
    report = _scrape(handler)
    assert report["amazon.eg phones"]["error"] == "HTTP 503"
    assert report["amazon.eg tvs"]["error"].startswith("not asked")  # (the old way: every category, 0.2 s apart)
    assert len(calls) == 1 + len(catalog.REFUSED_WAITS)
    assert catalog.REFUSED["amazon.eg"]["tries"] == 1
    now = time.time()
    assert catalog.retry_due(now + 1800) == [] and catalog.retry_due(now + 3700) == ["amazon.eg"]
    _scrape(handler)  # refused again: twice the wait
    assert catalog.REFUSED["amazon.eg"]["tries"] == 2 and catalog.retry_due(time.time() + 3700) == []
    report = _scrape(lambda r: httpx.Response(200, text=AMAZON))  # it opens again: nothing left to retry
    assert report["amazon.eg phones"]["products"] == 2 and catalog.REFUSED == {}


def test_a_403_is_not_asked_again():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(403, text="Just a moment...")
    report = _scrape(handler, stores=("jumia.com.eg",), categories=("phones",))
    assert report["jumia.com.eg phones"]["error"] == "HTTP 403" and len(calls) == 1 and catalog.REFUSED == {}


def test_the_server_clock_reads_a_refused_store_again_when_due(monkeypatch):
    from app import main
    now = time.time()
    monkeypatch.setattr(main, "_JOB_STARTED", {})
    fresh = {"prices": now - 3600, "deals": now - 3600, "pages": now - 3600, "watches": None}
    assert main.clock_due(fresh, now) == []
    catalog.REFUSED["amazon.eg"] = {"at": now - 2 * 3600, "tries": 1}
    assert main.clock_due(fresh, now) == ["stores"]
    late = {**fresh, "prices": now - 20 * 3600}
    assert main.clock_due(late, now) == ["prices"]  # the whole price list is due anyway: it reads the store too
    asked = []

    async def scrape(stores, *a, **k):
        asked.append(stores)
        catalog.REFUSED.pop("amazon.eg")
        return {"amazon.eg phones": {"products": 5, "seconds": 1.0}}
    monkeypatch.setattr(catalog, "scrape", scrape)
    asyncio.run(main._clock_stores())
    assert asked == [["amazon.eg"]] and main.clock_due(fresh, now) == []


def _open(handler, url="https://www.amazon.eg/dp/B0TEST", timeout=0):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await agent._get_page(c, url, agent._host(url), timeout)
    return asyncio.run(go())


def test_a_product_page_refused_by_both_names_is_asked_once_more_after_a_pause():
    agents = []

    def handler(request):
        agents.append(request.headers["user-agent"])
        return httpx.Response(503, text=CHALLENGE) if len(agents) <= 2 else httpx.Response(200, text=PAGE)
    r = _open(handler, timeout=13)
    assert r.status_code == 200 and len(agents) == 3 and agents[2] == catalog.BOT_HEADERS["User-Agent"]
    assert agent._host("https://www.amazon.eg/")["refused_then_opened"] == 1


def test_no_second_ask_when_the_page_has_no_time_left_or_was_a_403():
    agents = []

    def handler(request):
        agents.append(1)
        return httpx.Response(503, text=CHALLENGE)
    assert _open(handler, timeout=3).status_code == 503 and len(agents) == 2  # (7 s pages: no room for a pause)
    agents.clear()
    assert _open(lambda r: (agents.append(1), httpx.Response(403, text="no"))[1], "https://shop.test/p/1",
                 timeout=13).status_code == 403
    assert len(agents) == 2  # browser-like, then our crawler name: a 403 is no "come back later"
