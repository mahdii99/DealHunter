"""Search review 2026-12-14 (mahdy's screenshots and a live run of 15 requests): "18 قدم" after "عايز تلاجه" was
lost (the perfumes on screen came back, or the plain fridge answer), Samsung phones in a 10k budget were all "another
model", three decants of one perfume were the first cards, and the planner's question sat on top of 20 offers."""
import asyncio

from app import agent, llm, main
from app.models import Product
from app.query import amounts_in, another_product, named_model, only_amount, without_budget


def test_a_request_with_the_budget_range_added_has_no_budget_number_left():
    asked = "موبايل سامسونج في حدود 10 الاف"
    with_range = f"{asked} ({agent.price_range_text(7000, 10500)})"
    assert without_budget(with_range) == "موبايل سامسونج"
    assert not named_model(agent.english_words(without_budget(with_range)))  # no "Samsung 10" model
    a07 = Product("B.TECH", "Samsung Galaxy A07s , 64 GB , 4 GB , 4G LTE , Dual-SIM - Black", 8500, "https://btech.com/a07s")
    agent._label_other_models([a07], with_range)
    assert not a07.alternative and not a07.other_model
    assert without_budget("ريلمي 12 برو") == "ريلمي 12 برو"
    assert without_budget("تلاجة 18 قدم تحت 30 الف") == "تلاجة 18 قدم"


def test_a_size_alone_adds_to_the_request_never_another_product():
    for said in ("18 قدم", "١٨ قدم", "مقاس 43", "256 جيجا", "1.5 حصان", "13 فرد", "تحت 5000"):
        assert only_amount(said), said
        assert not another_product(said, "برفانات لطافة أصلية"), said
    for said in ("دمبل 10 كيلو", "حلة ضغط 6 لتر", "بس سامسونج", "عايز تلاجه 18 قدم"):
        assert not only_amount(said), said
    assert amounts_in("عايزها 16 قدم نو فروست تحت 20 الف") == ["16 قدم"]


def test_a_size_the_planner_left_out_of_a_follow_up_is_added():
    plan = {"action": "search", "request": "تلاجه", "queries": ["refrigerator"],
            "web_queries": ["اسعار الثلاجات في مصر"], "requirements": [], "product": {"kind": "refrigerator", "size": None},
            "understood": "تمام، هندور على أسعار الثلاجات"}
    agent.keep_followup_words(plan, "18 قدم", "تلاجه")
    assert plan["request"] == "تلاجه 18 قدم"
    assert plan["queries"] == ["refrigerator 18 ft"] and plan["web_queries"] == ["اسعار الثلاجات في مصر 18 قدم"]
    assert plan["requirements"] == ["18 قدم"] and plan["product"]["size"] == "18 قدم"
    assert "18 قدم" in plan["understood"]
    # the planner kept it, a new request, or no amount at all: nothing changes
    for p, newest in [({"action": "search", "request": "تلاجة 18 قدم"}, "١٨ قدم"),
                      ({"action": "search", "request": "حلة ضغط", "new_request": True}, "6 لتر"),
                      ({"action": "search", "request": "تلاجة نو فروست"}, "عايزها نو فروست")]:
        before = dict(p)
        agent.keep_followup_words(p, newest, "تلاجه")
        assert p == before


def test_what_is_written_while_a_new_request_is_understood_waits_for_it(monkeypatch):
    """Live 2026-12-14: "عايز تلاجه" sent under the Lattafa perfumes, then "18 قدم" while it ran: read against the
    perfumes (the request of the turn before), it was another product, the fridge search stopped and the perfumes
    came back. Now it waits for the fridge turn's plan and is read against the fridge."""
    seen = {}

    async def fake_plan(messages, current="", shown=None, price=(None, None), hits=None, hits_for="",
                        market_check=True):
        seen["current"] = current
        return {"action": "search", "request": "تلاجه 18 قدم", "product": {"kind": "refrigerator"},
                "new_request": False, "max_price": None, "min_price": None, "reply": "تمام"}
    monkeypatch.setattr(agent, "plan_turn", fake_plan)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(main, "client_id", lambda request: None)
    monkeypatch.setattr(main, "STEER_PLAN_WAIT", 3)
    steer = agent.Steer(None)
    steer.request, steer.planned = "برفانات لطافة أصلية", False
    main._STEERS["f1" * 12] = steer

    async def go():
        import httpx
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            post = asyncio.create_task(c.post("/api/chat/steer", json={
                "run_id": "f1" * 12, "request": "برفانات لطافة أصلية",
                "messages": [{"role": "user", "text": "عايز تلاجه"}, {"role": "user", "text": "18 قدم"}]}))
            await asyncio.sleep(0.3)
            token = agent.STEER.set(steer)
            try:
                main._settle_steer({"request": "تلاجه", "product": {"kind": "refrigerator"}}, "عايز تلاجه",
                                   "برفانات لطافة أصلية")
            finally:
                agent.STEER.reset(token)
            return (await post).json()
    try:
        got = asyncio.run(go())
    finally:
        main._STEERS.pop("f1" * 12, None)
    assert seen["current"] == "تلاجه"
    assert got["live"] is True and got["applied"] is True and steer.texts == ["18 قدم"]


