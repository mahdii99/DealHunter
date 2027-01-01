import asyncio
import json
import os
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import agent, extract, llm, main
from app.extract import extract_products
from app.query import parse_query
from app.ranking import rank
from app.stores import BTech, Jumia

FIX = Path(__file__).parent / "fixtures"



@pytest.fixture(autouse=True)
def _llm_state_in_tmp(tmp_path, monkeypatch):
    from app import llm
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    from app import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)  # .env may point at the real database
    if pg := os.getenv("TEST_DATABASE_URL"):  # also run against a real Postgres (an empty test database!)
        monkeypatch.setenv("DATABASE_URL", pg)
        for table in ("searches", "prices", "blocked_sites", "usage", "reports", "feedback", "events"):
            db._db.run(f"DROP TABLE IF EXISTS {table}")
        db.close()
    yield
    db.close()

def test_parse_arabic_query():
    q = parse_query("عايز باور بانك 10000 مللي تحت 1000 جنيه")
    assert q.keywords == ["power", "bank"]
    assert q.must_have == ["10000mah"]
    assert q.max_price == 1000


def test_jumia_parser():
    items = Jumia().parse((FIX / "jumia.html").read_text(encoding="utf-8"))
    assert len(items) == 4 and items[0].price == 1150 and items[0].old_price == 1400


def test_btech_real_page_generic_extraction():
    items = BTech().parse((FIX / "btech.html").read_text(encoding="utf-8"))
    assert len(items) >= 15
    wiwu = next(p for p in items if p.title.startswith("Wiwu Wi-P032"))
    assert wiwu.price == 399 and wiwu.coupon_price == 349 and wiwu.old_price is None
    assert wiwu.url == "https://btech.com/en/p/wiwu-wi-p032-wired-power-bank-10000-mah-2-ports-black"
    assert wiwu.image.startswith("https://media.btech.com/catalogs/8/f/0/c/8f0c6156")


def test_generic_extraction_jsonld():
    html = '<script type="application/ld+json">{"@type":"ItemList","itemListElement":[{"@type":"Product",' \
           '"name":"Test Power Bank 10000mAh","url":"/p/1","offers":{"price":"450.00"}}]}</script>'
    [p] = extract_products(html, "X", "https://x.com")
    assert (p.price, p.url) == (450, "https://x.com/p/1")


def test_rules_ranking_on_real_btech_page():
    products = BTech().parse((FIX / "btech.html").read_text(encoding="utf-8"))
    ranked = rank(products, parse_query("باور بانك 10000 مللي تحت 1000"))
    assert ranked and all("10000" in p.title.replace(",", "") and p.price <= 1000 for p in ranked)
    assert not any("Earbuds" in p.title or "Watch" in p.title for p in ranked)
    assert (ranked[0].price, ranked[0].coupon_price) == (399, 349)


def test_agent_with_fake_llm(monkeypatch):
    page = (FIX / "btech.html").read_text(encoding="utf-8")
    store = agent.ALL_STORES[0]

    async def fake_search(client, text):
        return store.parse(page)

    replies = iter([
        {"understood": "باور بانك 10000", "queries": ["power bank 10000mah"],
         "requirements": ["10000 mAh"], "avoid": ["bundles"], "max_price": 900, "min_price": None},
        {"matches": [{"id": 1, "note": "تلات منافذ"}, {"id": 0, "note": "أرخص واحد"}], "summary": "خد الـ Wiwu"},
    ])

    async def fake_ask(prompt, timeout=30, prefer=None, spread=0, budget=None, **kw):
        return next(replies)

    monkeypatch.setattr(store, "search", fake_search)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    out = asyncio.run(agent.run("باور بانك 10000 تحت 900"))
    assert out["mode"] == "llm" and out["summary"] == "خد الـ Wiwu"
    eff = [r["coupon_price"] or r["price"] for r in out["results"]]
    assert eff == sorted(eff)
    assert all(r["price"] <= 900 for r in out["results"]) and out["results"][0]["note"] == "أرخص واحد"


def test_llm_skips_busy_model_and_remembers(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    llm._COOLDOWN.clear()
    llm._LAST_GOOD.clear()
    calls = []

    async def fake_gemini(client, model, prompt):
        calls.append(model)
        if model == "gemini-flash-lite-latest":
            return httpx.Response(503, json={"error": "busy"})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"ok": 1}'}]}}]})

    async def no_list(client, provider):
        return []

    monkeypatch.setattr(llm, "_list_models", no_list)
    monkeypatch.setattr(llm, "_gemini", fake_gemini)
    assert asyncio.run(llm.ask_json("x")) == {"ok": 1}
    assert calls == ["gemini-flash-lite-latest", "gemini-flash-latest"]
    calls.clear()
    assert asyncio.run(llm.ask_json("y")) == {"ok": 1}
    assert calls == ["gemini-flash-latest"]  # busy one is skipped, last good one goes first


def test_llm_falls_back_to_groq_with_listed_model(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GROQ_API_KEY", "g")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    llm._MODEL_CACHE.clear()
    llm._COOLDOWN.clear()
    llm._LAST_GOOD.clear()

    async def fake_list(client, provider):
        return ["gemini-3-flash", "gemini-3-flash-image"] if provider == "gemini" else ["whisper-large-v3", "new-llama-x"]

    async def busy_gemini(client, model, prompt):
        return httpx.Response(429, json={"error": "quota"})

    used = []

    async def fake_groq(client, model, prompt):
        used.append(model)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 2}'}}]})

    async def no_sleep(_):
        return None

    monkeypatch.setattr(llm, "_list_models", fake_list)
    monkeypatch.setattr(llm, "_gemini", busy_gemini)
    monkeypatch.setattr(llm, "_groq", fake_groq)
    monkeypatch.setattr(llm.asyncio, "sleep", no_sleep)
    assert asyncio.run(llm.ask_json("x")) == {"ok": 2}
    assert used == ["new-llama-x"]


