"""The /admin numbers must be real (reviewer notes 2026-12-07): Gemini/Gemma answering at all, failures and tokens
per model, searches left today, clicks by where they came from, people (not just page beacons), job heartbeats."""
import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, db, llm, main


@pytest.fixture(autouse=True)
def _db_in_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    for name in ("DATABASE_URL", "ADMIN_PASSWORD", "AFFILIATE_TAGS", "CRON_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SESSION_SECRET", "test-secret")
    admin._tries.clear()
    llm._DAY.clear(); llm._FAILS.clear(); llm._FAILS_UNSAVED.clear(); llm._THINKING.clear()
    yield
    llm._DAY.clear(); llm._FAILS.clear(); llm._FAILS_UNSAVED.clear(); llm._THINKING.clear()
    db.close()


class _Gemini:
    """Answers like the Gemini API: 400 for a thinking setting the model doesn't take."""
    def __init__(self, refuses):
        self.refuses, self.sent = refuses, []

    async def post(self, url, headers, json):
        cfg = json["generationConfig"].get("thinkingConfig")
        self.sent.append(cfg)
        if cfg and next(iter(cfg)) in self.refuses:
            return httpx.Response(400, json={"error": {"message": "not supported"}})
        return httpx.Response(200, json={})


def test_gemini_3_and_gemma_4_are_told_not_to_think_and_the_setting_is_remembered(monkeypatch):
    # live 2026-12-08: flash-lite-latest (= 3.5) refused thinkingBudget and then thought by default (20 s), and
    # gemma-4-31b-it thought 600 tokens (40 s): every page read timed out at 10 s
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    c = _Gemini({"thinkingBudget"})
    asyncio.run(llm._gemini(c, "gemini-flash-lite-latest", "hi"))
    assert c.sent == [{"thinkingBudget": 0}, {"thinkingLevel": "minimal"}]
    asyncio.run(llm._gemini(c, "gemini-flash-lite-latest", "hi"))
    assert c.sent[-1] == {"thinkingLevel": "minimal"} and len(c.sent) == 3  # no 400 the second time
    g = _Gemini(set())
    asyncio.run(llm._gemini(g, "gemma-4-31b-it", "hi"))
    assert g.sent == [{"thinkingLevel": "minimal"}]
    old = _Gemini({"thinkingLevel"})
    asyncio.run(llm._gemini(old, "gemini-2.5-flash", "hi"))
    assert old.sent == [{"thinkingBudget": 0}]


def test_background_work_gives_gemma_its_time(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(llm, "GEMMA_BACKGROUND_TIMEOUT", 0.6)
    llm._COOLDOWN.clear()

    async def attempts(client):
        return [("gemini", "gemma-4-31b-it", slow)]

    async def slow(client, model, prompt, *a):
        await asyncio.sleep(0.3)  # longer than the shoppers' timeout below, within Gemma's background time
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"ok": 1}'}]}}]})
    monkeypatch.setattr(llm, "_attempts", attempts)
    monkeypatch.setattr(llm, "PERSIST", False)

    async def run():
        token = llm.background()
        try:
            return await llm.ask_json("x", timeout=0.1, budget=5, prefer="bulk", step="read_page")
        finally:
            llm.background_end(token)
    assert asyncio.run(run()) == {"ok": 1}
    llm._COOLDOWN.clear()