def test_a_question_about_a_new_request_carries_that_request(monkeypatch):
    async def fake_plan(*a, **kw):
        return {"action": "ask", "question": "كام قدم؟", "options": [], "request": "تلاجة", "new_request": True,
                "max_price": None, "min_price": None, "reply": "كام قدم؟"}
    monkeypatch.setattr(agent, "plan_turn", fake_plan)
    monkeypatch.setattr(llm, "available", lambda: True)

    async def no_hits(words):
        return []
    monkeypatch.setattr(agent, "shopper_hits", no_hits)
    turn = main.ChatTurn(messages=[{"role": "user", "text": "برفانات لطافة"}, {"role": "assistant", "text": "دي العروض"},
                                   {"role": "user", "text": "عايز تلاجه"}], request="برفانات لطافة أصلية",
                         shown=[{"title": "Lattafa Yara 100ml", "price": 1305, "store": "Bloom"}])
    d = asyncio.run(main._chat_turn_in_market(turn, None, 0))
    assert d["action"] == "ask" and d["request"] == "تلاجة" and d["new_request"] is True


def test_the_question_asked_with_offers_waits_under_them(monkeypatch):
    async def fake_plan(*a, **kw):
        return {"action": "search", "asked_while_searching": True, "request": "برفانات لطافة أصلية",
                "reply": "تحبي ريحة للنساء ولا للرجال؟", "understood": "تحبي ريحة للنساء ولا للرجال؟",
                "max_price": None, "min_price": None, "suggestions": ["للنساء", "للرجال"]}

    async def fake_search(q, plan=None, budget_text=None):
        return {"results": [{"title": "Lattafa Yara 100ml", "price": 1305, "store": "Bloom", "url": "https://b/y"}],
                "understood": plan["understood"], "suggestions": ["للنساء", "للرجال"]}

    async def no_hits(words):
        return []
    monkeypatch.setattr(agent, "plan_turn", fake_plan)
    monkeypatch.setattr(agent, "shopper_hits", no_hits)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(main, "_search", fake_search)
    turn = main.ChatTurn(messages=[{"role": "user", "text": "عايز برفانات بتاعت لطافه بس تكون اصليه"}])
    d = asyncio.run(main._chat_turn_in_market(turn, None, 0))
    assert d["ask_after"] == "تحبي ريحة للنساء ولا للرجال؟"
    assert d["understood"] == "دي العروض اللي لقيتها لـبرفانات لطافة أصلية."


def test_a_decant_goes_after_the_full_bottles():
    decant = Product("ourscent.online", "Mishlah Lattafa Perfumes — تقسيمة ٣ مل", 139, "https://ourscent.online/d3")
    bottle = Product("Bloom Pharmacy", "Lattafa Yara EDP For Women - 100ml", 1305, "https://bloom/yara")
    agent._judge_flags(decant, {"small": True})
    agent._judge_flags(bottle, {})
    assert decant.variant == agent.SMALL_SIZE_LABEL and not decant.best_deal
    assert [p.url for p in agent._show_order([decant, bottle])] == [bottle.url, decant.url]
    decant.fit_rank, bottle.fit_rank = 0, 1  # (a need: the judge's order, the small sizes still after)
    assert [p.url for p in agent._show_order([decant, bottle])] == [bottle.url, decant.url]


