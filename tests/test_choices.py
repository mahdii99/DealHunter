"""Chips the shopper taps must lead to results: a tap answer or next step that switches to another product, brand or
budget is shown only when the price index has offers for it (mahdy 2026-12-01: "توشيبا" -> لابتوب found nothing)."""
import pytest
from fastapi.testclient import TestClient

from app import agent, choices, db, llm, main


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield
    db.close()


def _shelf():
    rows = [("Toshiba 55 Inch 4K UHD Smart TV 55C350", 18999), ("Toshiba 43 Inch Full HD Smart TV 43V35", 11999),
            ("Toshiba 50 Inch 4K Smart TV 50C350", 15499),
            ("Toshiba Refrigerator 16 ft No Frost GR-EF40", 21999), ("Toshiba No Frost Refrigerator 14 ft", 19999),
            ("Samsung 55 Inch Crystal UHD Smart TV", 21999), ("LG 55 Inch UHD Smart TV", 20999),
            ("Samsung 65 Inch Crystal UHD Smart TV", 30999), ("LG 50 Inch UHD Smart TV", 17999),
            ("Toshiba Laptop Sleeve Bag 15.6 inch", 450)]  # a laptop bag is not a laptop
    db.save_catalog([{"url": f"https://www.jumia.com.eg/p{i}.html", "store": "Jumia", "title": t, "price": p}
                     for i, (t, p) in enumerate(rows)], "EG", "x")


def test_a_kind_the_brand_has_no_offers_of_is_not_offered():
    _shelf()
    assert choices.doable(["تليفزيون", "لابتوب", "ثلاجة"], "توشيبا") == ["تليفزيون", "ثلاجة"]


def test_too_few_answers_are_filled_with_what_the_index_has():
    _shelf()
    got = choices.doable(["لابتوب", "مكواة"], "توشيبا", fill=True)
    assert got == ["تليفزيون", "ثلاجة"]
    # a kind: its brands with offers
    got = choices.doable(["ابل"], "شاشة سمارت", fill=True)
    assert "ابل" not in got and got[0] == "توشيبا" and set(got[1:]) <= {"سامسونج", "ال جي", "إل جي"} and len(got) == 3


def test_answers_about_use_stay_and_budgets_are_checked():
    _shelf()
    assert choices.doable(["للمذاكرة", "أنهي أحسن؟"], "توشيبا") == ["للمذاكرة", "أنهي أحسن؟"]
    # 3 Toshiba TVs under 20,000, none under 5,000
    assert choices.doable(["تحت 20000", "تحت 5000"], "تليفزيون توشيبا") == ["تحت 20000"]


def test_a_request_the_index_doesnt_know_keeps_its_narrowing_chips():
    _shelf()
    # T-shirts aren't in the index: the search goes to the web anyway, a budget chip only narrows it
    assert choices.doable(["تحت 300", "مقاس XL"], "تيشرت قطن اسود") == ["تحت 300", "مقاس XL"]
    # ...but a switch to a brand nobody has offers of is not offered
    assert choices.doable(["ابل"], "تيشرت قطن اسود") == []


def test_another_brand_drops_the_old_model_and_another_kind_the_old_size():
    _shelf()
    assert choices.doable(["سامسونج بدالها", "ال جي"], "شاشة توشيبا 55C350") == ["سامسونج بدالها", "ال جي"]
    assert choices.doable(["ثلاجة"], "شاشة توشيبا 55 بوصة") == ["ثلاجة"]


def test_the_ask_answer_only_shows_chips_with_offers(monkeypatch):
    _shelf()
    monkeypatch.setattr(main, "DEMO", False)
    monkeypatch.setattr(llm, "available", lambda: True)

    async def plan(messages, current, shown, rng, **kw):
        return {"action": "ask", "question": "عايز توشيبا إيه؟", "options": ["تليفزيون", "لابتوب", "ثلاجة"],
                "request": "توشيبا", "suggestions": [], "max_price": None, "min_price": None}

    async def no_hits(words):
        return []
    monkeypatch.setattr(agent, "plan_turn", plan)
    monkeypatch.setattr(agent, "shopper_hits", no_hits)
    r = TestClient(main.app).post("/api/chat", json={"messages": [{"role": "user", "text": "توشيبا"}]})
    assert r.status_code == 200, r.text
    assert r.json()["options"] == ["تليفزيون", "ثلاجة"]


def test_a_phone_title_that_doesnt_say_phone_counts_from_its_store_list():
    db.save_catalog([{"url": f"https://www.amazon.eg/dp/a{i}", "store": "Amazon.eg", "title": t, "price": p}
                     for i, (t, p) in enumerate([("Samsung Galaxy A56 256GB", 18999), ("Samsung Galaxy A16 128GB", 7999),
                                                 ("Samsung Galaxy A06 64GB", 4499)])], "EG", "phones")
    assert choices.doable(["موبايل", "تابلت"], "سامسونج") == ["موبايل"]
    assert choices.doable(["تحت 10000", "تحت 3000"], "موبايل سامسونج") == ["تحت 10000"]
