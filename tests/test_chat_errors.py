"""Errors shoppers see in the chat (site and app) reach the owner's /admin card "أخطاء شات العملاء"."""
import json
import os

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import admin, agent, chaterrors, db, main


@pytest.fixture(autouse=True)
def _db_in_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    for name in ("DATABASE_URL", "ADMIN_PASSWORD", "CRON_SECRET"):
        monkeypatch.delenv(name, raising=False)
    if os.getenv("TEST_DATABASE_URL"):
        pytest.skip("sqlite only")
    monkeypatch.setenv("SESSION_SECRET", "test-secret")
    admin._tries.clear()
    chaterrors._saved.clear()
    chaterrors._by_client.clear()
    yield
    db.close()


def _admin(monkeypatch) -> TestClient:
    monkeypatch.setenv("ADMIN_PASSWORD", "right-one")
    c = TestClient(main.app)
    assert c.post("/api/admin/login", json={"password": "right-one"}).status_code == 200
    return c


def _stream(c: TestClient, text: str, **headers) -> list[dict]:
    r = c.post("/api/chat/stream", json={"messages": [{"role": "user", "text": text}]}, headers=headers)
    return [json.loads(x) for x in r.text.splitlines() if x.strip()]


def test_a_search_that_breaks_is_on_admin_with_its_step_code_line_and_store(monkeypatch):
    async def broken(turn, client, user):
        agent.PROGRESS.get()("بقرا صفحة المنتج على b-tech.com")
        raise RuntimeError("could not read https://www.noon.com/egypt-en/x?token=abc123")
    monkeypatch.setattr(main, "_chat_turn", broken)
    c = _admin(monkeypatch)
    lines = _stream(c, "غسالة توشيبا 10 كيلو")
    assert {k: v for k, v in lines[-1].items() if k != "seq"} == {"type": "error", "status": 500}
    ce = c.get("/api/admin/stats").json()["chat_errors"]
    assert ce["today"] == 1 and ce["by_kind"][0]["kind"] == "server"
    assert ce["by_place"] == [{"place": "site:chat", "n": 1}]
    e = ce["log"][0]
    assert e["request"] == "غسالة توشيبا 10 كيلو" and e["status"] == 500
    assert e["step"] == "بقرا صفحة المنتج على b-tech.com"
    assert e["store"] == "noon.com"  # the address in the error wins over the step's
    assert "RuntimeError" in e["error"] and "abc123" not in e["error"]  # keys in addresses aren't kept
    assert e["code"].startswith("main.py:")  # (the deepest line of our own code: here, the fake turn itself)
    assert len(e["client"]) == 6 and "ip" not in e


def test_the_daily_limit_in_the_app_is_counted_as_a_limit_not_a_server_error(monkeypatch):
    async def limited(turn, client, user):
        raise HTTPException(429, "وصلت لحد البحث النهارده")
    monkeypatch.setattr(main, "_chat_turn", limited)
    c = _admin(monkeypatch)
    _stream(c, "ايفون 15", **{"user-agent": "Catchna-App/1.0"})
    e = c.get("/api/admin/stats").json()["chat_errors"]["log"][0]
    assert (e["kind"], e["place"], e["status"]) == ("limit", "app:chat", 429)


def test_our_own_scheduled_checks_are_not_shoppers(monkeypatch):
    async def broken(turn, client, user):
        raise RuntimeError("x")
    monkeypatch.setattr(main, "_chat_turn", broken)
    monkeypatch.setenv("CRON_SECRET", "s")
    c = _admin(monkeypatch)
    _stream(c, "ايفون 15", **{"x-cron-secret": "s"})
    assert c.get("/api/admin/stats").json()["chat_errors"]["log"] == []


def test_the_device_reports_what_only_it_saw_with_a_cap_per_device(monkeypatch):
    c = _admin(monkeypatch)
    body = {"where": "more", "kind": "http", "status": 502, "step": "بدور في متاجر تانية...",
            "request": "شاشة سامسونج 55", "error": "Error: 502"}
    for _ in range(chaterrors.CLIENT_MAX + 3):
        assert c.post("/api/chat/error", json=body, headers={"user-agent": "Catchna-App/1.0"}).status_code == 204
    ce = c.get("/api/admin/stats").json()["chat_errors"]
    assert len(ce["log"]) == chaterrors.CLIENT_MAX
    assert ce["log"][0]["place"] == "app:more" and ce["log"][0]["status"] == 502
    assert ce["by_kind"][0]["people"] == 1
    # only the kinds the server can't see itself, and nothing extra is kept
    assert c.post("/api/chat/error", json={**body, "kind": "server"}).status_code == 422
    assert c.post("/api/chat/error", json={**body, "email": "a@b.c"}).status_code == 204
    # chat errors are their own card, not "recent activity"
    assert all(r["kind"] != "chat_error" for r in c.get("/api/admin/stats").json()["recent"])


def test_a_broken_hour_cannot_flood_the_table(monkeypatch):
    monkeypatch.setattr(chaterrors, "GLOBAL_MAX", 3)
    for i in range(10):
        chaterrors.note(f"c{i}", False, kind="network", where="chat", source="site", request="x")
    assert db._db.run("SELECT COUNT(*) FROM events WHERE kind = 'chat_error'")[0][0] == 3


def test_helpers():
    assert chaterrors.source_of("Catchna-App/1.0") == "app" and chaterrors.source_of("Mozilla/5.0") == "site"
    assert chaterrors.store_of("", "بقرا jumia.com.eg دلوقتي") == "jumia.com.eg"
    assert chaterrors.store_of("timeout") == ""
    f = chaterrors.row(kind="weird", where="elsewhere", source="site")
    assert f["action"] == "server" and f["title"] == "site:chat"


def test_admin_page_has_the_card():
    html = (main.ROOT / "static" / "admin.html").read_text(encoding="utf-8")
    assert 'id="chatErrorsCard"' in html and "drawChatErrors()" in html
    page = (main.ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert "/api/chat/error" in page and "server: true" in page
