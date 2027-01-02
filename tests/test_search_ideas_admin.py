"""The ideas under the search box (site and app): trending in Egypt / most searched, a mix of kinds, and the owner's
say on /admin (hide one, reword one, add their own). mahdy 2026-12-22."""
import asyncio
import os
import time

import pytest
from fastapi.testclient import TestClient

from app import admin, db, llm, main, trending

TRENDS = """<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:ht="https://trends.google.com/trending/rss" version="2.0"><channel>
<item><title>ايفون 17</title><ht:approx_traffic>5000+</ht:approx_traffic>
<ht:news_item><ht:news_item_title>سعر ايفون 17 في مصر</ht:news_item_title></ht:news_item></item>
<item><title>الأهلي</title><ht:approx_traffic>200+</ht:approx_traffic></item>
</channel></rss>"""


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    for name in ("DATABASE_URL", "ADMIN_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    if pg := os.getenv("TEST_DATABASE_URL"):
        monkeypatch.setenv("DATABASE_URL", pg)
        db._db.run("DROP TABLE IF EXISTS settings")
        db.close()
    monkeypatch.setenv("SESSION_SECRET", "test-secret")
    monkeypatch.setattr(main, "DEMO", False)
    monkeypatch.setattr(trending, "_memory", {})
    monkeypatch.setattr(trending, "_rules", {})
    monkeypatch.setattr(trending, "_tried", {})
    monkeypatch.setattr(trending, "_running", {})
    admin._tries.clear()
    yield
    db.close()


def _made(ideas):
    return {"ideas": ideas, "ar": [i["ar"] for i in ideas], "en": [i["en"] for i in ideas], "at": time.time(),
            "v": trending.VERSION}


PHONES = [{"ar": f"موبايل {n}", "en": f"phone {n}", "kind": "phones"} for n in range(4)]
OTHER = [{"ar": "دفاية للشتا", "en": "Heater for winter", "kind": "heaters"},
         {"ar": "سماعة بلوتوث", "en": "Bluetooth earbuds", "kind": "headphones"}]


def test_google_trends_list_is_read():
    got = trending._parse_trends(TRENDS)
    assert got == ["ايفون 17 (5000+) | سعر ايفون 17 في مصر", "الأهلي (200+)"]
    assert trending._parse_trends("not xml") == []


def test_never_a_row_of_one_kind():
    shown = trending._shown(_made(PHONES + OTHER))
    assert shown["ar"] == ["موبايل 0", "موبايل 1", "دفاية للشتا", "سماعة بلوتوث"]
    assert shown["en"][2] == "Heater for winter"


def _admin(monkeypatch) -> TestClient:
    monkeypatch.setenv("ADMIN_PASSWORD", "right-one")
    c = TestClient(main.app, headers={"user-agent": "Mozilla/5.0"})
    assert c.post("/api/admin/login", json={"password": "right-one"}).status_code == 200
    return c


def test_owner_hides_rewords_and_adds_ideas(monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: False)  # nothing made again during the test
    trending._memory["EG"] = _made(PHONES[:2] + OTHER)
    c = _admin(monkeypatch)
    assert TestClient(main.app).get("/api/admin/ideas").status_code == 401
    d = c.get("/api/admin/ideas").json()
    assert [i["ar"] for i in d["ideas"]] == ["موبايل 0", "موبايل 1", "دفاية للشتا", "سماعة بلوتوث"]
    assert all(i["shown"] for i in d["ideas"])

    c.post("/api/admin/ideas", json={"action": "hide", "ar": "موبايل 0"})
    c.post("/api/admin/ideas", json={"action": "edit", "ar": "دفاية للشتا", "new_ar": "دفاية زيت رخيصة",
                                     "new_en": "Cheap oil heater"})
    d = c.post("/api/admin/ideas", json={"action": "add", "new_ar": "هدية لأمي", "new_en": ""}).json()
    states = {i["ar"]: (i["state"], i["shown"]) for i in d["ideas"]}
    assert states["موبايل 0"] == ("hidden", False) and states["دفاية للشتا"] == ("edited", True)
    assert d["ideas"][0]["ar"] == "هدية لأمي" and d["ideas"][0]["state"] == "added"
    assert c.post("/api/admin/ideas", json={"action": "add", "new_ar": "x"}).status_code == 400

    shown = TestClient(main.app).get("/api/suggestions").json()  # what the site and the app get
    assert shown["ar"] == ["هدية لأمي", "موبايل 1", "دفاية زيت رخيصة", "سماعة بلوتوث"]
    assert shown["en"] == []  # the owner's own has no English twin: the English page keeps its examples

    trending._rules.clear()  # after a restart: read back from the database
    assert TestClient(main.app).get("/api/suggestions").json()["ar"][0] == "هدية لأمي"
    c.post("/api/admin/ideas", json={"action": "unhide", "ar": "موبايل 0"})
    c.post("/api/admin/ideas", json={"action": "reset", "ar": "دفاية للشتا"})
    c.post("/api/admin/ideas", json={"action": "remove", "ar": "هدية لأمي"})
    assert TestClient(main.app).get("/api/suggestions").json()["ar"] == [i["ar"] for i in PHONES[:2] + OTHER]
    assert "ideasCard" in c.get("/admin").text


def test_removed_ideas_never_come_back(monkeypatch):
    trending.save_overrides("EG", {"hidden": ["موبايل 0"], "edits": {}, "added": []})
    prompts = []

    async def fake_ask(prompt, **kw):
        prompts.append(prompt)
        return {"ideas": PHONES[:1] + OTHER + [{"ar": "شاشة ٤٣ بوصة", "en": "43 inch TV", "kind": "tvs"}]}

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(trending.websearch, "available", lambda: False)
    monkeypatch.setattr(trending.db, "search_topics", lambda: [("heater", 3)])
    monkeypatch.setattr(trending, "_google_trends", lambda client, geo: asyncio.sleep(0, []))
    d = asyncio.run(trending.suggestions(wait=30))
    assert "موبايل 0" in prompts[0] and "heater (3)" in prompts[0]  # the LLM is told not to suggest it again
    assert "موبايل 0" not in d["ar"] and "شاشة ٤٣ بوصة" in d["ar"]


def test_owner_idea_without_english_is_translated(monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: True)
    trending._memory["EG"] = _made(OTHER)
    asked = []

    async def fake_ask(prompt, **kw):
        asked.append(prompt)
        return {"en": "Gift for mom under 500"}

    monkeypatch.setattr(llm, "ask_json", fake_ask)
    c = _admin(monkeypatch)
    d = c.post("/api/admin/ideas", json={"action": "add", "new_ar": "هدية لأمي في حدود ٥٠٠", "new_en": ""}).json()
    assert d["ideas"][0]["en"] == "Gift for mom under 500" and "هدية لأمي" in asked[0]
    c.post("/api/admin/ideas", json={"action": "edit", "ar": "سماعة بلوتوث", "new_ar": "سماعة رخيصة", "new_en": "Cheap buds"})
    assert len(asked) == 1  # English written by the owner: no translation
    shown = TestClient(main.app).get("/api/suggestions").json()
    assert shown["en"] == ["Gift for mom under 500", "Heater for winter", "Cheap buds"]

    async def busy(prompt, **kw):
        raise llm.LLMError(details="busy")
    monkeypatch.setattr(llm, "ask_json", busy)
    assert asyncio.run(trending.to_english("دفاية")) == ""


def test_an_idea_never_carries_an_impossible_price(monkeypatch):
    """Live 2027-01-02: the home page suggested "آيفون ١٥ برو ٣٠٠٠" and a 55-inch Samsung TV at 10,000."""
    from app import shelf
    from app.models import Product
    stock = {"blender": 900.0, "samsung tv": 14000.0}
    monkeypatch.setattr(shelf, "find", lambda text, **k: [
        Product(store="s", title=t, price=p, url="https://s/1") for t, p in stock.items()
        if all(w in text for w in t.split())][:1])
    real = lambda ar, en="": (lambda i: (i["ar"], i["en"] or ""))(trending._real_price({"ar": ar, "en": en, "kind": "tvs"}))
    assert real("آيفون ١٥ برو ٣٠٠٠", "iPhone 15 Pro 3000") == ("آيفون ١٥ برو", "iPhone 15 Pro")
    assert real("تلفزيون سامسونج 55 بوصة ١٠٠٠٠", 'Samsung 55" TV 10000') == ("تلفزيون سامسونج 55 بوصة", 'Samsung 55" TV')
    assert real("تلفزيون سامسونج تحت ١٠٠٠٠", "samsung tv under 10000") == ("تلفزيون سامسونج", "samsung tv")
    for ar, en in (("هدية لأمي في حدود ٥٠٠", "Gift for mom around 500"), ("خلاط تحت ١٥٠٠", "blender under 1500"),
                   ("ايفون ١٧ برو ماكس ٢٥٦", "iPhone 17 Pro Max 256"), ("كارت RTX 5060", "RTX 5060"),
                   ("سخان كهربا ٥٠ لتر رخيص", "cheap 50 liter heater")):
        assert real(ar, en) == (ar, en)