def test_image_proxy_only_public_addresses_and_shrinks_big_photos(monkeypatch):
    import io
    from fastapi.testclient import TestClient
    from PIL import Image
    from app import main
    ips = {"cdn.shop.com": "93.184.216.34", "inside.shop.com": "10.0.0.7", "metadata.local": "169.254.169.254"}

    async def fake_resolve(host):
        return [(0, 0, 0, "", (ips.get(host, "127.0.0.1"), 443))]

    big = io.BytesIO()
    Image.new("RGB", (3000, 2000), "red").save(big, "JPEG")
    calls = []

    async def fake_get(url, headers=None):
        calls.append(url)
        if url.endswith("/moved.jpg"):
            return httpx.Response(302, headers={"location": "https://metadata.local/x"}, request=httpx.Request("GET", url))
        return httpx.Response(200, content=big.getvalue(), headers={"content-type": "image/jpeg"},
                              request=httpx.Request("GET", url))

    monkeypatch.setattr(main, "_resolve", fake_resolve)
    monkeypatch.setattr(main._img_client, "get", fake_get)
    main._thumbs.clear()
    c = TestClient(main.app)
    assert c.get("/img", params={"u": "https://inside.shop.com/x.jpg"}).status_code == 400   # private network
    assert c.get("/img", params={"u": "http://cdn.shop.com/x.jpg"}).status_code == 400       # not https
    assert c.get("/img", params={"u": "https://cdn.shop.com/moved.jpg"}).status_code == 400  # redirect inside
    r = c.get("/img", params={"u": "https://cdn.shop.com/big.jpg"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    assert max(Image.open(io.BytesIO(r.content)).size) <= main.THUMB_PX
    n = len(calls)
    c.get("/img", params={"u": "https://cdn.shop.com/big.jpg"})
    assert len(calls) == n  # the second time it's served from memory


def test_agent_web_mode_finds_stores_itself(monkeypatch):
    from app import trust, websearch
    page = (FIX / "btech.html").read_text(encoding="utf-8")

    searched = []

    async def fake_search(client, query, max_results=8, exclude_domains=None, include_domains=None):
        searched.append("famous" if include_domains else "other" if exclude_domains else "check: " + query)
        return [{"url": "https://btech.com/en/s?q=power+bank", "title": "", "snippet": ""},
                {"url": "https://www.youtube.com/watch?v=x", "title": "", "snippet": ""},
                {"url": "https://unknown-shop.com/p/1", "title": "", "snippet": ""}]

    async def fake_fetch(client, sem, url, **kw):
        if "btech" in url:
            ps = extract_products(page, trust.store_name(url), "https://btech.com", "https://btech.com/en/p/{slug}")
            for p in ps:
                p.store, p.trusted = trust.store_name(p.url), trust.is_known(p.url)
            return ps, page
        raise RuntimeError("blocked")

    replies = iter([
        {"understood": "x", "web_queries": ["power bank 10000mah price egypt"], "queries": ["power bank"],
         "requirements": [], "avoid": [], "max_price": None, "min_price": None},
        {"matches": [{"id": 0, "note": "ok"}], "summary": "s"},
    ])

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        if "Use these results to check" in prompt:  # the plan check sees the web results for the shopper's words
            assert "power bank 10000mah price egypt" in prompt
            return {"understood": "باور بانك", "web_queries": ["سعر باور بانك 10000", "power bank 10000mAh egypt"],
                    "model_codes": [], "requirements": ["10000 mAh"], "changed": True}
        return next(replies)

    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(websearch, "search", fake_search)
    monkeypatch.setattr(agent, "_fetch_page", fake_fetch)

    async def direct_must_not_run(queries):
        raise AssertionError("no store-specific search in web mode")

    monkeypatch.setattr(agent, "_search_all", direct_must_not_run)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    out = asyncio.run(agent.run("باور بانك 10000"))
    assert out["source"] == "web"
    assert out["results"][0]["store"] == "B.TECH" and out["results"][0]["trusted"] is True
    assert "unknown-shop.com" in out["store_errors"] and "youtube.com" not in out["store_errors"]
    # one check search of the shopper's own words, then each checked query on famous stores and on the other shops
    assert searched[0] == "check: باور بانك 10000" and sorted(searched[1:]) == ["famous", "famous", "other", "other"]
    assert out["queries"] == ["سعر باور بانك 10000", "power bank 10000mAh egypt"]


def test_trust_helpers():
    from app import trust
    assert trust.store_name("https://www.amazon.eg/dp/X") == "Amazon.eg" and trust.is_known("https://fakejumia.com.eg/x") is False
    assert trust.is_known("https://www.jumia.com.eg/x") and not trust.is_shop_candidate("https://m.youtube.com/x")


def test_shopify_style_listing_cents_link_and_condition():
    html = """<html><body>
    <div class="card"><a href="/products/hp-zbook-fury-15-g7">HP ZBook Fury 15 G7 | 15.6 FHD</a>
      <span class="price">LE 36,499.00</span></div>
    <div class="card"><a href="/products/hp-zbook-14u-g6">HP ZBook 14u G6</a><span>LE 19,999.00</span></div>
    <script>var meta = {"products":[
      {"id": 111, "handle": "hp-zbook-fury-15-g7", "title": "HP ZBook Fury 15 G7 | 15.6 FHD", "price": 3649900,
       "tags": ["Pre-Owned", "HP"]},
      {"id": 222, "title": "HP ZBook 14u G6", "price": 1999900, "product_type": "Laptop"}
    ]};</script></body></html>"""
    items = {p.title: p for p in extract_products(html, "montag", "https://shop.example/collections/zbook")}
    fury, g6 = items["HP ZBook Fury 15 G7 | 15.6 FHD"], items["HP ZBook 14u G6"]
    assert fury.price == 36499 and g6.price == 19999
    assert fury.url == "https://shop.example/products/hp-zbook-fury-15-g7"
    assert g6.url == "https://shop.example/products/hp-zbook-14u-g6"  # found via the page's own link
    assert fury.condition == "used" and g6.condition is None


def test_variants_collapse_and_cents_outlier():
    from app.models import Product
    u = "https://s.example/products/x"
    ps = [Product("s", "X", 40499, u), Product("s", "X", 4349900, u), Product("s", "X", 51999, u),
          Product("s", "Y", 1.0, "https://s.example/products/y")]
    out = agent._cheapest_variant(ps)
    assert [(p.title, p.price) for p in out] == [("X", 40499)]


def test_a_menus_dear_dishes_keep_their_prices():
    """2026-12-28: a pizza menu (one link for every dish) showed its 595 EGP deal at 5.95, and a 615.3 one at 6.153."""
    from app.models import Product
    u = "https://menu.example/roma-pizza"
    ps = [Product("m", "صوص رانش", 10, u), Product("m", "اتنين بيتزا والتالتة مجانا", 595, u),
          Product("m", "Akeela Duetto", 615.3, u)]
    out = agent._cheapest_variant(ps)
    assert [p.price for p in ps] == [10, 595, 615.3]
    assert [(p.title, p.price) for p in out] == [("صوص رانش", 10)]


def test_a_menu_gives_a_meal_never_its_ketchup():
    from app.models import Product
    u = "https://menu.example/x"
    names = [("اكسترا كاتشب", 5), ("مياه معدنية", 8), ("صوص ثومية", 30), ("عصير مانجو", 95), ("كولا دايت", 20), ("كول سلو", 25),
             ("بيتزا مارجريتا وسط", 160), ("وجبة عائلية", 450), ("عرض 2 بيتزا", 299)]
    out = agent._cheapest_variant([Product("m", t, p, u) for t, p in names])
    assert [(p.title, p.price) for p in out] == [("عرض 2 بيتزا", 299)]
    sizes = [Product("m", f"برفان {n} مل", 100 + n, "https://p.example/1") for n in range(10)]
    assert agent._cheapest_variant(sizes)[0].price == 100
    assert all(agent.menu_extra(t) for t in ("صوص سموكي رانش", "مياه معدنيه صغيرة", "Garlic Dip", "كومبو", "خليها كومبو - صغير", "BBQ Sauce"))
    assert not any(agent.menu_extra(t) for t in ("فراخ بالصوص الحار وجبة", "Chicken Burger Meal", "بيتزا مشكل جبن", "مانش مارجريتا"))


def test_llm_reads_page_without_structured_data(monkeypatch):
    html = '<html><body><div><a href="/dp/B01">HP ZBook Firefly 14 G10</a> EGP 52,999</div></body></html>'

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        assert "HP ZBook Firefly 14 G10 [link: /dp/B01]" in prompt and "52,999" in prompt
        return {"products": [{"title": "HP ZBook Firefly 14 G10", "price": 52999, "url": "/dp/B01", "condition": "new"},
                             {"title": "junk", "price": "n/a"}]}

    monkeypatch.setattr(llm, "ask_json", fake_ask)
    [p] = asyncio.run(agent._llm_read_page("https://www.amazon.eg/s?k=zbook", html, "hp zbook"))
    assert (p.price, p.url, p.store, p.trusted) == (52999, "https://www.amazon.eg/dp/B01", "Amazon.eg", True)


def test_guessed_budget_is_ignored(monkeypatch):
    page = (FIX / "btech.html").read_text(encoding="utf-8")
    store = agent.ALL_STORES[0]

    async def fake_search(client, text):
        return store.parse(page)

    replies = iter([
        {"understood": "x", "queries": ["power bank"], "requirements": [], "avoid": [], "max_price": 300, "min_price": None},
        {"matches": [{"id": 0, "note": "n"}], "summary": "s"},
    ])

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        return next(replies)

    monkeypatch.setattr(store, "search", fake_search)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    out = asyncio.run(agent.run("عايز باور بانك سعره حلو"))
    assert out["candidates_checked"] > 0 and out["max_price"] is None and out["results"]


def test_small_shop_trust_signals():
    from app import trust
    good = """<html><body><p>Hotline: 0100 123 4567</p><p>الدفع عند الاستلام متاح</p>
      <a href="/pages/return-policy">Return Policy</a><p>ضمان سنة</p><p>12 شارع عباس العقاد، مدينة نصر، القاهرة</p>
      <a href="https://facebook.com/smallshop">fb</a></body></html>"""
    score, signals = trust.page_signals(good, "https://smallshop.com.eg/p/1", True)
    assert score >= 80 and "دفع عند الاستلام" in signals and "رقم تليفون مصري" in signals
    shady, sig2 = trust.page_signals("<p>High copy master copy watch, order now</p>", "http://cheapx.shop/p", False)
    assert shady < 20 and any("كوبي" in x for x in sig2)
    assert trust.page_signals("", "https://www.amazon.eg/dp/1", False)[0] == 100


def test_discount_percent():
    from app.models import Product
    assert agent._discount(Product("s", "x", 750, "u", old_price=1000)) == 25
    assert agent._discount(Product("s", "x", 399, "u", coupon_price=349)) == 13
    assert agent._discount(Product("s", "x", 500, "u")) is None


def test_budget_needs_price_words():
    assert not agent._states_budget("مكواه باناسونيك 2200 وات ياباني بخار 650")
    assert not agent._states_budget("عايز موبايل سعره حلو")
    assert agent._states_budget("باور بانك تحت 700")
    assert agent._states_budget("سماعة في حدود 1500 جنيه")
    assert agent._states_budget("laptop under 30000")


def test_sold_out_detection():
    page = """<html><head><script type="application/ld+json">{"@type":"Product","name":"سخان مياه غاز فريش، 6 لتر، غاز طبيعي",
      "offers":{"price":"3330","priceCurrency":"EGP","availability":"https://schema.org/InStock"}}</script></head>
      <body><h1>سخان مياه غاز فريش، 6 لتر، غاز طبيعي</h1><span>3,330 جنيه</span><button>غير متوفر</button>
      <a>اعلمني</a><div class="related">Other heater 2,000 Add to cart</div></body></html>"""
    [p] = extract_products(page, "elghazawy", "https://elghazawy.com/p/1")
    assert p.in_stock is False  # the buy box wins over the page data that still says InStock

    data_oos = '<script type="application/ld+json">{"@type":"Product","name":"Olympic Hero Plus 50L",' \
               '"offers":{"price":"3900","availability":"http://schema.org/OutOfStock"}}</script><h1>Olympic Hero Plus 50L</h1>'
    assert extract_products(data_oos, "e", "https://e.com/p")[0].in_stock is False

    listing = """<div class="product outofstock"><a href="/p/heater-a">Heater A</a> 1,000</div>
      <div class="product instock"><a href="/p/heater-b">Heater B</a> 1,200 <button>Add to cart</button></div>
      <script>var d={"items":[{"name":"Heater A","url":"/p/heater-a","price":1000},
      {"name":"Heater B","url":"/p/heater-b","price":1200}]};</script>"""
    items = {p.title: p.in_stock for p in extract_products(listing, "s", "https://s.com/c/heaters")}
    assert items == {"Heater A": False, "Heater B": None}


def test_dedupe_same_item():
    from app.models import Product
    a = Product("H", "سخان أوليمبيك هيرو 50 لتر", 4270, "https://alhaythamgroup.com/en/product/x")
    b = Product("H", "سخان  أوليمبيك هيرو 50 لتر!", 4270, "https://alhaythamgroup.com/")
    c = Product("H", "سخان أوليمبيك هيرو 50 لتر", 4300, "https://alhaythamgroup.com/en/product/y")
    out = agent._dedupe([b, a, c])
    assert len(out) == 2 and any(p.url.endswith("/x") for p in out)


def test_small_price_never_divided_by_100():
    html = """<p>Hero 50L</p><span>4,399.00 EGP</span><span>rating 43.99</span>
      <script>var x={"items":[{"name":"Olympic Hero 50L heater","price":4399,"url":"/p/hero"}]};</script>"""
    [p] = extract_products(html, "s", "https://s.com/c")
    assert p.price == 4399


def test_chat_follow_up_refines_previous_request(monkeypatch):
    """'سامسونج بس' after a phone search: the planner sees the chat + current request and the search uses the
    merged request, and the budget guard checks what the shopper actually wrote."""
    page = (FIX / "btech.html").read_text(encoding="utf-8")
    store = agent.ALL_STORES[0]
    prompts = []

    async def fake_search(client, text):
        return store.parse(page)

    replies = iter([
        {"action": "search", "request": "موبايل سامسونج مش غالي بطاريته تكمل يومين", "need_based": True,
         "understood": "هدور على سامسونج بس", "suggested_products": ["Samsung Galaxy A16 (5000 mAh)"],
         "queries": ["samsung galaxy a16"], "requirements": ["Samsung", "battery 5000 mAh or more"],
         "avoid": [], "max_price": 7000, "min_price": None},
        {"matches": [{"id": 0, "note": "ok"}], "summary": "s"},
    ])

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        prompts.append(prompt)
        return next(replies)

    monkeypatch.setattr(store, "search", fake_search)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    from app import main, websearch
    monkeypatch.setattr(websearch, "available", lambda: False)
    c = TestClient(main.app)
    r = c.post("/api/chat", json={
        "request": "موبايل مش غالي بطاريته تكمل يومين",
        "messages": [{"role": "user", "text": "عايز موبايل مش غالي بطاريته تكمل يومين"},
                     {"role": "assistant", "text": "Shown: 1) Redmi 14C - 5500 EGP (B.TECH)"},
                     {"role": "user", "text": "لا انا عايز سامسونج بس"}]})
    d = r.json()
    assert r.status_code == 200 and d["action"] == "search"
    assert d["request"] == "موبايل سامسونج مش غالي بطاريته تكمل يومين"
    assert d["suggested_products"] == ["Samsung Galaxy A16 (5000 mAh)"]
    assert d["max_price"] is None  # the shopper never wrote a budget, the planner guessed 7000
    assert "Current request (from the previous search): موبايل مش غالي" in prompts[0]
    # the chat comes last: the long fixed instructions before it are a prefix the provider caches between searches
    assert prompts[0].rstrip().endswith("لا انا عايز سامسونج بس")
    assert prompts[0].index('"budget_cleared"') < prompts[0].index("لا انا عايز سامسونج بس")
    assert "Samsung Galaxy A16" in prompts[1]  # the judge knows which products fit the need


def test_chat_asks_when_too_vague(monkeypatch):
    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        return {"action": "ask", "question": "الهدية لمين؟", "options": ["لراجل", "لست", 3]}

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    from app import main
    d = TestClient(main.app).post("/api/chat", json={"messages": [{"role": "user", "text": "عايز هدية"}]}).json()
    assert d["action"] == "ask" and d["question"] == "الهدية لمين؟" and d["options"] == ["لراجل", "لست"]
    assert d["results"] == []


def test_chat_without_llm_appends_follow_up(monkeypatch):
    seen = []

    async def fake_rules(raw, note):
        seen.append(raw)
        return {"mode": "rules", "results": [], "request": raw, "store_errors": {}, "candidates_checked": 0}

    monkeypatch.setattr(llm, "available", lambda: False)
    monkeypatch.setattr(agent, "run_rules", fake_rules)
    from app import main
    d = TestClient(main.app).post("/api/chat", json={
        "request": "power bank", "messages": [{"role": "user", "text": "anker"}]}).json()
    assert seen == ["power bank anker"] and d["action"] == "search"


def test_reader_fallback_respects_robots_and_reads_blocked_pages(monkeypatch):
    from app import fetchers
    fetchers._ROBOTS.clear()
    monkeypatch.setenv("TAVILY_API_KEY", "t")

    def handler(request: httpx.Request):
        u = str(request.url)
        if "shop-d.com" in u and "r.jina.ai" not in u:
            raise httpx.ConnectTimeout("slow")                         # store doesn't answer us at all
        if u.endswith("/robots.txt"):
            if "r.jina.ai" in u:
                return httpx.Response(200, text="Title: robots\n\nUser-agent: *\nDisallow: /wp-admin/")
            if "shop-a" in u:
                return httpx.Response(200, text="User-agent: *\nDisallow: /cart")
            if "shop-b" in u:
                return httpx.Response(200, text="User-agent: *\nDisallow: /")
            return httpx.Response(404)
        if "api.tavily.com/extract" in u:
            return httpx.Response(200, json={"results": [
                {"url": "https://shop-a.com/p/heater", "raw_content": "Olympic Hero 50L heater EGP 3,629 " * 20}]})
        if "r.jina.ai" in u:
            return httpx.Response(200, text="Heater page text EGP 3,999 " * 20)
        return httpx.Response(500)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetchers.read_pages(client, ["https://shop-a.com/p/heater", "https://shop-b.com/p/heater",
                                                      "https://shop-c.com/p/heater", "https://shop-d.com/p/heater"])

    texts, why = asyncio.run(go())
    assert "EGP" in texts["https://shop-a.com/p/heater"]             # via Tavily Extract or Jina, whichever is first
    assert "3,999" in texts["https://shop-c.com/p/heater"]          # robots.txt missing -> allowed, via Jina
    assert "3,999" in texts["https://shop-d.com/p/heater"]          # robots.txt read through the reader
    assert why == {"https://shop-b.com/p/heater": "robots.txt disallows (or unreachable)"}


def test_reader_asks_tavily_extract_only_for_pages_jina_missed(monkeypatch):
    from app import fetchers
    monkeypatch.setenv("TAVILY_API_KEY", "t")
    asked = []

    def handler(request: httpx.Request):
        u = str(request.url)
        if u.endswith("/robots.txt"):
            return httpx.Response(404)
        if "api.tavily.com/extract" in u:
            asked.append(json.loads(request.read())["urls"])
            return httpx.Response(200, json={"results": [{"url": "https://b.com/p", "raw_content": "B page EGP 10 " * 30}]})
        if "r.jina.ai" in u:
            return httpx.Response(200, text="A page EGP 9 " * 30) if "a.com" in u else httpx.Response(500)
        return httpx.Response(500)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetchers.read_pages(client, ["https://a.com/p", "https://b.com/p"], deadline=2)

    texts, _ = asyncio.run(go())
    assert set(texts) == {"https://a.com/p", "https://b.com/p"}
    assert asked == [["https://b.com/p"]]  # Jina's page isn't sent to Tavily's monthly quota


def test_foreign_store_pages_and_domains_are_skipped():
    from app import trust
    from app.extract import extract_products
    saudi = ('<script type="application/ld+json">{"@type":"ItemList","itemListElement":[{"@type":"Product",'
             '"name":"Midea Refrigerator 18 Cubic Feet Silver","url":"/p/1","offers":{"price":"1738"}}]}</script>'
             '<script>var c={"currency":"SAR"};</script>')
    assert extract_products(saudi, "shakersa.com", "https://shakersa.com/s") == []
    assert not trust.is_shop_candidate("https://www.eurohome.sa/fridge")
    assert not trust.is_shop_candidate("https://www.amazon.ae/x")
    assert not trust.is_shop_candidate("https://us.shein.com/x")
    assert trust.is_shop_candidate("https://myxprs.com/x") and trust.is_shop_candidate("https://www.2b.com.eg/x")


def test_cents_price_fixed_from_other_copy_of_same_product():
    from app.extract import extract_products
    html = ('<script>var meta={"products":[{"id":1,"handle":"lg-washer-f4x5","title":"LG Washer F4X5RRG23BN",'
            '"price":4699900}]};var x={"currency":"EGP"};</script>'
            '<script type="application/json">{"items":[{"handle":"lg-washer-f4x5","title":"LG Washer F4X5RRG23BN",'
            '"price":46999.0}]}</script><div>LG Washer</div>')
    [p] = extract_products(html, "myxprs.com", "https://myxprs.com/search")
    assert p.price == 46999


def test_daily_quota_rests_model_until_reset_and_survives_restart(monkeypatch):
    from app import llm
    llm._COOLDOWN.clear(); llm._LAST_GOOD.clear()
    r = httpx.Response(429, text='{"error": {"message": "Quota exceeded for metric: generate_content_free_tier_requests, '
                                 'limit: 20, model: gemini-2.5-flash", "details": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}}')
    llm._rest("gemini-flash-latest", r)
    assert llm._COOLDOWN["gemini-flash-latest"] - time.time() > 600          # not just 3 minutes
    llm._rest("busy-model", httpx.Response(503, text="overloaded"))
    assert llm._COOLDOWN["busy-model"] - time.time() <= llm.BUSY_SECONDS + 1
    llm._COOLDOWN.clear()
    llm._load_state()                                                          # after a server restart
    assert "gemini-flash-latest" in llm._COOLDOWN


def test_price_db_cache_history_and_drop():
    from app import db
    key = db.cache_key("  Anker R50i NC ", "EG")
    assert key == db.cache_key("anker r50i nc", "EG") != db.cache_key("anker r50i nc", "SA")
    assert db.cached_search(key, 3600) is None
    db.save_search(key, "EG", {"results": [1]})
    assert db.cached_search(key, 3600) == {"results": [1]} and db.cached_search(key, -1) is None

    url = "https://shop.com/p/r50i"
    db.record_prices([{"url": url, "store": "shop.com", "title": "R50i", "price": 1350, "in_stock": True}], "EG")
    db.record_prices([{"url": url, "store": "shop.com", "title": "R50i", "price": 1350}], "EG")  # same price: not saved
    now = [{"url": url, "price": 1199}]
    db.add_price_context(now)
    assert now[0]["previous_price"] == 1350 and now[0]["lowest_seen"] == 1350
    db.record_prices([{"url": url, "store": "shop.com", "title": "R50i", "price": 1199}], "EG")
    assert [p["price"] for p in db.history(url)] == [1350, 1199]


def test_market_switch_changes_currency_and_local_domains(monkeypatch):
    from app import trust
    from app.extract import foreign_currency
    sar = '<script>{"priceCurrency":"SAR"}</script>'
    assert foreign_currency(sar) == "SAR" and not trust.is_shop_candidate("https://extra.sa/x")
    monkeypatch.setenv("MARKET", "SA")
    assert foreign_currency(sar) is None and trust.is_shop_candidate("https://extra.sa/x")
    assert not trust.is_shop_candidate("https://www.2b.com.eg/x")


def test_page_reads_spread_over_groq_models(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GROQ_API_KEY", "g")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    llm._MODEL_CACHE.clear(); llm._COOLDOWN.clear(); llm._LAST_GOOD.clear()

    async def fake_list(client, provider):
        return ["gemini-flash-latest"] if provider == "gemini" else ["model-a", "model-b", "model-c"]

    used = []

    async def fake_groq(client, model, prompt):
        used.append(model)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"products": []}'}}]})

    async def never_gemini(client, model, prompt):
        raise AssertionError("page reads should not spend Gemini quota while Groq answers")

    monkeypatch.setattr(llm, "_list_models", fake_list)
    monkeypatch.setattr(llm, "_groq", fake_groq)
    monkeypatch.setattr(llm, "_gemini", never_gemini)
    for i in range(3):
        llm._LAST_GOOD.clear()
        asyncio.run(llm.ask_json("page", prefer="bulk", spread=i))
    assert sorted(used) == ["model-a", "model-b", "model-c"]


def test_slow_pages_dont_hold_up_the_search():
    async def fast():
        return "ok"

    async def slow():
        await asyncio.sleep(5)
        return "late"

    async def boom():
        raise ValueError("bad")

    t = time.monotonic()
    res = asyncio.run(agent._within(0.2, [fast(), slow(), boom()]))
    assert time.monotonic() - t < 1
    assert res[0] == "ok" and isinstance(res[1], TimeoutError) and isinstance(res[2], ValueError)


def test_more_free_providers_and_fenced_json(monkeypatch):
    for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY", "CEREBRAS_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CEREBRAS_API_KEY", "c")
    llm._MODEL_CACHE.clear(); llm._COOLDOWN.clear(); llm._LAST_GOOD.clear()
    assert llm.available()
    seen = []

    def handler(request: httpx.Request):
        seen.append(str(request.url))
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "gpt-oss-120b"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": 'Sure:\n```json\n{"ok": 3}\n```'}}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert asyncio.run(llm.ask_json("x")) == {"ok": 3}
    assert seen[-1] == "https://api.cerebras.ai/v1/chat/completions"


def test_search_shares_free_quotas_and_falls_back(monkeypatch):
    from app import websearch
    for k in websearch.KEYS.values():
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TAVILY_API_KEY", "t")
    monkeypatch.setenv("EXA_API_KEY", "e")
    websearch._REST.clear()
    hits = []

    def handler(request: httpx.Request):
        hits.append(request.url.host)
        if request.url.host == "api.tavily.com":
            return httpx.Response(432, text="usage limit exceeded")
        body = request.read().decode()
        assert "includeDomains" in body and "btech.com" in body
        return httpx.Response(200, json={"results": [{"url": "https://btech.com/p/1", "title": "Hero 50L"}]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return [await websearch.search(c, f"hero 50l {i}", include_domains=["btech.com"]) for i in range(3)]

    res = asyncio.run(go())
    assert all(r == [{"url": "https://btech.com/p/1", "title": "Hero 50L", "snippet": "", "content": ""}] for r in res)
    assert hits.count("api.tavily.com") == 1        # out of quota once -> rested, Exa takes over
    assert websearch._REST["tavily"] - time.time() > 3600


def test_search_free_service_first_cached_and_metered_only_as_fallback(monkeypatch):
    from app import websearch
    monkeypatch.setattr(websearch, "KEYLESS", True)
    monkeypatch.setenv("TAVILY_API_KEY", "t")
    websearch._REST.clear()
    hits, now = [], time.time()
    fresh = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30 * 86400))

    def handler(request: httpx.Request):
        hits.append(request.url.host)
        if request.url.host == "api.keenable.ai":
            assert request.url.path == "/v1/search/public" and request.headers["X-Keenable-Title"]
            body = json.loads(request.read())
            if "nothing" in body["query"]:
                return httpx.Response(200, json={"results": []})
            assert body["query"].endswith(" مصر")  # no country filter there: the market is named in the words
            return httpx.Response(200, json={"results": [
                {"url": "https://cards.keenable.ai/w/1", "title": "price card", "snippet": "x"},
                {"url": "https://shop.eg/p/1", "title": "غسالة", "snippet": "copy " * 300, "acquired_at": fresh},
                {"url": "https://shop.eg/p/2", "title": "غسالة 2", "snippet": "old copy", "acquired_at": old}]})
        return httpx.Response(200, json={"results": [{"url": "https://btech.com/p/9", "title": "from tavily"}]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return (await websearch.search(c, "غسالة توشيبا"), await websearch.search(c, "غسالة  توشيبا"),
                    await websearch.search(c, "nothing here"))

    first, again, fallback = asyncio.run(go())
    assert [h["url"] for h in first] == ["https://shop.eg/p/1", "https://shop.eg/p/2"]  # no keenable cards
    assert first[0]["content"] and not first[1]["content"]  # an old crawl isn't used as the page's copy
    assert again == first  # same words: from the cache, no second search
    assert [h["url"] for h in fallback] == ["https://btech.com/p/9"]  # free one found nothing -> metered one
    assert hits == ["api.keenable.ai", "api.keenable.ai", "api.tavily.com"]


def test_monthly_quota_services_get_a_daily_share(monkeypatch):
    """A monthly-quota service answers at most its even daily share (what's left / days left), so a busy day or a
    run of empty free searches can't use up the month early; the free services aren't limited by it."""
    from app import websearch
    monkeypatch.setattr(websearch, "KEYLESS", True)
    monkeypatch.setenv("TAVILY_API_KEY", "t")
    monkeypatch.setenv("SEARCH_MONTHLY_LIMITS", "tavily=31")
    websearch._REST.clear()
    hits = []

    def handler(request: httpx.Request):
        hits.append(request.url.host)
        if request.url.host == "api.keenable.ai":
            return httpx.Response(200, json={"results": []})
        return httpx.Response(200, json={"results": [{"url": "https://btech.com/p/9", "title": "x"}]})

    async def go():
        websearch.reset_usage()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            out = [await websearch.search(c, f"nothing {i}") for i in range(4)]
            out.append(await websearch.search(c, "nothing 3"))  # an empty answer is kept too: not asked again
            return out, websearch.usage()
    allow = websearch.daily_allowance("tavily")
    assert 1 <= allow <= 31 and websearch.daily_allowance("keenable") is None
    (res, used) = asyncio.run(go())
    assert hits.count("api.tavily.com") == min(allow, 4) and hits.count("api.keenable.ai") == 4
    assert sum(1 for r in res[:4] if r) == min(allow, 4) and res[4] == res[3]
    assert used["keenable"] == 4 and used["cache"] == 1 and used.get("tavily", 0) == min(allow, 4)
    row = next(r for r in websearch.quota_report() if r["name"] == "tavily")
    assert row["today"] == min(allow, 4) and row["today_allowance"] == allow


def test_tavily_page_reader_keeps_to_the_daily_share(monkeypatch):
    from app import fetchers, websearch
    monkeypatch.setenv("TAVILY_API_KEY", "t")
    monkeypatch.setenv("SEARCH_MONTHLY_LIMITS", "tavily=1")
    calls = []

    def handler(request: httpx.Request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"results": [{"url": "https://shop.eg/p", "raw_content": "x" * 500}]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return [await fetchers._metered_read(c, ["https://shop.eg/p"]) for _ in range(2)]
    first, second = asyncio.run(go())
    assert first
    assert second == {} and calls == ["/extract"]


def test_page_readers_take_turns_by_todays_share(monkeypatch):
    from app import fetchers, websearch
    for k in ("TAVILY_API_KEY", "EXA_API_KEY", "FIRECRAWL_API_KEY"):
        monkeypatch.setenv(k, "k")
    monkeypatch.setenv("SEARCH_MONTHLY_LIMITS", "tavily=1, exa=1000, firecrawl=3000")
    websearch._count("tavily", "tavily_extract")  # Tavily's share for today is used
    asked = []

    def handler(request: httpx.Request):
        asked.append(request.url.host)
        body = json.loads(request.read())
        if request.url.host == "api.firecrawl.dev":  # most room today: asked first, misses one page
            ok = body["url"].endswith("/a")
            return httpx.Response(200, json={"data": {"markdown": "A page EGP 9 " * 40 if ok else ""}})
        return httpx.Response(200, json={"results": [{"url": u, "text": "B page EGP 10 " * 40} for u in body["urls"]]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await fetchers._metered_read(c, ["https://s.eg/a", "https://s.eg/b"])
    texts = asyncio.run(go())
    assert set(texts) == {"https://s.eg/a", "https://s.eg/b"} and texts["https://s.eg/b"].startswith("B page")
    assert asked == ["api.firecrawl.dev", "api.firecrawl.dev", "api.exa.ai"]  # never Tavily, over its share


def test_langsearch_is_only_keenables_backup(monkeypatch):
    from app import websearch
    monkeypatch.setattr(websearch, "KEYLESS", True)
    monkeypatch.setenv("LANGSEARCH_API_KEY", "l")
    monkeypatch.setenv("TAVILY_API_KEY", "t")
    websearch._REST.clear()
    assert [websearch._order(websearch.configured())[:2] for _ in range(3)] == [["keenable", "langsearch"]] * 3


def test_search_probe_checks_free_services_and_cache(monkeypatch):
    from app import websearch
    monkeypatch.setattr(websearch, "KEYLESS", True)
    monkeypatch.setenv("TAVILY_API_KEY", "t")
    hosts = []
    real = httpx.AsyncClient

    def handler(request: httpx.Request):
        if request.url.path == "/usage":  # Tavily's own count for the month report: not a search
            return httpx.Response(200, json={"account": {"plan_usage": 40, "plan_limit": 1000}})
        hosts.append(request.url.host)
        return httpx.Response(200, json={"results": [{"url": "https://www.2b.com.eg/p/1", "title": "A55"}]})
    monkeypatch.setattr(websearch.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    out = asyncio.run(websearch.probe())
    tav = next(r for r in out["month"] if r["name"] == "tavily")
    assert tav["used"] == 40 and tav["limit"] == 1000 and tav["today_allowance"] >= 1
    assert out["services"] == [{"name": "keenable", "key": False, "status": 200, "results": 1, "sites": ["2b.com.eg"],
                                "seconds": out["services"][0]["seconds"]}]
    assert out["cache"]["same"] and out["cache"]["results"] == 1
    assert "api.tavily.com" not in hosts and hosts.count("api.keenable.ai") == 2  # probe + one cached search


def test_openrouter_picks_big_free_models_and_rests_refused_ones():
    av = ["thinkingmachines/inkling-2-small:free", "liquid/lfm-3-1.7b:free", "openai/gpt-oss-120b:free",
          "meta-llama/llama-3.3-70b-instruct:free", "qwen/qwen3-coder-480b:free"]
    picks = llm._pick(av, llm.COMPAT["openrouter"][2], None, "openrouter")
    assert picks[0] == "openrouter/free" and "liquid/lfm-3-1.7b:free" not in picks and "openai/gpt-oss-120b:free" in picks
    llm._COOLDOWN.clear()
    llm._rest("inkling", httpx.Response(403, text="only available on agentic harnesses"))
    assert llm._COOLDOWN["inkling"] - time.time() > 600


def test_chat_stream_sends_progress_then_the_answer(monkeypatch):
    import json as _json
    page = (FIX / "btech.html").read_text(encoding="utf-8")
    store = agent.ALL_STORES[0]

    async def fake_search(client, text):
        return store.parse(page)

    replies = iter([
        {"action": "search", "request": "باور بانك 10000", "understood": "هدورلك على باور بانك 10000",
         "queries": ["power bank 10000"], "requirements": [], "avoid": []},
        {"matches": [{"id": 0, "note": "ok"}], "summary": "s"},
    ])

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        return next(replies)

    monkeypatch.setattr(store, "search", fake_search)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    from app import main, websearch
    monkeypatch.setattr(websearch, "available", lambda: False)
    r = TestClient(main.app).post("/api/chat/stream", json={"request": "",
                                                            "messages": [{"role": "user", "text": "باور بانك 10000"}]})
    events = [_json.loads(line) for line in r.text.splitlines() if line.strip()]
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    statuses = [e["text"] for e in events if e["type"] == "status"]
    assert statuses[0] == "هدورلك على باور بانك 10000" and any("بقارن" in t for t in statuses)
    assert events[-1]["type"] == "done" and events[-1]["data"]["action"] == "search" and events[-1]["data"]["results"]


def test_reader_returns_what_it_has_when_time_is_up(monkeypatch):
    from app import fetchers
    fetchers._ROBOTS.clear()
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)

    async def handler(request: httpx.Request):
        u = str(request.url)
        if u.endswith("/robots.txt"):
            return httpx.Response(404)
        if "slow-shop" in u:
            await asyncio.sleep(5)
        return httpx.Response(200, text="Anker R50i NC EGP 1,599 " * 30)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetchers.read_pages(client, ["https://fast-shop.com/p", "https://slow-shop.com/p"], deadline=0.5)

    t = time.monotonic()
    texts, why = asyncio.run(go())
    assert time.monotonic() - t < 2
    assert list(texts) == ["https://fast-shop.com/p"] and why == {"https://slow-shop.com/p": "reader too slow"}


def test_question_about_results_is_answered_without_a_new_search(monkeypatch):
    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        return {"action": "answer", "answer": "بي تك وكيل رسمي، بس السعر ده أقل بكتير من السوق فاتأكد من الموديل.",
                "request": "اول نتيجه دي اصليه؟"}

    async def no_search(*a, **k):
        raise AssertionError("a question about the results must not start a new search")

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(agent, "run", no_search)
    from app import main
    r = TestClient(main.app).post("/api/chat", json={
        "request": "سماعة انكر R50i NC",
        "messages": [{"role": "user", "text": "anker r50i nc"},
                     {"role": "assistant", "text": "Shown: 1) R50i NC - 649 EGP (B.TECH)"},
                     {"role": "user", "text": "اول نتيجه دي مضمون انها اصليه؟"}]})
    d = r.json()
    assert d["action"] == "answer" and "بي تك" in d["answer"] and d["request"] == "سماعة انكر R50i NC"


def test_price_far_below_the_others_is_flagged():
    from app.models import Product
    picks = [Product(store="B.TECH", title="R50i NC", price=649, url="u1", best_deal=True)] + [
        Product(store=s, title="R50i NC", price=p, url=s) for s, p in [("Amazon", 1120), ("Raya", 1619), ("x", 1599)]]
    agent._flag_price_outliers(picks)
    assert picks[0].unconfirmed and not picks[0].best_deal and "أقل بكتير" in picks[0].note
    assert not any(p.unconfirmed for p in picks[1:])


def test_retired_model_is_replaced_by_another_listed_one(monkeypatch):
    """NVIDIA answers 410 for retired models it still lists: the next pick must skip it."""
    llm._COOLDOWN.clear()
    listed = ["openai/gpt-oss-120b", "meta/llama-3.3-70b-instruct", "meta/llama-3.1-405b-instruct",
              "nvidia/nemotron-nano-9b-v2"]
    picks = llm._pick(listed, llm.COMPAT["nvidia"][2], None, "nvidia")
    assert picks[0] == "openai/gpt-oss-120b" and "nvidia/nemotron-nano-9b-v2" not in picks
    llm._rest("openai/gpt-oss-120b", httpx.Response(410, text="end of life"))
    llm._rest("meta/llama-3.3-70b-instruct", httpx.Response(503, text="busy"))
    picks = llm._pick(listed, llm.COMPAT["nvidia"][2], None, "nvidia")
    assert "openai/gpt-oss-120b" not in picks  # retired: gone from the choices
    assert "meta/llama-3.3-70b-instruct" in picks and "meta/llama-3.1-405b-instruct" in picks  # busy is only rested
    llm._COOLDOWN.clear()


def test_dedupe_short_and_long_title_of_same_listing():
    from app.models import Product
    long = Product("A", "Soundcore by Anker R50i NC Wireless Bluetooth Earphones, Noise Cancelling, Black", 1130,
                   "https://www.amazon.eg/dp/B0D1")
    short = Product("A", "Soundcore by Anker R50i NC Wireless Bluetooth Earphones", 1130, "https://www.amazon.eg/s?k=r50i")
    other_price = Product("A", "Soundcore by Anker R50i NC Wireless Bluetooth Earphones", 1179, "https://www.amazon.eg/dp/B0D2")
    other_shop = Product("N", "Soundcore by Anker R50i NC Wireless Bluetooth Earphones", 1130, "https://www.noon.com/egypt-ar/x")
    out = agent._dedupe([short, long, other_price, other_shop])
    assert len(out) == 3 and all(any(p is q for q in out) for p in (long, other_price, other_shop))


def test_well_known_stores_come_from_the_plan_for_any_category():
    from app import trust
    plan = {"stores": ["https://www.defacto.com.eg/", "namshi.com", "not a domain", "zara.com/eg", "amazon.sa"]}
    sites = agent._famous_sites(plan)
    assert sites[:3] == agent.MARKETPLACES and "defacto.com.eg" in sites and "namshi.com" in sites
    assert "zara.com" in sites and "amazon.sa" not in sites and "not a domain" not in sites
    assert agent._famous_sites({}) == trust.FAMOUS_SITES  # nothing named: our own list


def test_planner_suggestions_never_carry_guessed_prices(monkeypatch):
    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        return {"action": "search", "request": "تيشرت", "suggested_products": [
            "Zara Men Black Crew Neck T-Shirt 100% Cotton – 199 EGP", "Samsung Galaxy A16 (5000 mAh)"]}
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    plan = asyncio.run(agent.plan_turn([{"role": "user", "text": "تيشرت ماركة"}]))
    assert plan["suggested_products"] == ["Zara Men Black Crew Neck T-Shirt 100% Cotton", "Samsung Galaxy A16 (5000 mAh)"]


def test_page_reading_goes_to_fast_groq_models_first(monkeypatch):
    for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(k, "k")
    for k in ("MISTRAL_API_KEY", "NVIDIA_API_KEY", "CLOUDFLARE_API_KEY", "CEREBRAS_API_KEY", "GROQ_MODEL"):
        monkeypatch.delenv(k, raising=False)
    llm._MODEL_CACHE.clear()
    llm._COOLDOWN.clear()
    llm._LAST_GOOD[:] = ["openrouter/free"]  # even when another model answered last time
    used = []

    async def fake_list(client, provider):
        return {"gemini": ["gemini-flash-lite-latest"], "groq": ["openai/gpt-oss-120b", "openai/gpt-oss-20b"],
                "openrouter": ["openrouter/free"]}[provider]

    async def answer(client, model, prompt):
        used.append(model)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 1}'}}]})

    monkeypatch.setattr(llm, "_list_models", fake_list)
    monkeypatch.setattr(llm, "_groq", answer)
    monkeypatch.setattr(llm, "_caller", lambda p: answer)
    asyncio.run(llm.ask_json("x", prefer="bulk", spread=1))
    asyncio.run(llm.ask_json("x", prefer="bulk", spread=2))
    assert used and all(m.startswith("openai/") for m in used)  # Groq first, not the slow free models
    llm._LAST_GOOD.clear()


def test_sites_that_never_open_are_skipped_after_two_searches():
    from app import db
    from app.models import Product
    agent._remember_sites(["https://zara.com/eg/a", "https://btech.com/p/1"], [Product("B", "t", 10, "https://btech.com/p/1")],
                          {"zara.com": "403 / reader too slow"})
    assert db.blocked_sites() == set()  # one bad moment isn't enough
    agent._remember_sites(["https://zara.com/eg/b", "https://busy.com/x"], [], {"zara.com": "403", "busy.com": "LLM read failed: TimeoutError"})
    assert db.blocked_sites() == {"zara.com"}  # our busy LLM doesn't count against busy.com
    agent._remember_sites(["https://us-shop.com/x"], [], {"us-shop.com": "prices in USD"})
    assert db.blocked_sites() == {"zara.com", "us-shop.com"}
    assert db.unblock("zara.com") and db.blocked_sites() == {"us-shop.com"}


def test_page_we_cant_open_is_read_from_the_search_services_copy(monkeypatch):
    from app import fetchers, websearch
    copy = "DeFacto Basic Crew Neck T-Shirt 399 EGP [link: /p/basic-tee] " + "x " * 500

    async def fake_search(client, query, max_results=8, exclude_domains=None, include_domains=None):
        return [{"url": "https://www.defacto.com.eg/basic-tees", "title": "", "snippet": "", "content": copy}]

    async def blocked(client, sem, url):
        raise RuntimeError("403")

    async def reader_must_not_run(*a, **k):
        raise AssertionError("the search service's copy is enough")

    read = []

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        read.append(prompt)
        return {"products": [{"title": "DeFacto Basic Crew Neck T-Shirt", "price": 399, "url": "/p/basic-tee"}]}

    monkeypatch.setattr(websearch, "search", fake_search)
    monkeypatch.setattr(agent, "_fetch_page", blocked)
    monkeypatch.setattr(fetchers, "read_pages", reader_must_not_run)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    products, errors = asyncio.run(agent._web_find(["basic t-shirt"]))
    assert [p.price for p in products] == [399] and "DeFacto Basic Crew Neck" in read[0] and not errors


def test_low_trust_shops_never_reach_the_judge(monkeypatch):
    from app import websearch
    from app.models import Product
    shady = Product("2segypt.com", "basic tee", 319, "https://2segypt.com/p/1", trust_score=25)
    ok = Product("defacto.com.eg", "basic tee", 399, "https://defacto.com.eg/p/1", trust_score=65)

    async def fake_find(queries, seed=None, famous=None):
        return [shady, ok], {}

    judged = []

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        judged.append(prompt)
        return {"matches": [{"id": 0, "sure": True, "note": "ok"}], "summary": "s"}

    monkeypatch.setattr(websearch, "available", lambda: False)
    monkeypatch.setattr(agent, "_search_all", lambda q: fake_find(q))
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    out = asyncio.run(agent.run("تيشرت", plan={"action": "search", "request": "تيشرت", "queries": ["tee"]}))
    assert "2segypt" not in judged[0] and [r["store"] for r in out["results"]] == ["defacto.com.eg"]


def test_rate_limit_waits_as_long_as_the_provider_says():
    r = httpx.Response(429, text='{"error":{"message":"Rate limit reached ... Please try again in 1.53s. Need more tokens?"}}')
    assert llm.retry_hint(r) == 1.53
    assert llm.retry_hint(httpx.Response(429, text="try again in 1m2.5s")) == 62.5
    assert llm.retry_hint(httpx.Response(429, text="Please try again in 450ms.")) == 0.45
    assert llm.retry_hint(httpx.Response(429, text='"retryDelay": "17s"')) == 17
    assert llm.retry_hint(httpx.Response(429, headers={"retry-after": "3"}, text="")) == 3
    assert llm.retry_hint(httpx.Response(429, text="busy")) is None
    llm._COOLDOWN.clear()
    llm._rest("m-short", httpx.Response(429, text="Please try again in 1.5s."))
    assert llm._COOLDOWN["m-short"] - time.time() < 3  # not the fixed minute: the limit frees up in 1.5 s
    llm._COOLDOWN.clear()


def test_all_models_busy_waits_for_the_first_free_one_instead_of_giving_up(monkeypatch):
    """Live test 4.1: every Groq model was resting after per-minute 429s, the one model left was out of quota, and
    the planner gave up in 0.7 s with 24 s left -> a crude rules search with no results."""
    monkeypatch.setenv("GROQ_API_KEY", "k")
    llm._COOLDOWN.clear()
    llm._LAST_GOOD.clear()
    calls = []

    async def one_model(client, provider):
        return ["m1"]

    async def groq(client, model, prompt):
        calls.append(time.monotonic())
        if len(calls) == 1:
            return httpx.Response(429, text="Rate limit reached on tokens per minute (TPM). Please try again in 0.2s.")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 1}'}}]})

    monkeypatch.setattr(llm, "_list_models", one_model)
    monkeypatch.setattr(llm, "_groq", groq)
    assert asyncio.run(llm.ask_json("x", prefer="groq", budget=10)) == {"ok": 1}
    assert len(calls) == 2 and calls[1] - calls[0] >= 0.2
    llm._COOLDOWN.clear()
    llm._LAST_GOOD.clear()


def test_question_about_results_is_not_searched_when_the_llm_is_down(monkeypatch):
    """Live test 2.2: the planner failed, and 'is the first one original?' was glued onto the old request and searched."""
    async def down(*a, **k):
        raise llm.LLMError("busy")

    async def no_search(*a, **k):
        raise AssertionError("a question must not become a search")

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", down)
    monkeypatch.setattr(agent, "run_rules", no_search)
    from app import main
    d = TestClient(main.app).post("/api/chat", json={
        "request": "سماعة انكر R50i NC",
        "messages": [{"role": "user", "text": "سماعة انكر R50i NC"}, {"role": "assistant", "text": "Shown: 1) ..."},
                     {"role": "user", "text": "اول نتيجة دي اصلية ولا ممكن تكون تقليد؟"}]}).json()
    assert d["action"] == "answer" and d["request"] == "سماعة انكر R50i NC" and d["results"] == []


def test_pages_are_read_for_the_whole_request_not_the_first_query(monkeypatch):
    """Live test 3.1: with one query per brand, pages found by the 2nd/3rd query were read for the 1st brand only."""
    from app import websearch
    page = "<html><body>" + "LC Waikiki Basic Crew Neck T-Shirt 299 EGP " * 60 + "</body></html>"

    async def fake_search(client, query, max_results=8, exclude_domains=None, include_domains=None):
        return [{"url": "https://www.lcwaikiki.eg/basic-tees", "title": "", "snippet": "", "content": ""}]

    async def page_without_data(client, sem, url):
        return [], page

    read = []

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        read.append(prompt)
        return {"products": []}

    monkeypatch.setattr(websearch, "search", fake_search)
    monkeypatch.setattr(agent, "_fetch_page", page_without_data)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    asyncio.run(agent._web_find(["تيشرت بيزك TREE", "LC Waikiki basic t-shirt"],
                                want="تيشرتات بيزك سادة ماركة نضيفة (well-known brand)"))
    assert read and "تيشرتات بيزك سادة ماركة نضيفة (well-known brand)" in read[0]


def test_dedupe_one_page_in_two_languages_or_with_its_page_title():
    """Live test 6.1: Vodafone's iPhone 15 page showed 3 times (its <title>, the product name, the /en/ page)."""
    from app.models import Product
    u = "https://eshop.vodafone.com.eg/ar/prod/iphone-15"
    page_title = Product("V", "ايفون 15 | السعر والألوان والمواصفات في مصر 2025", 54999, u)
    name = Product("V", "iPhone 15 128GB Black", 54999, u)
    english = Product("V", "iPhone 15 5G in Egypt | 6GB | Latest Offers", 54999, u.replace("/ar/", "/en/"))
    other_price = Product("V", "iPhone 15 128GB Blue", 57999, u)
    assert agent._dedupe([page_title, name, english, other_price]) == [name, other_price]
    # two different items at one price on a listing page are both kept
    a = Product("S", "Basic tee black", 299, "https://shop.com/collections/basic-tees")
    b = Product("S", "Basic tee white", 299, "https://shop.com/collections/basic-tees")
    assert len(agent._dedupe([a, b])) == 2


def test_too_cheap_for_a_genuine_one_is_flagged_even_with_few_offers(monkeypatch):
    """Live test 8.1: Dior Sauvage 100 ml at 1,250 EGP was shown as a trusted pick: with 1-2 offers there's no
    median to compare with, so the judge's 'typical price of a genuine new one' is the reference."""
    from app.models import Product
    from app import websearch
    fake = Product("cezma.com", "عطر سوفاج من ديور للرجال 100 مل", 1250, "https://cezma.com/products/1", trust_score=65)
    real = Product("Amazon.eg", "Dior Sauvage EDP 100ml", 7900, "https://www.amazon.eg/dp/B1", trusted=True)

    async def fake_find(queries):
        return [fake, real], {}

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        assert "typical_price" in prompt
        return {"matches": [{"id": 0, "sure": True, "note": "من متجر موثوق"}, {"id": 1, "sure": True, "note": "أصلي"}],
                "typical_price": 8000, "best_deal_id": 0, "summary": "s"}

    monkeypatch.setattr(websearch, "available", lambda: False)
    monkeypatch.setattr(agent, "_search_all", fake_find)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    out = asyncio.run(agent.run("برفان ديور سوفاج 100 مل",
                                plan={"action": "search", "request": "برفان ديور سوفاج 100 مل", "queries": ["dior sauvage"]}))
    ok, cheap = out["results"]  # the one that may be a copy goes after the genuine one, whatever its price
    assert cheap["unconfirmed"] and cheap["suspect"] and not cheap["best_deal"] and "تقليد" in cheap["note"]
    assert not ok["unconfirmed"] and not ok["suspect"]


def test_slow_or_big_stores_are_not_skipped_and_blocks_expire():
    """noon.com got skipped for good after two searches where its ~1 MB pages were slower than our limit."""
    from app import db
    agent._remember_sites(["https://slowshop.com/p"], [], {"slowshop.com": "TimeoutError / reader too slow"})
    agent._remember_sites(["https://slowshop.com/p"], [], {"slowshop.com": "ReadTimeout"})
    agent._remember_sites(["https://www.noon.com/egypt-en/x"], [], {"noon.com": "403"})
    agent._remember_sites(["https://www.noon.com/egypt-en/y"], [], {"noon.com": "403"})
    assert db.blocked_sites() == set()  # slow != blocked; a well-known store is never skipped for it
    agent._remember_sites(["https://old.com/p"], [], {"old.com": "prices in SAR"})
    assert db.blocked_sites() == {"old.com"}
    db._db.run("UPDATE blocked_sites SET last_failed = ? WHERE domain = 'old.com'", (time.time() - 8 * 86400,))
    assert db.blocked_sites() == set()  # tried again after a week
    db.unblock("old.com")


def test_every_store_gets_a_turn_before_any_gets_a_second_page():
    """Live test: the well-known group's results were mostly Amazon pages, so noon/Jumia got no page budget."""
    urls = ["https://www.amazon.eg/a", "https://www.amazon.eg/b", "https://www.amazon.eg/c", "https://www.noon.com/x",
            "https://www.amazon.eg/d", "https://www.jumia.com.eg/y", "https://www.noon.com/z"]
    assert agent._take_turns(urls) == [
        "https://www.amazon.eg/a", "https://www.noon.com/x", "https://www.jumia.com.eg/y",
        "https://www.amazon.eg/b", "https://www.noon.com/z", "https://www.amazon.eg/c", "https://www.amazon.eg/d"]


def test_our_own_page_requests_respect_robots_txt(monkeypatch):
    from app import fetchers
    fetchers._ROBOTS.clear()
    fetched = []

    def handler(request: httpx.Request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /search")
        fetched.append(request.url.path)
        return httpx.Response(200, text="<html></html>")

    async def go(url):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await agent._fetch_page(c, asyncio.Semaphore(1), url)

    with pytest.raises(agent.RobotsDisallowed):
        asyncio.run(go("https://shop.test/search?q=x"))
    asyncio.run(go("https://shop.test/p/1"))
    assert fetched == ["/p/1"]
    fetchers._ROBOTS.clear()


def test_openrouter_daily_limit_rests_until_tomorrow():
    llm._COOLDOWN.clear()
    llm._rest("openrouter/free", httpx.Response(429, text='{"error":{"message":"Rate limit exceeded: free-models-per-day."}}'))
    assert llm._COOLDOWN["openrouter/free"] - time.time() > 600  # not retried every minute all day
    llm._COOLDOWN.clear()


def test_price_in_the_wrong_unit_is_dropped():
    """Live test 14.1 / 17.1: an office chair at 850,000 EGP and a vacuum at 829,900 (piasters read as pounds)."""
    from app.models import Product
    picks = [Product("arkan", "كرسي مكتب شبك", 7499, "u1"), Product("wood", "كرسي اداري شبك", 9900, "u2"),
             Product("wood", "كرسي شبك طبي اداري", 850000, "u3")]
    agent._flag_price_outliers(picks)
    assert [p.price for p in picks] == [7499, 9900]
    alone = [Product("x", "Panasonic MC-CL605", 829900, "u4")]
    agent._flag_price_outliers(alone, typical=5000)
    assert alone == []


def test_llm_use_is_counted_per_step(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    llm._COOLDOWN.clear(); llm._LAST_GOOD.clear(); llm.reset_usage()

    async def one_model(client, provider):
        return ["m1"]

    async def groq(client, model, prompt):
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 1}'}}], "usage": {"total_tokens": 1234}})

    monkeypatch.setattr(llm, "_list_models", one_model)
    monkeypatch.setattr(llm, "_groq", groq)
    asyncio.run(llm.ask_json("x", step="judge"))
    asyncio.run(llm.ask_json("x", step="judge"))
    assert llm.USAGE["calls"] == 2 and llm.USAGE["tokens"] == 2468 and llm.USAGE["by_step"]["judge"]["calls"] == 2
    llm._LAST_GOOD.clear(); llm.reset_usage()


def test_reply_without_text_tries_the_next_model(monkeypatch):
    """Live run 2: Cloudflare's gpt-oss used its default 256 tokens thinking and returned content=None, which
    crashed the whole chat turn (TypeError) instead of moving on to another model."""
    monkeypatch.setenv("CLOUDFLARE_API_KEY", "k")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "a")
    llm._COOLDOWN.clear(); llm._LAST_GOOD.clear()
    bodies = []

    def handler(request: httpx.Request):
        import json as _j
        body = _j.loads(request.content)
        bodies.append(body)
        if body["model"] == "@cf/openai/gpt-oss-120b":
            return httpx.Response(200, json={"choices": [{"message": {"content": None}, "finish_reason": "length"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 2}'}}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert asyncio.run(llm.ask_json("x")) == {"ok": 2}
    assert bodies[0]["max_tokens"] >= 1024
    llm._LAST_GOOD.clear()


def _groq_only(monkeypatch, models, extra_env=()):
    for k in ("GEMINI_API_KEY", "OPENROUTER_API_KEY", "MISTRAL_API_KEY", "NVIDIA_API_KEY", "CLOUDFLARE_API_KEY",
              "CEREBRAS_API_KEY", "GROQ_MODEL", "GEMINI_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "k")
    for k in extra_env:
        monkeypatch.setenv(k, "k")
    llm._MODEL_CACHE.clear(); llm._COOLDOWN.clear(); llm._LAST_GOOD.clear()

    async def fake_list(client, provider):
        return models.get(provider, [])
    monkeypatch.setattr(llm, "_list_models", fake_list)
    used = []

    async def answer(client, model, prompt):
        used.append(model)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 1}'}}],
                                         "candidates": [{"content": {"parts": [{"text": '{"ok": 1}'}]}}]})
    monkeypatch.setattr(llm, "_groq", answer)
    monkeypatch.setattr(llm, "_gemini", answer)
    monkeypatch.setattr(llm, "_caller", lambda p: answer)
    return used


def test_judge_uses_a_strong_model_not_the_last_page_reader(monkeypatch):
    """Live test 11 Nov, 4.1: the judge took 'the model that answered last', a page-reading model
    (llama-3.3-70b on Cloudflare), although gpt-oss-120b was free. Page reads no longer decide who judges."""
    used = _groq_only(monkeypatch, {"groq": ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"]})
    asyncio.run(llm.ask_json("page", prefer="bulk", spread=1, step="read_page"))
    assert used[-1] != "openai/gpt-oss-120b" and llm._LAST_GOOD == []  # reads keep off the strong model
    llm._LAST_GOOD[:] = ["openai/gpt-oss-20b"]  # even when a weak model answered last
    asyncio.run(llm.ask_json("judge", prefer="strong", step="judge"))
    assert used[-1] == "openai/gpt-oss-120b"
    assert llm.USAGE["by_step"]["judge"]["model"] == "openai/gpt-oss-120b"
    llm._LAST_GOOD.clear(); llm.reset_usage()


def test_judge_waits_a_few_seconds_for_a_strong_model(monkeypatch):
    """A strong model resting for its per-minute limit is worth a short wait: a weak judge lets no-name items in."""
    used = _groq_only(monkeypatch, {"groq": ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]})
    llm._COOLDOWN["openai/gpt-oss-120b"] = time.time() + 0.3
    asyncio.run(llm.ask_json("judge", prefer="strong", budget=10, step="judge"))
    assert used == ["openai/gpt-oss-120b"]
    llm._COOLDOWN["openai/gpt-oss-120b"] = time.time() + 600  # resting long: the weaker one answers now
    asyncio.run(llm.ask_json("judge", prefer="strong", budget=10, step="judge"))
    assert used[-1] == "openai/gpt-oss-20b"
    llm._COOLDOWN.clear(); llm._LAST_GOOD.clear()


def test_page_reads_use_small_models_then_gemini_before_the_strong_one(monkeypatch):
    used = _groq_only(monkeypatch, {"groq": ["openai/gpt-oss-120b", "openai/gpt-oss-20b"],
                                    "gemini": ["gemini-flash-lite-latest"]}, extra_env=("GEMINI_API_KEY",))
    asyncio.run(llm.ask_json("page", prefer="bulk", spread=1))
    assert used == ["openai/gpt-oss-20b"]
    llm._COOLDOWN["openai/gpt-oss-20b"] = time.time() + 600  # small one busy: Gemini, not the judge's model
    asyncio.run(llm.ask_json("page", prefer="bulk", spread=2))
    assert used[-1] == "gemini-flash-lite-latest"
    llm._COOLDOWN.clear(); llm._LAST_GOOD.clear()


def test_news_and_blog_addresses_are_not_shops():
    """Live test: news sites (tahiamasr, timesbull, al-ain, blog.btech) were opened as if they were stores."""
    from app import trust
    for u in ("https://www.tahiamasr.com/News/123", "https://al-ain.com/article/xiaomi-phones",
              "https://blog.btech.com/best-phones", "https://site.com/2025/05/best-phones", "https://x.com.eg/blog/tv"):
        assert not trust.is_shop_candidate(u), u
    for u in ("https://btech.com/ar/p/olympic-50l-945105411", "https://www.amazon.eg/dp/B0X", "https://shop.com/products/a"):
        assert trust.is_shop_candidate(u), u


def test_article_pages_are_not_read_as_stores(monkeypatch):
    news = ('<html><head><meta property="og:type" content="article"></head><body>'
            '<p>سعر سامسونج A16 في مصر 8999 جنيه</p></body></html>')
    shop = news.replace("</body>", '<button>Add to cart</button></body>')
    assert agent._is_article(news) and not agent._is_article(shop)
    assert agent._is_article('<script type="application/ld+json">{"@type": "NewsArticle"}</script>')

    replies = iter([{"page": "article", "currency": "EGP", "products": [{"title": "A16", "price": 8999}]},
                    {"page": "shop", "currency": "USD", "products": [{"title": "A16", "price": 199}]},
                    {"page": "shop", "currency": "EGP", "products": [
                        {"title": "A16", "price": 8999, "url": "/p/a16"},
                        {"title": "A16 (other country)", "price": 8000, "url": "https://www.amazon.in/dp/x"}]}])

    async def fake_ask(prompt, **kw):
        return next(replies)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    with pytest.raises(agent.NotAStore):
        asyncio.run(agent._llm_read_page("https://news.example.com/x", "<p>x</p>", "samsung"))
    with pytest.raises(agent.NotAStore):
        asyncio.run(agent._llm_read_page("https://shop.com/x", "<p>x</p>", "samsung"))
    got = asyncio.run(agent._llm_read_page("https://shop.com/x", "<p>x</p>", "samsung"))
    assert [p.url for p in got] == ["https://shop.com/p/a16"]  # links to another country's store are dropped


def test_page_text_sends_the_product_part_once():
    """Token use: the LLM gets the window with the products (search words + prices), each link once, no images."""
    menu = " ".join(f"<a href='/c/{i}'>Category {i}</a>" for i in range(400))
    cards = "".join(f"<div><a href='/dp/{i}'><img></a><a href='/dp/{i}'>Samsung Galaxy A{i} 5000mAh</a>"
                    f"<a href='/dp/{i}'>4.5 stars</a><span>EGP {8000 + i},00</span></div>" for i in range(30))
    html = f"<html><body><nav>{menu}</nav>{cards}<footer>{menu}</footer></body></html>"
    text = agent._page_text(html, ["samsung", "galaxy", "5000mah"], base_url="https://www.amazon.eg/s?k=a")
    assert len(text) <= agent.PAGE_CHARS
    assert text.count("Samsung Galaxy") == 30 and "Category 200 " not in text  # not the menus
    assert text.count("[link: /dp/5]") == 1
    md = "![img](https://cdn.x.com/a.jpg) [Galaxy A5 - EGP 8,999](https://www.amazon.eg/dp/5?ref=abc&tag=x)"
    out = agent._page_text(md, ["galaxy"], base_url="https://www.amazon.eg/s")
    assert "cdn.x.com" not in out and "](/dp/5)" in out


def test_judge_down_still_shows_the_candidates(monkeypatch):
    """Live test 11 Nov, 17.1: every model was busy at judging time and the simple rules wanted '2000w' in
    Arabic titles ("2000 وات"), so 28 found offers became 0 results. Now they're shown, all marked to check."""
    from app import websearch
    from app.models import Product
    items = [Product("Jumia", "مكنسة كهربائية توشيبا 2000 وات", 3500, "https://www.jumia.com.eg/p1", trusted=True),
             Product("B.TECH", "مكنسة باناسونيك 2000 وات", 4200, "https://btech.com/p2", trusted=True)]

    async def fake_find(queries):
        return items, {}

    async def busy(prompt, **kw):
        raise llm.LLMError("busy")
    monkeypatch.setattr(websearch, "available", lambda: False)
    monkeypatch.setattr(agent, "_search_all", fake_find)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", busy)
    out = asyncio.run(agent.run("مكنسة كهربائية 2000 وات",
                                plan={"action": "search", "request": "مكنسة كهربائية 2000 وات", "queries": ["vacuum"]}))
    assert out["results"] and out["results"][0]["price"] == 3500
    assert all(r["unconfirmed"] for r in out["results"]) and "مشغولة" in out["summary"]


def test_too_cheap_alternative_is_flagged_too():
    """Live test 11 Nov, 8.1: the judge found no exact match and offered a 1,250 EGP 'Dior Sauvage 100 ml' as an
    alternative (a genuine one is ~11,000 EGP); the safety net skipped alternatives, so it looked fine."""
    from app.models import Product
    alt = Product("cezma.com", "عطر سوفاج من ديور للرجال 100 مل", 1250, "https://cezma.com/p/1")
    alt.alternative = True
    agent._flag_price_outliers([alt], typical=11300)
    assert alt.unconfirmed and "تقليد" in alt.note
    close = Product("Amazon.eg", "Dior Sauvage EDT 60ml", 7000, "https://amazon.eg/dp/2")
    close.alternative = True
    agent._flag_price_outliers([close], typical=11300)
    assert not close.unconfirmed


def test_cloudflare_daily_allocation_rests_until_tomorrow():
    """Cloudflare says 'you have used up your daily free allocation of 10,000 neurons': that is a daily limit,
    not a one-minute one, so its models aren't retried on every call for the rest of the day."""
    llm._COOLDOWN.clear()
    r = httpx.Response(429, json={"errors": [{"message": "AiError: you have used up your daily free allocation of "
                                                         "10,000 neurons, please upgrade"}]})
    llm._rest("@cf/openai/gpt-oss-120b", r)
    assert llm._COOLDOWN["@cf/openai/gpt-oss-120b"] > time.time() + 600
    llm._COOLDOWN.clear()


def test_no_judge_fallback_keeps_the_searched_brand_and_grade():
    """Live test 11 Nov, 12.1 / 16.1 with every model out: the word rules showed ATA/Haier/Hisense TVs for
    'Samsung 55 inch' and 10W-40 oil for '5W-30'. Rare words of the searches now decide (no product rules)."""
    from app.models import Product
    tvs = ["ATA 55 Inch Smart TV , 4K UHD LED", "Haier 55 Inch Frameless Smart TV , 4K UHD", "Hisense 55 Inch Smart TV , 4K",
           "Samsung 55 Inch Smart TV , 4K LED", "LG 55 Inch Smart TV , 4K UHD LED", "شاشة سمارت سامسونج 55 بوصة 4K"]
    pool = [Product("B.TECH", t, 1000 + i, f"https://btech.com/p{i}") for i, t in enumerate(tvs)]
    got = agent._fallback_pick(pool, ["شاشة سامسونج 55 بوصة سمارت 4K", "Samsung 55 inch 4K smart TV price Egypt"])
    assert [p.title for p in got] == [tvs[3], tvs[5]]
    oils = ["Mobil 1 FS 5W-30 Motor Oil - 4 Liters", "Mobil Super Synthetic Technology X1 10W-40 4 Litres",
            "PROFI-CAR Eco-Drive Longlife 1 SAE 5W-30 Synthetic Engine Oil 4L", "MOBIL 1 ESP Formula 5W-30 Motor Oil 4L",
            "Mobil 1 10,000 km FS 5W-40Motor Oil, 4L", "1 10, 000 km 4 Liters 5W40 FS Motor Oil"]
    pool = [Product("A", t, 1000 + i, f"https://amazon.eg/dp/{i}") for i, t in enumerate(oils)]
    got = [p.title for p in agent._fallback_pick(pool, ["زيت عربية موبيل 1 5w30 4 لتر", "Mobil 1 5W-30 4L motor oil price Egypt"])]
    assert oils[0] in got and oils[3] in got and not any("40" in t for t in got)


def test_currency_block_needs_a_real_currency_and_spares_known_stores():
    """Live test 11 Nov: cairobook.com (an Egyptian bookshop) was blocked for 'prices in ABC' (a template
    placeholder), and samsung.com for a page of its India section (INR), which also hid samsung.com/eg."""
    from app import db
    from app.extract import foreign_currency
    assert foreign_currency('<script>var t = {currency: "ABC"}</script>') is None
    assert foreign_currency('<script>{"priceCurrency": "SAR"}</script>') == "SAR"
    agent._remember_sites(["https://www.samsung.com/in/x", "https://saudi-shop.com/p"], [],
                          {"samsung.com": "prices in INR", "saudi-shop.com": "prices in SAR"})
    assert "samsung.com" not in db.blocked_sites() and "saudi-shop.com" in db.blocked_sites()


def test_daily_limit_per_visitor_and_wrong_result_reports(monkeypatch):
    from app import db, main
    runs = []

    async def fake_run(q, plan=None, budget_text=None):
        runs.append(q)
        return {"mode": "rules", "results": [{"title": "t", "price": 10.0, "store": "s", "url": f"https://s.com/{q}"}]}

    monkeypatch.setattr(llm, "available", lambda: False)
    monkeypatch.setattr(agent, "run", fake_run)
    monkeypatch.setattr(main, "DAILY_LIMIT", 1)
    c = TestClient(main.app)
    ask = lambda text, ip: c.post("/api/chat", json={"messages": [{"role": "user", "text": text}]},
                                  headers={"X-Forwarded-For": ip}).json()
    assert ask("سخان 50 لتر", "1.1.1.1")["action"] == "search"
    blocked = ask("غسالة 8 كيلو", "1.1.1.1")
    assert blocked["action"] == "answer" and blocked["limit"] and runs == ["سخان 50 لتر"]
    assert ask("غسالة 8 كيلو", "2.2.2.2")["action"] == "search"  # another visitor has their own limit
    # a faked left entry or the host's internal hops don't give a visitor a fresh limit
    assert ask("غسالة 8 كيلو", "9.9.9.9, 1.1.1.1, 10.0.0.5")["action"] == "answer"
    r = c.post("/api/report", json={"reason": "wrong_price", "request": "سخان", "url": "https://s.com/x",
                                    "store": "s", "title": "t", "price": 10}, headers={"X-Forwarded-For": "1.1.1.1"})
    assert r.json() == {"ok": True}
    [rep] = db.list_reports()
    assert rep["reason"] == "wrong_price" and rep["request"] == "سخان"
    assert c.post("/api/report", json={"reason": "nonsense", "url": "u"}).status_code == 422
    assert "1.1.1.1" not in str(db._db.run("SELECT * FROM usage"))  # only a hash is stored


def test_price_db_keeps_working_when_postgres_is_unreachable(monkeypatch, caplog):
    from app import db
    monkeypatch.setenv("DATABASE_URL", "host=127.0.0.1 port=1 user=x dbname=x connect_timeout=1")
    db.close()
    db._db._pg_down_until = 0.0
    db.count_search("abc")  # no error: falls back to the local file
    assert db.searches_today("abc") == 1 and not db._db.pg
    assert "can't reach DATABASE_URL" in caplog.text
    db._db._pg_down_until = 0.0



def test_feedback_box_is_saved_and_config_lists_markets():
    from fastapi.testclient import TestClient
    from app import db
    from app.main import app
    c = TestClient(app)
    assert c.post("/api/feedback", json={"kind": "suggestion", "message": "ضيفوا مقارنة بين منتجين"}).json() == {"ok": True}
    assert c.post("/api/feedback", json={"kind": "spam", "message": "hello"}).status_code == 422
    assert c.post("/api/feedback", json={"kind": "complaint", "message": ""}).status_code == 422
    rows = db.list_feedback()
    assert len(rows) == 1 and rows[0]["kind"] == "suggestion" and rows[0]["contact"] == ""
    cfg = c.get("/api/config").json()
    assert cfg["market"] == "EG" and {m["code"] for m in cfg["markets"]} == {"EG", "SA", "AE"}
    assert [m["code"] for m in cfg["markets"] if m["enabled"]] == ["EG"]
    assert c.get("/").status_code == 200 and c.get("/logo.svg").status_code == 200


def test_one_shot_search_has_the_daily_limit_too_and_reports_are_capped(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    async def fake_run(q, plan=None, budget_text=None):
        return {"mode": "rules", "results": []}

    monkeypatch.setattr(agent, "run", fake_run)
    monkeypatch.setattr(main, "DAILY_LIMIT", 1)
    monkeypatch.setitem(main.SPAM_LIMITS, "report", 2)
    main._sent.clear()
    c = TestClient(main.app)
    ip = {"X-Forwarded-For": "5.5.5.5"}
    assert c.get("/api/search", params={"q": "غسالة"}, headers=ip).status_code == 200
    assert c.get("/api/search", params={"q": "تلاجة"}, headers=ip).status_code == 429
    rep = {"reason": "other", "url": "https://s.com/x"}
    assert [c.post("/api/report", json=rep, headers=ip).status_code for _ in range(3)] == [200, 200, 429]


def _jsonld_page(name, price, availability):
    return f"""<html><body><h1>{name}</h1><script type="application/ld+json">{{"@type": "Product", "name": "{name}",
    "offers": {{"@type": "Offer", "price": "{price}", "priceCurrency": "EGP",
    "availability": "https://schema.org/{availability}"}}}}</script></body></html>"""


def test_results_are_checked_on_their_own_page_before_showing(monkeypatch):
    """A listing can say "in stock" at an old price: each result's own page is opened just before showing it.
    Sold out there = dropped; a new price there = the shown price; a page we can't open = shown, marked unchecked."""
    from app import fetchers
    from app.models import Product
    pages = {"https://shop-a.com/p/olympic-hero-50": _jsonld_page("Olympic Hero 50L", 3849, "InStock")
             .replace("</h1>", "</h1><p>٣٬٨٤٩ جنيه</p>"),
             # the page's data says 3599 (another option): the LLM reads the page's own price, 4699
             "https://shop-e.com/p/olympic-hero-50": _jsonld_page("Olympic Hero 50L", 3599, "InStock")
             .replace("</h1>", "</h1><p>4,699 EGP</p><p>هيرو 3,599</p>"),
             "https://shop-b.com/p/olympic-hero-50": _jsonld_page("Olympic Hero 50L", 3700, "OutOfStock")}

    async def fake_fetch(client, sem, url, **kw):
        if url not in pages:
            raise httpx.ConnectError("blocked")
        return agent._cheapest_variant(extract_products(pages[url], "x", url)), pages[url]

    async def fake_read(client, urls, deadline=12):
        return {u: "Olympic Hero 50L 3,999 EGP غير متوفر حاليا" for u in urls if "shop-c" in u}, {}

    async def main_price(url, page, title, spread=0, wanted=""):  # the LLM reads the price of the page's own product
        return Product("E", title, 4699, url) if "shop-e" in url else None
    monkeypatch.setattr(agent, "_fetch_page", fake_fetch)
    monkeypatch.setattr(fetchers, "read_pages", fake_read)
    monkeypatch.setattr(agent, "_read_main_price", main_price)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    picks = [Product("A", "Olympic Hero 50L", 3999, "https://shop-a.com/p/olympic-hero-50"),
             Product("B", "Olympic Hero 50L", 3700, "https://shop-b.com/p/olympic-hero-50"),
             Product("C", "Olympic Hero 50L", 3999, "https://shop-c.com/p/olympic-hero-50"),
             Product("D", "Olympic Hero 50L", 4100, "https://shop-d.com/p/olympic-hero-50"),
             Product("E", "Olympic Hero 50L", 4699, "https://shop-e.com/p/olympic-hero-50")]
    kept, gone = asyncio.run(agent._verify_stock(picks))
    assert gone == 2 and [p.store for p in kept] == ["A", "D", "E"]
    assert kept[2].price == 4699 and kept[2].verified is True
    assert kept[0].price == 3849 and kept[0].verified is True and kept[0].in_stock is True
    assert kept[1].verified is False  # couldn't open it: not shown (checked_only keeps only verified ones)


def test_store_the_shopper_names_is_searched_on_its_own(monkeypatch):
    from app import websearch
    searched = []

    async def fake_search(client, query, max_results=8, exclude_domains=None, include_domains=None):
        searched.append(tuple(include_domains or ()))
        if include_domains == ["jumia.com.eg"]:
            return [{"url": "https://www.jumia.com.eg/olympic-hero-50l-oye05061wn.html", "title": "", "snippet": ""}]
        return [{"url": f"https://shop{len(searched)}.com/p/{i}", "title": "", "snippet": ""} for i in range(30)]

    opened = []

    async def fake_fetch(client, sem, url, **kw):
        opened.append(url)
        raise httpx.ConnectError("x")

    async def no_read(client, urls, deadline=12):
        return {}, {}

    monkeypatch.setattr(websearch, "search", fake_search)
    monkeypatch.setattr(agent, "_fetch_page", fake_fetch)
    monkeypatch.setattr(agent.fetchers, "read_pages", no_read)
    monkeypatch.setattr(agent, "_blocked_sites", lambda: asyncio.sleep(0, set()))
    monkeypatch.setattr(agent, "_remember_sites", lambda *a: None)
    assert agent._domains(["jumia.com.eg", "https://www.Noon.com/egypt-ar", "not a domain"]) == ["jumia.com.eg", "noon.com"]
    asyncio.run(agent._web_find(["سخان اوليمبيك هيرو 50"], famous=["amazon.eg"], named=["jumia.com.eg"]))
    assert ("jumia.com.eg",) in searched
    assert opened[0] == "https://www.jumia.com.eg/olympic-hero-50l-oye05061wn.html"


def test_search_box_ideas_follow_what_is_searched_and_trending(monkeypatch):
    """The examples under the search box come from the site's recent searches + the web's trends (one LLM call to
    make them, one to proofread them, kept for 12 hours); with no LLM or a bad answer the page keeps its built-in ones."""
    from app import db, main, trending, websearch
    monkeypatch.setattr(main, "DEMO", False)
    monkeypatch.setattr(trending, "_memory", {})
    monkeypatch.setattr(trending, "_tried", {})
    monkeypatch.setattr(trending, "_rules", {})
    monkeypatch.setattr(trending, "_google_trends", lambda client, geo: asyncio.sleep(0, ["ايفون 17 (5000+) | نزول ايفون 17"]))
    # three real people searched for an iPhone (in their own words), one for a heater, our own check for a phone
    for who, said in (("v-a", "ايفون 15"), ("v-b", "ايفون 15 برو ماكس لونه ازرق"), ("v-c", "عايز iphone 15 مستعمل")):
        db.add_event("turn", who, request=said, action="search")
    db.add_event("turn", "v-a", request="سخان كهربا 50 لتر", action="search")
    db.add_event("turn", "checker-ip-hash", request="موبايل Nubia Z70 Ultra سعر", action="search")
    prompts = []

    async def fake_ask(prompt, **kw):
        prompts.append(prompt)
        if len(prompts) == 1:
            return {"ideas": [
                {"ar": "عروض الموبايلات للجمعة البيضاء", "en": "Black Friday phones", "kind": "phones"},
                {"ar": "سخان ٥٠ لتر رخيص", "en": "Cheap 50L water heater", "kind": "heaters"},
                {"ar": "x" * 80, "en": "x", "kind": "phones"},
                {"ar": "دورة تدريب مهارات مبيعات أونلاين", "en": "Online sales course", "kind": "courses"},
                {"ar": "نواعم فيب مبيعًا في مصر", "en": "Vape", "kind": "grocery"},
                {"ar": "دفاية كهربا للشتا", "en": "Electric heater for winter", "kind": "heaters"}]}
        assert "نواعم فيب" in prompts[1] and "دورة تدريب" not in prompts[1]  # only real kinds are proofread
        return {"ideas": [  # the proofreader fixed the wording and dropped the vape
            {"ar": "موبايلات الجمعة البيضاء", "en": "Black Friday phones", "kind": "phones"},
            {"ar": "سخان ٥٠ لتر رخيص", "en": "Cheap 50L water heater", "kind": "heaters"},
            {"ar": "دفاية كهربا للشتا", "en": "Electric heater for winter", "kind": "heaters"}]}

    async def fake_search(client, query, max_results=8, **kw):
        return [{"url": "https://news.example/x", "title": "الأكثر مبيعا: دفايات", "snippet": "الشتا"}]

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(websearch, "search", fake_search)
    top = dict(db.search_topics())  # kinds and brands searched by 3+ different people, never their own words
    assert top["phone"] == 3 and top["iphone"] == 3 and top["phone iphone"] == 3
    assert "water heater" not in top and not any("nubia" in t for t in top)
    with TestClient(main.app) as c:
        d = c.get("/api/suggestions").json()
        assert d["ar"] == ["موبايلات الجمعة البيضاء", "سخان ٥٠ لتر رخيص", "دفاية كهربا للشتا"]
        assert d["en"] == ["Black Friday phones", "Cheap 50L water heater", "Electric heater for winter"]
        assert "phone iphone (3)" in prompts[0] and "water heater" not in prompts[0]
        assert not any(said in prompts[0] for said in ("ايفون 15", "لونه ازرق", "مستعمل", "50 لتر"))
        assert "الأكثر مبيعا: دفايات" in prompts[0] and "heaters: سخانات" in prompts[0]
        assert "نزول ايفون 17" in prompts[0] and "Nubia" not in prompts[0]
        assert c.get("/api/suggestions").json() == d and len(prompts) == 2  # kept, not made again
    monkeypatch.setattr(trending, "_memory", {})  # after a restart: read back from the database
    monkeypatch.setattr(llm, "available", lambda: False)
    assert asyncio.run(trending.suggestions())["ar"][0] == "موبايلات الجمعة البيضاء"


def test_search_box_ideas_from_the_old_recipe_are_not_shown_and_failures_wait(monkeypatch):
    from app import trending
    monkeypatch.setattr(trending, "_memory", {"EG": {"ar": ["فيب نكهات مبيعًا في مصر", "a1", "a2"], "at": 9e12}})
    monkeypatch.setattr(trending, "_tried", {})
    monkeypatch.setattr(trending, "_running", {})  # no task left over from another test's event loop
    monkeypatch.setattr(trending.db, "search_topics", lambda: [])  # no database wait on a busy CI machine
    monkeypatch.setattr(trending, "overrides", lambda mk: {"hidden": [], "edits": {}, "added": []})
    monkeypatch.setattr(trending, "_google_trends", lambda client, geo: asyncio.sleep(0, []))
    calls = []

    async def failing(prompt, **kw):
        calls.append(prompt)
        raise llm.LLMError(details="busy")

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", failing)
    monkeypatch.setattr(trending.websearch, "available", lambda: False)
    assert asyncio.run(trending.suggestions(wait=30)) == {}  # the page keeps its built-in examples
    assert asyncio.run(trending.suggestions(wait=30)) == {} and len(calls) == 1  # not asked again on every visit


def test_search_box_ideas_drop_english_when_it_does_not_line_up():
    from app import trending
    ideas = trending._ideas({"ideas": [{"ar": "هدية لأمي", "en": "Gift for mom", "kind": "perfumes"},
                                       {"ar": "سماعة", "en": "", "kind": "headphones"},
                                       {"ar": "Gift", "en": "Gift", "kind": "perfumes"}]})
    assert trending._pairs(ideas) == (["هدية لأمي", "سماعة"], [])
    assert trending._ideas({"ideas": "x"}) == [] and trending._ideas(None) == []


def test_search_engines_can_find_and_verify_the_site(monkeypatch):
    from app import main
    with TestClient(main.app) as c:
        r = c.get("/robots.txt")
        assert "Disallow: /api/" in r.text and "Sitemap: http://testserver/sitemap.xml" in r.text
        assert "<loc>http://testserver/</loc>" in c.get("/sitemap.xml").text
        assert c.get("/google1a2b3c.html").status_code == 404  # not set up yet
        monkeypatch.setenv("GOOGLE_SITE_VERIFICATION", "google1a2b3c.html")
        assert c.get("/google1a2b3c.html").text == "google-site-verification: google1a2b3c.html"
        assert c.get("/googlezzz.html").status_code == 404
        assert "Catchna" in c.get("/").text


def test_more_stores_reach_the_judge_and_deals_come_first():
    from app.models import Product

    def P(store, price, old=None):
        p = Product(store, f"{store} {price}", price, f"https://{store}.com/p/{price}", old_price=old)
        p.discount_pct = agent._discount(p)
        return p
    big = [P("big", 100 + i) for i in range(60)]  # one store's long listing page, all cheaper
    others = [P("small", 300), P("mid", 400), P("mid", 900, old=1200)]
    pool = agent._candidates(big + others)
    assert len(pool) == agent.MAX_CANDIDATES and {"small", "mid"} <= {p.store for p in pool}
    assert any(p.price == 900 for p in pool)  # discounted: always gets a place
    assert agent._candidates([P("only", 100 + i) for i in range(10)])[-1].price == 109  # one store: all of it
    shown = agent._show_order([P("a", 100), P("a", 101), P("a", 102), P("a", 103), P("b", 106), P("c", 108, old=150)])
    assert [p.price for p in shown] == [100, 101, 102, 103, 106, 108]  # cheapest first, discount or not


# ---------- the salesperson chat: ask, recommend, compare, next steps, reply typed live ----------

def test_chat_recommendations_are_found_in_the_stores_right_away(monkeypatch):
    """Suggested products are searched at once: the shopper sees real offers (checked price, picture, store), not
    just names, and never a price from the LLM's memory."""
    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        return {"reply": "دول أحسن اختيارات للبرمجة في الميزانية دي:", "action": "recommend",
                "recommendations": [{"name": "Lenovo IdeaPad Slim 3 (16GB) - 25,000 EGP", "why": "رامات كفاية"},
                                    {"name": "ASUS Vivobook 15", "why": "شاشة كويسة"}, {"why": "no name"}, "junk"],
                "request": "لابتوب للبرمجة", "web_queries": ["Lenovo IdeaPad Slim 3 price Egypt"],
                "suggestions": ["عايز أخف", 5]}
    searched = []

    async def fake_search(q, plan=None, budget_text=None):
        searched.append((q, plan))
        return {"results": [{"title": "ASUS Vivobook 15", "price": 21999, "store": "B.TECH", "url": "https://b/p"}]}

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(main, "_search", fake_search)
    d = TestClient(main.app).post("/api/chat", json={"messages": [{"role": "user", "text": "عايز لابتوب للبرمجة"}]}).json()
    [(q, plan)] = searched
    assert d["action"] == "search" and d["results"][0]["price"] == 21999 and q == "لابتوب للبرمجة"
    assert plan["need_based"] is True and plan["understood"].startswith("دول أحسن")
    assert plan["suggested_products"] == ["Lenovo IdeaPad Slim 3 (16GB)", "ASUS Vivobook 15"]  # never its price


def test_answer_with_a_price_nobody_checked_becomes_a_search(monkeypatch):
    """"شوف سعره" answered from memory ("في حدود 2,970 لحد 3,300 جنيه") would show an unchecked price: search."""
    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        return {"reply": "سعره في حدود 2,970 لحد 3,300 جنيه", "action": "answer", "request": "نايكي كورت رويال"}
    searched = []

    async def fake_search(q, plan=None, budget_text=None):
        searched.append(q)
        return {"results": []}
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(main, "_search", fake_search)
    d = TestClient(main.app).post("/api/chat", json={"messages": [{"role": "user", "text": "دوّرلي على سعر Nike Court Royale"}]}).json()
    assert d["action"] == "search" and searched == ["نايكي كورت رويال"]
    shown = [{"title": "Nike Court Royale", "price": 2970}]
    assert not agent.unchecked_prices("أرخص واحدة بـ 2,970 جنيه", shown)  # a shown price may be talked about
    assert agent.unchecked_prices("التانية ممكن تلاقيها بـ ٣٬١٠٠ ج.م", shown)
    assert not agent.unchecked_prices("Air Max 90 مقاس 46 أحسن للمشي", shown)


def test_answer_saying_it_found_products_with_none_shown_becomes_a_search(monkeypatch):
    """Live 2026-12-14: "لقيتلك كذا موديل من أديداس بمقاس 42..." answered with no offer under it."""
    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        return {"reply": "لقيتلك كذا موديل من أديداس بمقاس 42 زي Duramo وAdvantage. تحب أساعدك تختار؟",
                "action": "answer", "request": "حذاء رياضي اديداس رجالي مقاس 42"}
    searched = []

    async def fake_search(q, plan=None, budget_text=None):
        searched.append(q)
        return {"results": []}
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(main, "_search", fake_search)
    d = TestClient(main.app).post("/api/chat", json={"messages": [{"role": "user", "text": "حذاء رياضي اديداس رجالي مقاس 42"}]}).json()
    assert d["action"] == "search" and searched == ["حذاء رياضي اديداس رجالي مقاس 42"]
    assert not agent.claims_found("مالقيتش حاجة بالمواصفات دي") and not agent.claims_found("أديداس ماركة كويسة للجري")


def test_recommend_without_products_becomes_a_search(monkeypatch):
    replies = iter([{"reply": "هدورلك", "action": "recommend", "recommendations": [], "request": "سخان 50 لتر",
                     "queries": ["heater"], "requirements": [], "avoid": []},
                    {"matches": [], "summary": ""}])

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        return next(replies)

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    plan = asyncio.run(agent.plan_turn([{"role": "user", "text": "سخان 50 لتر"}]))
    assert plan["action"] == "search" and plan["understood"] == "هدورلك"


def test_question_sees_the_shown_results_and_gets_a_comparison(monkeypatch):
    prompts = []

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        prompts.append(prompt)
        return {"reply": "التانية أحسن: من متجر مشهور وسعرها أقل حاجة شفناها.", "action": "answer",
                "table": {"columns": ["", "الأولى", "التانية"], "rows": [["السعر", "649", "1120"], "bad", []]},
                "suggestions": ["فيه أرخص؟"]}

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    d = TestClient(main.app).post("/api/chat", json={
        "request": "سماعة انكر R50i NC",
        "shown": [{"title": "Anker R50i NC", "price": 649, "store": "shop.eg", "trust_score": 45, "verified": False},
                  {"title": "Anker R50i NC Black", "price": 1120, "old_price": 1400, "discount_pct": 20,
                   "store": "Amazon", "trusted": True, "verified": True, "lowest_seen": 1100}],
        "messages": [{"role": "user", "text": "anker r50i nc"},
                     {"role": "user", "text": "أنهي أحسن فيهم؟"}]}).json()
    assert d["action"] == "answer" and d["suggestions"] == ["فيه أرخص؟"]
    assert d["table"] == {"columns": ["", "الأولى", "التانية"], "rows": [["السعر", "649", "1120"]]}
    p = prompts[0]
    assert "1) Anker R50i NC | 649 EGP | store shop.eg | store trust 45/100 | stock not checked" in p
    assert "was 1400 (-20%)" in p and "well-known store" in p and "lowest price we've seen 1100" in p


def test_ask_gets_tap_answers_and_the_reply_field(monkeypatch):
    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        return {"reply": "هتستخدمه في إيه أكتر؟", "action": "ask", "options": ["ألعاب", "مذاكرة", "", 3, "شغل", "تصوير", "x"]}

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    d = TestClient(main.app).post("/api/chat", json={"messages": [{"role": "user", "text": "عايز موبايل"}]}).json()
    assert d["action"] == "ask" and d["question"] == "هتستخدمه في إيه أكتر؟"
    assert d["options"] == ["ألعاب", "مذاكرة", "شغل", "تصوير"]


def test_search_answer_carries_next_steps(monkeypatch):
    page = (FIX / "btech.html").read_text(encoding="utf-8")
    store = agent.ALL_STORES[0]

    async def fake_search(client, text):
        return store.parse(page)

    replies = iter([
        {"reply": "هدورلك على باور بانك", "action": "search", "request": "باور بانك 10000", "queries": ["power bank"],
         "requirements": [], "avoid": [], "suggestions": ["انكر بس"]},
        {"matches": [{"id": 0, "note": "ok"}], "summary": "s", "suggestions": ["أرخص من كده", "من متجر مشهور بس"]},
    ])

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, **kw):
        return next(replies)

    monkeypatch.setattr(store, "search", fake_search)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    from app import websearch
    monkeypatch.setattr(websearch, "available", lambda: False)
    d = TestClient(main.app).post("/api/chat", json={"messages": [{"role": "user", "text": "باور بانك 10000"}]}).json()
    assert d["action"] == "search" and d["understood"] == "هدورلك على باور بانك"
    assert d["suggestions"] == ["أرخص من كده", "من متجر مشهور بس"]  # the judge's, made from the results


def test_reply_so_far_reads_a_json_answer_that_is_still_arriving():
    assert agent.reply_so_far('{"reply": "تمام، هدو') == "تمام، هدو"
    assert agent.reply_so_far('{"reply": "قال \\"لا\\" وبعدين\\n') == 'قال "لا" وبعدين\n'
    assert agent.reply_so_far('{"reply": "abc\\u06') == "abc"  # a cut-off escape waits for the rest
    assert agent.reply_so_far('{"reply": "abc\\') == "abc"
    assert agent.reply_so_far('{"action": "search"') == ""


def test_llm_streams_the_answer_piece_by_piece(monkeypatch):
    pieces = ['{"reply": "أهلاً', ' بيك", ', '"action": "answer"}']

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        assert body["stream"] is True and "response_format" not in body
        sse = "".join(f"data: {json.dumps({'choices': [{'delta': {'content': p}}]})}\n\n" for p in pieces)
        sse += 'data: {"choices": [], "usage": {"total_tokens": 42}}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    seen = []
    monkeypatch.setenv("GROQ_API_KEY", "k")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await llm._compat("groq", client, "openai/gpt-oss-120b", "hi", on_text=seen.append)

    r = asyncio.run(go())
    assert r.status_code == 200 and json.loads(llm._text("groq", r)) == {"reply": "أهلاً بيك", "action": "answer"}
    assert seen[0] == pieces[0] and seen[-1] == "".join(pieces) and r.json()["usage"]["total_tokens"] == 42
    assert [agent.reply_so_far(x) for x in seen] == ["أهلاً", "أهلاً بيك", "أهلاً بيك"]


def test_llm_stream_falls_back_to_a_normal_request(monkeypatch):
    calls = []

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        calls.append(bool(body.get("stream")))
        if body.get("stream"):
            return httpx.Response(400, json={"error": "stream not supported"})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"reply": "ok"}'}}]})

    monkeypatch.setenv("GROQ_API_KEY", "k")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await llm._compat("groq", client, "m", "hi", on_text=lambda t: None)

    r = asyncio.run(go())
    assert r.status_code == 200 and calls == [True, False]


def test_chat_stream_sends_the_reply_while_it_is_written(monkeypatch):
    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, on_text=None, **kw):
        for part in ('{"reply": "سؤال', '{"reply": "سؤال حلو"'):
            on_text(part)
        return {"reply": "سؤال حلو", "action": "answer"}

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    r = TestClient(main.app).post("/api/chat/stream", json={"request": "x", "messages": [{"role": "user", "text": "ده كويس؟"}]})
    events = [json.loads(line) for line in r.text.splitlines() if line.strip()]
    assert [e["text"] for e in events if e["type"] == "reply"] == ["سؤال", "سؤال حلو"]
    assert events[-1]["type"] == "done" and events[-1]["data"]["answer"] == "سؤال حلو"


def test_price_range_from_the_box_is_the_search_budget(monkeypatch):
    seen = {}

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, step="", **kw):
        return {"reply": "هدورلك", "action": "search", "request": "سماعة انكر", "max_price": 9000, "queries": ["anker"]}

    async def fake_search(q, plan=None, budget_text=None):
        seen.update(q=q, maxp=plan["max_price"], minp=plan["min_price"], said=budget_text)
        return {"results": [], "request": q, "count": 0}

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(main, "_search", fake_search)
    TestClient(main.app).post("/api/chat", json={"messages": [{"role": "user", "text": "سماعة انكر"}],
                                                 "price_min": 2000, "price_max": 1000})
    assert seen["maxp"] == 2000 and seen["minp"] == 1000  # swapped: the shopper typed them the other way round
    assert seen["q"] == "سماعة انكر (السعر من 1000 لحد 2000 ج.م)" and agent._states_budget(seen["said"])


def test_planner_talks_with_a_bit_of_variety(monkeypatch):
    temps = {}

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, step="", temperature=0, **kw):
        temps[step] = temperature
        return {"reply": "هتستخدمها في إيه؟", "action": "ask", "options": ["جيم", "مكالمات"]}

    monkeypatch.setattr(llm, "ask_json", fake_ask)
    asyncio.run(agent.plan_turn([{"role": "user", "text": "ايربودز"}]))
    assert 0 < temps["plan"] <= 0.7


def test_llm_sends_the_temperature_asked_for(monkeypatch):
    bodies = []

    def handler(request: httpx.Request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 1}'}}]})

    monkeypatch.setenv("GROQ_API_KEY", "k")
    monkeypatch.setattr(llm, "_list_models", lambda client, provider: asyncio.sleep(0, ["openai/gpt-oss-120b"]))
    real = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    llm._COOLDOWN.clear()
    assert asyncio.run(llm.ask_json("x", temperature=0.5)) == {"ok": 1}
    assert asyncio.run(llm.ask_json("x")) == {"ok": 1}
    assert [b["temperature"] for b in bodies] == [0.5, 0]


def test_planner_checks_todays_market_prices_before_offering_ranges(monkeypatch):
    """'لاب استيراد للشغل ai': the planner knows the need (a strong GPU) but not today's prices, so it asks for one web
    search; the second call sees the prices and offers ranges that can buy it. The same check is reused for a day."""
    from app import websearch
    prompts, searched, live = [], [], []

    async def fake_ask(prompt, step="", on_text=None, **kw):
        prompts.append((step, prompt))
        if "Market check (" not in prompt:
            if on_text:
                on_text('{"need_specs": ["RTX 4060+"], "market_query": "سعر لابتوب RTX 4070 استيراد", "reply": "ميز')
            return {"need_specs": ["RTX 4060+"], "market_query": "سعر لابتوب RTX 4070 استيراد", "reply": "ميزانيتك؟",
                    "action": "ask", "options": ["أقل من 15000"]}
        if on_text:
            on_text('{"need_specs": [], "market_query": null, "reply": "اللابات اللي تنفع')
        return {"reply": "اللابات اللي تنفع للـ AI بتبدأ من حوالي 30 ألف، ميزانيتك قد إيه؟", "action": "ask",
                "options": ["30-40 ألف", "40-55 ألف", "أكتر من 55 ألف"], "market_query": None}

    async def fake_search(client, query, max_results=8, include_domains=None, **kw):
        searched.append(query)
        return [{"url": "https://import-shop.com/p", "title": "Lenovo Legion RTX 4070 استيراد", "snippet": "38,500 جنيه"}]

    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(websearch, "search", fake_search)
    msgs = [{"role": "user", "text": "عايز لاب استيراد للشغل ai ومش عارف أجيب إيه"}]
    token = agent.REPLY.set(live.append)
    try:
        plan = asyncio.run(agent.plan_turn(msgs))
    finally:
        agent.REPLY.reset(token)
    assert plan["action"] == "ask" and plan["options"][0] == "30-40 ألف" and plan["market_checked"]
    assert searched == ["سعر لابتوب RTX 4070 استيراد"]
    assert "38,500 جنيه | import-shop.com" in prompts[1][1] and prompts[1][0] == "plan_market"
    assert live == ["اللابات اللي تنفع"]  # the first, uninformed reply was never shown
    # the price range came from other sites' snippets, not from a store page: only the question is said
    assert plan["question"] == "ميزانيتك قد إيه؟"
    asyncio.run(agent.plan_turn(msgs))
    assert len(searched) == 1  # the same check today: from the database, no new search


def test_placeholder_prices_are_dropped():
    """Live chat 2026-11-12: nine RTX 3060 laptops at 100 EGP from one store (a placeholder on call-for-price pages);
    a genuine one costs ~38,000. They all share the price, so only the judge's typical price shows it's not real."""
    from app.models import Product
    picks = [Product("CompuMarts", f"ASUS ROG Strix G15 RTX 3060 #{i}", 100, f"u{i}") for i in range(5)] + [
        Product("deppsi.com", "Lenovo Legion 5 RTX 3060", 29000, "u9")]
    agent._flag_price_outliers(picks, typical=38000)
    assert [p.price for p in picks] == [29000]


def test_only_prices_confirmed_on_the_store_page_are_shown(monkeypatch):
    """A price the store's own page (opened just now) doesn't show is never shown: such offers become plain links.
    The judge's sentences with prices go (they were written before the check); a saved answer is checked again."""
    from app.models import Product
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    pages = {"https://a.com/p/heater-50": "<html><h1>Heater 50L</h1><p>السعر ٣٬٩٩٩ جنيه</p></html>",
             "https://b.com/p/heater-50": "<html><h1>Heater 50L</h1><p>4,850 EGP</p></html>"}  # not the price we had

    async def fake_fetch(client, sem, url, **kw):
        if url not in pages:
            raise httpx.ConnectError("robots")
        return [], pages[url]

    async def no_reader(client, urls, deadline=12):
        return {}, {}
    reads = []

    async def fake_ask(prompt, **kw):  # the LLM reads the main product's price on each page
        reads.append(prompt)
        price = 3999 if "٣٬٩٩٩" in prompt else 4850 if "4,850" in prompt else 1200
        return {"same_product": True, "price": price, "currency": "EGP", "choice_needed": False}
    monkeypatch.setattr(agent, "_fetch_page", fake_fetch)
    monkeypatch.setattr(agent.fetchers, "read_pages", no_reader)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    monkeypatch.setattr(agent.llm, "ask_json", fake_ask)
    picks = [Product("A", "Heater 50L", 3999, "https://a.com/p/heater-50"),
             Product("B", "Heater 50L", 3599, "https://b.com/p/heater-50"),
             Product("C", "Heater 50L", 3500, "https://c.com/p/heater-50")]
    shown, unchecked, gone = asyncio.run(agent.checked_only(picks))
    # B's page shows 4,850 for its product: that is the price shown; C's page couldn't be opened: not shown
    assert [(p.store, p.price, p.verified) for p in shown] == [("A", 3999, True), ("B", 4850, True)] and gone == 0
    # A's page shows our price right where it names the product: no LLM read; only B's (another price) is read
    assert [u["store"] for u in unchecked] == ["C"] and "price" not in unchecked[0] and len(reads) == 1
    s = agent._honest_summary("أرخص عرض في C بـ 3500. اختار ماركة معروفة.", shown)
    assert "3500" not in s and "3,999" in s and "اختار ماركة معروفة." in s
    saved = {"results": [dict(p.to_dict(), price_context="x") for p in picks], "summary": "C بـ 3500", "count": 3}
    again = asyncio.run(agent.recheck(saved))
    assert [r["store"] for r in again["results"]] == ["A", "B"] and again["results"][0]["price_context"] == "x"
    assert again["count"] == 2 and {u["store"] for u in again["unchecked"]} == {"C"}


def test_robots_txt_read_the_standard_way():
    """The longest matching rule wins (Allow on a tie), with * and $ (RFC 9309): a broad Disallow listed first
    doesn't block a page a longer Allow opens; other crawlers' groups don't apply to us."""
    from app.fetchers import Robots
    r = Robots("User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nUser-agent: other\nDisallow: /-/\n"
               "Disallow: /*/ref=\nAllow: /-/en/*/dp/\nDisallow: /gp/cart\nDisallow: /*.pdf$\nDisallow:\n")
    assert r.can_fetch("https://s.com/dp/B0CJZY1CTP")
    assert r.can_fetch("https://s.com/-/en/Puma/dp/B0CJZY1CTP")  # longer Allow beats Disallow: /-/
    assert r.can_fetch("https://s.com/-/en/Puma/dp/B0CJZY1CTP/ref=sr_1_46")  # the Allow is longer than /*/ref=
    assert not r.can_fetch("https://s.com/s/ref=sr_pg_2")
    assert not r.can_fetch("https://s.com/-/ar/x") and not r.can_fetch("https://s.com/gp/cart?x=1")
    assert not r.can_fetch("https://s.com/a/b.pdf") and r.can_fetch("https://s.com/a/b.pdf?x")
    assert r.rule_for("https://s.com/gp/cart")[1] == "Disallow: /gp/cart"
    assert Robots("").can_fetch("https://s.com/anything")


def test_main_price_read_starts_at_the_product_not_at_related_items(monkeypatch):
    """Related items lower down can name the same words more often; the main-price read gets the top of the page."""
    page = ("<h1>Nike Revolution 7</h1><p>EGP 2,899</p>" + "<p>filler text</p>" * 400 +
            "".join(f"<div>Nike Revolution 7 alike {i} EGP 1,{i}99</div>" for i in range(60)))
    seen = []

    async def fake_ask(prompt, **kw):
        seen.append(prompt)
        return {"same_product": True, "price": 2899, "currency": "EGP", "choice_needed": False}
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    p = asyncio.run(agent._read_main_price("https://shop.com/p/rev7", page, "Nike Revolution 7"))
    assert p.price == 2899 and "2,899" in seen[0]


def test_a_slow_model_does_not_use_up_the_whole_budget(monkeypatch):
    """Live chat 22 Nov: gemini-flash and a 550B nvidia model each timed out after 12 s, so the planner gave up after
    four models. A model that is slow now gets company: the next one is asked too, the first answer wins."""
    used = _groq_only(monkeypatch, {"groq": ["openai/gpt-oss-120b", "llama-3.3-70b-versatile"]})

    async def answer(client, model, prompt):
        used.append(model)
        if model == "openai/gpt-oss-120b":
            await asyncio.sleep(5)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": "%s"}' % model}}]})
    monkeypatch.setattr(llm, "_caller", lambda p: answer)
    monkeypatch.setattr(llm, "_groq", answer)
    monkeypatch.setattr(llm, "HEDGE_MIN", 0.2)
    monkeypatch.setattr(llm, "HEDGE_SHARE", 0.01)
    t = time.monotonic()
    assert asyncio.run(llm.ask_json("x", prefer="strong", timeout=10, budget=20)) == {"ok": "llama-3.3-70b-versatile"}
    assert time.monotonic() - t < 2 and used == ["openai/gpt-oss-120b", "llama-3.3-70b-versatile"]
    llm._COOLDOWN.clear(); llm._LAST_GOOD.clear()


def test_model_that_keeps_timing_out_rests_longer_each_time():
    llm._COOLDOWN.clear(); llm._SLOW_COUNT.clear()
    llm._rest("nvidia/nemotron-ultra", slow=True)
    first = llm._COOLDOWN["nvidia/nemotron-ultra"] - time.time()
    llm._rest("nvidia/nemotron-ultra", slow=True)
    assert llm._COOLDOWN["nvidia/nemotron-ultra"] - time.time() > first * 1.8
    llm._COOLDOWN.clear(); llm._SLOW_COUNT.clear()


def test_when_no_model_answers_the_shopper_sees_no_model_names(monkeypatch, _problems_in_memory):
    used = _groq_only(monkeypatch, {"groq": ["openai/gpt-oss-120b"]})

    async def busy(client, model, prompt):
        used.append(model)
        return httpx.Response(429, json={"error": "rate limit"})
    monkeypatch.setattr(llm, "_caller", lambda p: busy)
    monkeypatch.setattr(llm, "_groq", busy)
    with pytest.raises(llm.LLMError) as e:
        asyncio.run(llm.ask_json("x", budget=3))
    assert "gpt-oss" not in str(e.value) and "429" not in str(e.value) and "gpt-oss-120b: 429" in e.value.details
    assert _problems_in_memory and _problems_in_memory[-1][0] == "llm_busy"
    llm._COOLDOWN.clear(); llm._LAST_GOOD.clear()


def test_planner_down_searches_the_product_not_the_tapped_option(monkeypatch):
    """Live chat 22 Nov: 'عايز كوتشي بوما مقاس 46', a question, the shopper tapped 'دوّرلي على طول', then every model
    was busy: the simple search looked for 'دوّرلي على طول' only, and the model errors were shown to the shopper."""
    seen = []

    async def down(*a, **k):
        raise llm.LLMError(details="openai/gpt-oss-120b: 429")

    async def fake_rules(raw, note):
        seen.append((raw, note))
        return {"mode": "rules", "results": [], "request": raw, "store_errors": {}, "candidates_checked": 0,
                "understood": note}
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", down)
    monkeypatch.setattr(agent, "run_rules", fake_rules)
    from app import main
    d = TestClient(main.app).post("/api/chat", json={"messages": [
        {"role": "user", "text": "عايز كوتشي بوما مقاس 46"}, {"role": "assistant", "text": "عايزه للنوع إيه؟"},
        {"role": "user", "text": "عايز كوتشي بوما مقاس 46"}, {"role": "assistant", "text": "عايزه للنوع إيه؟"},
        {"role": "user", "text": "دوّرلي على طول"}]}).json()
    assert seen[0][0] == "كوتشي بوما مقاس 46"
    assert "429" not in d["understood"] and "gpt" not in d["understood"]


def test_no_model_falls_back_to_the_web_search_for_the_shoppers_words(monkeypatch):
    """With a search key, the no-model path uses the normal web search (search engines understand Arabic slang),
    not only the two built-in stores."""
    from app import websearch
    got = {}

    async def fake_run(raw, plan=None, budget_text=None):
        got.update(raw=raw, plan=plan)
        return {"mode": "llm", "results": [], "understood": "", "request": raw}
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(agent, "run", fake_run)
    out = asyncio.run(agent.run_rules("عايز كوتشي بوما مقاس 46", note=agent.BUSY_NOTE))
    assert got["raw"] == "كوتشي بوما مقاس 46" and got["plan"]["simple"] and got["plan"]["web_queries"] == [got["raw"]]
    assert out["understood"] == agent.BUSY_NOTE


def test_greyed_out_sizes_are_marked_for_the_llm():
    """A store's size list keeps which sizes are sold out in tags and classes; the page text the LLM reads must too."""
    page = ('<select name="size"><option value="">Select</option><option class="dropdownAvailable">40 EU</option>'
            '<option class="dropdownUnavailable" value="46">46 EU</option></select>'
            '<ul><li class="swatch out-of-stock">45</li><li class="swatch">41</li></ul><button disabled>Add to cart</button>')
    marked, choices = agent._mark_choices(page)
    text = agent._page_text(marked, ["size"])
    assert "46 EU (unavailable)" in text and "45 (unavailable)" in text and "40 EU (unavailable)" not in text
    assert "40 EU" in choices and "46 EU (unavailable)" in choices and "41" not in choices


def test_results_must_offer_the_shoppers_size(monkeypatch):
    """Live 22 Nov: a Puma shown for "كوتشي مقاس 46" had only small sizes left. When the shopper names a size, every
    result's page is read for it, even pages whose own data gives the price: sold out in that size = not shown;
    a page that doesn't say = shown after the confirmed ones, marked "check the size"."""
    from app.models import Product
    pages = {"https://a.com/p/puma-smash-3": _jsonld_page("Puma Smash", 1778, "InStock").replace("</h1>", "</h1><p>1,778 EGP</p>"),
             "https://b.com/p/puma-smash-3": "<html><h1>Puma Smash</h1><p>1,650 EGP</p><p>sizes 40 41</p></html>",
             "https://c.com/p/puma-smash-3": "<html><h1>Puma Smash</h1><p>1,900 EGP</p></html>"}

    async def fake_fetch(client, sem, url, **kw):
        return agent._cheapest_variant(extract_products(pages[url], "x", url)), pages[url]
    asked = []

    async def fake_ask(prompt, **kw):
        asked.append(prompt)
        assert "مقاس 46" in prompt
        price = 1778 if "1,778" in prompt else 1650 if "1,650" in prompt else 1900
        option = ({"offered": True, "available": True, "price": None} if price == 1778 else
                  {"offered": False, "available": None, "price": None} if price == 1650 else
                  {"offered": None, "available": None, "price": None})
        return {"same_product": True, "price": price, "currency": "EGP", "choice_needed": False, "in_stock": True,
                "option": option}
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    monkeypatch.setattr(agent, "_fetch_page", fake_fetch)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    monkeypatch.setattr(agent.llm, "ask_json", fake_ask)
    picks = [Product("A", "Puma Smash", 1778, "https://a.com/p/puma-smash-3"),
             Product("B", "Puma Smash", 1650, "https://b.com/p/puma-smash-3"),
             Product("C", "Puma Smash", 1900, "https://c.com/p/puma-smash-3")]
    shown, _, gone = asyncio.run(agent.checked_only(picks, "مقاس 46"))
    assert len(asked) == 3 and gone == 1  # A's page data alone isn't enough: read too
    assert [(p.store, p.option_ok) for p in agent._ordered(shown, "مقاس 46")] == [("A", True), ("C", None)]  # cheapest first
    assert shown[0].option == "مقاس 46"


WOO_SHOE = ('<html><head><meta property="og:image" content="https://shop.com/wp-content/uploads/af1-black.jpg"></head>'
            '<body><h1>Nike Air Force 1 Low 07 Black</h1><p>2,699 EGP</p>'
            '<select id="pa_size"><option value="44">44</option><option value="46">46</option></select>'
            '<form class="variations_form" data-product_variations="[{&quot;attributes&quot;:{&quot;attribute_pa_size&quot;:'
            '&quot;44&quot;},&quot;display_price&quot;:2699,&quot;is_in_stock&quot;:{s44}},{&quot;attributes&quot;:'
            '{&quot;attribute_pa_size&quot;:&quot;46&quot;},&quot;display_price&quot;:2699,&quot;is_in_stock&quot;:false}]">'
            '</form></body></html>')


def test_variant_stock_comes_from_the_store_data_not_the_size_menu():
    """Live 23 Nov: freshkicks listed size 46 in its menu but had it sold out; only the page's variant data
    (WooCommerce data-product_variations here, Shopify variants elsewhere) says which sizes are left."""
    page = WOO_SHOE.replace("{s44}", "true")
    assert extract.variant_stock(page) == [("44", True, 2699.0), ("46", False, 2699.0)]
    shopify = '<script>var meta = {"product":{"variants":[{"option1":"42","available":true,"price":189900},' \
              '{"option1":"46","available":false,"price":189900}]}};</script>'
    assert [(v[0], v[1]) for v in extract.variant_stock(shopify)] == [("42", True), ("46", False)]
    related = '<script>{"items":[{"name":"Shoe A","available":true},{"name":"Shoe B","available":false}]}</script>'
    assert extract.variant_stock(related) == []  # other products, not this one's options
    assert extract.page_image(page, "https://shop.com/p/af1") == "https://shop.com/wp-content/uploads/af1-black.jpg"


def test_size_read_sees_the_variant_stock(monkeypatch):
    seen = []

    async def fake_ask(prompt, **kw):
        seen.append(prompt)
        return {"same_product": True, "price": 2699, "currency": "EGP", "choice_needed": False, "in_stock": True,
                "option": {"offered": True, "available": False, "price": None}}
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    url = "https://shop.com/p/af1-black"
    p = asyncio.run(agent._read_main_price(url, WOO_SHOE.replace("{s44}", "true"), "Nike Air Force 1", wanted="مقاس 46"))
    # the page's own options data names size 46 as sold out: read without asking the LLM
    assert p.option_ok is False and p.in_stock is False and not seen
    # a size the options data doesn't name: the LLM reads the page, with the options' stock
    p = asyncio.run(agent._read_main_price(url, WOO_SHOE.replace("{s44}", "true"), "Nike Air Force 1", wanted="مقاس 47"))
    assert "46: OUT OF STOCK" in seen[0] and "44: in stock" in seen[0] and p.option_ok is False
    # every size sold out: the product is, without asking the LLM
    p = asyncio.run(agent._read_main_price(url, WOO_SHOE.replace("{s44}", "false"), "Nike Air Force 1"))
    assert p.in_stock is False and len(seen) == 1


def test_results_read_from_text_get_the_pages_picture(monkeypatch):
    from app.models import Product
    url = "https://shop.com/p/af1-black-low"
    page = WOO_SHOE.replace("{s44}", "true")

    async def fake_fetch(client, sem, u):
        return [], page

    async def fake_ask(prompt, **kw):
        return {"same_product": True, "price": 2699, "currency": "EGP", "choice_needed": False, "in_stock": True}
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    monkeypatch.setattr(agent, "_fetch_page", fake_fetch)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    monkeypatch.setattr(agent.llm, "ask_json", fake_ask)
    shown, _, _ = asyncio.run(agent.checked_only([Product("S", "Nike Air Force 1", 2699, url)]))
    assert shown[0].image == "https://shop.com/wp-content/uploads/af1-black.jpg"


def _widen_setup(monkeypatch, first):
    """A search whose first round finds `first`, and whose widening round (when it runs) finds two more offers."""
    from app import websearch
    from app.models import Product
    second = [Product("B", "Nike Court Vision", 2400, "https://b.com/p/nike-court-vision"),
              Product("C", "Nike Revolution 7", 2100, "https://c.com/p/nike-revolution-7"),
              Product("A", "Nike Air Force 1", 2699, "https://a.com/p/nike-af1-black")]  # already judged
    rounds, steps = [], []

    async def fake_find(queries, seed=None, famous=None, want="", named=None):
        rounds.append(queries)
        return (first if len(rounds) == 1 else second), {}

    async def fake_ask(prompt, **kw):
        steps.append(kw.get("step"))
        if kw.get("step") == "widen":
            assert "مقاس 46" in prompt
            return {"web_queries": ["كوتشي نايكي رجالي 46", "Nike men sneakers size 46 Egypt"], "stores": ["b.com"]}
        n = prompt.count("| Nike")
        return {"matches": [{"id": i, "sure": True} for i in range(n)], "summary": "s"}

    async def checked(picks, options="", **kw):
        return picks, [], 0
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(agent, "_web_find", fake_find)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    plan = {"action": "search", "request": "كوتشي نايكي مقاس 46", "web_queries": ["كوتشي نايكي مقاس 46"],
            "pick_options": ["مقاس 46"], "simple": True}
    return plan, rounds, steps


def test_too_few_offers_means_a_search_more_stores_button(monkeypatch):
    """Live 23 Nov: "كوتشي نايكي مقاس 46" ended with one offer out of 30 checked. Another round in other stores
    took ~100 s, 2-6 web searches and ~10 LLM calls on every such search, before the shopper saw any answer. Now the
    answer comes right away with a "search more stores" button; the round runs when the shopper taps it, and its
    new offers are judged and checked the same way."""
    import json as _json
    from app.models import Product
    plan, rounds, steps = _widen_setup(monkeypatch, [Product("A", "Nike Air Force 1", 2699, "https://a.com/p/nike-af1-black")])
    out = asyncio.run(agent.run("كوتشي نايكي مقاس 46", plan=plan))
    assert len(rounds) == 1 and "widen" not in steps and "widen" not in out["timings"]
    assert [r["store"] for r in out["results"]] == ["A"] and out["more_stores"] is True
    ctx = _json.loads(_json.dumps(out["_more"], ensure_ascii=False))  # it is kept in the database as JSON
    more = asyncio.run(agent.more_stores(ctx))
    assert rounds[1] == ["كوتشي نايكي رجالي 46", "Nike men sneakers size 46 Egypt"]
    assert sorted(r["store"] for r in more["results"]) == ["B", "C"] and more["candidates_checked"] == 2
    assert "عرضين زيادة" in more["summary"] and "widen" in more["timings"]


def test_no_offer_at_all_still_searches_other_stores_by_itself(monkeypatch):
    """An empty page makes a shopper leave: with no checked offer, the round in other stores runs without a tap."""
    plan, rounds, steps = _widen_setup(monkeypatch, [])
    out = asyncio.run(agent.run("كوتشي نايكي مقاس 46", plan=plan))
    assert len(rounds) == 2 and "widen" in steps and out["more_stores"] is False and out["_more"] is None
    assert sorted(r["store"] for r in out["results"]) == ["A", "B", "C"]
    assert "widen" in out["timings"] and "3 عروض زيادة" in out["summary"]


def test_enough_offers_need_no_button(monkeypatch):
    from app.models import Product
    first = [Product(s, f"Nike Air {s}", 2000 + i, f"https://{s.lower()}.com/p/nike-{i}") for i, s in enumerate("DEFG")]
    plan, rounds, _ = _widen_setup(monkeypatch, first)
    out = asyncio.run(agent.run("كوتشي نايكي مقاس 46", plan=plan))
    assert len(out["results"]) == 4 and out["more_stores"] is False and len(rounds) == 1


def test_enough_offers_all_from_one_store_search_other_stores_by_themselves(monkeypatch):
    """Four offers, every one from one store: the shopper wants a choice of stores, so the round in other stores runs
    without a tap and asks the model for other stores than that one."""
    from app.models import Product
    first = [Product("A", f"Nike Air {i}", 2000 + i, f"https://a.com/p/nike-{i}") for i in range(4)]
    plan, rounds, steps = _widen_setup(monkeypatch, first)
    asked = []
    ask = agent.llm.ask_json

    async def spy(prompt, **kw):
        if kw.get("step") == "widen":
            asked.append(prompt)
        return await ask(prompt, **kw)
    monkeypatch.setattr(agent.llm, "ask_json", spy)
    out = asyncio.run(agent.run("كوتشي نايكي مقاس 46", plan=plan))
    assert len(rounds) == 2 and "widen" in steps and out["more_stores"] is False
    assert {"B", "C"} <= {r["store"] for r in out["results"]} and "OTHER stores (not A)" in asked[0]


def test_enough_offers_from_two_stores_search_other_stores_too(monkeypatch):
    """Live 2026-12-14: furniture answers came from 2 shops while the web had many more."""
    from app.models import Product
    first = [Product("A" if i % 2 else "D", f"Nike Air {i}", 2000 + i,
                     f"https://{'a' if i % 2 else 'd'}.com/p/nike-{i}") for i in range(4)]
    plan, rounds, steps = _widen_setup(monkeypatch, first)
    asked = []
    ask = agent.llm.ask_json

    async def spy(prompt, **kw):
        if kw.get("step") == "widen":
            asked.append(prompt)
        return await ask(prompt, **kw)
    monkeypatch.setattr(agent.llm, "ask_json", spy)
    asyncio.run(agent.run("كوتشي نايكي مقاس 46", plan=plan))
    assert len(rounds) == 2 and "widen" in steps and "OTHER stores (not A or D)" in asked[0]


def test_the_search_more_stores_button_runs_the_round_and_keeps_it_for_the_next_shopper(monkeypatch):
    from app import db, main, market
    from app.models import Product
    plan, rounds, _ = _widen_setup(monkeypatch, [Product("A", "Nike Air Force 1", 2699, "https://a.com/p/nike-af1-black")])
    monkeypatch.setattr(main, "DEMO", False)
    client = TestClient(main.app)
    d = asyncio.run(main._search("كوتشي نايكي مقاس 46", plan=plan))
    assert d["more_stores"] is True and "_more" not in d
    r = client.post("/api/more/stream", json={"request": "كوتشي نايكي مقاس 46"})
    events = [json.loads(x) for x in r.text.splitlines() if x.strip()]
    done = events[-1]
    assert done["type"] == "done" and sorted(x["store"] for x in done["data"]["results"]) == ["B", "C"]
    saved = db.cached_search(db.cache_key("كوتشي نايكي مقاس 46", market.current().code), 3600)
    assert sorted(x["store"] for x in saved["results"]) == ["A", "B", "C"] and saved["more_stores"] is False
    again = client.post("/api/more/stream", json={"request": "كوتشي نايكي مقاس 46"})  # a second tap: no new round
    assert [json.loads(x) for x in again.text.splitlines() if x.strip()][-1]["type"] == "done" and len(rounds) == 2
    gone = client.post("/api/more/stream", json={"request": "طلب مش موجود"})
    assert [json.loads(x) for x in gone.text.splitlines() if x.strip()][-1]["data"]["results"] == []


def test_the_more_stores_button_works_when_the_answer_names_other_words_than_were_searched(monkeypatch):
    """The page sends back the answer's "request" (the planner's standalone request), often not the words searched:
    the button must still find the round (live 2026-12-10: "this search is a bit old" a minute after the answer)."""
    from app import db, main, market
    from app.models import Product
    plan, rounds, _ = _widen_setup(monkeypatch, [Product("A", "Nike Air Force 1", 2699, "https://a.com/p/nike-af1-black")])
    plan["request"] = "كوتشي نايكي أسود مقاس 46"
    monkeypatch.setattr(main, "DEMO", False)
    client = TestClient(main.app)
    d = asyncio.run(main._search("طب عايز كوتشي نايكي مقاس 46", plan=plan))
    assert d["more_stores"] is True and d["request"] == "كوتشي نايكي أسود مقاس 46"
    r = client.post("/api/more/stream", json={"request": d["request"]})
    done = [json.loads(x) for x in r.text.splitlines() if x.strip()][-1]
    assert done["type"] == "done" and sorted(x["store"] for x in done["data"]["results"]) == ["B", "C"]
    saved = db.cached_search(db.cache_key("طب عايز كوتشي نايكي مقاس 46", market.current().code), 3600)
    assert sorted(x["store"] for x in saved["results"]) == ["A", "B", "C"]


def test_cheap_words_without_a_comparison_are_no_budget():
    """"عايز حاجة رخيصة مش غالية أوي" describes the item: never a cap under the offers on screen."""
    plan = {"budget_kind": "cheaper", "max_price": 698}
    assert agent.settle_budget(plan, "غطا مقاس أكبر وعايز حاجه رخيصه مش غاليه اوي", [699, 900],
                               newest="غطا مقاس أكبر وعايز حاجه رخيصه مش غاليه اوي") == (None, None)
    plan = {"budget_kind": "cheaper"}
    assert agent.settle_budget(plan, "فيه أرخص؟", [699, 900], newest="فيه أرخص؟") == (None, 698)


def test_the_planners_english_product_words_find_the_price_list_with_no_extra_call(monkeypatch):
    """An Arabic-only request used to cost one more LLM call (catalog_words) for English words our price list's
    titles use; the planner's own English product fields are enough."""
    plan = {"product": {"kind": "washing machine", "brand": "Toshiba", "size": "8 kg", "model": None}}
    assert agent._product_words(plan) == ["Toshiba washing machine 8 kg"]
    assert agent._product_words({"product": {"kind": "غسالة"}}) == [] and agent._product_words({}) == []


def test_a_new_request_is_checked_against_the_web_inside_the_planning_call(monkeypatch):
    """The plan check used to be a second strong-model call after planning. Now the planner reads the search of
    the shopper's words itself, and the search doesn't spend that second call."""
    from app import main, websearch
    searched, steps, prompts = [], [], []

    async def fake_search(client, query, max_results=8, **kw):
        searched.append(query)
        return [{"url": "https://shop.example/p/a56", "title": "Samsung Galaxy A56 5G SM-A566", "snippet": "EGP 19,000"}]

    async def fake_ask(prompt, step="other", **kw):
        steps.append(step)
        prompts.append(prompt)
        if step == "plan":
            return {"action": "search", "reply": "هدورلك", "request": "سامسونج A56", "web_queries": ["Samsung A56"],
                    "model_codes": ["SM-A566"]}
        return {"matches": [], "summary": ""}

    async def fake_find(queries, seed=None, famous=None, want="", named=None):
        assert seed and seed[0]["url"] == "https://shop.example/p/a56"  # the hits are still read as store pages
        return [], {}
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(websearch, "search", fake_search)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(agent, "_web_find", fake_find)
    monkeypatch.setattr(agent, "MIN_RESULTS", 0)
    d = TestClient(main.app).post("/api/chat", json={"messages": [{"role": "user", "text": "سامسونج a56"}]}).json()
    assert d["action"] == "search" and searched == ["سامسونج a56"]
    assert "Samsung Galaxy A56 5G SM-A566" in prompts[0] and "check" not in steps


def test_light_steps_use_small_models_anywhere_before_gemini(monkeypatch):
    """Gemini's free daily quota is small and it plans and judges too: page reads go to small models of any
    provider first."""
    used = _groq_only(monkeypatch, {"groq": ["openai/gpt-oss-120b"], "mistral": ["mistral-small-latest"],
                                    "gemini": ["gemini-flash-lite-latest"]}, extra_env=("GEMINI_API_KEY", "MISTRAL_API_KEY"))
    asyncio.run(llm.ask_json("page", prefer="bulk", spread=1))
    assert used == ["mistral-small-latest"]
    llm._COOLDOWN.clear(); llm._LAST_GOOD.clear()


def test_budget_around_becomes_a_band_near_it():
    plan = {"max_price": 500, "budget_kind": "around"}
    assert agent.settle_budget(plan, "عايز هديه لصاحبي في حدود 500 جنيه") == (350, 525)
    assert plan["budget_ok"] and plan["min_price"] == 350 and plan["max_price"] == 525
    # "ب 500" is a budget too; the planner's own band is kept as it gave it
    assert agent.settle_budget({"min_price": 400, "max_price": 600, "budget_kind": "around"}, "هديه ب 500") == (400, 600)
    # "under" keeps no floor
    assert agent.settle_budget({"max_price": 8000, "budget_kind": "under"}, "موبايل تحت 8000") == (None, 8000)


def test_budget_guessed_from_a_model_number_is_dropped_but_an_earlier_one_carries_on():
    assert agent.settle_budget({"max_price": 650}, "مكواه 650") == (None, None)
    # a follow-up with no budget words keeps the budget of the last turn
    assert agent.settle_budget({"max_price": None}, "سامسونج بس", earlier=(350, 575)) == (350, 575)
    assert agent.settle_budget({"max_price": None, "budget_cleared": True}, "مش مهم السعر", earlier=(350, 575)) == \
        (None, None)


def test_cheaper_stays_under_the_cheapest_offer_on_screen():
    plan = {"max_price": None, "budget_kind": "cheaper"}
    assert agent.settle_budget(plan, "أرخص من كده", [900, 700, 1200], earlier=(350, 1500)) == (None, 699)
    # a ceiling the planner gave above the cheapest shown would only find the same offers again
    assert agent.settle_budget({"max_price": 800, "budget_kind": "cheaper"}, "فيه أرخص؟", [700])[1] == 699
    assert agent.settle_budget({"max_price": 600, "budget_kind": "cheaper"}, "فيه أرخص؟", [700])[1] == 600


def test_chat_budget_filters_results_and_carries_to_the_next_turn(monkeypatch):
    seen = {}

    async def fake_plan(messages, current="", shown=None, price=(None, None), hits=None, hits_for=""):
        return {"action": "search", "request": "هدية لراجل", "max_price": 500, "budget_kind": "around",
                "suggestions": [], "reply": "", "understood": ""}

    async def fake_search(q, plan=None, budget_text=None):
        seen.update(q=q, minp=plan["min_price"], maxp=plan["max_price"])
        return {"results": [], "max_price": plan["max_price"], "min_price": plan["min_price"], "mode": "llm"}

    async def no_hits(words):
        return []

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(agent, "plan_turn", fake_plan)
    monkeypatch.setattr(agent, "shopper_hits", no_hits)
    monkeypatch.setattr(main, "_search", fake_search)
    d = TestClient(main.app).post("/api/chat", json={
        "messages": [{"role": "user", "text": "عايز هديه لصاحبي في حدود 500 جنيه"}]}).json()
    assert (seen["minp"], seen["maxp"]) == (350, 525) and d["min_price"] == 350
    # the budget is in the request (its cache key), so another budget never gets this answer
    assert "350" in seen["q"] and "525" in seen["q"]

    async def plan_without_budget(messages, current="", shown=None, price=(None, None), hits=None, hits_for=""):
        return {"action": "ask", "question": "لونه إيه؟", "options": ["أسود"], "suggestions": []}
    monkeypatch.setattr(agent, "plan_turn", plan_without_budget)
    d = TestClient(main.app).post("/api/chat", json={
        "messages": [{"role": "user", "text": "عايز هديه"}, {"role": "user", "text": "ساعة"}],
        "request": "هدية لراجل", "budget_min": 350, "budget_max": 575}).json()
    assert d["action"] == "ask" and (d["min_price"], d["max_price"]) == (350, 575)


def test_suggestions_are_limited_to_what_the_agent_can_do():
    for prompt in (agent.UNDERSTAND_PROMPT, agent.JUDGE_PROMPT.format(
            raw="", req="", options="", prefs="", avoid="", minp=None, maxp=None, items="", codes="", known="", suggested="", kinds="",
            can_do=agent.CAN_DO)):
        assert "Offer ONLY what this site" in prompt and "cheaper offers of the same exact model" in prompt
    assert "أرخص من كده'" not in agent.JUDGE_PROMPT


def test_image_proxy_asks_again_when_the_store_is_busy_and_keeps_the_deals_pictures(monkeypatch, tmp_path):
    import io
    from PIL import Image
    from app import db, main
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(main, "IMG_RETRY_WAIT", 0)

    async def fake_resolve(host):
        return [(0, 0, 0, "", ("93.184.216.34", 443))]
    pic = io.BytesIO()
    Image.new("RGB", (400, 400), "blue").save(pic, "JPEG")
    calls = []

    async def fake_get(url, headers=None):
        calls.append(url)
        busy = url.endswith("/busy.jpg") and calls.count(url) == 1 or url.endswith("/down.jpg")
        return (httpx.Response(503, request=httpx.Request("GET", url)) if busy else
                httpx.Response(200, content=pic.getvalue(), headers={"content-type": "image/jpeg"},
                               request=httpx.Request("GET", url)))
    monkeypatch.setattr(main, "_resolve", fake_resolve)
    monkeypatch.setattr(main._img_client, "get", fake_get)
    main._thumbs.clear()
    c = TestClient(main.app)
    assert c.get("/img", params={"u": "https://cdn.shop.com/busy.jpg"}).status_code == 200  # 503 once, then fine
    assert c.get("/img", params={"u": "https://cdn.shop.com/down.jpg"}).status_code == 404
    assert calls.count("https://cdn.shop.com/down.jpg") == main.IMG_TRIES
    r = c.get("/img", params={"u": "https://cdn.shop.com/down.jpg"})
    assert r.status_code == 404 and r.headers["cache-control"] == "no-store"  # a failure is never cached on the way
    # saved by us: after a restart (memory empty) it's served from the database without asking the store again
    main._thumbs.clear()
    before = len(calls)
    r = c.get("/img", params={"u": "https://cdn.shop.com/busy.jpg"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp" and len(calls) == before


def test_deal_pictures_are_saved_a_few_at_a_time_and_a_huge_one_is_neither_decoded_nor_kept(monkeypatch, tmp_path):
    # all ~600 deal pictures at once ran the 512 MB free server out of memory (Render, 2026-11-29)
    import asyncio
    from app import db, deals, main
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    live = top = 0

    async def fake_thumb(u):
        nonlocal live, top
        live += 1
        top = max(top, live)
        await asyncio.sleep(0.01)
        live -= 1
        main._thumbs[u] = (b"x", "image/webp")
        return b"x", "image/webp"
    monkeypatch.setattr(main, "_thumb", fake_thumb)
    rows = [{"url": f"https://shop.com/{i}", "image": f"https://cdn.shop.com/{i}.jpg"} for i in range(40)]
    deals._save({"checked_at": 1, "deals": rows})
    got = asyncio.run(main.keep_deal_pictures())
    assert got["saved"] == 40 and top <= main.WARM_AT_ONCE
    from PIL import Image
    import io
    import pytest
    pic = io.BytesIO()
    Image.new("RGB", (60, 60)).save(pic, "PNG")
    monkeypatch.setattr(main, "THUMB_MAX_PIXELS", 50 * 50)
    with pytest.raises(ValueError):
        main._thumbnail(pic.getvalue())


def test_a_blank_placeholder_pixel_is_no_picture(monkeypatch):
    # a lazy-load placeholder (1x1) loaded fine and left the card blank: the page goes on to the next picture instead
    import io
    import httpx
    from PIL import Image
    from fastapi.testclient import TestClient
    from app import main

    async def fake_resolve(host):
        return [(0, 0, 0, "", ("93.184.216.34", 443))]
    pixel = io.BytesIO()
    Image.new("RGBA", (1, 1), (0, 0, 0, 0)).save(pixel, "GIF")

    async def fake_get(url, headers=None):
        return httpx.Response(200, content=pixel.getvalue(), headers={"content-type": "image/gif"},
                              request=httpx.Request("GET", url))
    monkeypatch.setattr(main, "_resolve", fake_resolve)
    monkeypatch.setattr(main._img_client, "get", fake_get)
    main._thumbs.clear()
    assert TestClient(main.app).get("/img", params={"u": "https://cdn.shop.com/lazy.gif"}).status_code == 404
    assert "https://cdn.shop.com/lazy.gif" not in main._thumbs
    page = (main.ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert 'onload="imgOk(this)"' in page and "onerror=\"this.replaceWith" not in page


def test_one_offer_per_product_of_a_store():
    from app.models import Product
    amz = "https://www.amazon.eg/dp/"
    graphite = Product("Amazon.eg", "Samsung Galaxy A56 5G, Android Smartphone, 256GB Storage, 8GB RAM, Awesome Graphite",
                       25300, amz + "B0DX1")
    gray = Product("Amazon.eg", "Samsung Galaxy A56 5G, Android Smartphone, 256GB Storage, 8GB RAM, Awesome Lightgray",
                   25300, amz + "B0DX2")
    en = Product("B.TECH", "Beko Refrigerator No Frost 420 Liter RDSG420M20SXBEG Silver", 19999, "https://btech.com/en/p/beko-1")
    ar = Product("B.TECH", "ثلاجة بيكو نوفروست 420 لتر RDSG420M20SXBEG", 19999, "https://btech.com/ar/p/beko-1-ar")
    other_storage = Product("Amazon.eg", "Samsung Galaxy A56 5G, Android Smartphone, 128GB Storage, 8GB RAM, Awesome Graphite",
                            25300, amz + "B0DX3")
    other_store = Product("Jumia", graphite.title, 25300, "https://www.jumia.com.eg/a56.html")
    laptop_a = Product("B.TECH", "Lenovo IdeaPad 3 Laptop, Intel Core i5-1135G7, 8GB", 27999, "https://btech.com/en/p/l1")
    laptop_b = Product("B.TECH", "Lenovo V15 G2 Laptop, Intel Core i5-1135G7, 8GB", 27999, "https://btech.com/en/p/l2")
    out = agent._ordered([graphite, gray, en, ar, other_storage, other_store, laptop_a, laptop_b])
    assert len(out) == 6 and gray not in out and ar not in out  # colours and two names of one fridge: one offer each
    gray.option_ok = True  # the shopper asked for that colour and its page says it's there: that one is kept
    assert gray in agent._ordered([graphite, gray], "لون Lightgray") and graphite not in agent._ordered([graphite, gray], "Lightgray")


def test_one_item_reached_by_two_links_shows_once():
    from app.models import Product
    long_link = Product("Amazon.eg", "SHARP Refrigerator Capacity 450 Liter No Frost, Ag+ Nano Deodorizer Fixed Speed", 36660,
                        "https://www.amazon.eg/-/en/Refrigerator-Deodorizer-Compressor-SJ-58C-BE/dp/B0HP7V4BF8/ref=sr_1_4")
    short_link = Product("Amazon.eg", "SHARP Refrigerator 450 Liter Beige SJ-58C(BE)", 36660, "https://www.amazon.eg/dp/B0HP7V4BF8")
    other_item = Product("Amazon.eg", "SHARP Refrigerator 450 Liter Silver SJ-58C(SL)", 36660, "https://www.amazon.eg/dp/B0HP7V4XX1")
    jumia = Product("Jumia", "Sharp fridge 396 Liter", 32099, "https://www.jumia.com.eg/sharp-fridge-396-liter-133396148.html")
    jumia_ar = Product("Jumia", "ثلاجة شارب 396 لتر", 32099, "https://www.jumia.com.eg/ar/sharp-fridge-133396148.html")
    out = agent._ordered([long_link, short_link, other_item, jumia, jumia_ar])
    assert len(out) == 3 and short_link not in out and jumia_ar not in out


def test_the_answer_never_names_brands_the_list_does_not_have():
    from app import agent
    from app.models import Product
    picks = [Product("B.TECH", "Anker Soundcore R50i NC Earbuds", 1055, "https://btech.com/a", verified=True),
             Product("Amazon.eg", "Anker Soundcore R50i", 1100, "https://www.amazon.eg/dp/A", verified=True)]
    said = "اخترتلك سماعات من JBL و Joyroom وأنكر. سماعات انكر بطاريتها طويلة. كلها بلوتوث 5.3"
    out = agent._honest_summary(said, picks)
    assert "JBL" not in out and "بطاريتها طويلة" in out
    assert agent._brands_in("سماعات جي بي ال") <= {"jbl"}


def test_a_narrower_kind_not_asked_for_is_labelled_and_shown_after_the_plain_ones():
    from app import agent
    from app.models import Product
    from app.query import narrower_kind
    assert narrower_kind("CeraVe Reparative Hand Cream 50ml", "كريم مرطب سيرافي") == "كريم إيدين"
    assert narrower_kind("كريم اليدين من سيرافي", "كريم مرطب سيرافي") == "كريم إيدين"
    assert narrower_kind("CeraVe Moisturising Cream 340g", "كريم مرطب سيرافي") is None
    assert narrower_kind("CeraVe Reparative Hand Cream 50ml", "كريم ايدين سيرافي") is None
    assert narrower_kind("Toshiba Semi Automatic Washing Machine 10 KG Twin Tub", "غسالة توشيبا 10 كيلو") == "نص أوتوماتيك"
    assert narrower_kind("غسالة توشيبا نصف اوتوماتيك 10 كيلو", "غسالة توشيبا 10 كيلو") == "نص أوتوماتيك"
    assert narrower_kind("Toshiba Fully Automatic Washing Machine 10 KG", "غسالة توشيبا 10 كيلو") is None
    assert narrower_kind("Toshiba Semi Automatic Washing Machine 10 KG", "غسالة نص اوتوماتيك توشيبا") is None
    assert narrower_kind("Eye Cream", "كريم مرطب") == "للعين بس"
    hand = Product("Amazon.eg", "CeraVe Reparative Hand Cream 50ml", 399, "https://www.amazon.eg/dp/H1")
    face = Product("Jumia", "CeraVe Moisturising Cream 177ml", 650, "https://www.jumia.com.eg/c.html")
    shown = agent._ordered(agent._label_other_models([hand, face], "كريم مرطب سيرافي"))
    assert [p.url for p in shown] == [face.url, hand.url] and hand.variant == "كريم إيدين" and face.variant is None


BTECH_OTHER_SELLERS = (
    '<html><head><title>HONOR X5c Plus</title></head><body><h1>HONOR X5c Plus 128GB Ocean Cyan</h1>'
    '<span>8,999<!-- --> <!-- -->LE</span><span>Sold by</span><span>VOOC</span>'
    '<button><div><span>Prices from other sellers</span></div><div class="min-w-0"><span class="flex">'
    '<span class="typo">From</span><span class="hl">8,600<!-- --> <!-- -->LE</span><img alt="" src="/c.svg"/>'
    '</span></div></button><section><h2>Specifications</h2></section>'
    '<script>self.__next_f.push([1,"{\\"marketplace_other_offers_body\\":\\"Prices from other sellers 5\\"}"])</script>'
    '</body></html>')


def test_a_lower_price_of_other_sellers_on_the_same_page_is_named_not_shown_as_the_price():
    from app import agent, extract
    from app.models import Product
    assert extract.other_sellers_from(BTECH_OTHER_SELLERS) == 8600
    assert extract.other_sellers_from("<p>Prices from other sellers</p><p>Specifications 5260 mAh</p>") is None
    assert extract.other_sellers_from("<p>عروض بائعين آخرين تبدأ من 1,270 ج.م</p>") == 1270
    p = Product("B.TECH", "HONOR X5c Plus 128GB", 8999, "https://btech.com/en/p/x?offering_id=1")
    agent._note_other_sellers(p, BTECH_OTHER_SELLERS)
    assert p.other_sellers_from == 8600 and p.price == 8999
    q = Product("B.TECH", "Anker R50i", 832, "https://btech.com/en/p/y")  # others dearer (From 999): nothing to say
    agent._note_other_sellers(q, BTECH_OTHER_SELLERS.replace("8,600", "999"))
    assert q.other_sellers_from is None


def _fixed_prefix(a: str, b: str) -> int:
    n = 0
    while n < min(len(a), len(b)) and a[n] == b[n]:
        n += 1
    return n


def test_prompts_put_the_fixed_instructions_first():
    """Groq caches a prompt's exact beginning and doesn't count cached tokens on its free limits: the long fixed
    instructions of planning and judging must come before anything that changes from one search to the next."""
    one = agent.UNDERSTAND_PROMPT.replace("{chat}", "Shopper: موبايل سامسونج")
    two = agent.UNDERSTAND_PROMPT.replace("{chat}", "Shopper: غسالة توشيبا")
    assert _fixed_prefix(one, two) > 0.95 * len(one)

    def judge(raw, items):
        return agent.JUDGE_PROMPT.format(raw=raw, req="[]", options="", prefs="[]", codes="[]", suggested="[]", kinds="", avoid="[]",
                                         minp=None, maxp=None, known="", items=items, can_do=agent.CAN_DO)
    a, b = judge("سماعة جي بي ال", "0. [Jumia] JBL Tune"), judge("لابتوب لينوفو", "0. [B.TECH] Lenovo IdeaPad")
    assert _fixed_prefix(a, b) > 0.85 * len(a)
    assert "سماعة جي بي ال" in a and "JBL Tune" in a


def test_groq_cached_prompt_tokens_dont_count():
    r = httpx.Response(200, json={"usage": {"total_tokens": 6000, "prompt_tokens_details": {"cached_tokens": 4500}}})
    assert llm.used_tokens("groq", r) == (1500, 4500)
    assert llm.used_tokens("nvidia", r) == (6000, 4500)  # other providers count the whole prompt
    g = httpx.Response(200, json={"usageMetadata": {"totalTokenCount": 900}})
    assert llm.used_tokens("gemini", g) == (900, 0)
    g = httpx.Response(200, json={"usageMetadata": {"totalTokenCount": 9000, "cachedContentTokenCount": 6000}})
    assert llm.used_tokens("gemini", g) == (9000, 6000)  # whole total counts; the implicit cache hit is reported


def test_daily_tokens_stop_a_model_and_background_first(monkeypatch):
    monkeypatch.setattr(llm, "_DAY", {})
    day = llm.quota_day("openai/gpt-oss-120b")
    llm._DAY[(day, "openai/gpt-oss-120b", "judge")] = [20, 100_000]
    # half of Groq's 200K a day used: shoppers go on, background work (40% share) has had its part
    assert not llm.over_budget("groq", "openai/gpt-oss-120b", False)
    assert llm.over_budget("groq", "openai/gpt-oss-120b", True)
    llm._DAY[(day, "openai/gpt-oss-120b", "judge")] = [40, 199_000]
    assert llm.over_budget("groq", "openai/gpt-oss-120b", False)  # tokens gone, though only 40 of 1,000 requests


def test_light_steps_ask_groq_to_think_little(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    sent = []

    class Client:
        async def post(self, url, headers=None, json=None):
            sent.append(dict(json))
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    async def go(step):
        token = llm._EFFORT.set(None if step in llm.DEEP_STEPS else "low")
        try:
            await llm._compat("groq", Client(), "openai/gpt-oss-120b", "p")
        finally:
            llm._EFFORT.reset(token)
    asyncio.run(go("read_page"))
    asyncio.run(go("judge"))
    assert sent[0].get("reasoning_effort") == "low" and "reasoning_effort" not in sent[1]


def test_a_model_short_of_minute_tokens_waits(monkeypatch):
    monkeypatch.setattr(llm, "_MINUTE_LEFT", {"openai/gpt-oss-120b": (1200, time.time() + 40)})
    assert llm.minute_short("openai/gpt-oss-120b", llm.need_tokens("x" * 19000)) > 30  # a plan: ~7,800 tokens
    assert llm.minute_short("openai/gpt-oss-120b", 1000) == 0  # a small call fits
    assert llm.minute_short("openai/gpt-oss-20b", 9000) == 0  # nothing known


def test_nvidia_fast_models_before_giant_ones():
    listed = ["nvidia/nemotron-3-ultra-550b-a55b", "moonshotai/kimi-k3.1-pro", "mistralai/mistral-large-4-1t-a52b",
              "meta/llama-3.3-70b-instruct", "qwen/qwen3-next-80b-a3b-instruct"]
    picked = llm._pick(listed, (), None, "nvidia")
    assert picked[:2] == ["qwen/qwen3-next-80b-a3b-instruct", "meta/llama-3.3-70b-instruct"]
    assert set(picked[2:]) == {"nvidia/nemotron-3-ultra-550b-a55b", "moonshotai/kimi-k3.1-pro",
                               "mistralai/mistral-large-4-1t-a52b"}


def test_retired_model_remembered_after_restart(monkeypatch):
    monkeypatch.setattr(llm, "PERSIST", False)
    monkeypatch.setattr(llm, "_REPORTED", {})
    monkeypatch.setattr(llm, "_COOLDOWN", {})
    monkeypatch.setattr(llm, "_save_state", lambda: None)
    llm._rest("@cf/qwen/qwen3-30b-a3b-fp8", httpx.Response(410))
    assert llm._REPORTED["@cf/qwen/qwen3-30b-a3b-fp8"]["out_until"] > time.time() + 86400
    assert llm._gone("@cf/qwen/qwen3-30b-a3b-fp8")


def test_judge_ids_written_as_text():
    assert [agent._index(v) for v in (3, 3.0, "3", "#3", " 12 ", True, "x", 2.5, None)] == \
        [3, 3, 3, 3, 12, None, None, None, None]


def test_model_with_bad_replies_goes_last_for_that_step(monkeypatch):
    monkeypatch.setattr(llm, "_BAD", {})
    monkeypatch.setattr(llm, "_COOLDOWN", {})
    monkeypatch.setattr(llm, "PERSIST", False)
    monkeypatch.setattr(llm, "_save_state", lambda: None)
    asked = []

    async def bad(client, model, prompt, on_text=None):
        asked.append(model)
        return httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})

    async def good(client, model, prompt, on_text=None):
        asked.append(model)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 1}'}}]})

    async def attempts(client):
        return [("groq", "openai/gpt-oss-20b", bad), ("groq", "qwen/qwen3.8-27b", good)]
    monkeypatch.setattr(llm, "_attempts", attempts)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "_LAST_GOOD", ["openai/gpt-oss-20b"])
    for _ in range(3):
        asked.clear()
        llm._LAST_GOOD[:] = ["openai/gpt-oss-20b"]
        assert asyncio.run(llm.ask_json("p", step="plan")) == {"ok": 1}
    assert asked == ["qwen/qwen3.8-27b"]  # after two bad replies it isn't asked first any more


def test_model_json_with_notes_and_trailing_commas():
    text = '''Here: {"action": "search", // what to do
      "url": "https://x.com/a//b", "note": "say \\"hi\\" // not a comment",
      "max_price": null, /* none */ "queries": ["a", "b",],
    }'''
    got = llm._json(text)
    assert got == {"action": "search", "url": "https://x.com/a//b", "note": 'say "hi" // not a comment',
                   "max_price": None, "queries": ["a", "b"]}


def test_gemini_thoughts_are_not_the_answer():
    r = httpx.Response(200, json={"candidates": [{"content": {"parts": [
        {"text": "Let me find the price... maybe 12,500?", "thought": True}, {"text": '{"price": 10999}'}]}}]})
    assert llm._json(llm._text("gemini", r)) == {"price": 10999}


def test_zai_asked_without_thinking(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "x")
    sent = []

    class Client:
        async def post(self, url, headers=None, json=None):
            sent.append((url, dict(json)))
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
    asyncio.run(llm._compat("zai", Client(), "glm-4.7-flash", "p"))
    assert sent[0][0] == "https://api.z.ai/api/paas/v4/chat/completions"
    assert sent[0][1]["thinking"] == {"type": "disabled"}


def test_scrapingant_reads_pages_as_markdown(monkeypatch):
    from app import fetchers
    monkeypatch.setenv("SCRAPINGANT_API_KEY", "k")
    asked = []

    class Client:
        async def get(self, url, params=None, headers=None, timeout=None):
            asked.append((url, params, headers))
            return httpx.Response(200, json={"url": params["url"], "markdown": "# Phone\nEGP 10,999"})
    got = asyncio.run(fetchers._scrapingant(Client(), ["https://shop.example/p/1"]))
    assert got == {"https://shop.example/p/1": "# Phone\nEGP 10,999"}
    assert asked[0][1]["browser"] == "false" and asked[0][2] == {"x-api-key": "k"}


def test_big_prompt_not_hedged_to_a_token_limited_model(monkeypatch):
    monkeypatch.setattr(llm, "_COOLDOWN", {})
    monkeypatch.setattr(llm, "PERSIST", False)
    monkeypatch.setattr(llm, "_save_state", lambda: None)
    monkeypatch.setattr(llm, "HEDGE_MIN", 0.05)
    monkeypatch.setattr(llm, "HEDGE_SHARE", 0.01)
    asked = []

    async def slow(client, model, prompt, on_text=None):
        asked.append(model)
        await asyncio.sleep(0.4)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 1}'}}]})

    async def attempts(client):
        return [("nvidia", "meta/llama-3.3-70b-instruct", slow), ("groq", "openai/gpt-oss-120b", slow)]
    monkeypatch.setattr(llm, "_attempts", attempts)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "_LAST_GOOD", [])
    llm._SPEED[("meta/llama-3.3-70b-instruct", "judge")] = 0.1  # (it answers soonest: asked first)
    asyncio.run(llm.ask_json("x" * 20000, step="judge"))
    assert asked == ["meta/llama-3.3-70b-instruct"]
    asked.clear()
    asyncio.run(llm.ask_json("small", step="judge"))
    assert len(asked) == 2  # a small call is still hedged


def test_overloaded_model_asked_again_in_seconds(monkeypatch):
    monkeypatch.setattr(llm, "_COOLDOWN", {})
    monkeypatch.setattr(llm, "_save_state", lambda: None)
    llm._rest("gemini-flash-lite-latest", httpx.Response(503, json={"error": {"message": "The model is overloaded."}}))
    assert llm._COOLDOWN["gemini-flash-lite-latest"] - time.time() <= llm.OVERLOAD_SECONDS
    assert llm.hard_wait("gemini-flash-lite-latest") == 0  # never "busy" for the shopper
    llm._rest("glm-4.7-flash", httpx.Response(429, json={"error": {"code": "1305", "message": "temporarily overloaded"}}))
    assert llm.hard_wait("glm-4.7-flash") == 0
    llm._rest("openai/gpt-oss-120b", httpx.Response(429, text="Rate limit reached ... try again in 20s"))
    assert llm.hard_wait("openai/gpt-oss-120b") > 10  # a real per-minute limit still rests


def test_plan_retries_an_overloaded_model_within_its_time(monkeypatch):
    monkeypatch.setattr(llm, "_COOLDOWN", {})
    monkeypatch.setattr(llm, "_SOFT", set())
    monkeypatch.setattr(llm, "PERSIST", False)
    monkeypatch.setattr(llm, "_save_state", lambda: None)
    monkeypatch.setattr(llm, "OVERLOAD_SECONDS", 0.2)
    calls = []

    async def flaky(client, model, prompt, on_text=None):
        calls.append(model)
        if len(calls) == 1:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 1}'}}]})

    async def attempts(client):
        return [("nvidia", "meta/llama-3.3-70b-instruct", flaky)]
    monkeypatch.setattr(llm, "_attempts", attempts)
    monkeypatch.setattr(llm, "available", lambda: True)
    assert asyncio.run(llm.ask_json("plan", step="plan", budget=5)) == {"ok": 1}
    assert len(calls) == 2


