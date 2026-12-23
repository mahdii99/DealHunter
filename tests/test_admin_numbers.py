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
    c = TestClient(main.app, headers={"user-agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/131"})
    assert c.post("/api/admin/login", json={"password": "right-one"}).status_code == 200
    return c


def test_people_clicks_by_source_and_bots_on_the_admin_page(monkeypatch):
    db.add_event("visit", "a", detail="", action="mobile")
    db.add_event("turn", "a", detail="A17", request="A17", action="search", results=5)
    db.add_event("turn", "b", detail="A17", request="A17", action="search", results=5)  # chatted, no page beacon
    for client, req in (("a", "A17"), ("a", "A17"), ("b", "deals"), ("c", "p"), ("vfeed1234feed1234", "deals")):
        db.add_event("click", client, detail="https://www.jumia.com.eg/x.html", store="jumia", request=req)
    bot = TestClient(main.app, headers={"user-agent": "python-requests/2.32"})
    assert bot.post("/api/event", json={"kind": "visit", "source": ""}).status_code == 200
    c = _admin(monkeypatch)
    s = c.get("/api/admin/stats?days=7").json()
    # people = a browser that ran the page: "a" (its visit) and the visitor number; "b" and "c" never opened a page
    assert s["people"] == 2 and s["chat_without_visit"] == 1
    assert {r["source"]: r["n"] for r in s["click_sources"]} == {"chat": 2, "deals": 1}
    assert {t["kind"]: t["n"] for t in s["totals"]}["visit"] == 1  # the script's visit isn't counted
    assert {t["kind"]: t["n"] for t in s["everything"]}["click"] == 5
    assert s["affiliate_on"] is False and s["first_at"]
    assert "capacity" in c.get("/api/admin/health").json()
    for ua in ("Mozilla/5.0 HeadlessChrome/131", "dealhunter-live-check", "dealhunter-prewarm", "", "testclient",
               "Go-http-client/2.0"):
        assert main.is_bot(type("R", (), {"headers": {"user-agent": ua}})()), ua
    for ua in ("Mozilla/5.0 (Linux; Android 14) Chrome/131", "Catchna-App/1.0"):
        assert not main.is_bot(type("R", (), {"headers": {"user-agent": ua}})()), ua


BROWSER = {"user-agent": "Mozilla/5.0 (Linux; Android 14; SM-A556E) AppleWebKit/537.36 Chrome/131 Mobile Safari/537.36"}


def test_a_visitor_number_keeps_one_person_one_visitor_and_their_path_is_shown(monkeypatch):
    """mahdy 2026-12-19: the visitor count must be right, and he wants to see where each visitor came from and what
    they did. A phone's IP changes often: the page's visitor number keeps it one visitor."""
    phone = TestClient(main.app, headers={**BROWSER, "x-forwarded-for": "41.33.1.1"})
    phone.cookies.set(main.VISITOR_COOKIE, "ab12ab12ab12ab12")
    assert phone.post("/api/event", json={"kind": "visit", "source": "https://m.facebook.com/x", "mobile": True,
                                          "page": "/deals?x=1", "tz": "Africa/Cairo"}).status_code == 200
    phone.headers["x-forwarded-for"] = "41.33.9.9"  # a new IP, the same phone
    assert phone.post("/api/event", json={"kind": "visit", "inner": True, "page": "/p/iphone-15", "mobile": True,
                                          "tz": "Africa/Cairo"}).status_code == 200
    db.add_event("turn", "vab12ab12ab12ab12", detail="ايفون 15", request="ايفون 15", action="search", results=4)
    c = _admin(monkeypatch)
    s = c.get("/api/admin/stats?days=1").json()
    assert s["people"] == 1 and s["bucket"] == 3600  # a day: by the hour
    assert s["sources"] == [{"source": "m.facebook.com", "n": 1, "people": 1}]  # the move inside the site isn't a source
    assert {p["page"] for p in s["pages"]} == {"/deals", "/p/iphone-15"}
    assert s["browsers"] == [{"browser": "Chrome · Android", "people": 1}] and s["zones"][0]["tz"] == "Africa/Cairo"
    v = c.get("/api/admin/visitors?days=1").json()["visitors"]
    assert len(v) == 1 and v[0]["client"] == "vab12ab12ab12ab12" and v[0]["source"] == "m.facebook.com"
    assert (v[0]["landing"], v[0]["pages"], v[0]["searches"], v[0]["visits"]) == ("/deals", 2, 1, 1)
    assert v[0]["asked"] == ["ايفون 15"] and v[0]["device"] == "mobile"
    path = c.get("/api/admin/visitor", params={"client": "vab12ab12ab12ab12"}).json()["events"]
    assert [e["kind"] for e in path] == ["visit", "visit", "turn"]
    assert c.get("/api/admin/visitors").status_code == 200
    assert TestClient(main.app).get("/api/admin/visitors").status_code == 401


