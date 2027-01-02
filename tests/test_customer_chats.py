"""Fixes from reviewing shoppers' real chats (2026-12-19): a store link sent in the chat is opened and its price
checked (never answered from memory), and a message written while a search ran is counted as the shopper's."""
import asyncio

from fastapi.testclient import TestClient

from app import agent, llm, main
from app.models import Product
from app.query import is_accessory

ETISALAT = "https://www.etisalat.com.eg/eshop2/product/Handset-Infinix-Note60-Pro-12-256GB?pid=156845"
SHOWN = [{"title": "Infinix Note 60 Pro 256GB", "price": 24430, "store": "Jumia"},
         {"title": "Infinix Note 60 Pro 256GB", "price": 24890, "store": "B.TECH"}]


def _chat(text: str, shown=SHOWN):
    return TestClient(main.app).post("/api/chat", json={
        "messages": [{"role": "user", "text": "Infinix NOTE 60 Pro"}, {"role": "assistant", "text": "Shown: ..."},
                     {"role": "user", "text": text}],
        "request": "Infinix NOTE 60 Pro", "shown": shown}).json()


def test_shop_link_finds_a_store_page_only():
    assert agent.shop_link(f"it is here {ETISALAT}.") == ETISALAT
    assert agent.shop_link("شوف ده https://www.jumia.com.eg/infinix-note-60-pro-123.html؟") == \
        "https://www.jumia.com.eg/infinix-note-60-pro-123.html"
    assert agent.shop_link("https://catchna.com/p/infinix-note-60-pro") == ""  # our own page
    assert agent.shop_link("https://www.jumia.com.eg/") == ""  # a home page names no product
    assert agent.shop_link("موبايل انفنكس نوت 60 برو") == ""


def test_unreadable_link_names_no_price_and_no_warranty(monkeypatch):
    async def unreadable(url, options=""):
        assert url == ETISALAT
        return None, "no_price"

    async def no_planner(*a, **kw):
        raise AssertionError("a link is checked on its page, not answered by the planner")
    monkeypatch.setattr(agent, "check_link", unreadable)
    monkeypatch.setattr(agent, "plan_turn", no_planner)
    d = _chat(f"mobile is available on below link but was not listed by your search? {ETISALAT}")
    assert d["action"] == "answer" and not d["results"]
    assert "مش هقولك سعر أو ضمان" in d["answer"]
    assert "24,430 ج.م في Jumia" in d["answer"]  # the cheapest checked offer they already had


def test_readable_link_shows_its_checked_offer(monkeypatch):
    async def readable(url, options=""):
        return Product("etisalat.com.eg", "Infinix Note 60 Pro 12/256GB", 23999, url, verified=True), ""
    monkeypatch.setattr(agent, "check_link", readable)
    d = _chat(ETISALAT)
    assert d["action"] == "search" and len(d["results"]) == 1 and d["results"][0]["price"] == 23999
    assert d["results"][0]["verified"] is True
    assert "أرخص من أرخص عرض" in d["understood"] and d["request"] == "Infinix NOTE 60 Pro"


def test_check_link_reads_the_page_price(monkeypatch):
    async def page(client, sem, url, timeout=0, even_slow=False, patient=False):
        return [], "<html><h1>Infinix Note 60 Pro</h1><b>23,999 EGP</b><button>Add to cart</button></html>"

    async def read(url, html, title, spread=0, wanted="", reuse=False):
        return Product("etisalat.com.eg", title, 23999.0, url)
    monkeypatch.setattr(agent, "_open_page", page)
    monkeypatch.setattr(agent, "_read_main_price", read)
    offer, why = asyncio.run(agent.check_link(ETISALAT))
    assert why == "" and offer.price == 23999 and offer.verified and offer.checked_at and offer.url == ETISALAT


def test_check_link_never_guesses_a_price(monkeypatch):
    async def page(client, sem, url, timeout=0, even_slow=False, patient=False):
        return [], "<html><div id=app></div></html>"  # a page that loads its price in the browser

    async def read(url, html, title, spread=0, wanted="", reuse=False):
        return None
    monkeypatch.setattr(agent, "_open_page", page)
    monkeypatch.setattr(agent, "_read_main_price", read)
    assert asyncio.run(agent.check_link(ETISALAT)) == (None, "no_price")

    async def refused(*a, **kw):
        raise agent.RobotCheck()
    monkeypatch.setattr(agent, "_open_page", refused)
    assert asyncio.run(agent.check_link(ETISALAT)) == (None, "refused")


def test_planner_is_told_not_to_vouch_for_what_it_did_not_see():
    assert "Never state as a fact anything about a store, page, link or product" in agent.UNDERSTAND_PROMPT