def test_cloudflare_json_mode_answer_already_parsed():
    r = httpx.Response(200, json={"choices": [{"message": {"content": {"action": "search"}}}]})
    assert llm._json(llm._text("cloudflare", r)) == {"action": "search"}


def test_busy_answer_says_why_models_were_left_out(monkeypatch):
    monkeypatch.setattr(llm, "_COOLDOWN", {"gemini-flash-lite-latest": time.time() + 50})
    monkeypatch.setattr(llm, "_SOFT", set())
    monkeypatch.setattr(llm, "PERSIST", False)
    monkeypatch.setattr(llm, "_save_state", lambda: None)

    async def fails(client, model, prompt, on_text=None):
        return httpx.Response(401, text="no")

    async def attempts(client):
        return [("gemini", "gemini-flash-lite-latest", fails), ("nvidia", "meta/llama-3.3-70b-instruct", fails)]
    monkeypatch.setattr(llm, "_attempts", attempts)
    monkeypatch.setattr(llm, "available", lambda: True)
    llm.reset_usage()
    with pytest.raises(llm.LLMError):
        asyncio.run(llm.ask_json("plan", step="plan", budget=3))
    fails_seen = llm.usage()["by_step"]["plan"]["fails"]
    assert any(k.startswith("gemini-flash-lite-latest: skipped: resting") for k in fails_seen)


