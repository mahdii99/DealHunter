"""Spending the free LLM and web-search quotas only where they change what the shopper sees: one search for visitors
asking the same thing at once, no hedged calls for background work, hedges never on the small daily quotas, and a
day-long web-search cache (empty answers kept shorter)."""
import asyncio
import time

import httpx
import pytest

from app import agent, llm, main, websearch


# ---- one search for the same request asked at the same moment ----

def _slow_run(monkeypatch, runs: list, wait: float = 0.2, fail_first: bool = False):
    async def fake_run(q, plan=None, budget_text=None):
        runs.append(q)
        agent._progress("بقارن العروض")
        agent._partial({"results": [{"title": "early"}]})
        await asyncio.sleep(wait)
        if fail_first and len(runs) == 1:
            raise asyncio.CancelledError
        return {"results": [{"url": "https://shop.eg/p/1", "price": 999, "title": "Kettle", "store": "S"}],
                "mode": "rules", "steered": []}
    monkeypatch.setattr(main, "DEMO", False)
    monkeypatch.setattr(agent, "run", fake_run)


def test_visitors_asking_the_same_thing_at_once_share_one_search(monkeypatch):
    runs, seen = [], {1: [], 2: []}
    _slow_run(monkeypatch, runs)

    async def visitor(n: int, delay: float):
        await asyncio.sleep(delay)
        agent.PROGRESS.set(lambda text: seen[n].append(("status", text)))
        agent.PARTIAL.set(lambda data: seen[n].append(("partial", data)))
        return await main._search("غلاية كهربا توشيبا")

    async def go():
        return await asyncio.gather(visitor(1, 0), visitor(2, 0.05), main._search("غسالة شارب"))

    first, second, other = asyncio.run(go())
    assert sorted(runs) == ["غسالة شارب", "غلاية كهربا توشيبا"]  # the same request searched once
    assert first["results"] == second["results"] and other["results"]
    second["results"].append({"title": "x"})  # each visitor gets their own copy (the chat adds to it)
    assert len(first["results"]) == 1
    assert ("status", "بقارن العروض") in seen[2] and ("partial", {"results": [{"title": "early"}]}) in seen[2]
    assert main._FLIGHTS == {}


def test_when_the_first_visitor_leaves_the_others_search_themselves(monkeypatch):
    runs = []
    _slow_run(monkeypatch, runs, fail_first=True)

    async def go():
        first = asyncio.ensure_future(main._search("غلاية"))
        await asyncio.sleep(0.05)
        second = asyncio.ensure_future(main._search("غلاية"))
        with pytest.raises(asyncio.CancelledError):
            await first
        return await second

    assert asyncio.run(go())["results"] and runs == ["غلاية", "غلاية"]


def test_a_shopper_who_adds_to_their_request_stops_waiting_for_the_other_search(monkeypatch):
    runs = []
    _slow_run(monkeypatch, runs, wait=0.3)

    async def go():
        first = asyncio.ensure_future(main._search("غسالة توشيبا"))
        await asyncio.sleep(0.05)
        steer = agent.Steer()
        agent.STEER.set(steer)
        second = asyncio.ensure_future(main._search("غسالة توشيبا"))
        await asyncio.sleep(0.05)
        steer.add("11 كيلو", {"request": "غسالة توشيبا 11 كيلو"})
        await asyncio.gather(first, second)

    asyncio.run(go())
    assert runs == ["غسالة توشيبا", "غسالة توشيبا"]  # the second one searched its own (now different) request


# ---- hedged calls ----