def test_message_written_while_searching_is_counted_as_the_shoppers():
    turn = main.ChatTurn(messages=[{"role": "user", "text": "روج سيبال"}, {"role": "user", "text": "اللون الأحمر"},
                                   {"role": "assistant", "text": "هبحث عن روج سيبال... Shown: 1) Cybele"}])
    assert main._newest(turn) == "اللون الأحمر"


def test_bad_reply_says_why_when_the_provider_does():
    import httpx
    cut = httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "{\"a\": "}]},
                                                    "finishReason": "MAX_TOKENS"}]})
    assert llm._why_bad("gemini", cut) == " (max_tokens)"
    ok = httpx.Response(200, json={"choices": [{"message": {"content": "x"}, "finish_reason": "stop"}]})
    assert llm._why_bad("groq", ok) == ""


def test_preview_never_shows_other_models_of_a_named_model(monkeypatch):
    """Live 2026-12-20: "Infinix NOTE 60 Pro" first showed only Smart 20 / Hot 70 / Hot 60i from one shop."""
    sent = []
    monkeypatch.setattr(agent, "_partial", lambda data, grow=True: sent.append(data) or True)
    others = [Product("Kimo Store", "Infinix Hot 70 Dual SIM (128GB / 4GB Ram / 6.7 Inch / 4G LTE)", 10200,
                      "https://kimostore.net/products/hot-70"),
              Product("Kimo Store", "Infinix Smart 20 Dual SIM (64GB / 4GB Ram)", 7949, "https://kimostore.net/products/smart-20")]
    plan = {"request": "Infinix NOTE 60 Pro"}
    assert agent._preview(others, plan, "Infinix NOTE 60 Pro", "", "x") is False and not sent
    right = Product("Jumia", "Infinix Note 60 Pro Dual SIM, 256GB, 12GB, 5G - Torino Black", 23999,
                    "https://www.jumia.com.eg/infinix-note-60-pro-1.html")
    assert agent._preview(others + [right], plan, "Infinix NOTE 60 Pro", "", "x")
    assert [r["title"] for r in sent[-1]["results"]] == [right.title]


def test_streamed_reply_line_ends_whole(monkeypatch):
    """Live 2026-12-21: "Got it, I'll pull the latest offers for the Infinix Note" stayed on screen, cut."""
    async def fake_ask(prompt, step="", on_text=None, **kw):
        if on_text:
            on_text('{"need_specs": [], "market_query": null, "reply": "Got it, I\'ll pull the latest offers for the Infinix Note 60')
        return {"reply": "Got it, I'll pull the latest offers for the Infinix Note 60 Pro.", "action": "search",
                "request": "Infinix NOTE 60 Pro", "web_queries": ["Infinix Note 60 Pro"], "market_query": None}
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    live = []
    token = agent.REPLY.set(live.append)
    try:
        asyncio.run(agent.plan_turn([{"role": "user", "text": "Infinix NOTE 60 Pro"}]))
    finally:
        agent.REPLY.reset(token)
    assert live[-1] == "Got it, I'll pull the latest offers for the Infinix Note 60 Pro."


def test_store_search_also_asks_brand_and_kind():
    """Live 2026-12-22: "شاحن اوبو اصلي 50 وات" planned as "Oppo original 50W SuperVOOC fast charger Egypt" found
    nothing in the stores' own search; B.TECH sells Oppo's 45 W charger."""
    assert agent.brand_kind_query({"product": {"brand": "Oppo", "kind": "wall charger", "size": "50W"}}) == "Oppo wall charger"
    assert agent.brand_kind_query({"product": {"brand": "Infinix", "kind": "phone", "model": "Note 60 Pro"}}) == ""
    assert agent.brand_kind_query({"product": {"kind": "charger"}}) == ""


def test_store_search_sends_the_broad_query(monkeypatch):
    asked = []
    monkeypatch.setattr(agent, "STORE_SEARCHES", {"EG": ["https://btech.com/en/s?q={q}"]})

    async def fetch(client, sem, url, timeout=0, even_slow=False, patient=False):
        asked.append(url)
        return [], ""
    monkeypatch.setattr(agent, "_fetch_page", fetch)
    monkeypatch.setattr(agent, "_search_page_cards", lambda html, url: [])
    monkeypatch.setattr(agent.cards_mod, "listing_cards", lambda html, store, url: [])
    out = asyncio.run(agent._store_search(["Oppo original 50W SuperVOOC fast charger Egypt"], broad="Oppo wall charger"))
    assert any("Oppo+wall+charger" in u for u in asked), (asked, out)


