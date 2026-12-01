"""'Every model is busy' only when the providers themselves say no (429/503, daily quota used, not allowed): a model
that was merely slow, or beaten by a faster one, can still answer and never makes the shopper wait for nothing."""
import asyncio
import time

import httpx
import pytest

from app import llm


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    for k in ("GEMINI_API_KEY", "OPENROUTER_API_KEY", "MISTRAL_API_KEY", "NVIDIA_API_KEY", "CLOUDFLARE_API_KEY",
              "CEREBRAS_API_KEY", "GROQ_MODEL", "GEMINI_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "k")
    for book in (llm._MODEL_CACHE, llm._COOLDOWN, llm._SLOW_COUNT, llm._SLOW_AT, llm._SOFT):
        book.clear()
    llm._LAST_GOOD.clear()

    async def fake_list(client, provider):
        return {"groq": ["openai/gpt-oss-120b", "llama-3.3-70b-versatile"]}.get(provider, [])
    monkeypatch.setattr(llm, "_list_models", fake_list)
    yield
    for book in (llm._COOLDOWN, llm._SLOW_COUNT, llm._SLOW_AT, llm._SOFT):
        book.clear()
    llm._LAST_GOOD.clear()


def _answers(monkeypatch, slow: dict[str, float] = {}, status: dict[str, int] = {}):
    used = []

    async def answer(client, model, prompt, on_text=None):
        used.append(model)
        await asyncio.sleep(slow.get(model, 0))
        code = status.get(model, 200)
        return httpx.Response(code, json={"choices": [{"message": {"content": '{"ok": "%s"}' % model}}]}
                              if code == 200 else {"error": "rate limit"})
    monkeypatch.setattr(llm, "_caller", lambda p: answer)
    monkeypatch.setattr(llm, "_groq", answer)
    return used


def test_slow_models_are_not_busy_for_the_shopper():
    for m in ("openai/gpt-oss-120b", "llama-3.3-70b-versatile"):
        llm._rest(m, slow=True)  # both timed out in the last search
    assert asyncio.run(llm.free_in()) == 0  # the normal search, not the "every model is busy" answer
    llm._rest("openai/gpt-oss-120b", httpx.Response(429, json={"error": "rate limit"}))
    assert asyncio.run(llm.free_in()) == 0  # the other one can still answer
    llm._rest("llama-3.3-70b-versatile", httpx.Response(429, json={"error": "rate limit"}))
    assert asyncio.run(llm.free_in()) > 30  # now the providers themselves said no


def test_a_slow_resting_model_still_answers_when_nothing_else_can(monkeypatch):
    used = _answers(monkeypatch)
    llm._rest("openai/gpt-oss-120b", slow=True)
    llm._rest("llama-3.3-70b-versatile", httpx.Response(429, json={"error": "rate limit"}))
    assert asyncio.run(llm.ask_json("x", prefer="strong", budget=10)) == {"ok": "openai/gpt-oss-120b"}
    assert used == ["openai/gpt-oss-120b"]


def test_model_beaten_by_a_faster_one_is_not_put_to_rest(monkeypatch):
    _answers(monkeypatch, slow={"openai/gpt-oss-120b": 5})
    monkeypatch.setattr(llm, "HEDGE_MIN", 0.2)
    monkeypatch.setattr(llm, "HEDGE_SHARE", 0.01)
    assert asyncio.run(llm.ask_json("x", prefer="strong", timeout=10, budget=20)) == {"ok": "llama-3.3-70b-versatile"}
    assert llm._COOLDOWN.get("openai/gpt-oss-120b", 0) <= time.time()  # asked first next time again


def test_slow_streak_is_capped_and_forgotten(monkeypatch):
    m = "openai/gpt-oss-120b"
    for _ in range(8):
        llm._rest(m, slow=True)
    assert llm._COOLDOWN[m] - time.time() <= llm.SLOW_MAX + 1  # never an hour
    llm._SLOW_AT[m] = time.time() - llm.SLOW_FORGET - 1  # its last timeout was long ago
    llm._rest(m, slow=True)
    assert llm._COOLDOWN[m] - time.time() <= llm.COOLDOWN_SECONDS + 1


def test_provider_refusal_after_a_slow_rest_is_hard_again():
    m = "openai/gpt-oss-120b"
    llm._rest(m, slow=True)
    assert llm.hard_wait(m) == 0
    llm._rest(m, httpx.Response(429, text="Rate limit reached on requests per day (RPD)"))
    assert llm.hard_wait(m) > 600


def test_gemini_omni_models_are_not_picked():
    got = llm._pick(["gemini-flash-lite-latest", "gemini-flash-latest", "gemini-omni-1.2-flash", "gemini-2.5-flash"],
                    llm.GEMINI_PREFERRED, None, "gemini")
    assert "gemini-omni-1.2-flash" not in got and "gemini-2.5-flash" in got
