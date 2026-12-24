"""Clothes searches (live 2026-12-09: "جاكيت شتوي رجالي مقاس XL", first offer after 67 s): a big marketplace's
pages are opened side by side, a Shopify shop's own data settles the shopper's size with no LLM call, and a failed
second planner call doesn't stop the search."""
import asyncio
import json

import httpx
import pytest

from app import agent, fetchers, llm
from app.models import Product
from app.stores import shopify

REAL_CLIENT = httpx.AsyncClient


@pytest.fixture(autouse=True)
def _allowed(monkeypatch):
    async def allowed(client, url):
        return True
    monkeypatch.setattr(agent.fetchers, "robots_allows", allowed)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    yield
    fetchers._ROBOTS.clear()


def _peak(urls):
    now, peak = [0], [0]

    async def handler(request):
        now[0] += 1
        peak[0] = max(peak[0], now[0])
        await asyncio.sleep(0.05)
        now[0] -= 1
        return httpx.Response(200, text="<html></html>")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            sem = asyncio.Semaphore(20)
            await asyncio.gather(*(agent._fetch_page(c, sem, u) for u in urls), return_exceptions=True)
    asyncio.run(go())
    return peak[0]


def test_a_marketplace_gets_more_pages_at_once_than_a_small_shop():
    assert _peak([f"https://www.amazon.eg/dp/B0{i}" for i in range(10)]) == agent.MARKETPLACE_PARALLEL
    assert _peak([f"https://small-shop.test/p/{i}" for i in range(6)]) == agent.HOST_PARALLEL


def test_a_page_waiting_for_its_site_holds_no_shared_slot():
    """Eight shared slots, nine pages of one small shop and one page of another: the other shop's page isn't
    queued behind the pages waiting for the first shop's turn."""
    done = {}

    async def handler(request):
        await asyncio.sleep(0.3)
        done[request.url.host + request.url.path] = asyncio.get_running_loop().time()
        return httpx.Response(200, text="<html></html>")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            sem = asyncio.Semaphore(8)
            t0 = asyncio.get_running_loop().time()
            urls = [f"https://busy-shop.test/p/{i}" for i in range(9)] + ["https://other-shop.test/p/1"]
            await asyncio.gather(*(agent._fetch_page(c, sem, u) for u in urls))
            return done["other-shop.test/p/1"] - t0
    assert asyncio.run(go()) < 0.6


URL = "https://dreamstores-eg.com/products/winter-puffer-jacket"


def _jacket(xl_ok=True, xl_price=120000):
    return json.dumps({"title": "Winter Puffer Jacket", "variants": [
        {"title": "L / Black", "options": ["L", "Black"], "price": 120000, "available": True},
        {"title": "X-Large / Black", "options": ["X-Large", "Black"], "price": xl_price, "available": xl_ok}]})


EGP_SHOP = '<script>Shopify.currency = {"active":"EGP","rate":"1.0"};</script>'  # (an Egyptian shop's pages say so)


