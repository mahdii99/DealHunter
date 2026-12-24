"""Deals digest on the Telegram channel (app/telegram.py): off without its settings, measured deals only, once a day."""
import asyncio
import time

import httpx

from app import db, llm, telegram

NOW = time.time()


def _deal(title, store, kind="drop", hist=None, was=1200, price=900):
    if hist is None and kind == "drop":  # the price before the drop, read on two days
        hist = [[NOW - d * 86400, was] for d in (3, 2)]
    return {"title": title, "store": store, "url": f"https://{store}.example/{title}", "price": price, "was": was,
            "pct": round((was - price) / was * 100), "kind": kind, "hist": hist or [], "checked_at": NOW}


ROWS = [_deal("a", "btech"), _deal("b", "jumia"), _deal("c", "amazon"), _deal("d", "btech"),
        _deal("claim", "raya", kind="store")]  # a store's claim our history doesn't back: never posted


def test_only_measured_deals_one_store_at_a_time():
    got = [d["title"] for d in telegram.picks(ROWS, NOW)]
    assert "claim" not in got and got[:3] == ["a", "b", "c"]
    text = telegram.message(ROWS, "https://catchna.com", NOW)
    assert "/go?src=telegram&u=https%3A%2F%2Fbtech.example%2Fa" in text and "بدل 1,200" in text
    assert "صفحة المتجر" in text and "https://catchna.com/deals" in text


def test_posts_only_when_set_up_and_due(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHANNEL"):
        monkeypatch.delenv(k, raising=False)
    sent = []

    async def post(self, url, json=None, **kw):
        sent.append((url, json))
        return httpx.Response(200, json={"ok": True})
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    try:
        assert asyncio.run(telegram.maybe_post(ROWS, "https://catchna.com")) is False and not sent
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
        monkeypatch.setenv("TELEGRAM_CHANNEL", "@catchna_deals")
        assert asyncio.run(telegram.maybe_post(ROWS, "https://catchna.com")) is True
        assert sent[0][1]["chat_id"] == "@catchna_deals" and sent[0][1]["parse_mode"] == "HTML"
        assert asyncio.run(telegram.maybe_post(ROWS, "https://catchna.com")) is False  # once a day
        assert len(sent) == 1
    finally:
        db.close()


def test_go_accepts_the_first_digest_links():
    from fastapi.testclient import TestClient
    from app.main import app
    r = TestClient(app).get("/go?src=telegram&amp;u=ftp%3A%2F%2Fx", follow_redirects=False)
    assert r.status_code == 422 and "web address" in r.text  # reached the address check, so "amp;u" was read