def test_a_model_that_fails_all_day_is_not_shown_as_working_and_tokens_are_the_groq_cap(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GROQ_API_KEY", "k")
    monkeypatch.setattr(llm, "PERSIST", False)
    llm._COOLDOWN.clear(); llm._MISSES.clear()
    for _ in range(4):
        llm._fail("gemini", "gemma-4-31b-it", "TimeoutError")
    llm._fail("gemini", "gemma-4-31b-it", "503")
    for _ in range(3):
        llm._tally("groq", "openai/gpt-oss-20b", "judge", 16000)
    llm._fail("groq", "openai/gpt-oss-20b", "429")
    rows = {r["name"]: r for r in llm.quota_report()}
    gemma = rows["gemini gemma"]
    assert gemma["failing"] and gemma["fails_today"] == 5 and gemma["ok_today"] == 0
    assert gemma["fail_why"] == {"TimeoutError": 4, "503": 1}
    groq = rows["openai/gpt-oss-20b"]
    assert not groq["failing"] and groq["ok_today"] == 3 and groq["fails_today"] == 1
    assert groq["token_limit"] == 200_000 and groq["tokens_today"] == 48_000 and groq["tokens_left"] == 152_000
    llm._COOLDOWN.clear()


def test_failures_are_saved_with_the_days_counts_but_never_count_as_calls(monkeypatch):
    monkeypatch.setattr(llm, "PERSIST", True)
    monkeypatch.setattr(llm, "FLUSH_EVERY", 10 ** 9)
    day = llm.quota_day("openai/gpt-oss-20b")
    llm._loaded_days.add(day)  # nothing saved yet for today
    llm._fail("groq", "openai/gpt-oss-20b", "TimeoutError")
    llm._tally("groq", "openai/gpt-oss-20b", "judge", 10)
    llm.flush_usage()
    llm._DAY.clear(); llm._FAILS.clear()  # the server restarts and reads the day back
    llm._load_day_now(day)
    assert llm.calls_today("groq", "openai/gpt-oss-20b")[0] == 1
    assert llm.fails_today("openai/gpt-oss-20b") == {"TimeoutError": 1}


def test_searches_left_today_is_the_lower_of_models_and_web_search():
    by_action = [{"action": "search", "turns": 10, "calls": 50, "tokens": 166_000}]  # 5 calls, 16,600 tokens each
    llm_rows = [
        {"name": "openai/gpt-oss-20b", "limit": 1000, "left": 990, "token_limit": 200_000, "tokens_left": 166_000},
        {"name": "gemini-flash-latest", "limit": 20, "left": 20, "token_limit": None},
        {"name": "gemini gemma", "limit": 14400, "left": 14400, "token_limit": None},           # reads pages only
        {"name": "qwen/qwen3.8-27b", "limit": 1000, "left": 900, "token_limit": 200_000, "tokens_left": 0},
        {"name": "x", "limit": 1000, "left": 1000, "failing": True}]
    cap = admin.capacity(llm_rows, [], by_action, None)
    assert cap["llm"] == 14 and cap["models"][0] == {"name": "openai/gpt-oss-20b", "searches": 10, "by": "tokens"}
    web = [{"name": "keenable", "limit": 100_000, "left": 99_000, "today_allowance": None, "today": 3},
           {"name": "firecrawl", "limit": 1000, "left": 100, "today_allowance": 10, "today": 4, "search_cost": 2},
           {"name": "langsearch", "limit": None, "left": None},
           {"name": "exa", "limit": 1000, "left": 0, "quota_out_until": time.time() + 60}]
    now = time.mktime((2026, 12, 22, 12, 0, 0, 0, 0, 0)) - time.timezone  # 10 days left in December
    cap = admin.capacity(llm_rows, web, by_action, 8.0, now)
    assert cap["web"] == int((9900 + 3) / 8) and cap["searches"] == 14 and cap["bound"] == "llm"
    cap = admin.capacity(llm_rows, [web[1]], by_action, 8.0, now)  # only firecrawl: 6 credits = 3 searches today
    assert cap["web"] == 0 and cap["searches"] == 0 and cap["bound"] == "web"


def _admin(monkeypatch) -> TestClient:
    monkeypatch.setenv("ADMIN_PASSWORD", "right-one")
    c = TestClient(main.app)
    assert c.post("/api/admin/login", json={"password": "right-one"}).status_code == 200
    return c


def test_people_clicks_by_source_and_bots_on_the_admin_page(monkeypatch):
    db.add_event("visit", "a", detail="", action="mobile")
    db.add_event("turn", "a", detail="A17", request="A17", action="search", results=5)
    db.add_event("turn", "b", detail="A17", request="A17", action="search", results=5)  # chatted, no page beacon
    for client, req in (("a", "A17"), ("a", "A17"), ("b", "deals"), ("c", "p")):
        db.add_event("click", client, detail="https://www.jumia.com.eg/x.html", store="jumia", request=req)
    bot = TestClient(main.app, headers={"user-agent": "python-requests/2.32"})
    assert bot.post("/api/event", json={"kind": "visit", "source": ""}).status_code == 200
    s = _admin(monkeypatch).get("/api/admin/stats?days=7").json()
    assert s["people"] == 3 and s["chat_without_visit"] == 1
    assert {r["source"]: r["n"] for r in s["click_sources"]} == {"chat": 2, "deals": 1, "p": 1}
    assert {t["kind"]: t["n"] for t in s["totals"]}["visit"] == 1  # the script's visit isn't counted
    assert s["affiliate_on"] is False and s["first_at"] and "capacity" in s
    assert main.is_bot(type("R", (), {"headers": {"user-agent": "Mozilla/5.0 HeadlessChrome/131"}})())
    assert not main.is_bot(type("R", (), {"headers": {"user-agent": "Mozilla/5.0 (Linux; Android 14) Chrome/131"}})())


def test_scheduled_jobs_leave_a_heartbeat_shown_next_to_the_data(monkeypatch):
    from app import deals, market
    monkeypatch.setenv("CRON_SECRET", "s")
    now = time.time()
    mk = market.current().code
    db.save_search(db.cache_key(deals.KEY, mk), mk, {"checked_at": now - 60, "deals": []})  # a visitor refreshed it
    db.add_event("job", "cron", action="deals-refresh", detail="start")
    db._db.run("UPDATE events SET at = ? WHERE kind = 'job'", (now - 30 * 3600,))  # GitHub last ran it 30 h ago
    jobs = {j["job"]: j for j in main.job_freshness(now)}
    assert not jobs["deals"]["late"] and abs(jobs["deals"]["last"] - (now - 60)) < 1  # fresh (the server's clock)
    assert abs(jobs["deals"]["ran"] - (now - 30 * 3600)) < 5                            # GitHub's run: 30 h ago
    c = TestClient(main.app)
    c.post("/api/cron/coupons", headers={"x-cron-secret": "s"})
    c.post("/api/cron/coupons", headers={"x-cron-secret": "wrong"})  # not ours: no heartbeat
    beats = db.job_beats()
    assert beats["coupons"]["start"] and (beats["coupons"]["ok"] or beats["coupons"]["failed"])
    assert len(db._db.run("SELECT 1 FROM events WHERE kind = 'job' AND action = 'coupons' AND detail = 'start'")) == 1