def test_a_named_models_alternative_is_in_its_class(monkeypatch):
    """Live 2026-12-22: "ريد ماجيك 11 برو" (a gaming flagship) got ten 9-15k budget phones as its alternatives."""
    from app import llm
    from app.models import Product

    async def fake_ask(prompt, **kw):
        fake_ask.prompt = prompt
        return {"matches": [], "typical_price": 45000, "alternatives": [
            {"id": 0, "note": "x", "same_kind": True}, {"id": 1, "note": "x", "same_kind": True}]}
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    items = [Product("Kimo Store", "Xiaomi Redmi A7 Pro Dual SIM 128GB", 8899, "https://kimostore.net/a7"),
             Product("Kimo Store", "ROG Phone 9 Pro 512GB", 39999, "https://kimostore.net/rog9")]
    for p in items:
        p.trusted, p.trust_score = True, 100
    plan = {"requirements": [], "product": {"kind": "smartphone", "model": "RedMagic 11 Pro"}}
    _, picks, *_ = asyncio.run(agent._judge(items, plan, "ريد ماجيك 11 برو", None, None, [], []))
    assert [p.title for p in picks] == ["ROG Phone 9 Pro 512GB"] and picks[0].alternative
    assert "close\n             // rival in its class and price range" in fake_ask.prompt
    # a brand + kind (no model number) keeps a cheaper compatible item (the Oppo charger case)
    assert not agent._below_class(items[0], {"product": {"kind": "charger", "brand": "Oppo"}}, 45000)


def test_a_link_to_a_page_of_many_products_is_answered_as_one():
    """Live 2026-12-22: an Amazon brand portal link, "give me all products with 25% off", got "page didn't open"."""
    portal = "https://www.amazon.eg/tez/browse/search?qcbrand=sAuWWBROaG"
    assert agent.listing_link(portal) and agent.listing_link("https://www.amazon.eg/s?k=tv")
    assert not agent.listing_link("https://kimostore.net/collections/phones/products/infinix-note-60")
    assert not agent.listing_link("https://www.jumia.com.eg/infinix-note-60-133396148.html")
    assert asyncio.run(agent.check_link(portal)) == (None, "listing")
    turn = main.ChatTurn(messages=[{"role": "user", "text": portal}])
    out = asyncio.run(main._link_turn(portal, turn))
    assert out["action"] == "answer" and "/deals" in out["answer"] and "مش منتج واحد" in out["answer"]
    assert "whole store's or section's discounts" in agent.UNDERSTAND_PROMPT


def test_other_models_of_the_same_series_come_first(monkeypatch):
    """Live 2026-12-22: four "Hot 60 Pro Plus" offered for "Infinix NOTE 60 Pro" before the Note series' own."""
    hot = Product("B.TECH", "Infinix Hot 60 Pro Plus 256GB 8GB", 15951, "https://btech.com/hot-60-pro-plus.html")
    note = Product("Jumia", "Infinix NOTE 60 256GB 8GB", 19899, "https://jumia.com.eg/note-60-1.html")
    for p in (hot, note):
        p.trusted = True

    async def fake_checked(items, options="", **kw):
        return list(items), [], 0
    monkeypatch.setattr(agent, "checked_only", fake_checked)
    monkeypatch.setattr(agent, "_shelf_offers", lambda *a, **k: [])
    got = asyncio.run(agent._other_models_instead("Infinix NOTE 60 Pro", "Infinix NOTE 60 Pro", None, None,
                                                   found=[hot, note]))
    assert [p.title for p in got][:1] == ["Infinix NOTE 60 256GB 8GB"]


def test_the_no_match_line_is_said_once():
    """Live 2026-12-23 "Infinix Note 60 ultra": "مفيش تطابق مؤكد للموديل ده في المتاجر اللي دورنا فيها." twice."""
    alt = Product("Jumia", "Infinix Note Edge 256GB", 16403, "https://jumia.com.eg/edge-1.html")
    alt.alternative = alt.other_model = True
    once = agent._honest_summary("", [alt])
    again = agent._honest_summary(once, [alt])
    assert again.count("مفيش تطابق مؤكد") == 1 and once.count("مفيش تطابق مؤكد") == 1


def test_a_shop_selling_in_another_money_is_never_shown(monkeypatch):
    """Live 2026-12-24: dfvmobile.store (a European Shopify shop) belt holsters at 25-45 "ج.م" for "جراب بوكو M4 Pro":
    its ".js" data has bare numbers in euros."""
    from app.stores import shopify
    home = '<script>Shopify.currency = {"active":"EUR","rate":"1.0"}; meta.currency = \'EUR\';</script>'
    opened = []

    class Resp:
        status_code, text = 200, home

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            opened.append(url)
            return Resp()

    async def allowed(client, url):
        return True
    monkeypatch.setattr(agent.fetchers, "robots_allows", allowed)
    monkeypatch.setattr(agent.netguard, "guarded_client", lambda: Client())
    agent._SHOP_CURRENCY.clear()
    p = Product("dfvmobile.store", "Holster Case for Poco M4 Pro 5G", 44.95,
                "https://dfvmobile.store/products/holster-poco-m4-pro")
    assert shopify.maybe(p.url)
    shown, gone = asyncio.run(agent._verify_stock([p]))
    assert not any(q.verified for q in shown) and opened == ["https://dfvmobile.store/"]
    assert asyncio.run(agent._foreign_shop(Client(), p.url)) == "EUR" and len(opened) == 1  # kept a day
    # a store we know is Egyptian is never asked
    assert asyncio.run(agent._foreign_shop(Client(), "https://www.btech.com/products/x")) is None


