"""Prices with piasters (mahdy, 2026-12-24): "44,95" / "89,7" were read as 4495 / 897. Pages draw the pounds large and
the two-digit fraction small and raised (Amazon's way), plain text says the piasters in words, nothing is rounded."""
from app import agent, money
from app.models import Product


def test_plain_text_words_and_whole_prices():
    assert money.text_ar(1299) == "1,299 ج.م"
    assert money.text_ar(44.95) == "44 جنيه و95 قرش"
    assert money.text_ar(89.7) == "89 جنيه و70 قرش"
    assert money.text_ar(59 - 52.51) == "6 جنيه و49 قرش"  # (float noise never shows)
    assert money.text_ar(1299, sign=None) == "1,299"
    assert money.text_en(44.95) == "EGP 44.95" and money.text_en(1299) == "EGP 1,299"


def test_page_price_raised_fraction():
    h = money.html_ar(44.95)
    assert h == '44<span class="dp">.</span><sup class="fr">95</sup> ج.م'
    assert money.html_ar(52.5).endswith('<sup class="fr">50</sup> ج.م')
    assert money.html_ar(1299) == "1,299 ج.م"
    assert money.html_en(44.95).startswith("EGP 44")


def test_answer_words_rewrite_only_prices():
    shown = [89.7, 44.95]
    assert money.clear_decimals("أرخصهم بـ 89,7 في أمازون", shown) == "أرخصهم بـ 89 جنيه و70 قرش في أمازون"
    assert money.clear_decimals("السعر ٤٤٫٩٥ ج.م.", []) == "السعر 44 جنيه و95 قرش."
    assert money.clear_decimals("شاشة 6.7 بوصة و2.4 GHz", shown) == "شاشة 6.7 بوصة و2.4 GHz"
    assert money.clear_decimals("1,299 ج.م", shown) == "1,299 ج.م"
    assert money.clear_decimals("Cheapest EGP 44,95 at Amazon", shown) == "Cheapest EGP 44.95 at Amazon"


def test_cheapest_line_keeps_the_piasters():
    p = Product(title="Poco M4 Pro case", price=44.95, store="dfvmobile.store", url="https://dfvmobile.store/x")
    d = {"results": [p.__dict__ | {}], "summary": "أرخص سعر اتأكدنا منه من صفحة المتجر دلوقتي: 45 في dfvmobile.store. كلام تاني"}
    out = agent.match_cards(d)
    assert "44 جنيه و95 قرش في dfvmobile.store" in out["summary"]
    assert "كلام تاني" in out["summary"]
    again = agent.match_cards(out)  # (the line made with words is found again and made the same way)
    assert again["summary"].count("44 جنيه و95 قرش") == 1


def test_pages_carry_the_fraction_style():
    from app import main
    assert ".fr{" in main.DEALS_PAGE and ".dp{" in main.DEALS_PAGE
    assert main._money(44.95) == "44 جنيه و95 قرش" and main._money_h(44.95).startswith("44<span")