def test_the_owner_and_our_checkers_are_not_counted_and_a_visitor_can_be_hidden(monkeypatch):
    """Not mahdy's laptop, not Claude's checks, not the outside reviewer: signing in to /admin marks the device (its
    old visits leave the numbers too), ?notrack=1 sets the same cookie, any visitor can be hidden by hand."""
    laptop = TestClient(main.app, headers=BROWSER)
    laptop.cookies.set(main.VISITOR_COOKIE, "1111222233334444")
    laptop.post("/api/event", json={"kind": "visit", "page": "/", "mobile": True})  # before signing in: counted...
    friend = TestClient(main.app, headers=BROWSER)
    friend.cookies.set(main.VISITOR_COOKIE, "5555666677778888")
    friend.post("/api/event", json={"kind": "visit", "page": "/", "mobile": True})
    checker = TestClient(main.app, headers=BROWSER)
    checker.cookies.set(main.NOT_COUNTED_COOKIE, "1")
    checker.post("/api/event", json={"kind": "visit", "page": "/", "mobile": True})  # a checker's browser: never saved
    monkeypatch.setenv("ADMIN_PASSWORD", "right-one")
    assert laptop.post("/api/admin/login", json={"password": "right-one"}).status_code == 200
    assert laptop.cookies.get(main.NOT_COUNTED_COOKIE) == "1"
    s = laptop.get("/api/admin/stats?days=1").json()
    assert s["people"] == 1 and s["this_device_hidden"]  # ...until the owner signed in on it: only the friend is left
    assert [h["client"] for h in s["hidden"]] == ["v1111222233334444"]
    laptop.post("/api/admin/logout")
    laptop.post("/api/event", json={"kind": "visit", "page": "/", "mobile": True})  # signed out: still not counted
    assert db._db.run("SELECT COUNT(*) FROM events WHERE kind = 'visit'")[0][0] == 2
    assert laptop.post("/api/admin/login", json={"password": "right-one"}).status_code == 200
    assert laptop.post("/api/admin/hide", json={"client": "v5555666677778888", "label": "صاحبي"}).json()["ok"]
    assert laptop.get("/api/admin/stats?days=1").json()["people"] == 0
    assert laptop.get("/api/admin/stats?days=1&auto=1").json()["people"] == 2  # everything, when asked
    laptop.post("/api/admin/hide", json={"client": "v5555666677778888", "hide": False})
    assert laptop.get("/api/admin/stats?days=1").json()["people"] == 1
    assert laptop.post("/api/admin/device", json={"mine": False}).json()["mine"] is False
    assert laptop.get("/api/admin/stats?days=1").json()["people"] == 2


def test_any_period_and_every_page_is_counted(monkeypatch):
    c = _admin(monkeypatch)
    now = time.time()
    db.add_event("visit", "vaaaaaaaaaaaaaaaa", detail="", request="/", action="desktop")
    db._db.run("UPDATE events SET at = ?", (now - 3 * 86400,))
    db.add_event("visit", "vbbbbbbbbbbbbbbbb", detail="", request="/", action="desktop")
    s = c.get("/api/admin/stats", params={"since": now - 4 * 86400, "until": now - 2 * 86400}).json()
    assert s["people"] == 1 and s["bucket"] == 3600
    assert c.get("/api/admin/stats", params={"since": now - 10 * 86400}).json()["bucket"] == 86400
    # the shell pages carry the counting script; the admin page and the API don't
    shopper = TestClient(main.app, headers=BROWSER)
    for path in ("/", "/about", "/privacy"):
        assert "dh_v=" in shopper.get(path).text, path
    assert "dh_v=" not in shopper.get("/admin").text
    assert main.browser_of("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Version/18.0 Mobile/15E148 "
                           "Safari/604.1") == "Safari · iPhone"
    assert main.browser_of("Catchna-App/1.0") == "الأبلكيشن"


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