def test_an_accessorys_alternatives_are_accessories(monkeypatch):
    """Live 2026-12-24: POCO C71 and C95 Pro phones shown as the alternatives to "جراب بوكو M4 Pro 5G"."""
    phone = Product("KAZA", "Mobile Xiaomi POCO C71 - 4GB RAM - 64GB - Black", 8399, "https://kaza.com.eg/poco-c71")
    case = Product("Amazon.eg", "(Poco X4 Pro 5G) Clear Case Slim Flexible TPU Shockproof Cover", 84.55,
                   "https://www.amazon.eg/dp/B0CASE1234")
    for p in (phone, case):
        p.trusted = True

    async def fake_checked(items, options="", **kw):
        return list(items), [], 0
    monkeypatch.setattr(agent, "checked_only", fake_checked)
    monkeypatch.setattr(agent, "_shelf_offers", lambda *a, **k: [])
    got = asyncio.run(agent._other_models_instead("جراب بوكو m4 pro 5g", "Poco M4 Pro 5G phone case", None, None,
                                                   found=[phone, case]))
    assert got and all("Case" in p.title for p in got)
    got = asyncio.run(agent._other_models_instead("Poco M4 Pro 5G", "Poco M4 Pro 5G", None, None, found=[phone, case]))
    assert all("Case" not in p.title for p in got)


def test_a_shop_whose_money_cant_be_told_is_not_shown(monkeypatch):
    """Review of #442: unknown money (home page closed, no currency named) must not pass as pounds."""
    pages = {"https://eg-shop.example/": '<script>Shopify.currency = {"active":"EGP","rate":"1.0"};</script>',
             "https://blank.example/": "<html>no money named</html>"}

    class Resp:
        def __init__(self, text):
            self.status_code, self.text = (200, text) if text is not None else (500, "")

    class Client:
        async def get(self, url, **kw):
            return Resp(pages.get(url))

    async def allowed(client, url):
        return url != "https://closed.example/"
    monkeypatch.setattr(agent.fetchers, "robots_allows", allowed)
    agent._SHOP_CURRENCY.clear()
    ask = lambda u: asyncio.run(agent._foreign_shop(Client(), u))  # noqa: E731
    assert ask("https://eg-shop.example/products/a") is None  # sells in pounds: shown
    assert ask("https://blank.example/products/a") == agent.SHOP_MONEY_UNKNOWN
    assert ask("https://closed.example/products/a") == agent.SHOP_MONEY_UNKNOWN
    assert ask("https://down.example/products/a") == agent.SHOP_MONEY_UNKNOWN  # (500)


def test_a_gift_while_every_model_rests_gets_gift_ideas(monkeypatch):
    """Live 2026-12-24 16:10 Cairo: "عايز هدية لماما في حدود 1000 جنيه" got only "the models are busy"; minutes
    later the same request gave 8 offers. With no model: perfume, a bag, a watch for her, in the budget, checked."""
    shop = {"women perfume": [Product("Amazon.eg", "Women Perfume Eau de Parfum 100ml", 850, "https://www.amazon.eg/dp/B0PERF0001")],
            "women handbag": [Product("Jumia", "Women Leather Handbag Black", 900, "https://www.jumia.com.eg/bag-1.html")],
            "women watch": [Product("B.TECH", "Women Watch Rose Gold Steel", 3500, "https://btech.com/watch-1.html")]}

    async def stores(queries, **kw):
        return list(shop.get(queries[0], [])), {}

    async def checked(picks, options="", **kw):
        for p in picks:
            p.verified = True
        return list(picks), [], 0
    monkeypatch.setattr(agent, "_store_search", stores)
    monkeypatch.setattr(agent, "checked_only", checked)
    monkeypatch.setattr(agent, "_shelf_offers", lambda *a, **k: [])
    monkeypatch.setattr(agent, "budget_shelf", lambda *a, **k: [])
    monkeypatch.setattr(agent, "pages_matching", lambda *a, **k: [])
    raw = "عايز هدية لماما في حدود 1000 جنيه"
    out = asyncio.run(agent._outage_answer(raw, agent.plain_request([agent._without_budget(raw)]), 300, ""))
    assert sorted(r["title"] for r in out["results"]) == ["Women Leather Handbag Black",
                                                          "Women Perfume Eau de Parfum 100ml"]  # the watch: over budget
    assert "أفكار هدايا" in out["summary"] and "برفان حريمي" in out["summary"] and "شنطة يد حريمي" in out["summary"] and not out.get("ask")
    # nothing found for any idea: still asked what they have in mind
    shop.clear()
    out = asyncio.run(agent._outage_answer(raw, agent.plain_request([agent._without_budget(raw)]), 300, ""))
    assert out.get("ask") and not out["results"]


