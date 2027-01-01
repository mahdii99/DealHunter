"""The pizza search of 2026-12-28: a coupon site's page shown as an offer, and restaurants in general kept to pizza."""
import asyncio

import pytest

from app import agent, trust


@pytest.mark.parametrize("url,page", [
    ("https://foodidu.com/ar/Pizza-King-PromoCode/", True), ("https://x.com/coupons/noon", True),
    ("https://order.roma2go.com/ar/offer/special-one", False), ("https://shop.eg/products/coupon-book-holder", False)])
def test_coupon_pages_are_no_shop(url, page):
    assert trust.is_article_url(url) is page


def _plan(request):
    return {"action": "search", "request": request, "queries": ["pizza deals"], "web_queries": [request], "places": []}


def test_restaurants_in_general_arent_kept_to_pizza():
    plan = _plan("بيتزا عروض رخيصة من مطاعم مختلفة")
    agent.keep_restaurants(plan, "ايه في نطاق بتاعي كمطاعم عمالين عروض حلوه")
    assert plan["request"] == "عروض مطاعم" and any("برجر" in q for q in plan["web_queries"])


@pytest.mark.parametrize("said", ["مطاعم بيتزا قريبة مني", "بيتزا رخيصة", "كراسي مطعم", "عروض كراسي مطاعم"])
def test_a_named_dish_stays(said):
    plan = _plan("بيتزا رخيصة")
    agent.keep_restaurants(plan, said)
    assert plan["request"] == "بيتزا رخيصة"


def test_an_answer_turned_search_isnt_kept_to_pizza(monkeypatch):
    """Live 2027-01-01: the planner answered with prices, the turn became a search after the check, still for pizza."""
    from app import main
    seen = {}

    async def plan_turn(*a, **k):
        return {**_plan("بيتزا عروض"), "action": "answer", "answer": "بيتزا روما بـ 190 جنيه", "reply": "", "suggestions": [],
                "suggested_products": ["Dominos pizza"], "max_price": None, "min_price": None, "table": None}

    async def run(raw, *a, **k):
        seen.update(k.get("plan") or {}, raw=raw)
        raise RuntimeError("enough")
    monkeypatch.setattr(agent, "plan_turn", plan_turn)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    monkeypatch.setattr(agent, "run", run)
    said = "ايه في نطاق بتاعي كمطاعم عمالين عروض حلوه"
    turn = main.ChatTurn(messages=[{"role": "user", "text": "بيتزا"}, {"role": "assistant", "text": "لقيت"},
                                   {"role": "user", "text": said}], request="بيتزا",
                         shown=[{"title": "Pizza", "price": 185, "store": "roma"}])
    try:
        asyncio.run(main._chat_turn(turn, None))
    except Exception:
        pass
    assert seen.get("request") == "عروض مطاعم" and not seen["suggested_products"]


def test_restaurants_are_searched_by_several_dishes():
    plan = {**_plan("عروض مطاعم وخصومات"), "queries": ["restaurant coupons"], "places": ["المعادي"]}
    agent.keep_restaurants(plan, "مطاعم عاملة عروض في المعادي")
    assert len(plan["web_queries"]) == 3 and all("المعادي" in q for q in plan["web_queries"])


@pytest.mark.parametrize("action", ["answer", "ask", "recommend", "search"])
def test_restaurants_deals_are_never_told_from_memory(action):
    plan = {**_plan("عروض مطاعم"), "action": action, "answer": "دومينوز عندهم عروض قوية"}
    agent.keep_restaurants(plan, "ايه في نطاق بتاعي كمطاعم عمالين عروض حلوه")
    assert plan["action"] == "search" and plan["checked"]  # (run() doesn't rewrite its queries: _check_plan)