def test_a_browser_driven_by_a_program_is_never_counted():
    """Playwright/Selenium pretending to be a phone (our own page checks showed up as Android visitors)."""
    js = main.TRACK_JS
    assert js.index("if(navigator.webdriver){d.cookie='dh_nt=1'+y;return;}") < js.index("d.cookie='dh_v='")


def test_visits_that_look_like_a_program_are_not_people():
    """mahdy 2026-12-21: only real people on /admin. Edge with no time zone (a machine that runs pages) and an
    "iPhone" with a mouse on Los Angeles time were listed as visitors."""
    iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile Safari/604.1"
    edge = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36 Edg/131.0"

    def visit(vid, ua, **body):
        c = TestClient(main.app, headers={"user-agent": ua})
        c.cookies.set(main.VISITOR_COOKIE, vid)
        c.post("/api/event", json={"kind": "visit", "page": "/", **body})
    visit("1111111111111111", iphone, mobile=True, tz="Africa/Cairo")       # a person on a phone
    visit("2222222222222222", edge, tz="Africa/Cairo")                      # a person on a laptop
    visit("3333333333333333", edge, tz="Etc/Unknown")                       # no time zone: a program
    visit("4444444444444444", iphone, mobile=False, tz="America/Los_Angeles")  # a "phone" with a mouse
    visit("5555555555555555", edge, tz="Etc/Unknown")                       # a program, then a person on it
    visit("5555555555555555", edge, tz="Africa/Cairo")
    now = time.time()
    real = {c[-4:] for c in db.real_clients(now - 3600, now + 60)}
    assert real == {"1111", "2222", "5555"}
    assert {c[-4:] for c in db.automated_clients(now - 3600, now + 60)} == {"3333", "4444"}


def test_a_links_utm_source_wins_over_the_referrer():
    """Marketing posts: catchna.com/?utm_source=fb_group opened from Facebook is saved as fb_group, not facebook.com,
    so /admin tells each post apart. A move inside the site stays 'self'."""
    js = main.TRACK_JS
    assert "if(!inner)s=q.get('utm_source')||q.get('ref')||s||" in js
    c = TestClient(main.app, headers={"user-agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/131.0"})
    c.post("/api/event", json={"kind": "visit", "page": "/deals", "source": "fb_group", "tz": "Africa/Cairo"})
    assert db._db.run("SELECT detail FROM events WHERE kind = 'visit'")[-1][0] == "fb_group"


def test_a_signed_in_visitor_shows_their_account_name_and_the_link_goes_with_the_account(monkeypatch):
    """mahdy 2026-12-23: a visitor signed in with an account shows its name on /admin."""
    from app import accounts
    main._LINKED.clear()
    user = accounts.upsert_user({"id": "g:123", "email": "mona@example.com", "name": "Mona Ali", "picture": ""})
    shopper = TestClient(main.app, headers=BROWSER)
    shopper.cookies.set(main.VISITOR_COOKIE, "abcdabcdabcdabcd")
    shopper.cookies.set(accounts.COOKIE, accounts.make_session(user["id"]))
    shopper.post("/api/event", json={"kind": "visit", "page": "/", "mobile": True, "tz": "Africa/Cairo"})
    shopper.post("/api/event", json={"kind": "visit", "page": "/deals", "inner": True, "mobile": True, "tz": "Africa/Cairo"})
    c = _admin(monkeypatch)
    v = c.get("/api/admin/visitors?days=1").json()["visitors"]
    assert v[0]["account"] == {"name": "Mona Ali", "email": "mona@example.com"} and v[0]["member"]
    assert c.get("/api/admin/visitor", params={"client": "vabcdabcdabcdabcd"}).json()["account"]["name"] == "Mona Ali"
    assert db._db.run("SELECT COUNT(*) FROM visitor_accounts")[0][0] == 1  # saved once, not on every page
    accounts.delete_user(user["id"])
    assert c.get("/api/admin/visitors?days=1").json()["visitors"][0]["account"] is None
    assert db._db.run("SELECT COUNT(*) FROM visitor_accounts")[0][0] == 0