def test_a_model_freed_during_the_call_is_asked_before_slow_ones(monkeypatch):
    monkeypatch.setattr(llm, "_COOLDOWN", {"gemini-flash-lite-latest": time.time() + 0.3})
    monkeypatch.setattr(llm, "_SOFT", {"gemini-flash-lite-latest"})
    monkeypatch.setattr(llm, "PERSIST", False)
    monkeypatch.setattr(llm, "_save_state", lambda: None)
    monkeypatch.setattr(llm, "_LAST_GOOD", [])
    asked = []

    async def slow(client, model, prompt, on_text=None):
        asked.append(model)
        await asyncio.sleep(0.5)
        return httpx.Response(504, text="gateway timeout")

    async def good(client, model, prompt, on_text=None):
        asked.append(model)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"ok": 1}'}]}}]})

    async def attempts(client):
        return [("cloudflare", "@cf/a", slow), ("nvidia", "n/b", slow), ("nvidia", "n/c", slow),
                ("gemini", "gemini-flash-lite-latest", good)]
    monkeypatch.setattr(llm, "_attempts", attempts)
    monkeypatch.setattr(llm, "available", lambda: True)
    assert asyncio.run(llm.ask_json("plan", step="plan", prefer="strong", timeout=2, budget=5)) == {"ok": 1}
    assert "gemini-flash-lite-latest" in asked and asked.index("gemini-flash-lite-latest") <= 2


