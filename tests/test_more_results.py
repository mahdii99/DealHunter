"""More offers from the big stores: their reader copies, their slow evenings, and offers named by an option only."""
import asyncio
import time

from app import agent, extract, market


AMAZON_COPY = ("Title: Amazon.eg: TOSHIBA Refrigerator GR-RT468WE-PMN(49) Inverter 14 Feet : Home & Kitchen\n\n"
               "URL Source: https://www.amazon.eg/dp/B0TEST1234\n\nMarkdown Content:\n"
               "Skip to main content\nDeliver to Cairo\nAll\nHello, sign in\nAccount & Lists\nReturns & Orders\nCart\n"
               + "Today's Deals Mobile Phones Electronics Home Fashion Grocery Prime Video Sell Gift Cards\n" * 12 +
               "\n# TOSHIBA Refrigerator GR-RT468WE-PMN(49) Inverter 14 Feet\n\nVisit the TOSHIBA Store\n"
               "4.4 out of 5 stars 210 ratings\n\nEGP 19,879.00\n\nFREE delivery Sunday\n\nIn Stock\n\nAdd to Cart\n"
               "Buy Now\n")


def test_a_reader_copy_is_read_where_its_content_names_the_product():
    # the "Title:" line names it first, with the site's menus after it: the price is after the page's own heading
    got = extract.main_product_text(AMAZON_COPY, "TOSHIBA Refrigerator GR-RT468WE-PMN(49) Inverter 14 Feet")
    assert got and got[1] == 19879.0 and got[2] is True
    # no title from the search service: the copy's own "Title:" (without "Amazon.eg:") names it
    got = extract.main_product_text(AMAZON_COPY, "")
    assert got and got[1] == 19879.0


def test_a_mention_with_several_prices_is_still_not_clear():
    copy = ("Title: Phone X 256GB\n\nMarkdown Content:\nnav\n# Phone X 256GB\nEGP 20,000 EGP 25,000 EGP 30,000\n"
            "\nPhone X 256GB\nEGP 21,000\n")
    assert extract.main_product_text(copy, "Phone X 256GB") is None


def test_a_big_store_that_opened_before_keeps_its_slots(monkeypatch):
    agent._HOSTS.clear()
    for url in ("https://www.jumia.com.eg/phone-1.html", "https://tinyshop.example/p/1"):
        agent._host(url).update(skip_until=time.time() + 3600, opened=True)
    assert not agent.site_skipped("https://www.jumia.com.eg/phone-2.html")
    assert agent.site_skipped("https://tinyshop.example/p/2")  # a small shop is still skipped
    agent._host("https://www.noon.com/egypt-en/x/p/").update(skip_until=time.time() + 3600)
    assert agent.site_skipped("https://www.noon.com/egypt-en/y/p/")  # never opened for us: skipped
    agent._HOSTS.clear()


def test_a_big_stores_search_page_is_asked_even_when_its_pages_were_slow(monkeypatch):
    monkeypatch.setattr(market, "current", lambda: market.MARKETS["EG"])
    monkeypatch.setattr(agent, "STORE_SEARCHES", {"EG": ["https://www.amazon.eg/s?k={q}"]})
    agent._HOSTS.clear()
    agent._host("https://www.amazon.eg/").update(slow_until=time.time() + 600)
    card = ('<div data-asin="B0CXYZ1234"><h2><a href="/dp/B0CXYZ1234"><span>Realme 12 Pro+ 512GB</span></a></h2>'
            '<span class="a-price"><span class="a-price-whole">21,999</span></span></div>')

    class R:
        status_code, text, url, headers = 200, f"<html>{card}</html>", "https://www.amazon.eg/s?k=realme", {}

        def raise_for_status(self):
            pass

    async def fake_get(client, url, host, timeout=0):
        return R()

    async def allowed(client, url):
        return True
    monkeypatch.setattr(agent, "_get_page", fake_get)
    monkeypatch.setattr(agent.fetchers, "robots_allows", allowed)
    got, errors = asyncio.run(agent._store_search(["realme 12 pro plus"]))
    assert [p.price for p in got] == [21999.0] and not errors
    assert agent._host("https://www.amazon.eg/")["slow_until"] == 0.0  # it answered: no longer slow
    agent._HOSTS.clear()


def test_an_offer_named_only_by_its_option_gets_the_page_name():
    P = agent.Product
    html = "<html><h1>Dior Sauvage Eau de Parfum</h1></html>"
    offers = [P("Flowrista", "100 مل", 10379, "https://flowrista.com/p/1"),
              P("Flowrista", "Dior Sauvage EDP 60 ml", 7000, "https://flowrista.com/p/1")]
    agent._name_weak_titles(offers, html)
    assert offers[0].title == "Dior Sauvage Eau de Parfum - 100 مل"
    assert offers[1].title == "Dior Sauvage EDP 60 ml"
    assert agent._weak_title("256GB / 8GB") and agent._weak_title("256GB / Black")  # (options only: 2026-12-31)


def test_a_bigger_sibling_is_not_the_requested_model():
    P = agent.Product
    titles = {"Realme 12 Pro 5G 256GB": [False, True], "Realme 12 Pro+ 5G 256GB": [True, False],
              "Realme 12 Pro Plus 256GB": [True, False], "Apple iPhone 16 Pro Max": [False, False]}
    for t, want in titles.items():
        p = P("x", t, 1, "https://a.eg/x")
        assert [agent._names_code(p, ["12 Pro+"]), agent._names_code(p, ["12 Pro"])] == want, t
    assert agent._names_code(P("x", "Apple iPhone 16 Pro 512GB", 1, "https://a.eg/x"), ["16 Pro"])
    assert not agent._names_code(P("x", "Apple iPhone 16 Pro Max 512GB", 1, "https://a.eg/x"), ["16 Pro"])


def test_prices_under_another_products_heading_are_not_this_ones():
    copy = ("Title: Apple iPhone 16 Pro 512GB\n\nMarkdown Content:\nnav\n# Apple iPhone 16 Pro 512GB Desert\n"
            "EGP 75,999\nAdd to cart\n\n### Apple iPhone 15 128GB Black\nEGP 40,399\n### Apple iPhone 16 256GB\n"
            "EGP 48,449\n")
    got = extract.main_product_text(copy, "Apple iPhone 16 Pro 512GB")
    assert got and got[1] == 75999.0 and got[2] is True
    related = ("Title: Phone Y 128GB\n\nMarkdown Content:\n# Phone Y 128GB\nEGP 9,999\nAdd to cart\nRecently viewed\n"
               "Phone Z 256GB EGP 15,000\n")
    assert extract.main_product_text(related, "Phone Y 128GB")[1] == 9999.0
