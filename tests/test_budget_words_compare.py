"""Live 2026-12-19 ("اير بودز من الف لالفين"): offers far under the budget showed up while the search ran, and the
tapped suggestion "مقارنة تفصيلية" ran a new search instead of comparing the offers on screen."""
from app import agent
from app.models import Product
from app.query import budget_in, latest_budget, without_budget


def P(price, title="Anker Soundcore R50i NC"):
    return Product("B.TECH", title, price, f"https://btech.com/p/{int(price)}")


def test_budget_written_in_words():
    assert budget_in("اير بودز من الف لالفين")[:2] == (1000, 2000)
    assert budget_in("عايز اير بودز من الف لالفين جنيه")[:2] == (1000, 2000)
    assert budget_in("بين الف والفين")[:2] == (1000, 2000)
    assert budget_in("غسالة من خمستاشر الف لعشرين الف")[:2] == (15000, 20000)
    assert budget_in("سماعة تحت الف ونص")[:2] == (None, 1500)
    assert budget_in("موبايل في حدود تلات تلاف")[:2] == (2100, 3150)
    assert budget_in("من ميتين لخمسمية")[:2] == (200, 500)
    assert budget_in("هدية بخمسمية جنيه")[:2] == (350, 525)
    assert latest_budget("سماعة | من الف لالفين")[:2] == (1000, 2000)
    assert without_budget("اير بودز من الف لالفين") == "اير بودز"


def test_words_that_are_not_money_stay():
    for text in ("رواية ألف ليلة وليلة", "ميت مرة", "ايفون 15 برو", "خمسمية"):
        assert budget_in(text)[:2] == (None, None), text
    assert without_budget("رواية ألف ليلة وليلة") == "رواية ألف ليلة وليلة"
    assert without_budget("ميت مرة") == "ميت مرة"


def test_far_under_the_range_is_left_out():
    kept, over = agent._keep_budget([P(100, "Wired earphones"), P(950), P(1500), P(2100)], 1000, 2000)
    assert [p.price for p in kept] == [950, 1500] and len(over) == 1  # a price that fell a little stays


def test_previews_keep_the_budget(monkeypatch):
    sent = []
    monkeypatch.setattr(agent, "_partial", lambda data, grow=False: sent.append(data) or True)
    plan = {"request": "اير بودز", "min_price": 1000, "max_price": 2000}
    agent._preview([P(100, "Wired earphones 3.5mm"), P(1227)], plan, "اير بودز", "", "note")
    assert [r["price"] for r in sent[-1]["results"]] == [1227]


def test_compare_suggestion_is_not_a_new_search():
    assert agent._about_shown("مقارنة تفصيلية") and agent._about_shown("قارنلي بينهم")
    assert not agent._about_shown("بشرتي جافة")
    current = "سماعات ايربودز لاسلكية في حدود من ألف لألفين جنيه"
    planned = current + " صوت نقي وبطارية طويلة"  # details from earlier turns copied into the request
    assert not agent._adds_words(planned, current, "مقارنة تفصيلية")
    # a statement that brings its own detail still adds to the request (launch audit 2026-12-18)
    assert agent._adds_words("كريم سيرافي مرطب للبشرة الجافة", "كريم مرطب سيرافي", "بشرتي جافة")


def test_budget_in_words_is_kept_for_the_search():
    """Live 2026-12-19 after the first fix: the planner's 1000-2000 was dropped as "no price words", so 649 showed."""
    plan = {"min_price": 1000, "max_price": 2000, "budget_kind": "between"}
    assert agent.settle_budget(plan, "عاوز سماعات اير بودز من الف لالفين") == (1000, 2000)
    assert agent.settle_budget({"min_price": 1000, "max_price": 2000}, "رواية ألف ليلة وليلة") == (None, None)