def _check(monkeypatch, data, options="مقاس XL"):
    asked = []

    def handler(request):
        if request.url.path.endswith(".js"):
            return httpx.Response(200, text=data)
        return httpx.Response(200, text=EGP_SHOP + "<html>big page</html>", headers={"content-type": "text/html"})

    async def no_llm(*a, **k):
        asked.append(k.get("step"))
        raise llm.LLMError("busy")
    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda *a, **k: REAL_CLIENT(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(llm, "ask_json", no_llm)
    monkeypatch.setattr(llm, "available", lambda: True)
    agent.new_search()
    picks = [Product("Dream Stores", "Winter Puffer Jacket", 1200, URL)]
    return asyncio.run(agent.checked_only(picks, options)), asked


def test_the_shoppers_size_is_settled_by_the_shops_own_data(monkeypatch):
    (shown, unchecked, gone), asked = _check(monkeypatch, _jacket())
    assert [(p.price, p.option_ok, p.verified) for p in shown] == [(1200.0, True, True)]
    assert not asked  # no LLM read
    (shown, _, gone), asked = _check(monkeypatch, _jacket(xl_ok=False))
    assert not shown and gone == 1 and not asked  # XL sold out: not shown, though L is for sale
    (shown, _, _), _ = _check(monkeypatch, _jacket(xl_price=125000))
    assert [p.price for p in shown] == [1250.0]  # the XL's own price


def test_size_names_match_whichever_way_they_are_written():
    variants = [("S", True, None), ("X-Large", True, None), ("XXL", False, None)]
    assert agent._option_hit("مقاس XL", variants)[0] == "X-Large"
    assert agent._option_hit("مقاس اكس لارج", variants)[0] == "X-Large"
    assert agent._option_hit("مقاس 2XL", variants)[0] == "XXL"
    assert agent._option_hit("مقاس L", variants) is None  # L isn't XL
    assert agent._option_hit("مقاس 43", [("42", True, None), ("EU 43", True, None)])[0] == "EU 43"


def test_shopify_live_data_keeps_its_options():
    html = shopify.live_html(_jacket())
    assert html.startswith(shopify.LIVE_MARK)
    from app import extract
    assert extract.variant_stock(html) == [("L / Black", True, 1200.0), ("X-Large / Black", True, 1200.0)]
    assert shopify.live_html(json.dumps({"title": "x", "variants": [
        {"title": "Default Title", "price": 5000, "available": True}]})) == shopify.LIVE_MARK


def test_the_first_plan_stands_when_the_market_replan_fails(monkeypatch):
    from app import websearch

    async def fake_ask(prompt, step="", **kw):
        if step == "plan_market":
            raise llm.LLMError("busy")
        return {"action": "search", "request": "جاكيت شتوي رجالي مقاس XL", "market_query": "سعر جاكيت شتوي رجالي",
                "queries": ["جاكيت شتوي رجالي"], "reply": "تمام"}

    async def fake_search(client, query, max_results=8, **kw):
        return [{"url": "https://shop.test/p", "title": "جاكيت", "snippet": "1,200 جنيه"}]
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(websearch, "search", fake_search)
    plan = asyncio.run(agent.plan_turn([{"role": "user", "text": "جاكيت شتوي رجالي مقاس XL"}]))
    assert plan["action"] == "search" and "market_checked" not in plan


def _reader_wait(monkeypatch, opened_offers: int) -> list[float]:
    """The deadline the reader got in a web round where `opened_offers` offers came from pages that opened."""
    from app import websearch
    from app.models import Product as P

    async def fake_search(client, query, max_results=8, **kw):
        return [{"url": f"https://shop{i}.com/products/jacket-{i}", "title": "", "snippet": ""} for i in range(30)]

    async def fake_fetch(client, sem, url, **kw):
        i = int(url.rsplit("-", 1)[1])
        if i >= opened_offers:
            raise httpx.ConnectError("x")
        return [P("S", f"Winter Jacket {i}", 1000 + i, url)], "<html></html>"
    waits = []

    async def reader(client, urls, deadline=12):
        waits.append(deadline)
        return {}, {}
    monkeypatch.setattr(websearch, "search", fake_search)
    monkeypatch.setattr(agent, "_fetch_page", fake_fetch)
    monkeypatch.setattr(agent.fetchers, "read_pages", reader)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    monkeypatch.setattr(agent, "_blocked_sites", lambda: asyncio.sleep(0, set()))
    monkeypatch.setattr(agent, "_remember_sites", lambda *a: None)
    asyncio.run(agent._web_find(["جاكيت شتوي"]))
    return waits


def test_the_reader_waits_less_when_the_opened_pages_gave_plenty(monkeypatch):
    assert _reader_wait(monkeypatch, 3) == [agent.READER_DEADLINE]
    assert _reader_wait(monkeypatch, 16) == [agent.READER_SHORT]


def test_the_page_checks_keep_to_the_whole_checks_time(monkeypatch):
    """20 Amazon pages that all arrived in time took 45 s to check one by one on the free server (live 2026-12-09):
    pages still waiting when the check's time is up aren't checked, and their offers aren't shown."""
    import time as _time
    from app.models import Product as P

    async def fake_fetch(client, sem, url, **kw):
        return [P("Amazon.eg", "Leather Jacket", 2000, url, in_stock=True)], "<html>2,000</html>"

    def slow(p, html):  # stands for reading a 1 MB page on the free server's CPU
        _time.sleep(0.3)
    monkeypatch.setattr(agent, "_fetch_page", fake_fetch)
    monkeypatch.setattr(agent, "_note_other_sellers", slow)
    monkeypatch.setattr(agent, "VERIFY_TOTAL", 0.5)
    agent.new_search()
    picks = [P("Amazon.eg", "Leather Jacket", 2000, f"https://www.amazon.eg/dp/B0JACKET{i}") for i in range(8)]
    t = _time.monotonic()
    shown, unchecked, gone = asyncio.run(agent.checked_only(picks, use_llm=False))
    assert _time.monotonic() - t < 1.6
    assert 1 <= len(shown) < 8 and len(shown) + len(unchecked) == 8


def test_llm_reads_start_while_the_next_pages_are_still_checked(monkeypatch):
    """A size on Amazon pages needs an LLM read of each page: each starts as soon as its page's own check sends it,
    not after the last page was checked (live 2026-12-09: the checks used the whole time, no read ran, 6 of 59)."""
    import time as _time
    from app import extract
    from app.models import Product as P

    async def fake_fetch(client, sem, url, **kw):
        return [], "<html><body>jacket page</body></html>"

    def slow_sold_out(*a, **k):  # stands for checking a 1 MB page on the free server's CPU
        _time.sleep(0.2)
        return False

    async def read(url, page, title, spread=0, wanted="", reuse=False):
        await asyncio.sleep(0.5)
        return P("Amazon.eg", title, 1000, url, in_stock=True)
    monkeypatch.setattr(agent, "_fetch_page", fake_fetch)
    monkeypatch.setattr(extract, "_page_says_sold_out", slow_sold_out)
    monkeypatch.setattr(agent, "_read_main_price", read)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    monkeypatch.setattr(agent, "VERIFY_TOTAL", 1.3)
    monkeypatch.setattr(agent, "VERIFY_LLM_MIN", 0)
    agent.new_search()
    picks = [P("Amazon.eg", "Women Winter Jacket", 1000, f"https://www.amazon.eg/dp/B0WJACKET{i}") for i in range(6)]
    shown, _, _ = asyncio.run(agent.checked_only(picks))
    assert len(shown) >= 3


def test_a_preview_never_shows_items_made_for_the_other_one_of_women_and_men():
    seen = agent.Shown()
    seen.changed(agent._wanted_words({"request": "جاكيت شتوي حريمي"}, "جاكيت شتوي حريمي مقاس L"))
    assert seen.contradicts("Men's Puffer Jacket with Hood, Navy Blue")
    assert not seen.contradicts("Women's Puffer Jacket, Green")
    assert not seen.contradicts("Puffer Jacket, Black")


def _card(price, **kw):
    from app.models import Product as P
    p = P("Amazon.eg", "Men's Puffer Jacket", price, f"https://www.amazon.eg/dp/B0J{price}")
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def test_the_cheapest_price_line_names_only_a_card_that_confirms_it():
    """Live 2026-12-09: "cheapest checked price 600" was a card marked as a doubtful model."""
    picks = [_card(600, suspect=True), _card(929, option="مقاس XL", option_ok=None),
             _card(999, option="مقاس XL", option_ok=True)]
    assert "999" in agent._honest_summary("", picks) and "600" not in agent._honest_summary("", picks)
    unsure = agent._honest_summary("", picks[:2])
    assert "929" in unsure and "اتأكد من المقاس" in unsure


def test_a_confirmed_size_comes_first():
    picks = [_card(929, option="مقاس XL", option_ok=None, fit_rank=0), _card(999, option="مقاس XL", option_ok=True, fit_rank=1)]
    assert [p.price for p in agent._show_order(picks)] == [999, 929]
    picks = [_card(929, option="مقاس XL", option_ok=None), _card(999, option="مقاس XL", option_ok=True)]
    assert [p.price for p in agent._show_order(picks)] == [999, 929]


def test_with_no_model_a_size_alone_is_not_searched_for(monkeypatch):
    """Live 2026-12-09: jeans in XL with every model resting brought HP laptop batteries "SR04XL"."""
    from app.query import english_words
    assert agent._names_product(english_words("بنطلون جينز رجالي مقاس XL"), "بنطلون جينز رجالي مقاس XL")
    assert not agent._names_product("men xl", "حاجة رجالي مقاس XL")
    assert agent._names_product("adidas 42", "اديداس 42") and agent._names_product("a56", "a56")
    from app.query import same_kind, kinds_in
    wanted = kinds_in(english_words("بنطلون جينز رجالي مقاس XL"))
    assert not same_kind("Generic HP SR04XL Laptop Battery for HP Omen 15", wanted)
    assert same_kind("Men's Slim Fit Denim Jeans", wanted)


def test_smaller_shops_that_timed_out_among_all_pages_get_a_second_try(monkeypatch):
    """Live 2026-12-10: shoe shops "TimeoutError" in a search (every page at once on the free server) opened in 1-4 s
    alone, and Amazon answered with its robot check: one store was left. A smaller shop's page that only timed out is
    opened once more, side by side with the reader service, and its offers count."""
    from app import websearch
    from app.models import Product as P
    tries: dict[str, int] = {}

    async def fake_search(client, query, max_results=8, **kw):
        return [{"url": f"https://shoes{i}.com/products/sneaker-{i}", "title": "", "snippet": ""} for i in range(3)]

    async def fake_fetch(client, sem, url, **kw):
        tries[url] = tries.get(url, 0) + 1
        if tries[url] == 1 or url.endswith("-2"):
            raise httpx.ReadTimeout("slow")
        return [P("S", f"Sneaker {url[-1]}", 1000, url)], "<html></html>"

    async def reader(client, urls, deadline=12):
        return {}, {u: "reader couldn't open it" for u in urls}
    monkeypatch.setattr(websearch, "search", fake_search)
    monkeypatch.setattr(agent, "_fetch_page", fake_fetch)
    monkeypatch.setattr(agent.fetchers, "read_pages", reader)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    monkeypatch.setattr(agent, "_blocked_sites", lambda: asyncio.sleep(0, set()))
    monkeypatch.setattr(agent, "_remember_sites", lambda *a: None)
    products, errors = asyncio.run(agent._web_find(["كوتشي"]))
    assert sorted(p.title for p in products) == ["Sneaker 0", "Sneaker 1"]
    assert "shoes0.com" not in errors and "shoes2.com" in errors


def _amazon_like_page() -> str:
    cats = "".join(f'<option value="search-alias={i}">Category {i} long name</option>' for i in range(60))
    sizes = "".join(f'<option value="{i},B0X{i}" class="{"dropdownAvailable" if s in ("41 EU", "43 EU", "43") else "dropdownUnavailable"}">{s}</option>'
                    for i, s in enumerate(["24 EU", "25 EU", "40 EU", "41 EU", "42 EU", "43", "43 EU", "44 EU"]))
    return (f'<html><head><title>PUMA Day Active Sneaker</title></head><body><select>{cats}</select>'
            f'<h1 id="title">PUMA Unisex Day Active Sneaker</h1><span class="a-offscreen">EGP 2,000.00</span>'
            f'<select name="dropdown_selected_size_name">{sizes}</select><div id="availability">In Stock</div></body></html>')


def test_a_size_menu_after_a_long_category_menu_still_settles_the_size(monkeypatch):
    """Live 2026-12-11: Amazon shoe pages list 30 search categories before the size menu; the choices kept for the
    size check were cut before "43 EU" (marked available), so 4 of 6 cards said "check size 43". Every choice is kept
    for the check (a greyed-out size needs no LLM read), and the size goes first in the LLM's copy."""
    seen = []

    async def fake(prompt, **kw):
        seen.append(prompt.split("CHOICES ON THE PAGE: ")[1][:120])
        return {"same_product": True, "price": 2000, "currency": "EGP", "in_stock": True,
                "option": {"offered": True, "available": True}}
    monkeypatch.setattr(agent.llm, "ask_json", fake)
    agent.new_search()
    url, title = "https://www.amazon.eg/dp/B0CM1JRJJH", "PUMA Unisex Day Active Sneaker"
    ok = asyncio.run(agent._read_main_price(url, _amazon_like_page(), title, wanted="مقاس 43"))
    assert ok.price == 2000 and ok.option_ok is True and "43 EU" in seen[0]
    off = asyncio.run(agent._read_main_price(url, _amazon_like_page(), title, wanted="مقاس 42"))
    assert off.option_ok is False and len(seen) == 1


def test_a_shopify_collection_page_is_read_as_its_product_data(monkeypatch):
    """Live 2026-12-10: shoe shops' collection pages (~400 KB) timed out among all the pages on the free server. A
    /collections/<name> page is asked for as its products.json (a few KB, each product's stock), with the shop's trust
    from its home page; the title doesn't name the first size for sale (the shopper's size is checked later)."""
    from app import websearch
    asked = []
    data = {"products": [{"title": "Running Shoe Pro", "handle": "running-shoe-pro", "vendor": "Shoes",
                          "variants": [{"id": 1, "title": "41", "price": "1500.00", "available": True},
                                       {"id": 2, "title": "43", "price": "1500.00", "available": True}],
                          "images": []}]}

    def handler(request):
        asked.append(str(request.url))
        if request.url.path.endswith("/products.json"):
            return httpx.Response(200, json=data)
        return httpx.Response(200, text=EGP_SHOP + "<html><body>Contact us 01012345678 cash on delivery return policy "
                                        "<a href='tel:01012345678'>call</a></body></html>")

    async def fake_search(client, query, max_results=8, **kw):
        return [{"url": "https://shoes.example.com/collections/running", "title": "", "snippet": ""}]
    monkeypatch.setattr(agent.httpx, "AsyncClient",
                        lambda *a, **kw: REAL_CLIENT(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(websearch, "search", fake_search)
    monkeypatch.setattr(agent.llm, "available", lambda: False)
    monkeypatch.setattr(agent, "_blocked_sites", lambda: asyncio.sleep(0, set()))
    monkeypatch.setattr(agent, "_remember_sites", lambda *a: None)
    products, errors = asyncio.run(agent._web_find(["running shoes"]))
    assert [(p.title, p.price, p.in_stock) for p in products] == [("Running Shoe Pro", 1500, True)]
    assert products[0].url == "https://shoes.example.com/products/running-shoe-pro"
    assert products[0].trust_score is not None
    assert not any(u.rstrip("/").endswith("/collections/running") for u in asked)


def test_a_marketplace_size_menu_data_settles_the_size(monkeypatch):
    """Amazon pages whose sizes load behind a "See available options" button still carry each size's state in their
    page data ({"dimensionValueDisplayText": "43 EU", "dimensionValueState": "AVAILABLE"}): read as the page's
    options, a sold-out size needs no LLM read and an available one reaches the read as "in stock"."""
    data = ('{"sortedDimValuesForAllDims":{"size_name":['
            '{"defaultAsin":"B1","dimensionValueState":"UNAVAILABLE","dimensionValueDisplayText":"42 EU"},'
            '{"defaultAsin":"B2","dimensionValueState":"AVAILABLE","dimensionValueDisplayText":"43 EU"},'
            '{"defaultAsin":"B3","dimensionValueState":"SELECTED","dimensionValueDisplayText":"44 EU"}]}}')
    html = (f'<html><head><title>adidas Run 70s</title></head><body><h1>adidas Men Run 70s</h1>'
            f'<span class="a-offscreen">EGP 2,239.00</span><script type="a-state">{data}</script></body></html>')
    seen = []

    async def fake(prompt, **kw):
        seen.append(prompt)
        return {"same_product": True, "price": 2239, "currency": "EGP", "in_stock": True,
                "option": {"offered": True, "available": True}}
    monkeypatch.setattr(agent.llm, "ask_json", fake)
    agent.new_search()
    url, title = "https://www.amazon.eg/dp/B0CYTD7C5W", "adidas Men Run 70s"
    off = asyncio.run(agent._read_main_price(url, html, title, wanted="مقاس 42"))
    assert off.option_ok is False and not seen
    ok = asyncio.run(agent._read_main_price(url, html, title, wanted="مقاس 43"))
    assert ok.option_ok is True and (not seen or "43 EU: in stock" in seen[-1])


def test_a_marketplace_product_s_sizes_with_buyable_flags_are_its_options():
    from app import extract
    html = ('<html><script>window.__STORE__={"products":[{"simples":['
            '{"sku":"a","name":"43","isBuyable":false},{"sku":"b","name":"44","isBuyable":true}]}]}</script></html>')
    assert extract.variant_stock(html) == [("43", False, None), ("44", True, None)]


def test_the_summary_never_recommends_an_item_or_store_that_no_card_shows():
    """Live 2026-12-14: "the best choice is the Miza jacket on Amazon" over one Jumia card."""
    from app.models import Product as P
    picks = [P("Jumia", "جاكيت شتوي أولادي مبطن", 619, "https://www.jumia.com.eg/kids-jacket-123.html")]
    text = agent._honest_summary("أفضل خيار هو جاكيت Miza المتاح على أمازون. الجاكيت ده مبطن ودافي. "
                                 "جاكيت جوميا ده مناسب للسن.", picks)
    assert "Miza" not in text and "أمازون" not in text
    assert "مبطن ودافي" in text and "مناسب للسن" in text
