"""Daily customer-chats review 2026-12-20: a model that answers 400 to every request is skipped until tomorrow, and
the chats export no longer blanks its own times as phone numbers."""
import asyncio

import httpx

from app import llm
from scripts import recent_chats


def test_model_refusing_every_request_is_skipped_until_tomorrow(monkeypatch):
    monkeypatch.setattr(llm, "_COOLDOWN", {})
    monkeypatch.setattr(llm, "_SOFT", set())
    monkeypatch.setattr(llm, "PERSIST", False)
    monkeypatch.setattr(llm, "_save_state", lambda: None)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "_BAD_REQUESTS", {})
    monkeypatch.setattr(llm, "MAX_PARALLEL", 1)
    asked = []

    async def refuses(client, model, prompt, on_text=None):
        asked.append(model)
        return httpx.Response(400, json={"error": {"message": "bad request"}})

    async def answers(client, model, prompt, on_text=None):
        asked.append(model)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 1}'}}]})

    async def attempts(client):
        return [("groq", "refusing-model", refuses), ("groq", "good-model", answers)]
    monkeypatch.setattr(llm, "_attempts", attempts)
    for _ in range(llm.BAD_REQUEST_LIMIT):
        monkeypatch.setattr(llm, "_LAST_GOOD", ["refusing-model"])  # (asked first)
        llm._RECENT.clear(); llm._SPEED.clear(); llm._FAILS.clear(); llm._DAY.clear()  # (else the one answering goes first)
        assert asyncio.run(llm.ask_json("p", step="judge", budget=5)) == {"ok": 1}
    assert asked.count("refusing-model") == llm.BAD_REQUEST_LIMIT
    asked.clear()
    monkeypatch.setattr(llm, "_LAST_GOOD", ["refusing-model"])
    asyncio.run(llm.ask_json("p", step="judge", budget=5))
    assert asked == ["good-model"]  # not asked again today
    assert llm._COOLDOWN["refusing-model"] > __import__("time").time() + 600


def test_export_keeps_its_own_times_and_blanks_phones():
    row = {"at": "2026-12-19 10:20", "said": "كلمني 0101 234 5678 على 2026-12-19 10:20",
           "data": {"updated": "2026-12-19 10:21"}}
    out = recent_chats._scrub(row)
    assert out["at"] == "2026-12-19 10:20" and out["data"]["updated"] == "2026-12-19 10:21"
    assert "0101" not in out["said"] and "[رقم]" in out["said"]