def test_size_greyed_out_on_page_needs_no_llm(monkeypatch):
    """A page that greys out the shopper's size in its own menu is dropped without an LLM read: the read's instructions
    give "available: false" for exactly that."""
    import asyncio
    from app import agent, llm

    async def never(*a, **k):
        raise AssertionError("no LLM call for a greyed-out size")
    monkeypatch.setattr(llm, "ask_json", never)
    html = ('<html><body><h1>Vinitto Men Sneakers</h1><span class="a-price">EGP 490</span><select>'
            '<option class="dropdownAvailable">42</option><option class="dropdownUnavailable">43</option>'
            '<option>44</option></select>' + "<p>x</p>" * 300 + "</body></html>")
    got = asyncio.run(agent._read_main_price("https://www.amazon.eg/dp/B0X", html, "Vinitto Men Sneakers", wanted="مقاس 43"))
    assert got is not None and got.option_ok is False and got.price == 0


def test_greyed_choice_matches_only_the_one_size():
    from app import agent
    assert agent._choice_off("مقاس 43", "42 | EU 43 (unavailable) | 44")
    assert not agent._choice_off("مقاس 42", "42 | 43 (unavailable)")
    assert not agent._choice_off("مقاس 45", "42 | 43 (unavailable)")  # not listed: the LLM reads the page
    assert not agent._choice_off("مقاس 43", "43 | 43 (unavailable)")  # two menus disagree: the LLM reads it
    assert agent._choice_off("مقاس XL", "L | X-Large (unavailable) | XXL")


