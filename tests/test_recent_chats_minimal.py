"""The owner's chat export carries only what a review needs (outside review 2026-12-19)."""
from scripts import recent_chats


def test_emails_and_phones_blanked_links_kept():
    out = recent_chats._scrub({"said": "كلمني على 01012345678 او a.b@gmail.com",
                               "data": [{"m": "+20 100 123 4567"}],
                               "url": "https://www.jumia.com.eg/x-12345678901234.html", "price": 25999})
    assert "01012345678" not in out["said"] and "gmail" not in out["said"]
    assert "4567" not in out["data"][0]["m"]
    assert out["url"] == "https://www.jumia.com.eg/x-12345678901234.html" and out["price"] == 25999
    assert recent_chats._scrub("سعره 25,999 جنيه") == "سعره 25,999 جنيه"


def test_ids_are_per_file_numbers():
    a = recent_chats._Alias("v")
    assert a("dh_v_abcdef") == "v1" and a("other") == "v2" and a("dh_v_abcdef") == "v1" and a(None) is None


def test_visits_say_where_people_came_from(tmp_path, monkeypatch):
    """A visitor who only looked around (came from a post, opened pages) is in the export with where they came from."""
    from app import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    try:
        db.add_event("visit", "vabc", detail="linkedin.com", request="/", action="mobile")
        db.add_event("visit", "vabc", detail="self", request="/deals", action="mobile")
        db.add_event("turn", "198.51.100.7", detail="موبايل", request="phone", action="search", results=3)  # a script
        out = recent_chats.collect(1)
        people = [v for v in out["visitors"] if v["real"]]
        assert len(people) == 1 and people[0]["rows"][0] == {
            "at": people[0]["rows"][0]["at"], "type": "visit", "came_from": "linkedin.com", "page": "/", "device": "mobile"}
        assert any(not v["real"] for v in out["visitors"])
    finally:
        db.close()
