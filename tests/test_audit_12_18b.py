"""Launch audit 2026-12-18, second round."""
from app import db


def test_answer_from_an_older_version_is_not_served(monkeypatch):
    key = db.cache_key("برفان رجالي في حدود 1500 test-build", "EG")
    monkeypatch.setattr(db, "BUILD", "old")
    db.save_search(key, "EG", {"results": [], "_build": "old"})
    assert db.cached_answer(key, 3600) is not None
    monkeypatch.setattr(db, "BUILD", "new")
    assert db.cached_answer(key, 3600) is None
    assert db.cached_search(key, 3600) is not None  # (an older answer stays for the busy-model fallback)


def test_confirmed_size_note_says_no_check():
    from app import agent
    from app.models import Product
    p = Product("onemillionshoes.com", "كوتشي تشانكي سبور رجالي", 650, "https://onemillionshoes.com/p/1")
    p.note, p.unconfirmed, p.option, p.option_ok = "مقاس مش متأكد، تأكد من المقاس، سبور ومريح", True, "مقاس 43", True
    agent._option_settled(p, "مقاس 43")
    assert p.note == "سبور ومريح" and p.unconfirmed is False
    q = Product("x.com", "كوتشي", 650, "https://x.com/p/2")
    q.note, q.unconfirmed, q.option, q.option_ok = "تأكد من المقاس، اتأكد إنه أصلي", True, "مقاس 43", True
    agent._option_settled(q, "مقاس 43")
    assert q.note == "اتأكد إنه أصلي" and q.unconfirmed is True
    r = Product("x.com", "كوتشي", 650, "https://x.com/p/3")
    r.note, r.unconfirmed, r.option_ok = "تأكد من المقاس", True, None
    agent._option_settled(r, "مقاس 43")
    assert r.note == "تأكد من المقاس"
