"""A shopper's connection drops mid-search and comes back (mahdy 2026-12-19, /admin "TypeError: Load failed" at
"ثانية واحدة، بحاول تاني..."): the search goes on on the server and the page picks it up from the line it stopped
at, instead of starting over or breaking."""
import asyncio
import json

from fastapi.testclient import TestClient

from app import agent, main


def _lines(text: str) -> list[dict]:
    return [json.loads(x) for x in text.splitlines() if x.strip() and '"ping"' not in x]


def _counting_turn(monkeypatch, wait: float = 0.0):
    calls = []

    async def fake_turn(turn, client=None, user=None):
        calls.append(turn.messages[-1].text)
        agent._progress("بدور في المتاجر...")
        await asyncio.sleep(wait)
        return {"action": "search", "request": "غسالة", "count": 1,
                "results": [{"title": "Fresh", "price": 15999, "store": "Jumia", "url": "u1"}]}
    monkeypatch.setattr(main, "_chat_turn", fake_turn)
    return calls


def test_the_same_run_id_again_follows_the_search_instead_of_starting_another(monkeypatch):
    calls = _counting_turn(monkeypatch)
    body = {"run_id": "1a" * 12, "messages": [{"role": "user", "text": "غسالة"}]}
    c = TestClient(main.app)
    first = _lines(c.post("/api/chat/stream", json=body).text)
    assert [e["type"] for e in first] == ["status", "done"] and [e["seq"] for e in first] == [0, 1]
    # the connection dropped after the status line: the page asks again for line 1 on, and gets the answer only
    again = _lines(c.post("/api/chat/stream?after=1", json=body).text)
    assert [e["type"] for e in again] == ["done"] and again[0]["data"]["count"] == 1
    assert calls == ["غسالة"]  # one search, not two


def test_a_dropped_connection_does_not_stop_the_search_and_the_rest_comes_after_reconnecting():
    async def go():
        gate = asyncio.Event()

        async def pump(run):
            run.push({"type": "status", "text": "بدور..."})
            await gate.wait()
            run.push({"type": "done", "data": {"count": 3}})
        run = main._start_run("2b" * 12, pump)
        stream = run.follow(0)
        first = json.loads(await stream.__anext__())
        await stream.aclose()  # the phone lost its signal
        assert first["seq"] == 0 and run.followers == 0
        gate.set()
        await asyncio.sleep(0.01)
        assert not run.task.cancelled() and run.ended_at is not None  # it finished meanwhile
        rest = [json.loads(x) async for x in main._RUNS["2b" * 12].follow(1)]
        return rest
    rest = asyncio.run(go())
    assert rest == [{"type": "done", "data": {"count": 3}, "seq": 1}]


def test_nobody_coming_back_stops_the_search(monkeypatch):
    monkeypatch.setattr(main, "RUN_ORPHAN_SECONDS", 0.05)

    async def go():
        async def pump(run):
            run.push({"type": "status", "text": "بدور..."})
            await asyncio.sleep(10)
        run = main._start_run("3c" * 12, pump)
        stream = run.follow(0)
        await stream.__anext__()
        await stream.aclose()
        await asyncio.sleep(0.2)
        return run
    run = asyncio.run(go())
    assert run.task.cancelled() and run.ended_at is not None


def test_coming_back_in_time_keeps_it_going(monkeypatch):
    monkeypatch.setattr(main, "RUN_ORPHAN_SECONDS", 0.1)

    async def go():
        async def pump(run):
            run.push({"type": "status", "text": "بدور..."})
            await asyncio.sleep(0.3)
            run.push({"type": "done", "data": {}})
        run = main._start_run("4d" * 12, pump)
        stream = run.follow(0)
        await stream.__anext__()
        await stream.aclose()
        await asyncio.sleep(0.05)
        return [json.loads(x)["type"] async for x in run.follow(1) if '"ping"' not in x]
    assert asyncio.run(go()) == ["done"]


def test_the_page_can_stop_a_search_it_dropped():
    async def go():
        import httpx

        async def pump(run):
            await asyncio.sleep(10)
        run = main._start_run("5e" * 12, pump)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
            r = await c.post("/api/chat/stop", json={"run_id": "5e" * 12})
        await asyncio.sleep(0.01)
        return r.status_code, run
    status, run = asyncio.run(go())
    assert status == 204 and run.task.cancelled()
    assert TestClient(main.app).post("/api/chat/stop", json={"run_id": "ff"}).status_code == 204  # unknown: fine


def test_old_finished_runs_are_forgotten(monkeypatch):
    old = main._Run("6f" * 12)
    old.ended_at = 1.0
    main._RUNS["6f" * 12] = old

    async def go():
        async def pump(run):
            run.push({"type": "done", "data": {}})
        main._start_run("", pump)
        await asyncio.sleep(0.01)
    asyncio.run(go())
    assert "6f" * 12 not in main._RUNS


def test_a_search_the_server_lost_starts_again_from_its_first_line(monkeypatch):
    """The server restarted while the shopper was offline: asking to continue from line 5 gets the new search whole,
    marked new so the page doesn't skip its first lines."""
    _counting_turn(monkeypatch)
    r = TestClient(main.app).post("/api/chat/stream?after=5", json={"run_id": "7a" * 12,
                                                                   "messages": [{"role": "user", "text": "غسالة"}]})
    assert r.headers["x-run"] == "new" and [e["seq"] for e in _lines(r.text)] == [0, 1]
    again = TestClient(main.app).post("/api/chat/stream?after=1", json={"run_id": "7a" * 12,
                                                                       "messages": [{"role": "user", "text": "غسالة"}]})
    assert again.headers["x-run"] == "same"
