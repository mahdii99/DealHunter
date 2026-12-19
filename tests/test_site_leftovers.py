"""Site leftovers (2026-12-19): product pages sent to crawlers at once (checked behind them), follow-up searches."""
import asyncio
import time

from app import agent, db, pages


def _page(age_minutes: float) -> dict:
    t = time.time() - age_minutes * 60
    return {"slug": "x-phone", "name": "X Phone", "category": "phones", "brand": "", "urls": [],
            "offers": [{"store": "S", "title": "X Phone 128", "price": 1000.0, "url": "https://s.example/x",
                        "checked_at": t}]}


def test_crawler_gets_the_page_at_once(monkeypatch):
    calls, saved = [], []

    async def slow_check(picks, **kw):
        calls.append(len(picks))
        await asyncio.sleep(0.2)
        for p in picks:
            p.verified = True
            p.price = 900.0
        return picks, [], []
    monkeypatch.setattr(agent, "checked_only", slow_check)
    monkeypatch.setattr(db, "save_product_page", lambda *a: saved.append(a))

    async def run():
        page = _page(90)  # checked 1.5 h ago: still shown
        t0 = time.monotonic()
        got = await pages.refresh(page, wait=False)
        took = time.monotonic() - t0
        assert got is page and took < 0.1  # sent at once with the last check
        await asyncio.gather(*list(pages._background))
    asyncio.run(run())
    assert calls == [1] and saved and saved[0][6][0]["price"] == 900.0


def test_shopper_waits_for_the_check(monkeypatch):
    async def check(picks, **kw):
        for p in picks:
            p.verified, p.price = True, 900.0
        return picks, [], []
    monkeypatch.setattr(agent, "checked_only", check)
    monkeypatch.setattr(db, "save_product_page", lambda *a: None)
    got = asyncio.run(pages.refresh(_page(90)))
    assert got["offers"][0]["price"] == 900.0


def test_page_with_nothing_to_show_waits(monkeypatch):
    async def check(picks, **kw):
        for p in picks:
            p.verified = True
        return picks, [], []
    monkeypatch.setattr(agent, "checked_only", check)
    monkeypatch.setattr(db, "save_product_page", lambda *a: None)
    page = _page(pages.SHOW_HOURS * 60 + 30)  # too old to show
    got = asyncio.run(pages.refresh(page, wait=False))
    assert pages.fresh_offers(got)


def test_recent_page_not_checked(monkeypatch):
    monkeypatch.setattr(agent, "checked_only", lambda *a, **k: (_ for _ in ()).throw(AssertionError("checked")))
    page = _page(10)
    assert asyncio.run(pages.refresh(page)) is page


def test_an_answer_to_a_question_is_not_searched_alone():
    """Live 2026-12-19: "غسالة اطباق بوش" then "عايزها 12 فرد" searched "عايزها 12 فرد" on the web: limousine sites."""
    from app import agent
    chat = [{"role": "user", "text": "غسالة اطباق بوش"}, {"role": "assistant", "text": "سعة كام؟"},
            {"role": "user", "text": "عايزها 12 فرد"}]
    queries = ["سعر غسالة أطباق بوش 12 فرد", "Bosch dishwasher 12 place settings"]
    plan = {"web_queries": list(queries)}
    agent.own_words_query(plan, agent._shopper_words(chat))
    assert plan["web_queries"] == queries
    plan = {"web_queries": ["مستحضرات تجميل مكياج مصر"]}  # one short message: still its own words first
    agent.own_words_query(plan, agent._shopper_words([{"role": "user", "text": "ميكب بيز"}]))
    assert plan["web_queries"][0] == "ميكب بيز"


def test_removed_offers_counted_in_arabic():
    from app import agent
    assert agent._its_page(1) == "صفحته" and agent._its_page(7) == "صفحاتهم"
    assert "خلصانين" in agent._found_sold_out(3)