def test_a_size_checked_on_the_page_is_no_requirement_for_the_judge():
    """Live 2026-12-14: "كوتشي نايكي مقاس 43" gave 1 card: Jumia's Nike sneakers (titles never name a size) were all
    dropped by a judge reading "size 43"; the size is checked on each offer's own page."""
    reqs, picked = agent._page_checked({"requirements": ["brand Nike", "size 43"], "pick_options": ["مقاس 43"]})
    assert reqs == ["brand Nike"] and picked == ["مقاس 43"]
    assert agent._page_checked({"requirements": ["No Frost"]}) == (["No Frost"], [])
    prompt = agent.JUDGE_PROMPT.format(raw="", req="[]", options="Options the shopper picks...\n", prefs="[]",
                                       avoid="[]", minp=None, maxp=None, items="", codes="[]", known="",
                                       suggested="[]", kinds="", can_do="")
    assert "Options the shopper picks" in prompt


def test_a_question_about_a_named_kind_searches_it_meanwhile(monkeypatch):
    async def fake_ask(prompt, **kw):
        return {"action": "ask", "reply": "هتستخدمها في إيه؟", "options": ["قابلة للطي", "لطفلين"],
                "request": "عربية اطفال", "product": {"kind": "baby stroller"}, "web_queries": []}
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    plan = asyncio.run(agent.plan_turn([{"role": "user", "text": "عربية اطفال"}], market_check=False))
    assert plan["action"] == "search" and plan["asked_while_searching"]
    assert plan["web_queries"][0] == "عربية اطفال" and "قابلة للطي" in plan["suggestions"]

    async def gift(prompt, **kw):
        return {"action": "ask", "reply": "بتحب إيه؟", "options": ["عطور"], "request": "هدية لماما",
                "product": {"kind": "gift for mom"}, "web_queries": []}
    monkeypatch.setattr(llm, "ask_json", gift)
    plan = asyncio.run(agent.plan_turn([{"role": "user", "text": "هدية لماما"}], market_check=False))
    assert plan["action"] == "ask"


def test_the_named_brand_gets_the_judge_places_first():
    """Live 2026-12-14: cheapest-first, no-name and other-brand shoes filled the judge's 50 places and the Nike
    sneakers (3,000+) never reached it: 0-1 results for "كوتشي نايكي مقاس 43"."""
    cheap = [Product("Jumia", f"Roadwalker حذاء رياضي رجالي {i}", 300 + i, f"https://jumia.com.eg/r{i}") for i in range(60)]
    nike = [Product("Jumia", "Nike Air Winflo 11 Running Shoes Black", 3500, "https://jumia.com.eg/n1"),
            Product("rozks.com", "كوتشي نايك اير فورس", 599, "https://rozks.com/n2")]
    got = agent._candidates(cheap + nike, {"product": {"kind": "sneakers", "brand": "Nike"}})
    assert [p.url for p in got[:2]] == ["https://rozks.com/n2", "https://jumia.com.eg/n1"]
    assert len(got) == agent.MAX_CANDIDATES
    # no brand named: cheapest first as before
    assert agent._candidates(cheap + nike, {"product": {"kind": "sneakers"}})[0].price == 300


def test_a_size_written_in_arabic_digits_is_checked_and_kept_out_of_the_judge_request():
    assert agent.shopper_named("مقاس 43", "محتاج كوتشي نايك رجالي مقاس ٤٣")
    assert agent._without_options("كوتشي نايكي اصلي مقاس 43", ["مقاس 43"]) == "كوتشي نايكي اصلي (option: مقاس 43)"
    assert agent._without_options("ريلمي 12 برو 256 جيجا", ["256 جيجا"]) == "ريلمي 12 برو (option: 256 جيجا)"
    assert agent._without_options("تلاجة", []) == "تلاجة"


