"""The owner's model comparison: one chat planned by each named model only (/api/cron/plan-compare)."""
import asyncio

from fastapi.testclient import TestClient

from app import agent, llm, main


def test_only_sends_every_call_to_that_model(monkeypatch):
    asked = []

    async def fake_compat(provider, client, model, prompt, on_text=None):
        asked.append((provider, model))
        raise llm.httpx.ConnectError("down")
    monkeypatch.setattr(llm, "_compat", fake_compat)
    monkeypatch.setattr(llm, "available", lambda: True)

    async def run():
        token = llm.only("nvidia", "deepseek-ai/deepseek-v4")
        try:
            await llm.ask_json("{}", timeout=1, step="plan")
        except llm.LLMError:
            pass
        finally:
            llm.only_end(token)
    asyncio.run(run())
    assert asked and set(asked) == {("nvidia", "deepseek-ai/deepseek-v4")}


def test_plan_compare_needs_the_secret_and_plans_per_model(monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "s")
    seen = []

    async def fake_plan(messages, market_check=True, **kw):
        seen.append((llm._ONLY.get(), [m["text"] for m in messages], market_check))
        return {"action": "search", "request": "مبرد هواء", "kinds": [], "web_queries": ["سعر مبرد هواء"]}
    monkeypatch.setattr(agent, "plan_turn", fake_plan)
    client = TestClient(main.app)
    body = {"turns": ["تلاجة", "متوسطة"], "models": ["gemini:gemini-flash-latest", "nvidia:qwen/qwen3", "bad"]}
    assert client.post("/api/cron/plan-compare", json=body).status_code == 403
    got = client.post("/api/cron/plan-compare", json=body, headers={"x-cron-secret": "s"}).json()
    assert [r["model"] for r in got["results"]] == body["models"]
    assert got["results"][0]["plan"] == {"action": "search", "request": "مبرد هواء", "web_queries": ["سعر مبرد هواء"]}
    assert got["results"][2]["error"] == "unknown provider"
    assert {s[0] for s in seen} == {("gemini", "gemini-flash-latest"), ("nvidia", "qwen/qwen3")}
    assert all(s[1] == ["تلاجة", "...", "متوسطة"] and s[2] is False for s in seen)
    assert llm._ONLY.get() is None