def test_the_photo_prompt_asks_for_the_kinds_real_name():
    """Live 2026-12-24: a black Braun kettle photo was labelled "كاتم براون اسود كهربائي"."""
    from app import imagesearch
    assert "كاتيل" in imagesearch.PROMPT and "never a word that only looks close" in imagesearch.PROMPT


def test_its_price_at_another_store_is_the_same_product():
    """Live 2026-12-24, every model busy: "Briva dual boiler" then "ممكن تشفلي سعره علي alfy coffee" searched
    "alfy coffee" alone (0 offers). "سعره" points back at the product on screen; the store's name is no product."""
    from app import query
    said = "ممكن تشفلي سعره علي alfy coffee"
    assert not query.another_product(said, "Briva dual boiler")
    assert query.without_store_named(said) == ("ممكن تشفلي سعره", "alfy coffee")
    assert query.without_store_named("جراب ايفون 15 على amazon")[1] == ""  # no word points back: a request of its own
    assert query.without_store_named("Briva dual boiler") == ("Briva dual boiler", "")



def test_another_brand_and_its_code_are_searched_as_written():
    """Live 2026-12-25: "لا هواوي 7i" after an Asus TUF laptop was planned "Huawei laptop Core i7" (0, then tablets);
    the shopper wanted Huawei FreeBuds 7i."""
    plan = {"action": "search", "new_request": False, "request": "لابتوب هواوي core i7",
            "web_queries": ["سعر لابتوب هواوي ميت بوك معالج i7"], "queries": ["huawei laptop core i7"],
            "product": {"kind": "laptop", "brand": "Huawei"}, "requirements": ["Core i7"]}
    agent.keep_model_code(plan, "لا هواوي 7i", "3050 asus tuf core i7")
    assert plan["request"] == "huawei 7i" and plan["new_request"] and plan["requirements"] == []
    assert plan["web_queries"] == ["huawei 7i"] and "kind" not in plan["product"]
    # the planner kept the code: nothing changes; no other brand named: nothing changes
    kept = {"action": "search", "request": "Huawei FreeBuds 7i", "web_queries": ["Huawei FreeBuds 7i"]}
    agent.keep_model_code(kept, "لا هواوي 7i", "3050 asus tuf core i7")
    assert kept["request"] == "Huawei FreeBuds 7i"
    same = {"action": "search", "request": "3050 asus tuf core i7", "web_queries": ["asus tuf core i7"]}
    agent.keep_model_code(same, "7i", "3050 asus tuf")
    assert same["request"] == "3050 asus tuf core i7"
    sized = {"action": "search", "request": "سامسونج تلاجة", "web_queries": ["سامسونج تلاجة"]}
    agent.keep_model_code(sized, "سامسونج 18 قدم", "تلاجة")
    assert sized["request"] == "سامسونج تلاجة"


def test_three_dimensions_are_searched_as_the_longest_side():
    """Live 2026-12-25: "55 x 40 x 23" luggage gave 0, 2 and 4 offers (stores' own search answered with suitcase
    covers), and 17 when the search said "55 cm"."""
    from app import query
    assert query.box_to_side("carry-on luggage 55x40x23 cm") == "carry-on luggage 55 cm"
    assert query.box_to_side("شنط سفر مقاس ٥٥ * ٤٠ * ٢٣") == "شنط سفر مقاس 55 سم"
    assert query.box_to_side("شنطة سفر 40 في 55 في 23 سم أرخص") == "شنطة سفر 55 سم أرخص"
    assert query.box_to_side("travel bag 22 x 14 x 9 inch") == "travel bag 22 inch"
    for same in ("سجادة 160x230", "carpet 160 x 230 cm", "Samsung 55 inch TV", "iphone 15 256gb", "2 في 1"):
        assert query.box_to_side(same) == same
    assert query.without_box("شنطة سفر 55 في 40 في 23") == "شنطة سفر"


def test_luggage_is_a_kind_and_its_cover_an_accessory():
    from app import query
    assert query.english_words("شنط سفر") == "luggage" and query.kinds_in("luggage") == {"luggage"}
    for t in ("American Tourister Trolley Bag 55 cm", "شنطة سفر أمريكان توريستر", "Skytrac Suitcase 55 cm"):
        assert query.why_not(t, "luggage") is None, t
    assert query.why_not("natOnat Travel Luggage Cover Protector", "luggage") == "accessory"
    assert query.why_not("Laptop Backpack Bag 15.6", "luggage") == "kind" or query.why_not("Triangle bag", "luggage")


