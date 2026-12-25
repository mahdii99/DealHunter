"""Who is asked first for a shopper's step: models that really answer today, not the order of their names
(mahdy 2026-12-25: searches answered "try again in a minute" while /admin showed many models with quota left)."""
import asyncio

import httpx

from app import llm


def _ok(content='{"ok": 1}'):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def _setup(monkeypatch):
    monkeypatch.setattr(llm, "_COOLDOWN", {})
    monkeypatch.setattr(llm, "_SOFT", set())
    monkeypatch.setattr(llm, "_save_state", lambda: None)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "_LAST_GOOD", [])


def _day(model, answers, fails):
    day = llm.quota_day(model)
    llm._DAY[(day, model, "judge")] = [answers, 0]
    if fails:
        llm._FAILS[(day, model)] = {"503": fails}


def test_failing_models_go_after_the_ones_that_answer(monkeypatch):
    _setup(monkeypatch)
    monkeypatch.setattr(llm, "MAX_PARALLEL", 1)
    asked = []

    async def call(client, model, prompt, on_text=None):
        asked.append(model)
        return _ok()

    async def attempts(client):
        return [("cloudflare", "@cf/openai/gpt-oss-120b", call), ("groq", "openai/gpt-oss-20b", call),
                ("compat", "gemini-flash-latest", call), ("compat", "gemini-3.1-flash-lite", call)]
    monkeypatch.setattr(llm, "_attempts", attempts)
    monkeypatch.setattr(llm, "strong", lambda m, p="": "120b" in m or m.startswith("gemini"))
    _day("gemini-flash-latest", 2, 21)       # (mahdy's /admin, 2026-12-25)
    _day("@cf/openai/gpt-oss-120b", 1, 9)
    _day("gemini-3.1-flash-lite", 10, 0)
    _day("openai/gpt-oss-20b", 50, 0)
    asyncio.run(llm.ask_json("p", step="judge", prefer="strong", budget=5))
    assert asked == ["gemini-3.1-flash-lite"]  # the healthy strong one, not the first strong name
    assert llm.sick("gemini-flash-latest") and not llm.sick("gemini-3.1-flash-lite")


def test_big_healthy_model_judges_before_failing_strong_ones(monkeypatch):
    _setup(monkeypatch)
    monkeypatch.setattr(llm, "MAX_PARALLEL", 1)
    asked = []

    async def call(client, model, prompt, on_text=None):
        asked.append(model)
        return _ok()

    async def attempts(client):
        return [("cloudflare", "@cf/openai/gpt-oss-120b", call), ("groq", "llama-3.1-8b-instant", call),
                ("groq", "openai/gpt-oss-20b", call)]
    monkeypatch.setattr(llm, "_attempts", attempts)
    _day("@cf/openai/gpt-oss-120b", 0, 12)
    asyncio.run(llm.ask_json("p", step="judge", prefer="strong", budget=5))
    assert asked == ["openai/gpt-oss-20b"]  # big and answering, before the small one too
    assert llm.capable("openai/gpt-oss-20b") and not llm.capable("llama-3.1-8b-instant")


def test_last_seconds_rescue_asks_a_fast_model_while_slow_ones_hold_every_slot(monkeypatch):
    _setup(monkeypatch)
    monkeypatch.setattr(llm, "MAX_PARALLEL", 1)
    monkeypatch.setattr(llm, "RESCUE_LEFT", 1.5)
    monkeypatch.setattr(llm, "RESCUE_AFTER", 0.5)
    asked = []

    async def hangs(client, model, prompt, on_text=None):
        asked.append(model)
        await asyncio.sleep(5)
        return _ok()

    async def fast(client, model, prompt, on_text=None):
        asked.append(model)
        return _ok('{"fast": 1}')

    async def attempts(client):
        return [("groq", "slow-strong-120b", hangs), ("groq", "quick-model-70b", fast)]
    monkeypatch.setattr(llm, "_attempts", attempts)
    llm._SPEED[("slow-strong-120b", "judge")] = 0.1  # (asked first: it usually answers at once)
    llm._SPEED[("quick-model-70b", "judge")] = 0.2
    got = asyncio.run(llm.ask_json("p", step="judge", prefer="strong", timeout=10, budget=2.5))
    assert got == {"fast": 1} and asked == ["slow-strong-120b", "quick-model-70b"]


def test_answers_and_failures_remembered_with_speed(monkeypatch):
    llm._note_outcome("m", True, 2.0, "judge")
    llm._note_outcome("m", True, 4.0, "judge")
    assert 2.0 < llm.speed("x", "m", "judge") < 4.0
    assert llm.speed("x", "m", "plan") == llm.speed("x", "m", "judge")  # (another step: what it showed elsewhere)
    for _ in range(4):
        llm._note_outcome("m", False)
    assert llm.health("m")[0] < 0.5
