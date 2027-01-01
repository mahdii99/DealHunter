"""The pizza search of 2026-12-28: a coupon site's page shown as an offer, and restaurants in general kept to pizza."""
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
    assert plan["request"] == "عروض مطاعم" and not any("بيتزا" in q for q in plan["web_queries"])


@pytest.mark.parametrize("said", ["مطاعم بيتزا قريبة مني", "بيتزا رخيصة", "كراسي مطعم"])
def test_a_named_dish_stays(said):
    plan = _plan("بيتزا رخيصة")
    agent.keep_restaurants(plan, said)
    assert plan["request"] == "بيتزا رخيصة"
