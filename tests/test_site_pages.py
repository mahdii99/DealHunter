"""The price index is linked from every page (header, phone menu, home page, other pages' tabs) so search engines
find it, and the about / contact pages that affiliate networks look for exist and are in the sitemap."""
from pathlib import Path

from fastapi.testclient import TestClient

from app import main

STATIC = Path(__file__).resolve().parent.parent / "static"


def test_home_links_price_index_in_header_menu_hero_and_footer():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    header = html[html.index('<nav class="tools desktop-only"'):html.index("</header>")]
    menu = html[html.index('<div class="overlay" id="menu"'):]
    hero = html[html.index('<section class="hero"'):html.index("</section>", html.index('<section class="hero"'))]
    footer = html[html.index("<footer>"):html.index("</footer>")]
    for part in (header, menu, hero, footer):
        assert 'href="/prices"' in part
    for link in ('href="/about"', 'href="/contact"', 'href="/privacy"', 'href="/terms"'):
        assert link in footer and link in menu  # the footer is hidden on phones: the menu carries them


def test_server_pages_have_price_index_tab_and_site_links():
    shell = main._shell("prices/tvs", "https://x")
    assert 'href="/prices" aria-current=page' in shell and 'href="/p">' in shell
    assert 'href="/deals" aria-current' in main._shell("deals", "https://x")
    for link in ("/about", "/contact", "/privacy", "/terms"):
        assert f'href="{link}"' in shell


def test_about_and_contact_pages_and_sitemap():
    c = TestClient(main.app)
    about = c.get("/about")
    assert about.status_code == 200 and "عن ScoutMM" in about.text and "Affiliate" in about.text
    contact = c.get("/contact")
    assert contact.status_code == 200 and "/api/feedback" in contact.text and "mailto:mmdmahdii99@gmail.com" in contact.text
    assert "Mohamed Mahdi" in about.text
    sm = c.get("/sitemap.xml").text
    assert "/about</loc>" in sm and "/contact</loc>" in sm
    assert 'href="/contact"' in c.get("/privacy").text and 'href="/contact"' in c.get("/terms").text


def test_contact_form_message_reaches_feedback_box(monkeypatch):
    saved = []
    monkeypatch.setattr(main.db, "add_feedback", lambda *a: saved.append(a))
    r = TestClient(main.app).post("/api/feedback", json={"kind": "question", "message": "عايز أعمل شراكة",
                                                          "contact": "a@b.c", "lang": "ar"})
    assert r.status_code == 200 and saved and saved[0][0] == "question"


def test_privacy_states_training_data_and_how_long(tmp_path, monkeypatch):
    html = TestClient(main.app).get("/privacy").text
    assert "تدريب" in html and "12 شهر" in html and "6 شهور" in html and "Training" in html
    # the page's numbers are the code's numbers
    assert main.db.TRAINING_DAYS == 365 and main.db.SEARCHES_DAYS == 180


def test_old_training_examples_and_saved_searches_are_deleted(tmp_path, monkeypatch):
    import time
    from app import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    try:
        old, now = time.time() - 400 * 86400, time.time()
        db.save_judge_examples([("old", "r", "{}", "{}", 1, 1, "m", old)])
        db.save_search("EG:old request", "EG", {"text": "x"})
        db._db.run("UPDATE searches SET saved_at = ?", (old,))
        monkeypatch.setattr(db, "_training_pruned", [0.0])
        monkeypatch.setattr(db, "_searches_pruned", [0.0])
        db.save_judge_examples([("new", "r", "{}", "{}", 1, 1, "m", now)])
        db.save_search("EG:new request", "EG", {"text": "y"})
        assert [r["key"] for r in db.judge_examples()] == ["new"]
        assert [k for (k,) in db._db.run("SELECT key FROM searches")] == ["EG:new request"]
    finally:
        db.close()


def test_privacy_rights_transfers_and_links():
    c = TestClient(main.app)
    html = c.get("/privacy").text
    assert "حقوقك" in html and "151" in html and "بره مصر" in html and "Your rights" in html
    assert "مشفّرة" not in html and "مش مربوطة بيك" not in html  # a hash is not encryption; request text can be personal
    for page in ("/privacy", "/terms", "/about", "/contact"):
        text = c.get(page).text
        for link in ("/prices", "/about", "/contact", "/privacy", "/terms"):
            assert f'href="{link}"' in text, (page, link)