def test_no_womans_form_said_to_a_shopper_nobody_sees():
    d = agent.match_cards({"summary": "تأكدي دائمًا من الأبعاد", "results": [
        {"title": "Bag 55 cm", "store": "X", "price": 900, "url": "https://x.com/a", "note": "تأكدي من المقاس"}]})
    assert "تأكدي" not in d["summary"] and d["results"][0]["note"] == "تأكد من المقاس"


def test_three_dimensions_written_bare_or_read_word_by_word():
    """Live 2026-12-25 after #466: the planner wrote "كابين 55 40 23" and the no-model request lost its second "*"."""
    from app import query
    said = "شنطة سفر 55* 40 * 23 أرخص"
    assert query.box_to_side("شنطة سفر كابين 55 40 23 سعر", said) == "شنطة سفر كابين 55 سم سعر"
    assert query.box_to_side("ddr 8 16 32") == "ddr 8 16 32"
    plain = agent.plain_request(["شنط سفر مقاس ٥٥ * ٤٠ * ٢٣"])
    assert "55x40x23" in plain and query.english_words(query.without_box(plain)) == "luggage"


def test_no_model_luggage_is_no_scale_and_not_far_bigger():
    """Live 2026-12-25 after #467: luggage scales, and 70-80 cm bags, for "55 x 40 x 23" with no model."""
    from app import query
    assert query.why_not("Generic Digital Luggage Scale , 50 Kilogram Black", "luggage") == "accessory"
    assert query.why_not("Suitcase 55 cm with TSA Lock", "luggage") is None
    side = query.longest_side("شنط سفر مقاس ٥٥ * ٤٠ * ٢٣")
    assert side == 55 and query.longest_side("سجادة 160x230") is None
    assert query.longer_than("MUSSELZ Pyramid Luggage Trolley Bag 80 cm", side)
    assert query.longer_than("Luggage Trolley Size 28 Inch", side)
    for ok in ("Sky Line 20 Inch Purple", "SKYTRAC 55 cm", "American Tourister"):
        assert not query.longer_than(ok, side), ok


def test_a_follow_up_with_only_an_amount_is_the_new_budget():
    """Live 2026-12-25: "طب لو ب ١٥٠٠" after earbuds "في حدود 1000 جنيه" was searched within 700-1,050."""
    from app.query import latest_budget
    said = "ايربودز كويسه بسعر معقول في حدود 1000 جنيه"
    for more in ("طب لو ب ١٥٠٠", "ولو 1500؟", "خليها 1500 جنيه", "طب لو بـ 1500"):
        assert latest_budget(f"{said} | {more}")[:2] == (1050, 1575), more
    assert latest_budget(f"{said} | طب لو ب ١٥٠٠ | اللون اسود")[:2] == (1050, 1575)  # and stays
    assert latest_budget("لابتوب تحت 20000 | طب لو ب 25000")[:2] == (None, 25000)
    for other in ("256", "15", "مقاس 43", "غسالة 9 كيلو", "ايفون 15"):
        assert latest_budget(f"{said} | {other}")[:2] == (700, 1050), other
    assert latest_budget("ايربودز | طب لو ب 1500")[2] == []  # no budget before it to change
    plan = {"min_price": 1050, "max_price": 1575, "budget_kind": "around", "request": "ايربودز"}
    agent.settle_budget(plan, f"{said} | طب لو ب ١٥٠٠", [], (700, 1050), "طب لو ب ١٥٠٠")
    assert (plan["min_price"], plan["max_price"]) == (1050, 1575)


def test_a_condition_searched_but_not_in_the_request_changes_the_request():
    """Live 2026-12-25: "خروج شتوي" after girls' clothes was in the searches only; the request, which is the saved
    answer's key, stayed the same and the same 16 offers came back."""
    current = "لبس أطفال بناتي مقاس 4-5 سنوات"
    plan = {"action": "search", "request": current, "web_queries": ["لبس خروج شتوي بناتي 4-5 سنوات"], "requirements": []}
    agent.keep_followup_words(plan, "خروج شتوي", current)
    assert "خروج شتوي" in plan["request"] and plan["web_queries"] == ["لبس خروج شتوي بناتي 4-5 سنوات"]


def test_with_no_model_the_new_amount_replaces_the_old_budget(monkeypatch):
    from app.query import budget_in
    asked = []

    async def rules(q, note=""):
        asked.append(q)
        return {"results": [], "summary": "", "request": q}
    monkeypatch.setattr(agent, "run_rules", rules)
    monkeypatch.setattr(main, "DEMO", False)
    token = agent.NO_LLM.set(True)
    try:
        asyncio.run(main._chat_turn(main.ChatTurn(
            messages=[{"role": "user", "text": "ايربودز في حدود 1000 جنيه"}, {"role": "user", "text": "طب لو ب ١٥٠٠"}],
            request="ايربودز في حدود 1000 جنيه (السعر من 700 لحد 1050 ج.م)", budget_min=700, budget_max=1050)))
    finally:
        agent.NO_LLM.reset(token)
    assert budget_in(asked[0])[:2] == (1050, 1575) and "1000" not in asked[0] and "ايربودز" in asked[0]