def test_a_judge_that_kept_too_few_gets_one_second_look(monkeypatch):
    calls = []

    async def fake_ask(prompt, **kw):
        calls.append(prompt)
        if len(calls) == 1:  # the first look keeps one copy-shop card
            return {"matches": [{"id": 0, "sure": True, "note": ""}], "summary": "", "suggestions": []}
        assert agent.SECOND_LOOK_NOTE in prompt and "copy shop" in prompt  # (the kept one is shown, not judged)
        return {"matches": [{"id": i, "sure": False, "note": ""} for i in range(3)], "summary": "", "suggestions": []}
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    copy = Product("copy shop", "كوتشي نايك اير فورس — 43", 360, "https://shop.example/c", trust_score=70)
    real = [Product("Jumia", f"Nike Air Force 1 '07 Sneakers {c}", 6700, f"https://jumia.com.eg/n{c}", trusted=True,
                    trust_score=100) for c in ("Black", "White", "Grey")]
    plan = {"request": "كوتشي نايكي مقاس 43", "product": {"kind": "sneakers", "brand": "Nike"}, "requirements": []}
    info: dict = {}
    _, picks, *_ = asyncio.run(agent._judge([copy] + real, plan, "كوتشي نايكي مقاس 43", None, None, [], [], "",
                                            info=info, second_look=True))
    assert len(calls) == 2 and len(picks) == 4
    calls.clear()
    asyncio.run(agent._judge([copy] + real, plan, "كوتشي نايكي مقاس 43", None, None, [], [], "", info={}))
    assert len(calls) == 1  # (only the main round looks twice)


def test_the_shoppers_own_words_are_searched_when_no_query_has_them():
    """Live 2026-12-14: "ميكب بيز" (a makeup base) planned as "مستحضرات تجميل مكياج مصر": powders and palettes."""
    plan = {"web_queries": ["مستحضرات تجميل مكياج مصر", "makeup products Egypt"]}
    agent.own_words_query(plan, "ميكب بيز")
    assert plan["web_queries"] == ["ميكب بيز", "مستحضرات تجميل مكياج مصر", "makeup products Egypt"]
    for said, queries in [("عايز تلاجه توشيبا 16 قدم", ["سعر ثلاجة توشيبا 16 قدم", "Toshiba refrigerator 16 ft"]),
                          ("كوتشي نايكي مقاس 43", ["كوتشي نايك رجالي مقاس 43", "Nike sneakers"]),
                          ("عايز برفانات بتاعت لطافه بس تكون اصليه", ["برفان لطافة أصلي", "Lattafa perfume original"])]:
        plan = {"web_queries": list(queries)}
        agent.own_words_query(plan, said)
        assert plan["web_queries"] == queries, said  # spelling variants and Latin names count as there


def test_a_described_need_is_not_searched_word_for_word():
    for said, plan in [("حاجة أنضف بيها السجاد من غير ما أوطي", {"web_queries": ["مكنسة عمودية لاسلكية"], "need_based": True}),
                       ("هدية لمراتي بتحب الميكب والبرفانات", {"web_queries": ["بوكس هدايا مكياج وعطور"]})]:
        queries = list(plan["web_queries"])
        agent.own_words_query(plan, said)
        assert plan["web_queries"] == queries, said


def test_a_followup_condition_the_planner_dropped_is_searched():
    """Live 2026-12-14: "ساعة ذكية" then "تكون بتقيس الضغط" planned as "ساعة ذكية" again: the old answer and a question."""
    plan = {"action": "search", "request": "ساعة ذكية", "web_queries": ["ساعة ذكية سعر"], "queries": ["smart watch"],
            "requirements": [], "asked_while_searching": True}
    agent.keep_followup_words(plan, "تكون بتقيس الضغط", "ساعة ذكية")
    assert plan["request"] == "ساعة ذكية تكون بتقيس الضغط"
    assert "تكون بتقيس الضغط" in plan["requirements"] and "الضغط" in plan["web_queries"][0]
    assert not plan.get("asked_while_searching")


def test_a_followup_the_planner_already_read_is_left_alone():
    for newest, plan in [("تكون بتقيس الضغط", {"action": "search", "request": "ساعة ذكية بتقيس ضغط الدم",
                                                "web_queries": ["ساعة ذكية ضغط"]}),
                         ("ايه احسن واحدة فيهم؟", {"action": "search", "request": "ساعة ذكية", "web_queries": ["ساعة ذكية"]}),
                         ("دورلي على طول", {"action": "search", "request": "ساعة ذكية", "web_queries": ["ساعة ذكية"]})]:
        before = dict(plan)
        agent.keep_followup_words(plan, newest, "ساعة ذكية")
        assert plan["request"] == before["request"], newest


def test_dishwashers_are_not_washing_machines():
    from app import query
    assert query.kinds_in("غسالة أطباق بيكو 13 فرد") == {"dishwasher"} == query.kinds_in("غسالة اطباق")
    assert not query.same_kind("Fresh Top Load washing Machine , 8 kg", {"dishwasher"})
    assert query.english_words("غسالة أطباق تحت 15 الف").startswith("dishwasher")
    assert query.kinds_in("أحمر شفاه") == {"lipstick"}  # hamza letters fold like their plain alef