def test_same_page_text_read_once(monkeypatch):
    """The same page text read twice (two rounds of a search, the next shopper's same request) costs one LLM call."""
    import asyncio
    from app import agent, llm
    calls = []

    async def answer(prompt, **k):
        calls.append(k.get("step"))
        return {"same_product": True, "currency": "EGP", "price": 490, "choice_needed": False, "in_stock": True,
                "option": {"offered": True, "available": None, "price": None}}
    monkeypatch.setattr(llm, "ask_json", answer)
    html = ('<html><body><h1>Vinitto Men Sneakers</h1><p>EGP 490</p><select><option>42</option><option>43</option>'
            '</select>' + "<p>x</p>" * 300 + "</body></html>")
    for _ in range(2):
        got = asyncio.run(agent._read_main_price("https://shop.example/p/1", html, "Vinitto Men Sneakers",
                                                 wanted="مقاس 43", reuse=True))
        assert got is not None and got.price == 490 and got.option_ok is None
    assert calls == ["read_price"]
    changed = html.replace("EGP 490", "EGP 520")
    asyncio.run(agent._read_main_price("https://shop.example/p/1", changed, "Vinitto Men Sneakers", wanted="مقاس 43",
                                       reuse=True))
    assert len(calls) == 2  # the page changed: read again
    asyncio.run(agent._read_main_price("https://shop.example/p/1", html, "Vinitto Men Sneakers", wanted="مقاس 43"))
    assert len(calls) == 3  # a followed price's check always reads anew (an alert needs two separate reads)


