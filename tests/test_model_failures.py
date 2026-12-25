"""Fewer failed model requests on /admin (2026-12-19): 413 "too large" not asked again, z.ai one request at a time,
a provider that keeps saying "overloaded" rests longer each time."""
import asyncio
import time

import httpx

from app import llm


def _quiet(monkeypatch):
    monkeypatch.setattr(llm, "_COOLDOWN", {})
    monkeypatch.setattr(llm, "_SOFT", set())
    monkeypatch.setattr(llm, "PERSIST", False)
    monkeypatch.setattr(llm, "_save_state", lambda: None)
    monkeypatch.setattr(llm, "available", lambda: True)


def _ok(text='{"ok": 1}'):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


def test_model_that_refused_a_big_prompt_is_not_asked_again_for_one_as_big(monkeypatch):
    _quiet(monkeypatch)
    asked = []

    async def groq(client, model, prompt, on_text=None):
        asked.append(model)
        if len(prompt) > 10000:
            return httpx.Response(413, json={"error": {"message": "Request too large for model `openai/gpt-oss-120b` "
                                                       "on tokens per minute (TPM): Limit 8000, Requested 9500"}})
        return _ok()

    async def other(client, model, prompt, on_text=None):
        asked.append(model)
        return _ok()

    async def attempts(client):
        return [("groq", "openai/gpt-oss-120b", groq), ("nvidia", "meta/llama-3.3-70b-instruct", other)]
    monkeypatch.setattr(llm, "_attempts", attempts)
    monkeypatch.setattr(llm, "MAX_PARALLEL", 1)
    monkeypatch.setattr(llm, "_LAST_GOOD", [])
    big = "x" * 30000
    assert asyncio.run(llm.ask_json(big, step="judge", budget=5)) == {"ok": 1}
    assert asked == ["openai/gpt-oss-120b", "meta/llama-3.3-70b-instruct"]
    asked.clear()
    asyncio.run(llm.ask_json(big, step="judge", budget=5))
    assert asked == ["meta/llama-3.3-70b-instruct"]          # the 413 is not asked for again
    asked.clear()
    monkeypatch.setattr(llm, "_LAST_GOOD", [])  # (the last model that answered goes first otherwise)
    llm._RECENT.clear(); llm._SPEED.clear(); llm._FAILS.clear()  # (and so would the one that answers soonest)
    asyncio.run(llm.ask_json("small", step="judge", budget=5))
    assert asked[0] == "openai/gpt-oss-120b"                  # a small prompt still goes to it


def test_too_big_cap_uses_the_providers_own_count():
    r = httpx.Response(413, text="Limit 8000, Requested 10000")
    llm._note_too_big("m", 5000, r)
    assert llm._TOO_BIG["m"] == 4000
    assert not llm.too_big("m", 3900) and llm.too_big("m", 4000)


def test_one_at_a_time_model_not_asked_twice_at_once(monkeypatch):
    _quiet(monkeypatch)
    at_once, most = [0], [0]

    async def glm(client, model, prompt, on_text=None):
        at_once[0] += 1
        most[0] = max(most[0], at_once[0])
        await asyncio.sleep(0.2)
        at_once[0] -= 1
        return _ok()

    async def attempts(client):
        return [("zai", "glm-4.7-flash", glm)]
    monkeypatch.setattr(llm, "_attempts", attempts)

    async def many():
        return await asyncio.gather(*(llm.ask_json("page", step="read_page", budget=5) for _ in range(3)))
    assert asyncio.run(many()) == [{"ok": 1}] * 3
    assert most[0] == 1
    assert not any(llm._RUNNING.values())


def test_overloaded_again_and_again_rests_longer(monkeypatch):
    monkeypatch.setattr(llm, "_COOLDOWN", {})
    monkeypatch.setattr(llm, "_save_state", lambda: None)
    r = httpx.Response(503, json={"error": {"message": "The model is overloaded."}})
    waits = []
    for _ in range(6):
        llm._rest("gemma-4-26b-a4b-it", r)
        waits.append(llm._COOLDOWN["gemma-4-26b-a4b-it"] - time.time())
    assert waits[0] <= llm.OVERLOAD_SECONDS + 0.1
    assert waits[1] > waits[0] and waits[-1] <= llm.OVERLOAD_MAX + 0.1
    assert llm.hard_wait("gemma-4-26b-a4b-it") == 0  # still never "busy" for the shopper