def test_a_broken_link_on_a_store_page_is_skipped():
    """Live 2026-12-14: a furniture shop's card linked to "http://[offer_link]"; urljoin raised and the follow-up
    "دورلي في المودرن بس ..." ended in "حصلت مشكلة عندنا"."""
    from app import cards
    from app.utils import join_url
    assert join_url("https://shop.com/x", "http://[offer_link]") == ""
    html = ("<html><body>" + "".join(
        f'<div class="product"><a href="{h}"><h3>انتريه مودرن {i}</h3></a><span class="price">{20000 + i} EGP</span></div>'
        for i, h in enumerate(["http://[offer_link]", "/products/modern-living-room-1", "/products/modern-living-room-2",
                               "/products/modern-living-room-3"])) + "</body></html>")
    got = cards.listing_cards(html, "shop.com", "https://shop.com/collections/living")  # no exception
    assert all("offer_link" not in p.url for p in got)


def test_a_furniture_set_is_not_a_clothes_set():
    """Live 2026-12-14: "bedroom furniture set" brought clothing shops' co-ord sets to the judge."""
    from app import brands
    assert brands.asked_kind("bedroom furniture set") == "" == brands.asked_kind("طقم حلل")
    assert brands.asked_kind("طقم حريمي صيفي") == "set" == brands.asked_kind("co-ord set")
    assert brands.search_offers(["bedroom furniture set"], "غرفة نوم مودرن") == []


def test_with_no_model_a_place_name_no_title_has_does_not_hide_every_offer():
    from app.models import Product
    pool = [Product("Damson", f"انتريه مودرن {n}", 40000 + i, f"https://d.com/p/{i}") for i, n in enumerate(["كوبرا", "ايفا", "نوفا"])] \
        + [Product("Damson", "سفرة كلاسيك", 30000, "https://d.com/p/9")]
    got = agent._fallback_pick(pool, ["انتريه مودرن دمياط الزقازيق"])
    assert [p.title for p in got] == ["انتريه مودرن كوبرا", "انتريه مودرن ايفا", "انتريه مودرن نوفا"]


def test_with_no_model_titles_starting_with_the_products_name_are_kept():
    """Live 2026-12-14: "انتريه مودرن" with every judge model busy kept 1 of 58: the style word outweighed the name."""
    from app.models import Product
    titles = ["انتريه نوفا", "انتريه سينا", "كنبه نوڤا ثلاثيه", "ترابيزه انتريه اوبل", "طقم ترابيزه انتريه دمعة",
              "ترابيزة انتريه نجمة", "أنتريه مودرن لازوردي", "Sofa cover for living room", "غرفة نوم ايكو"]
    pool = [Product("S", t, 1000 + i, f"https://s.com/p/{i}") for i, t in enumerate(titles)]
    assert [p.title for p in agent._head_noun_pick(pool, ["انتريه مودرن"])] == \
        ["انتريه نوفا", "انتريه سينا", "أنتريه مودرن لازوردي"]  # (tables for one are not living-room sets)
    tvs = [Product("S", t, 1000 + i, f"https://s.com/t/{i}") for i, t in enumerate(
        ["شاشة سامسونج 55 بوصة", "شاشة سامسونج 43 بوصة", "شاشة ال جي 55 بوصة", "حامل شاشة 55 بوصة"])]
    assert [p.title for p in agent._head_noun_pick(tvs, ["شاشة سامسونج 55"])] == ["شاشة سامسونج 55 بوصة", "شاشة ال جي 55 بوصة"]


def test_a_saved_answer_names_its_alternatives_once():
    """Live 2026-12-15: a saved answer read again said "وتحت النتايج دي فيه بدائل قريبة ..." twice."""
    from app.models import Product
    picks = [Product("Amazon.eg", "Sofa", 2500, "https://amazon.eg/dp/1"),
             Product("Forbed", "انتريه نوفا", 30000, "https://forbed.com/p/1", alternative=True, other_model=True)]
    once = agent._honest_summary("", picks)
    assert once.count(agent.ALTS_BELOW) == 1 and agent._honest_summary(once, picks).count(agent.ALTS_BELOW) == 1