def test_no_judge_keeps_kids_clothes_and_reads_an_age_as_no_model_number():
    """Live 2026-12-26: girls' winter clothes for 4-5 years with the judge busy kept 1 of 69 (words matched: "4 5")."""
    from app.query import without_age
    raw = "لبس أطفال بناتي مقاس 4 لـ 5 سنين خروج شتوي"
    assert without_age(raw) == "لبس أطفال بناتي خروج شتوي" and without_age("girls set 4-5 years") == "girls set"
    for same in ("iphone 15", "شاشة 55 بوصة", "غسالة 9 كيلو"):
        assert without_age(same) == same
    assert not any(c.isdigit() for c in agent._fallback_words(raw, {"product": {"kind": "girls' winter clothing"}}))
    titles = ["Miza Winter Girls Fur Set 2 Pieces", "ترنج بناتي شتوي مضلع", "طقم خروج شتوي بناتي قطيفة",
              "BEBO Girls Winter Dress", "Boys Winter Jacket", "CPU AMD Ryzen 5 3400G 4 cores", "Leather jacket",
              "Kids Winter Gloves Girls", "Women Wool Coat"]
    pool = [Product("A", t, 300 + i, f"https://a.eg/{i}") for i, t in enumerate(titles)]
    assert [p.title for p in agent._clothes_pick(pool, raw)] == titles[:2] + titles[2:4]
    assert [p.title for p in agent._clothes_pick(pool, "فستان بناتي 5 سنين")] == [titles[3]]
    assert agent._clothes_pick(pool, "لابتوب للمذاكرة") == []


def test_an_iphone_named_by_letters_is_that_model():
    """Live 2026-12-27: "ايفون X Max" used showed iPhone 17 and 18 Pro Max from 79,440 as matches, twice."""
    from app.query import english_words, named_model, why_not
    for said in ("iPhone XS Max مستعمل", "ايفون X Max", "ايفون اكس ماكس", "لا عايزه اكس ماكس"):
        eng = english_words(said)
        assert named_model(eng), said
        assert why_not("Apple iPhone XS Max 64GB Gold", eng) is None, said
        for other in ("Apple iPhone 18 Pro Max", "iPhone XS 64GB", "iPhone X 64GB", "iPhone XR", "iPhone 11"):
            assert why_not(other, eng) == "model", (said, other)
    assert why_not("ايفون اكس ار 128 جيجا", english_words("iphone xr")) is None
    assert why_not("Apple iPhone 16 Pro 256GB", english_words("ايفون 16 برو")) is None
    assert not named_model(english_words("موبايل ايفون"))
    plan = {"product": {"model": "iPhone XS Max"}}
    cost = lambda n: agent._below_class(Product("A", "iPhone", n, "https://a.eg/1"), plan, 9000)  # noqa: E731
    assert cost(79440) and cost(3000) and not cost(15000)


def test_shops_ways_of_writing_xs_max_are_the_model():
    """Live 2026-12-27 after #471: yojad.com's XS Max listings were marked as other models."""
    from app.query import english_words, why_not
    eng = english_words("ايفون X Max")
    for t in ("اكس ماكس256", "iphone xsmax", "اكس ماكس٢٥٦ مع علبه وصله", "آيفون XS ماكس كسر زيرو", "ايفون اكس اس ماكس"):
        assert why_not(t, eng) is None, t
    for t in ("ايفون XS جولد 64", "ايفون Xابيض 64", "ايفون 17 برو ماكس"):
        assert why_not(t, eng) == "model", t


def test_a_named_model_is_searched_not_talked_about(monkeypatch):
    async def ask(*a, **k):
        return {"action": "answer", "reply": "الموديل ده قديم", "request": "iPhone XS Max مستعمل"}
    monkeypatch.setattr(llm, "ask_json", ask)
    plan_of = lambda said: asyncio.run(agent.plan_turn([{"role": "user", "text": said}], "", []))  # noqa: E731
    plan = plan_of("ايفون XS Max مستعمل بحالة كويسة")
    assert plan["action"] == "search" and plan["web_queries"]
    assert plan_of("ايه رأيك في ايفون XS Max؟")["action"] == "answer"


