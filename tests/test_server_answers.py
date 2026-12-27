"""The server keeps answering (Render's health check gives 5 s) while a search reads big store pages."""
import asyncio
import threading
import time

import httpx

from app import agent, fetchers, main


def test_health_and_home_page_answer_on_the_event_loop():
    # async endpoints: never queued behind busy worker threads
    import inspect
    assert inspect.iscoroutinefunction(main.health) and inspect.iscoroutinefunction(main.index)


def test_store_pages_are_read_off_the_event_loop(monkeypatch):
    async def allowed(client, url):
        return True
    monkeypatch.setattr(agent.fetchers, "robots_allows", allowed)
    where = []
    slow = agent.extract_products

    def heavy(html, store, url):  # a big page on a slow CPU
        where.append(threading.current_thread() is threading.main_thread())
        time.sleep(0.6)
        return slow(html, store, url)
    monkeypatch.setattr(agent, "extract_products", heavy)
    page = "<html><body>" + "<div>x</div>" * 1000 + "</body></html>"

    async def go():
        lags = []

        async def ping():  # what /health needs: the loop free every few moments
            while True:
                t = time.monotonic()
                await asyncio.sleep(0.05)
                lags.append(time.monotonic() - t - 0.05)
        pinger = asyncio.create_task(ping())
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page))) as c:
            await asyncio.gather(*(agent._fetch_page(c, asyncio.Semaphore(4), f"https://shop{i}.example/p/{i}")
                                   for i in range(4)))
        pinger.cancel()
        return lags
    lags = asyncio.run(go())
    assert where and not any(where)  # parsed in worker threads
    assert max(lags) < 0.4  # the loop was never held for a page's parsing


def test_huge_pages_are_cut():
    r = httpx.Response(200, text="<html>" + "a" * (agent.MAX_PAGE_CHARS + 10), request=httpx.Request("GET", "https://x.example/p/1"))
    _, html = agent._parse_page("https://x.example/p/1", r)
    assert len(html) == agent.MAX_PAGE_CHARS

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda req: httpx.Response(200, text="b" * (fetchers.MAX_TEXT_CHARS + 5)))) as c:
            return await fetchers._jina(c, "https://x.example/p/1")
    assert len(asyncio.run(go())) == fetchers.MAX_TEXT_CHARS


