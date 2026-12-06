"""Live audit 2026-12-06: "سامسونج A56 256" fell from 7 results to 1 (12 store pages "showed no price"),
"Samsung Galaxy A15 128GB" showed two A15 "256GGB" as the best deal, Jumia's "Dior Sauvage" at an /eau-sauvage-...
link came first for "ديور سوفاج", two /deals cards showed Amazon's logo, "ثلاجة 14 قدم" showed 450+ liter fridges."""
from pathlib import Path

import httpx

from app import agent, deals, extract
from app.models import Product
from app.query import english_words, why_not
from app.utils import normalize

FIX = Path(__file__).parent / "fixtures"
A56_AR = ("https://www.jumia.com.eg/ar/samsung-galaxy-a56-dual-sim-256gb-8gb-ram-5g-awesome-graphite-132060371.html")


def P(store, title, price, url, **kw):
    return Product(store=store, title=title, price=price, url=url, trusted=True, **kw)


def test_storage_typos_read_as_storage():
    assert "256gb" in normalize("Samsung Galaxy A15 Dual SIM 8GB Ram+256GGB ROM")
    assert "128gb" in normalize("Galaxy A15 128 G.B")
    assert "256gb" in normalize("A15 8G RAM+256G")
    assert normalize("Galaxy A56 5G") == "galaxy a56 5g"  # the network, not a size
    assert "16 g" in normalize("Lip balm 16 g")  # grams, not storage


def test_a15_in_another_storage_is_never_the_best_deal():
    asked = "Samsung Galaxy A15 128GB"
    title = "Samsung Galaxy A15 Dual SIM 8GB Ram+256GGB ROM (6.5 Inches) (4G LTE) - Yellow"
    assert why_not(title, english_words(asked)) == "size"
    assert agent._storage_alternative(title, english_words(asked)) == "256GB"
    picks = [P("Amazon.eg", title, 17400, "https://www.amazon.eg/dp/1", best_deal=True),
             P("Jumia", "Samsung Galaxy A15 128GB 4GB RAM", 17900, "https://www.jumia.com.eg/a15.html")]
    agent._label_other_models(picks, asked)
    assert picks[0].other_size and picks[0].alternative and not picks[0].best_deal and picks[0].variant == "256GB"
    assert not picks[1].alternative
    assert [p.price for p in agent._show_order(picks)] == [17900, 17400]


def test_jumia_arabic_page_reads_its_own_price_not_the_tracking_euros():
    html = (FIX / "jumia_ar_product.html").read_text(encoding="utf-8")
    r = httpx.Response(200, text=html, request=httpx.Request("GET", A56_AR),
                       headers={"content-type": "text/html; charset=utf-8"})
    products, _ = agent._parse_page(A56_AR, r)
    assert [(p.price, p.url) for p in products] == [(24995.0, A56_AR)]  # not 249.95 at a sign-in or reviews link
    title = "Samsung هاتف سامسونج جالاكسي A56 ثنائي الشريحة، 256 جيجابايت، 8 جيجابايت رام، 5G - رمادي رائع"
    assert agent._size_option_shown("256 جيجا", title, html)


def test_fridge_feet_and_liters_are_one_size_converted():
    feet = english_words("ثلاجة توشيبا 14 قدم")
    assert why_not("Toshiba Refrigerator 463 Liter No Frost", feet) == "size"
    assert why_not("Toshiba Refrigerator 338 L", feet) is None  # net liters of a 14-foot fridge
    assert why_not("توشيبا ثلاجة 411 لتر", feet) is None
    assert why_not("Toshiba 14.5 cu ft", feet) is None
    assert why_not("Toshiba Refrigerator 14 Feet", feet) is None
    assert why_not("Toshiba Refrigerator 12 قدم", feet) == "size"
    assert why_not("Toshiba Refrigerator No Frost", feet) == "size?"  # says no size: may be it
    liters = english_words("ثلاجة توشيبا 400 لتر")
    assert why_not("Toshiba Refrigerator 14 Feet", liters) is None
    assert why_not("Toshiba Refrigerator 397 L", liters) is None
    assert why_not("Toshiba Refrigerator 338 L", liters) == "size"
    assert why_not("Toshiba Refrigerator 10 قدم", liters) == "size"
    # whatever let it through (the judge), a fridge well off the size asked is an alternative, after the rest
    picks = [P("B.TECH", "Toshiba Refrigerator 463 Liter No Frost", 20000, "https://btech.com/1", best_deal=True),
             P("B.TECH", "Toshiba Refrigerator 355 Liter No Frost", 21000, "https://btech.com/2")]
    agent._label_other_models(picks, "ثلاجة توشيبا 14 قدم")
    assert picks[0].alternative and not picks[0].best_deal and "14 قدم" in picks[0].note
    assert not picks[1].alternative
    assert [p.price for p in agent._show_order(picks)] == [21000, 20000]


def test_store_logo_is_never_a_product_picture():
    logo = "https://m.media-amazon.com/images/G/01/share-icons/previewdoh/amazon.png"
    assert extract.site_wide_image(logo)
    assert not extract.site_wide_image("https://m.media-amazon.com/images/I/51YYcvBFemL.jpg")
    page = f'<meta property="og:image" content="{logo}"><h1>Bosch Vacuum</h1>'
    assert extract.page_image(page, "https://www.amazon.eg/dp/B0BBDVJ8TF") is None
    assert deals._secure(logo) is None
    from app import main
    assert "<img" not in main._pic(logo, "x", "🧹")


def test_perfume_whose_link_names_another_bottle_comes_after_the_sure_ones():
    offers = [P("Jumia", "Dior Sauvage - For Men - EDT - 100ml", 7360,
                "https://www.jumia.com.eg/ar/eau-sauvage-edt-for-men-100ml-dior-mpg41781.html"),
              P("Amazon.eg", "Dior Sauvage EDT for Men 100ml", 9185, "https://www.amazon.eg/dp/B0923585ML")]
    got, _ = agent._perfume_line_up(offers, "ديور سوفاج 100 مل", {"queries": ["Dior Sauvage 100ml"]})
    assert [p.price for p in agent._show_order(got)] == [9185, 7360]