def test_an_iphone_no_longer_made_is_searched_used():
    def after(request):
        plan = {"request": request, "web_queries": [f"سعر {request}"]}
        agent._old_iphone_used(plan)
        return plan
    got = after("ايفون XS Max")
    assert "مستعمل" in got["request"] and "مستعمل" in got["web_queries"][0]
    for same in ("ايفون XS Max مستعمل", "ايفون XR جديد", "جراب ايفون XR", "ايفون 16 برو", "موبايل ايفون"):
        assert after(same)["request"] == same


def test_x_max_is_searched_under_its_real_name():
    plan = {"request": "ايفون X Max", "web_queries": ["سعر ايفون X Max في مصر"]}
    agent._old_iphone_used(plan)
    assert plan["request"].startswith("ايفون XS Max") and not any("X Max" in q for q in plan["web_queries"])
    other = {"request": "سماعة Beats X Max", "web_queries": []}
    agent._old_iphone_used(other)
    assert other["request"] == "سماعة Beats X Max"


def test_the_unconfirmed_line_is_kept_whole():
    line = agent.UNCONFIRMED_ONLY.format(n="3 عروض", what="")
    assert agent._says_only(line, set(), True) == line


def test_an_old_iphone_is_searched_in_both_languages():
    plan = {"request": "ايفون XS Max مستعمل بحالة كويسة", "web_queries": ["سعر ايفون XS Max مستعمل"]}
    agent._old_iphone_used(plan)
    assert plan["request"] == "ايفون XS Max مستعمل بحالة كويسة"
    assert plan["web_queries"][:2] == ["ايفون XS Max مستعمل بحالة كويسة", "iPhone XS Max used for sale Egypt"]


def test_new_phones_are_no_alternative_to_an_old_model_nobody_has(monkeypatch):
    new = Product(store="Dream 2000", title="Apple iPhone 15", price=58490, url="https://dream2000.com/products/a", trusted=True)
    monkeypatch.setattr(agent, "_shelf_offers", lambda *a, **k: [new])
    got = asyncio.run(agent._other_models_instead("ايفون XS Max", "ايفون XS Max مستعمل", None, None, found=[]))
    assert got == []
    assert is_accessory("Apple D Lito Iphone 11 Pro Max Screen Privacy Orginal")


def test_a_used_flagship_never_gets_the_brands_cheapest_phones_instead(monkeypatch):
    """Live 2027-01-02: a used S22 Ultra, none found, was answered with a new Galaxy A07s at 8,803."""
    ps = [Product(store="Amazon.eg", title=t, price=c, url=f"https://www.amazon.eg/dp/{i}", trusted=True) for i, (t, c) in enumerate([
        ("Samsung Galaxy A07s 64GB", 8803), ("Samsung Galaxy S26 Ultra 256GB", 69900), ("Samsung Galaxy S24 FE 256GB", 24500)])]
    monkeypatch.setattr(agent, "_shelf_offers", lambda *a, **k: [])

    async def checked(picks, *a, **k):
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    got = asyncio.run(agent._other_models_instead("سامسونج S22 الترا مستعمل", "سامسونج S22 الترا مستعمل", None, None, found=ps))
    assert [p.price for p in got] == [24500, 69900]


def test_a_menus_meal_names_its_restaurant_and_says_to_check_the_price():
    import json as _json

    import httpx

    from app import agent
    dishes = [{"@type": "MenuItem", "name": f"وجبة فراخ {n}", "offers": {"price": 200 + n, "priceCurrency": "EGP"}} for n in range(9)]
    def page(*names):
        data = {"@graph": [{"@type": "Restaurant", "name": n} for n in names] + dishes}
        return httpx.Response(200, headers={"content-type": "text/html"}, request=httpx.Request("GET", "https://menuwy.com/eg/x"),
                              text=f'<script type="application/ld+json">{_json.dumps(data)}</script>')
    got, _ = agent._parse_page("https://menuwy.com/eg/x", page("أبو طالب"))
    assert got and got[0].title == "وجبة فراخ 0 · مطعم أبو طالب"
    agent._note_menu_prices(got)
    assert agent.MENU_PRICE_NOTE in got[0].note
    got, _ = agent._parse_page("https://menuwy.com/eg/x", page("بازوكا", "وهمي"))  # a list of restaurants: whose is unknown
    assert got[0].title == "وجبة فراخ 0"


def test_a_meal_the_model_read_from_a_menu_names_its_restaurant_too(monkeypatch):
    import asyncio

    from app import agent

    async def read(*a, **k):
        return {"page": "product", "currency": "EGP", "products": [{"title": "عرض دبل ديل", "price": 614}]}
    monkeypatch.setattr(agent.llm, "ask_json", read)
    html = '<script type="application/ld+json">{"@type": "Restaurant", "name": "روما بيتزا"}</script><p>عرض دبل ديل 614</p>'
    [p] = asyncio.run(agent._llm_read_page("https://menuwy.com/eg/roma", html, "بيتزا"))
    assert p.title == "عرض دبل ديل · مطعم روما بيتزا"