def test_page_text_stays_fast_on_broken_pages():
    from app import extract, utils
    n = 200_000
    broken = ["<" * n, "<div " * (n // 5), "<script>" * (n // 8), "](https://a.b/" + "c" * n, "[" * n, "![" * (n // 2),
              '<a href="x">' * (n // 12), "<h1>" * (n // 4)]
    for page in broken:
        t = time.monotonic()
        agent._page_text(page, ["Toshiba"], 3000, "https://www.amazon.eg/dp/x")
        extract._visible_text(page)
        extract.read_text_copy(page, "Toshiba")
        extract.page_title(page)
        list(utils.script_bodies(page))
        assert time.monotonic() - t < 2, page[:20]


def test_linear_helpers_match_the_old_patterns():
    from app import utils
    html = '<p>a</p><SCRIPT type="x">var s = "<b>";</script><style>b{}</style><h1 class="t">Name <b>X</b></h1><script>open'
    assert utils.drop_blocks(html) == "<p>a</p>  <h1 class=\"t\">Name <b>X</b></h1> "
    assert utils.strip_tags("<p>a</p><b>b</b>") == " a  b "
    assert utils.first_block(html, "h1").group(1) == "Name <b>X</b>"
    assert list(utils.script_bodies(html)) == ['var s = "<b>";', "open"]


def test_the_server_starts_without_waiting_for_the_database(monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(main.agent.llm, "load_reported", lambda: time.sleep(3))
    t = time.monotonic()
    with TestClient(main.app) as c:
        assert c.get("/health").json() == {"ok": True}
        assert time.monotonic() - t < 2


def test_a_query_stuck_ahead_never_holds_the_event_loop():
    from app import db
    db._db._lock.acquire()  # another thread's query hangs with the connection
    try:
        async def go():
            t = time.monotonic()
            try:
                db.cached_search("x", 60)
            except TimeoutError:
                pass
            return time.monotonic() - t
        assert asyncio.run(go()) < db.LOOP_LOCK_WAIT + 0.5
    finally:
        db._db._lock.release()


def test_the_deals_page_is_made_quickly():
    from app import deals as deals_mod
    titles = ["Samsung Galaxy A56 5G 256GB", "Toshiba Refrigerator No Frost 16 ft", "Fabyo Men Winter Jacket",
              "LG Smart TV 55 inch 4K", "Anker Soundcore Q20i Headphones", "Nivea Body Lotion 400ml"]
    rows = [{"title": f"{titles[i % len(titles)]} {i}", "store": "Amazon.eg", "url": f"https://www.amazon.eg/dp/B{i}",
             "image": "", "price": 1000 + i, "was": 2000 + i, "pct": 40, "kind": "drop", "category": "phones",
             "checked_at": 0, "hist": [], "real": True, "brand": None, "kind_ar": None} for i in range(300)]
    t = time.monotonic()
    page = main._deals_html({"checked_at": time.time(), "deals": rows}, "https://x.example")
    assert time.monotonic() - t < 3 and "Toshiba" in page
    assert deals_mod.facets(rows[:1])[0]["brand_name"] == "Samsung"


def test_a_held_loop_is_logged_from_a_python_thread_not_faulthandler(monkeypatch, caplog):
    # faulthandler.dump_traceback_later walked running threads' frames from a C thread: segfaults (status 139)
    import inspect
    assert "dump_traceback_later" not in inspect.getsource(main._watch_event_loop)
    monkeypatch.setattr(main, "LOOP_DUMP_AFTER", 0.5)

    async def go():
        watch = asyncio.create_task(main._watch_event_loop())
        await asyncio.sleep(0.1)
        time.sleep(2.5)  # the loop held
        watch.cancel()
    with caplog.at_level("WARNING", logger="uvicorn.error"):
        asyncio.run(go())
    assert any("event loop held" in r.getMessage() and "test_server_answers" in r.getMessage() for r in caplog.records)


def test_background_work_waits_while_memory_is_near_the_limit(monkeypatch):
    from app import llm, utils
    seen = iter([500.0, 500.0, 300.0, 300.0])
    monkeypatch.setattr(utils, "rss_mb", lambda: next(seen, 300.0))
    monkeypatch.setattr(utils, "give_back_memory", lambda: None)
    monkeypatch.setattr(llm, "MEMORY_SOFT_MB", 400.0)

    async def go():
        token = llm.background()
        try:
            t = time.monotonic()
            await llm.shopper_first()
            return time.monotonic() - t
        finally:
            llm.background_end(token)
    assert 0.9 < asyncio.run(go()) < 5  # waited until memory came back

    async def shopper():  # a shopper's own work never waits for memory
        t = time.monotonic()
        await llm.shopper_first()
        return time.monotonic() - t
    monkeypatch.setattr(utils, "rss_mb", lambda: 999.0)
    assert asyncio.run(shopper()) < 0.5
    assert utils.rss_mb.__module__  # (real rss_mb reads /proc on Linux)


def test_background_store_pages_held_in_memory_a_few_at_a_time(monkeypatch):
    # the price pages job downloaded 25 pages together that waited for 2 parse slots, all in memory: Render ran out
    # of its 512 MB as the job began (2026-12-27 00:01 UTC). Background pages now take a slot from download to parsed.
    import asyncio
    import httpx
    from app import agent, llm, fetchers

    live, top = [0], [0]

    async def fake_get(client, url, host, timeout=0):
        live[0] += 1
        top[0] = max(top[0], live[0])
        await asyncio.sleep(0.02)
        return httpx.Response(200, text="<html></html>", request=httpx.Request("GET", url))

    def fake_parse(url, r):
        live[0] -= 1
        return [], ""

    async def allowed(client, url):
        return True
    monkeypatch.setattr(agent, "_get_page", fake_get)
    monkeypatch.setattr(agent, "_parse_page", fake_parse)
    monkeypatch.setattr(fetchers, "robots_allows", allowed)

    async def run(background):
        token = llm.background() if background else None
        try:
            sem = asyncio.Semaphore(25)
            async with httpx.AsyncClient() as c:
                await asyncio.gather(*[agent._open_page(c, sem, f"https://shop{i}.example/p", patient=True)
                                       for i in range(20)])
        finally:
            if token:
                llm.background_end(token)
    asyncio.run(run(True))
    assert top[0] <= agent.BACKGROUND_PAGES_AT_ONCE
    top[0] = 0
    asyncio.run(run(False))
    assert top[0] > agent.BACKGROUND_PAGES_AT_ONCE  # a shopper's pages don't wait for those slots


def test_near_the_memory_limit_the_log_says_what_runs(monkeypatch, caplog):
    # out-of-memory restarts left nothing in the log about their cause (2026-12-22..27)
    monkeypatch.setattr(main, "rss_mb", lambda: 450.0)
    monkeypatch.setattr(main, "MEMORY_NOTE_EVERY", 0)
    monkeypatch.setattr(main, "_JOB_STARTED", {"deals": time.time() - 500, "pages": time.time() - 5})

    async def go():
        watch = asyncio.create_task(main._watch_event_loop())
        await asyncio.sleep(1.5)
        watch.cancel()
    with caplog.at_level("WARNING", logger="uvicorn.error"):
        asyncio.run(go())
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("memory 450 MB")]
    assert len(said) >= 1 and "last job pages" in said[0]


def test_freed_memory_is_given_back_before_the_limit(monkeypatch):
    trims = []
    monkeypatch.setattr(main, "MEMORY_TRIM_EVERY", 0)  # (the watcher thread may have trimmed in an earlier test)
    monkeypatch.setattr(main, "trim_memory", lambda: trims.append(1))

    async def go():
        watch = asyncio.create_task(main._watch_event_loop())
        await asyncio.sleep(1.6)
        watch.cancel()
    monkeypatch.setattr(main, "rss_mb", lambda: main.MEMORY_TRIM_MB - 1)
    asyncio.run(go())
    assert not trims
    monkeypatch.setattr(main, "rss_mb", lambda: main.MEMORY_TRIM_MB + 1)
    asyncio.run(go())
    assert trims