@pytest.fixture
def _models(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    for k in ("OPENROUTER_API_KEY", "MISTRAL_API_KEY", "NVIDIA_API_KEY", "CLOUDFLARE_API_KEY", "CEREBRAS_API_KEY",
              "GROQ_MODEL", "GEMINI_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "k")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    for book in (llm._MODEL_CACHE, llm._COOLDOWN, llm._SLOW_COUNT, llm._SLOW_AT, llm._SOFT):
        book.clear()
    llm._LAST_GOOD.clear()
    monkeypatch.setattr(llm, "HEDGE_MIN", 0.1)
    monkeypatch.setattr(llm, "HEDGE_SHARE", 0.01)
    lists = {"groq": ["openai/gpt-oss-120b", "llama-3.3-70b-versatile"], "gemini": ["gemini-flash-latest"]}

    async def fake_list(client, provider):
        return lists.get(provider, [])
    monkeypatch.setattr(llm, "_list_models", fake_list)
    used, slow = [], {}

    async def answer(client, model, prompt, on_text=None):
        used.append(model)
        await asyncio.sleep(slow.get(model, 0))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": "%s"}' % model}}],
                                         "candidates": [{"content": {"parts": [{"text": '{"ok": "%s"}' % model}]}}]})
    monkeypatch.setattr(llm, "_caller", lambda p: answer)
    monkeypatch.setattr(llm, "_groq", answer)
    monkeypatch.setattr(llm, "_gemini", answer)
    yield used, slow
    for book in (llm._COOLDOWN, llm._SLOW_COUNT, llm._SLOW_AT, llm._SOFT):
        book.clear()
    llm._LAST_GOOD.clear()


def test_background_work_asks_one_model_at_a_time(_models):
    used, slow = _models
    slow["openai/gpt-oss-120b"] = 0.5

    async def go():
        token = llm.background()
        try:
            return await llm.ask_json("x", prefer="strong", timeout=5, budget=10)
        finally:
            llm.background_end(token)
    assert asyncio.run(go()) == {"ok": "openai/gpt-oss-120b"} and used == ["openai/gpt-oss-120b"]


def test_a_hedge_never_spends_a_small_daily_quota(_models):
    used, slow = _models
    assert llm.scarce("gemini", "gemini-flash-latest") and not llm.scarce("groq", "openai/gpt-oss-120b")
    slow.update({"openai/gpt-oss-120b": 0.6, "llama-3.3-70b-versatile": 0.6})
    t = time.monotonic()
    got = asyncio.run(llm.ask_json("x", prefer="strong", timeout=5, budget=10))
    assert got["ok"] in ("openai/gpt-oss-120b", "llama-3.3-70b-versatile") and time.monotonic() - t < 1.5
    assert "gemini-flash-latest" not in used  # the 20-a-day model waits for a real failure, not a slow answer


def test_a_hedge_goes_to_another_provider_than_the_slow_one(_models, monkeypatch):
    # live 2026-12-10 at night: a judge hedged from one slow Gemini flash-lite to the next, all out of time, while
    # other providers were never asked; a slow model is mostly its provider being overloaded
    used, slow = _models
    lites = ["gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-3.1-flash-lite"]
    lists = {"groq": ["llama-3.3-70b-versatile"], "gemini": lites}

    async def fake_list(client, provider):
        return lists.get(provider, [])
    monkeypatch.setattr(llm, "_list_models", fake_list)
    assert not any(llm.scarce("gemini", m) for m in lites)
    slow.update({m: 3 for m in lites})
    t = time.monotonic()
    got = asyncio.run(llm.ask_json("x", prefer="strong", timeout=5, budget=10))
    assert got == {"ok": "llama-3.3-70b-versatile"} and time.monotonic() - t < 1.5
    assert used[0] in lites and used[1] == "llama-3.3-70b-versatile"


def test_a_small_quota_model_still_answers_when_the_others_fail(_models, monkeypatch):
    used, _ = _models

    async def answer(client, model, prompt, on_text=None):
        used.append(model)
        if "gemini" in model:
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"ok": "g"}'}]}}]})
        return httpx.Response(429, json={"error": "rate limit"})
    monkeypatch.setattr(llm, "_caller", lambda p: answer)
    monkeypatch.setattr(llm, "_groq", answer)
    monkeypatch.setattr(llm, "_gemini", answer)
    assert asyncio.run(llm.ask_json("x", prefer="strong", timeout=5, budget=10)) == {"ok": "g"}


# ---- web-search cache ----

def test_search_links_are_kept_a_day_but_empty_answers_only_half(monkeypatch):
    assert websearch.CACHE_TTL == 24 * 3600 and websearch.EMPTY_TTL == 12 * 3600
    websearch._CACHE.update({"full": (time.time() - 20 * 3600, [{"url": "https://shop.eg/p/1"}]),
                             "empty": (time.time() - 13 * 3600, [])})
    assert websearch._cached("full") == [{"url": "https://shop.eg/p/1"}]
    monkeypatch.setattr(websearch, "PERSIST", False)
    assert websearch._cached("empty") is None