def test_page_reads_keep_half_of_a_models_day(monkeypatch):
    """Page reads stop at BULK_SHARE of a model's daily requests: the rest is for planning and judging."""
    from app import llm
    monkeypatch.setattr(llm, "real_use", lambda p, m: (300, 500))
    monkeypatch.setattr(llm, "daily_tokens", lambda p, m: None)
    assert llm.over_budget("gemini", "gemini-flash-lite-latest", False, bulk=True)
    assert not llm.over_budget("gemini", "gemini-flash-lite-latest", False)


def test_a_page_reader_out_of_credits_is_skipped_until_it_renews(monkeypatch):
    """Firecrawl answered 402 (its free credits used up, live 2026-12-10): it isn't asked again for the next pages;
    they go to the other readers."""
    import asyncio
    import httpx
    from app import fetchers, websearch
    monkeypatch.setenv("FIRECRAWL_API_KEY", "k")
    monkeypatch.setenv("SCRAPINGANT_API_KEY", "k")
    monkeypatch.setattr(websearch, "PERSIST", False)
    monkeypatch.setattr(websearch, "_QUOTA_OUT", {})
    monkeypatch.setattr(websearch, "_REST", {})
    asked = []

    def handler(request):
        asked.append(request.url.host)
        if "firecrawl" in request.url.host:
            return httpx.Response(402, json={"error": "Insufficient credits"})
        return httpx.Response(200, json={"markdown": "Runner Pro sneakers EGP 1,290 " + "x" * 600})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            a = await fetchers._firecrawl_scrape(client, ["https://s.example/1", "https://s.example/2"])
            names = fetchers._readers_by_room()
            b = await fetchers._metered_read(client, ["https://s.example/3"])
        return a, names, b
    a, names, b = asyncio.run(go())
    assert a == {} and "firecrawl" not in names and "scrapingant" in names
    assert list(b) == ["https://s.example/3"]
    assert asked.count("api.firecrawl.dev") <= 2


def test_a_no_name_offer_is_no_match_when_the_shopper_named_brands():
    """Adidas / Puma / Nike asked: a Latin title naming none of them (nor a line the search's own titles tie to a
    brand, like "Galaxy" for Samsung) isn't a match; Arabic titles and the brand's own shop are left to the judge."""
    from app.models import Product
    plan = {"product": {"brand": "Adidas / Puma / Nike", "kind": "sneakers"}}
    titles = ["PUMA unisex Caven 2.0", "Nike Air Max 90", "Men's Casual Chunky Sole Sneakers"]
    lines = agent._brand_lines(plan, titles)
    miss = lambda t, u="https://www.amazon.eg/dp/x": agent._misses_named_brand(Product("A", t, 100, u), plan, lines)
    assert miss("Men's Casual Chunky Sole Sneakers")
    assert not miss("PUMA unisex Caven 2.0") and not miss("Air Force 1 '07") and not miss("كوتشي بوما رجالي")
    assert not miss("Runfalcon 3.0 Shoes", "https://www.adidas.com.eg/runfalcon")
    samsung = {"product": {"brand": "Samsung"}}
    seen = agent._brand_lines(samsung, ["Samsung Galaxy S24 Ultra"])
    assert not agent._misses_named_brand(Product("A", "Galaxy S24", 1, "https://b.com/x"), samsung, seen)
    assert not agent._misses_named_brand(Product("A", "anything", 1, "https://b.com/x"), {"product": {}}, set())


def test_guessed_size_is_a_preference_not_a_requirement():
    # live 2026-12-10: "تلاجة لبيت صغير في حدود 22 ألف" then "عايزها نو فروست" was planned as a 180 L fridge: every
    # NoFrost fridge under 22k became an alternative and the searches for 180 L found 4 offers instead of 9
    said = "محتاج تلاجة لبيت صغير في حدود 22 ألف عايزها نو فروست"
    plan = {"requirements": ["No Frost", "capacity around 180 L"], "request": "تلاجة نو فروست سعة 180 لتر لبيت صغير",
            "web_queries": ["ثلاجة نو فروست سعة 180 لتر سعر مصر", "No Frost refrigerator 180 L price Egypt",
                            "Beko RDN350M20 price"],
            "queries": ["No Frost refrigerator 180L"], "product": {"kind": "refrigerator", "size": "180 L"}}
    agent._soften_guesses(plan, said)
    assert plan["requirements"] == ["No Frost"] and plan["preferences"] == ["capacity around 180 L"]
    assert plan["web_queries"] == ["ثلاجة نو فروست سعر مصر", "No Frost refrigerator price Egypt",
                                   "Beko RDN350M20 price"]  # (a model number is no size)
    assert plan["queries"] == ["No Frost refrigerator"] and plan["product"]["size"] is None
    assert "180" not in plan["request"]
    # what the shopper wrote (digits, Arabic digits, words) and floors the need demands stay requirements
    for words, req in [("تكييف حصان ونص", "1.5 HP"), ("موبايل بطاريته تكمل يومين", "battery 5000 mAh or more"),
                       ("سامسونج A56 256 جيجا", "256GB storage"), ("تلاجة ١٤ قدم", "14 cubic feet"),
                       ("لابتوب جيمنج", "RTX 4060 GPU"), ("غسالة 10 كيلو", "10 kg")]:
        p = {"requirements": [req]}
        agent._soften_guesses(p, words)
        assert p["requirements"] == [req], words
    p = {"requirements": ["55 inch"]}
    agent._soften_guesses(p, "شاشة كبيرة للصالة")
    assert p["requirements"] == [] and p["preferences"] == ["55 inch"]


def test_judge_sees_preferences_apart_from_requirements():
    prompt = agent.JUDGE_PROMPT.format(raw="تلاجة نو فروست", req='["No Frost"]', options="", prefs='["smaller capacity"]',
                                       codes="[]", suggested="[]", kinds="", avoid="[]", minp=None, maxp=22000,
                                       known="", items="0. [B.TECH] Beko NoFrost 350 L", can_do=agent.CAN_DO)
    assert 'Requirements: ["No Frost"]' in prompt and '["smaller capacity"]' in prompt
    assert "never dropped or made" in prompt and "ONLY if NO candidate meets every" in prompt
    assert "عايزها نو فروست" in agent.UNDERSTAND_PROMPT and '"preferences"' in agent.UNDERSTAND_PROMPT


def test_background_cpu_work_waits_while_a_shopper_searches(monkeypatch):
    """Cron jobs' CPU work (parsing pages in a worker thread) waits for a running shopper's search: the free server's
    small CPU goes to the shopper first."""
    import asyncio
    from app import agent, llm
    monkeypatch.setattr(llm, "SHOPPER_FIRST_WAIT", 5)
    order = []

    async def main():
        async def job():
            llm.background()
            await asyncio.to_thread(order.append, "job")

        async def shopper():
            with llm.live():
                await asyncio.sleep(0.8)
                await asyncio.to_thread(order.append, "shopper")

        s = asyncio.create_task(shopper())
        await asyncio.sleep(0.1)
        await asyncio.gather(job(), s)
    asyncio.run(main())
    assert order == ["shopper", "job"]
    assert agent.cpu_clock()["other"] >= 0


def test_page_numbers_and_buy_box_read_once_per_page_same_answers():
    """A page's shown numbers, buy box and variants are worked out once per page text: asking again gives the same
    answer, and Arabic digits still count."""
    from app import agent, buybox, cards
    page = ('<html><body><h1>Sony Headphones WH-1000XM5 Black</h1><div class="box"><span class="old-price">٩٬٩٩٩ جنيه</span>'
            '<span class="price">٨٬٥٠٠ جنيه</span><button>أضف إلى السلة</button></div></body></html>')
    first = agent._shown_numbers(page)
    assert 8500 in first and agent._shown_numbers(page) == first
    assert cards.latin_digits("٨٬٥٠٠") == "8,500" and cards.latin_digits("8,500 EGP") == "8,500 EGP"
    assert buybox.read(page, "https://shop.example.com/p/1") == buybox.read(page, "https://shop.example.com/p/1")


def test_a_small_shops_branded_item_far_under_the_big_stores_is_a_likely_copy():
    """Live 2026-12-10: "Air Max 97 Nike" at 720 in a shoe shop was the best deal for running shoes, while the big
    stores sell that line for thousands: marked as maybe not genuine, after the genuine ones, never the best deal."""
    from app.models import Product as P
    pool = [P("Amazon.eg", "Nike Men's Air Max 97 Running Shoes", 6500, "https://www.amazon.eg/dp/a"),
            P("Amazon.eg", "Nike Air Max 97 Sneakers", 7200, "https://www.amazon.eg/dp/b")]
    copy = P("mrkotchy.com", "Air Max 97 Nike", 720, "https://mrkotchy.com/p/1")
    copy.best_deal = True
    fair = P("shoes.com", "Nike Air Max 97 Black", 5900, "https://shoes.com/p/2")
    plain = P("shoes.com", "Running Shoes Men", 400, "https://shoes.com/p/3")
    agent._flag_copies([copy, fair, plain], pool)
    assert copy.suspect and not copy.best_deal and "أصلي" in copy.note
    assert not fair.suspect and not plain.suspect
    assert [p.store for p in agent._show_order([copy, fair])] == ["shoes.com", "mrkotchy.com"]


def test_a_shop_once_far_under_the_big_stores_has_its_branded_items_marked_later():
    """Live 2026-12-10: after its Air Max 97 at 720, the same shop's "Nike Air Force 1 High" at 360 had no big-store
    price to compare with in that search: the shop is remembered, its branded items are marked as maybe not genuine."""
    from app.models import Product as P
    pool = [P("Amazon.eg", "Nike Air Max 97 Running Shoes", 6500, "https://www.amazon.eg/dp/a"),
            P("Amazon.eg", "Nike Air Max 97 Sneakers", 7200, "https://www.amazon.eg/dp/b")]
    agent._flag_copies([P("copyshoes", "Air Max 97 Nike", 720, "https://copyshoes.com/p/1")], pool)
    later = P("copyshoes", "كوتشي نايك اير فورس | Nike Air Force 1 High", 360, "https://copyshoes.com/p/2")
    other = P("othershop", "Nike Air Force 1 High", 360, "https://othershop.com/p/2")
    agent._flag_copies([later, other], [])
    assert later.suspect and "المتجر ده" in later.note and not other.suspect


def test_a_kind_only_request_doesnt_price_different_products_against_each_other():
    """Live 2026-12-10 "جزمة رياضي رجالي مقاس 43": no-name sneakers at 390-495 marked "may be a copy" and an Adidas
    at 2,429 "overpriced", every card flagged: they're different products. A named product still is compared."""
    from app.models import Product as P

    def offers():
        return [P("Amazon.eg", "Vinitto Men's Sneakers", 390, "https://www.amazon.eg/dp/a"),
                P("Amazon.eg", "Vinitto Men Sports Sneakers", 495, "https://www.amazon.eg/dp/b"),
                P("Amazon.eg", "Activ Running Shoes", 1989, "https://www.amazon.eg/dp/c"),
                P("Jumia", "Adidas Galaxy 7 Running", 2429, "https://www.jumia.com.eg/x.html"),
                P("Amazon.eg", "Vinitto Sports Sneakers", 875, "https://www.amazon.eg/dp/d")]
    kind = offers()
    agent._flag_price_outliers(kind, typical=1500,
                               one_product=agent._one_product({"product": {"kind": "sneakers"}}, []))
    assert len(kind) == 5 and not any(p.suspect or p.note for p in kind)
    named = offers()
    agent._flag_price_outliers(named, typical=1500,
                               one_product=agent._one_product({"product": {"brand": "Vinitto"}}, []))
    assert any(p.suspect or p.note for p in named)


def test_store_funnel_counts_each_stage_per_store():
    from app import agent
    agent.new_search()
    agent._funnel("found", ["https://www.2b.com.eg/a", "https://2b.com.eg/b", "https://btech.com/x"])
    agent._funnel("offers", ["https://btech.com/x"])
    agent._funnel("shown", ["https://btech.com/x"])
    f = agent.store_funnel()
    assert list(f) == ["btech.com", "2b.com.eg"]  # the store with a shown offer first
    assert f["2b.com.eg"] == {"found": 2}
    assert f["btech.com"] == {"found": 1, "offers": 1, "shown": 1}


def test_well_known_store_that_refuses_us_leaves_the_web_search_for_a_day(monkeypatch):
    """2B answers 403 to every page and noon's robots.txt disallows us: their offers (from the search service's
    copies) can never be confirmed on their page, so they're never shown, yet they took most well-known hits."""
    from app import db
    from app.models import Product
    copy = [Product("2B", "LG TV", 9000, "https://2b.com.eg/ar/lg-tv")]  # read from the search service's copy
    for i in range(2):
        if i:  # in between: a search with a 2B copy and no answer of its own
            agent._remember_sites(["https://2b.com.eg/ar/x"], copy, {"2b.com.eg": "reader too slow"}, ours=set())
        agent._remember_sites(["https://2b.com.eg/ar/lg-tv", "https://www.noon.com/egypt-en/x", "https://btech.com/p"],
                              copy, {"2b.com.eg": "403 / reader too slow", "noon.com": "RobotsDisallowed / x",
                                     "btech.com": "TimeoutError"}, ours={"rayashop.com"})
    # a search whose only 2B offer came from a copy and where its page wasn't asked for: no clean slate
    agent._remember_sites(["https://2b.com.eg/ar/lg-tv"], copy, {"2b.com.eg": "reader too slow"}, ours=set())
    assert asyncio.run(agent._blocked_sites()) == {"2b.com.eg", "noon.com"}  # (slow B.TECH is not)
    later = time.time() + agent.KNOWN_BLOCK_HOURS * 3600 + 60
    monkeypatch.setattr(agent.time, "time", lambda: later)
    assert asyncio.run(agent._blocked_sites()) == set()  # tried again a day later
    monkeypatch.undo()
    # a page of it opened for us: it's back at once
    agent._remember_sites(["https://2b.com.eg/ar/lg-tv"], copy, {}, ours={"2b.com.eg"})
    assert asyncio.run(agent._blocked_sites()) == set()


def test_refused_means_how_the_site_answered_us():
    assert agent._refuses_us("403 / reader too slow") and agent._refuses_us("RobotsDisallowed / robots.txt disallows")
    assert not agent._refuses_us("TimeoutError / 403") and not agent._refuses_us("404") and not agent._refuses_us("")


def test_web_search_places_go_to_stores_we_dont_read_ourselves(monkeypatch):
    from app.models import Product
    monkeypatch.setattr(agent, "STORE_SEARCHES", {"EG": ["https://www.amazon.eg/s?k={q}", "https://btech.com/en/s?q={q}"]})
    famous = ["amazon.eg", "noon.com", "jumia.com.eg", "btech.com", "rayashop.com", "select.com.eg"]
    stocked = [Product("Jumia", f"t{i}", 10, f"https://www.jumia.com.eg/p{i}") for i in range(3)] + [
        Product("Amazon", "t", 10, "https://www.amazon.eg/dp/1")]
    left = agent._without_own(famous, stocked, agent.direct_domains(["LG 50 inch tv"]))
    assert left == ["noon.com", "rayashop.com", "select.com.eg"]  # Jumia (3 offers), Amazon + B.TECH (own search)
    assert agent._without_own(famous, [], agent.direct_domains(["تلفزيون"])) == famous  # no English: nothing read
    assert agent._without_own(["amazon.eg"], [], {"amazon.eg"}) == ["amazon.eg"]  # never an empty group


def test_specs_read_from_the_use_are_preferences_when_the_shopper_gave_a_budget():
    plan = {"max_price": 18900, "requirements": ["Core i5 or better", "8GB RAM or more", "laptop"],
            "web_queries": ["لابتوب للجامعة Core i5 رام", "laptop Core i5 8GB price Egypt"], "queries": ["laptop i5"]}
    agent._soften_guesses(plan, "لابتوب للجامعة في حدود 18 ألف جنيه")
    assert plan["requirements"] == ["laptop"]
    assert plan["preferences"] == ["Core i5 or better", "8GB RAM or more"]
    assert plan["web_queries"] == ["لابتوب للجامعة Core رام", "laptop Core price Egypt"]
    # what the shopper wrote stays, and with no budget a floor the need demands stays too
    p = {"max_price": 20000, "requirements": ["16GB RAM"]}
    agent._soften_guesses(p, "لابتوب رام 16 تحت 20 الف")
    assert p["requirements"] == ["16GB RAM"]
    p = {"requirements": ["RTX 4060 GPU"]}
    agent._soften_guesses(p, "لابتوب جيمنج")
    assert p["requirements"] == ["RTX 4060 GPU"]


def test_judge_keeps_new_entry_level_models_in_a_budget_for_the_use_named():
    assert "new entry-level model of the kind asked that can do the use" in agent.JUDGE_PROMPT
    assert "never a reason to drop it or to prefer used items over it" in agent.JUDGE_PROMPT
    assert "laptop under 20,000" not in agent.JUDGE_PROMPT  # (that example taught the judge no new one exists)


def test_preferred_store_is_searched_for_appliances_only(monkeypatch):
    monkeypatch.setattr(agent, "PREFERRED_STORES", {"EG": [{"search": "https://elboghdadystore.com/shop?q={q}",
                                                            "for": "appliances"}]})
    plan = {"request": "ثلاجة شارب 16 قدم نوفروست", "product": {"brand": "Sharp", "kind": "refrigerator"}}
    urls = agent.preferred_searches(plan, plan["request"])
    assert [u.split("q=")[1] for u in urls] == ["%D8%AB%D9%84%D8%A7%D8%AC%D8%A9+%D8%B4%D8%A7%D8%B1%D8%A8",
                                                 "Sharp+refrigerator"]  # short: its search wants every word
    assert agent.preferred_searches({"request": "موبايل ريلمي", "product": {"kind": "smartphone"}}, "موبايل ريلمي") == []


def test_preferred_store_search_page_read_from_its_cards(monkeypatch):
    monkeypatch.setattr(agent, "PREFERRED_STORES", {"EG": [{"search": "https://elboghdadystore.com/shop?q={q}",
                                                            "for": "appliances"}]})
    html = (Path(__file__).parent / "fixtures" / "elboghdady_search.html").read_text(encoding="utf-8")

    async def fake_fetch(client, sem, url, **kw):
        return [], html
    monkeypatch.setattr(agent, "_fetch_page", fake_fetch)
    found, errors = asyncio.run(agent._store_search(["ثلاجة شارب"], extra=["https://elboghdadystore.com/shop?q=x"]))
    assert not errors and len(found) >= 10
    assert all(p.url.startswith("https://elboghdadystore.com/p/") and p.price > 100 for p in found)
    assert found[0].store == "El Boghdady" and agent.is_preferred(found[0].url)


def test_preferred_store_offers_are_never_cut(monkeypatch):
    from app.models import Product
    monkeypatch.setattr(agent, "PREFERRED_STORES", {"EG": [{"search": "https://elboghdadystore.com/shop?q={q}",
                                                            "for": "appliances"}]})
    pool = [Product("Amazon.eg", f"Sharp fridge {i}", 1000 + i, f"https://www.amazon.eg/dp/{i}") for i in range(60)]
    pool.append(Product("El Boghdady", "ثلاجة شارب 450 لتر", 33900, "https://elboghdadystore.com/p/419-x"))
    assert any(agent.is_preferred(p.url) for p in agent._candidates(pool))  # the dearest, still judged
    plan = {"product": {"kind": "refrigerator"}, "need_based": True}
    picks = [Product("Amazon.eg", "Sharp Refrigerator 450 Liter", 30000 + i, f"https://www.amazon.eg/dp/{i}")
             for i in range(5)] + [Product("El Boghdady", "Sharp Refrigerator 450 Liter", 33900,
                                           "https://elboghdadystore.com/p/419-x")]
    assert any(agent.is_preferred(p.url) for p in agent._shown_varied(picks, plan))


def test_catalog_reads_a_store_with_its_own_card_layout():
    from app import catalog
    html = (Path(__file__).parent / "fixtures" / "elboghdady_search.html").read_text(encoding="utf-8")
    got = catalog.read_listing(html, "https://elboghdadystore.com/d/fridges?page=1")
    assert len(got) >= 15 and all("/p/" in p.url for p in got)


def test_store_search_address_found_from_what_the_home_page_says():
    from app import storesearch
    base = "https://shop.example/"
    ld = '<script type="application/ld+json">{"potentialAction":{"@type":"SearchAction","target":{"urlTemplate":' \
         '"https://shop.example/search?keyword={search_term_string}"},"query-input":"required name=search_term_string"}}</script>'
    assert storesearch.guesses(ld, base) == ["https://shop.example/search?keyword={q}"]
    form = '<form action="/shop" method="get"><input type="search" name="q" placeholder="ابحث"></form>'
    assert storesearch.guesses(form, base) == ["https://shop.example/shop?q={q}"]
    shop = '<link href="//cdn.shopify.com/s/files/x.css">'
    assert storesearch.guesses(shop, base)[0].startswith("https://shop.example/search/suggest.json?q={q}")
    woo = '<body class="woocommerce-page">'
    assert storesearch.guesses(woo, base) == ["https://shop.example/?s={q}&post_type=product"]
    other = '<form action="https://other.example/s"><input name="q"></form><form method="post"><input name="q"></form>'
    assert storesearch.guesses(other, base) == []  # another site's search, a POST form: not this store's search page
    assert storesearch.test_word(["Sharp Fridge 450L", "Sharp Washer 7kg", "Toshiba TV"]) == "sharp"


def test_store_search_read_from_its_answer_and_picked_by_kind(monkeypatch):
    from app import storesearch
    html = (Path(__file__).parent / "fixtures" / "elboghdady_search.html").read_text(encoding="utf-8")
    got = storesearch.read_answer(html, "https://elboghdadystore.com/shop?q=sharp")
    assert len(got) >= 10 and all(p.price > 100 for p in got)
    monkeypatch.setitem(storesearch._CACHE, "at", time.time())
    monkeypatch.setitem(storesearch._CACHE, "rows", {
        "fridges.example": {"template": "https://fridges.example/s?q={q}", "lang": "ar",
                            "kinds": ["refrigerator", "ثلاجة", "freezer"], "trust": 70},
        "phones.example": {"template": "https://phones.example/search?q={q}", "lang": "en",
                           "kinds": ["smartphone", "موبايل"], "trust": 80},
        "mixed.example": {"template": "https://mixed.example/?s={q}", "lang": "en",
                          "kinds": ["tv", "air fryer", "refrigerator"], "trust": 60}})
    plan = {"request": "ثلاجة شارب نوفروست", "product": {"brand": "Sharp", "kind": "refrigerator"}}
    urls = storesearch.pick(plan, plan["request"], set(), ["ثلاجة شارب", "Sharp refrigerator"])
    assert urls == ["https://fridges.example/s?q=%D8%AB%D9%84%D8%A7%D8%AC%D8%A9+%D8%B4%D8%A7%D8%B1%D8%A8",
                    "https://mixed.example/?s=Sharp+refrigerator"]  # (the phone shop isn't asked)
    assert storesearch.pick(plan, plan["request"], {"fridges.example"}, ["ثلاجة شارب"]) == [
        "https://mixed.example/?s=%D8%AB%D9%84%D8%A7%D8%AC%D8%A9+%D8%B4%D8%A7%D8%B1%D8%A8"]
    assert storesearch.trust_of("fridges.example") == 70


def test_store_search_discovery_tries_the_address_and_keeps_it_only_if_it_lists_products(monkeypatch):
    from app import storesearch, fetchers
    html = (Path(__file__).parent / "fixtures" / "elboghdady_search.html").read_text(encoding="utf-8")
    home = '<form action="/shop"><input type="search" name="q"></form>'

    async def allowed(client, url):
        return True

    def answer(request):
        return httpx.Response(200, text=home if request.url.path == "/" else html)
    monkeypatch.setattr(fetchers, "robots_allows", allowed)
    monkeypatch.setattr(storesearch, "PAUSE", 0)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await storesearch.discover(client, "elboghdadystore.com", ["ثلاجة شارب 450 لتر", "غسالة شارب"])
    got = asyncio.run(go())
    assert got["template"] == "https://elboghdadystore.com/shop?q={q}" and got["lang"] == "ar"


def test_pictures_are_decoded_within_a_pixel_budget(monkeypatch):
    # two huge brand PNGs shrunk at once went past Render's 512 MB (2026-12-23): decoded pixels have a shared budget,
    # and a picture bigger than it is shrunk by the resizer and only the small copy is opened here
    import io
    import threading
    import time
    from PIL import Image
    from app import main

    pic = io.BytesIO()
    Image.new("RGB", (600, 600), (200, 10, 10)).save(pic, "PNG")
    monkeypatch.setattr(main, "DECODE_BUDGET_PIXELS", 600 * 600)
    live, top, lock = [0], [0], threading.Lock()
    real = Image.Image.thumbnail

    def slow_thumbnail(self, *a, **k):
        with lock:
            live[0] += 1
            top[0] = max(top[0], live[0])
        time.sleep(0.05)
        try:
            return real(self, *a, **k)
        finally:
            with lock:
                live[0] -= 1
    monkeypatch.setattr(Image.Image, "thumbnail", slow_thumbnail)
    threads = [threading.Thread(target=main._thumbnail, args=(pic.getvalue(),)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert top[0] == 1 and main._decode_used[0] == 0

    monkeypatch.setattr(main, "THUMB_MAX_PIXELS", 100 * 100)
    import pytest
    with pytest.raises(main.PictureTooBig):
        main._thumbnail(pic.getvalue())


def test_a_picture_too_big_to_open_is_shrunk_by_the_resizer(monkeypatch):
    import asyncio
    import io
    import httpx
    from PIL import Image
    from app import main, db

    def png(side):
        b = io.BytesIO()
        Image.new("RGB", (side, side), (10, 200, 10)).save(b, "PNG")
        return b.getvalue()
    asked = []

    async def fake_get(url):
        asked.append(url)
        body = png(400) if url.startswith(main.brands.RESIZER) else png(900)
        return httpx.Response(200, content=body, headers={"content-type": "image/png"}, request=httpx.Request("GET", url))
    monkeypatch.setattr(main, "_get_image", fake_get)
    monkeypatch.setattr(main, "THUMB_MAX_PIXELS", 500 * 500)
    monkeypatch.setattr(db, "picture", lambda u: None)
    monkeypatch.setattr(db, "save_picture", lambda *a: None)
    main._thumbs.clear()
    body, ctype = asyncio.run(main._thumb("https://cdn.shop.com/huge.png"))
    assert ctype == "image/webp" and len(asked) == 2 and asked[1].startswith(main.brands.RESIZER)


def test_a_long_next_js_page_is_read_in_little_memory():
    """Live 2027-01-01 04:23 UTC: five 3 MB restaurant menus in one search ran the server out of memory."""
    import json
    import resource

    from app.extract import _json_texts
    data = json.dumps('{"name": "بيتزا \\"كبيرة\\"", "price": 100}' + " " * 3_000_000)
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    got = next(iter(_json_texts(f"<script>self.__next_f.push([1,{data}])</script>")))
    assert "بيتزا" in got
    assert resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before < 60_000  # KB
