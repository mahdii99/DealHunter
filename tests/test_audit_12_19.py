"""Launch audit 2026-12-19 fixes."""
from app import agent
from app.models import Product


def _p(title, price, store="El Boghdady"):
    return Product(store, title, price, f"https://shop.example/p/{abs(hash(title)) % 10**8}")


def test_alternatives_never_a_narrower_kind():
    picks = [_p("Fresh Top Load washing Machine, 8 kg, Black", 8999, "B.TECH"),
             _p("غسالة اطفال فريش 4 كيلو بحلة عصر", 2310), _p("غسالة هاف فريش 7 كيلو ستار", 5580),
             _p("غسالة فوق اوتوماتيك وايت بوينت 11 كيلو", 11650)]
    shown = agent._label_other_models(picks, "غسالة أوتوماتيك 8 كيلو")
    titles = [p.title for p in shown]
    assert "غسالة اطفال فريش 4 كيلو بحلة عصر" not in titles and "غسالة هاف فريش 7 كيلو ستار" not in titles
    assert "غسالة فوق اوتوماتيك وايت بوينت 11 كيلو" in titles  # same kind, other size: still an alternative


def test_summary_never_says_nothing_fits_over_fitting_cards():
    picks = [_p("Xiaomi Redmi 15 128GB", 12490, "Jumia"), _p("Samsung Galaxy A18 128GB", 12895, "Jumia")]
    text = agent._honest_summary("للأسف مفيش عروض مطابقة للمواصفات في الحدود دي. ريدمي كاميرته كويسة.", picks)
    assert "مفيش عروض" not in text and "كاميرته كويسة" in text


def test_old_device_model_marked_maybe_used():
    p = _p("Dell Latitude E5540 Intel Core i5 15.6in Notebook", 13950, "Amazon.eg")
    agent._judge_flags(p, {"old": True})
    assert p.condition == "maybe used" and agent.OLD_MODEL_NOTE in p.note and agent._doubtful(p)
    new = _p("Asus Vivobook Go 15 Core i3-N305", 19999, "B.TECH")
    agent._judge_flags(new, {})
    assert new.condition is None
    assert [q.title for q in agent._ordered([p, new])] == [new.title, p.title]


def test_narrower_alternative_not_added_back_from_the_screen():
    seen = agent.Shown()
    half = _p("غسالة هاف ميديا 12 كيلو", 7450)
    half.alternative, half.variant = True, "نص أوتوماتيك"
    seen.note({"results": [half.to_dict()]})
    assert seen.keep([]) == []


def test_narrower_alternatives_go_even_when_nothing_else_is_left():
    picks = [_p("غسالة اطفال فريش 4 كيلو بحلة عصر", 2310), _p("غسالة هاف فريش 7 كيلو ستار", 5580)]
    assert agent._label_other_models(picks, "غسالة أوتوماتيك 8 كيلو") == []


def test_empty_answer_keeps_no_card_lines():
    text = ("مالقيناش عرض مناسب لطلبك في ميزانيتك (لحد 8,998 ج.م) واتأكدنا من سعره وتوفره من صفحة المتجر دلوقتي. "
            "مفيش تطابق مؤكد للي طلبته بالظبط. دي أقرب بدائل ليه ومتعلم على كل واحدة إنها بديل، أرخصها 2,310 في "
            "El Boghdady. ضفتلك 6 من صفحات الأسعار بتاعتنا في ميزانيتك.")
    out = agent._without_card_lines(text)
    assert out.startswith("مالقيناش عرض مناسب") and "بدائل" not in out and "ضفتلك" not in out


def test_half_automatic_never_shown_for_an_automatic_request():
    picks = [_p("Fresh top load 7 kg automatic", 9000, "B.TECH"), _p("غسالة هاف فريش 7 كيلو ستار", 5580)]
    shown = agent._label_other_models(picks, "غسالة فوق أوتوماتيك 7 كيلو")
    assert [p.title for p in shown] == ["Fresh top load 7 kg automatic"]
    keep = agent._label_other_models([_p("غسالة هاف فريش 7 كيلو ستار", 5580)], "غسالة 7 كيلو")
    assert len(keep) == 1 and keep[0].variant == "نص أوتوماتيك"  # not ruled out: labelled, after the plain ones


def test_thin_kind_of_a_gift_is_looked_for():
    def k(title, kind):
        p = _p(title, 1500, "Amazon.eg")
        p.kind = kind
        return p
    plan = {"kinds": ["women perfume", "makeup kit", "perfume gift set"]}
    picks = [k("A", "perfume gift set"), k("B", "women perfume"), k("C", "makeup kit"), k("D", "perfume gift set"),
             k("E", "women perfume")]
    assert agent._missing_kinds(picks, plan) == ["makeup kit"]
    assert agent._missing_kinds(picks + [k("F", "makeup palette")], plan) == []


def test_manual_washer_ruled_out_by_automatic():
    picks = [_p("Fresh Smart Top Load Manual Washing Machine , 7 kg , White", 3579, "B.TECH"),
             _p("Fresh Washing Machine - 7 Kg - White", 6075, "Jumia")]
    shown = agent._label_other_models(picks, "غسالة فوق أوتوماتيك 7 كيلو")
    assert [p.price for p in shown] == [6075]


def test_shelf_note_counts_the_offers_still_shown():
    text = "أرخص سعر: 6,049 في Amazon.eg. " + agent._shelf_note(5, None, 8998) + " خلاصة."
    assert "ضفتلك 1 من" in agent._shelf_note_count(text, 1, None, 8998)
    out = agent._shelf_note_count(text, 0, None, 8998)
    assert "ضفتلك" not in out and out.endswith("خلاصة.")


def test_kind_carries_over_from_the_same_product_in_another_store():
    from app.query import kind_from_twin
    pool = ["غسالة هاف فريش 7 كيلو ستار", "Tornado Full Automatic Washing Machine 7 KG",
            "TORNADO Semi-Automatic Washing Machine 7kg - White and Black TMH-HS07",
            "Tornado Top Load Half Automatic Washing Machine , 7 kg , Black", "Zanussi Washing Machine 7 KG Front Load",
            "Fresh Washing Machine STAR 7 KG", "Fresh Fully Automatic Washing Machine 7 KG FWM-700",
            "غسالة تورنادو فول اوتوماتيك 7 كيلو"]
    want = "غسالة فوق اوتوماتيك 7 كيلو"
    assert kind_from_twin("Fresh Washing Machine STAR 7 KG", pool, want) == "نص أوتوماتيك"
    for t in pool[1:2] + pool[4:5] + pool[6:]:  # same brand or size alone isn't the same product
        assert kind_from_twin(t, pool, want) is None, t
    # the brand is most of the search's offers (live: Fresh): its line name still tells the product
    fresh = pool + [f"Fresh Top Load Automatic Washing Machine 7 kg Silver - F{n}" for n in range(30)]
    assert kind_from_twin("Fresh Washing Machine STAR 7 KG", fresh, want) == "نص أوتوماتيك"
    # one colour and the brand aren't one product, nor are two model codes
    black = ["Tornado Half Automatic Washing Machine 7 kg Black TWH-07", "Tornado Full Automatic 7 kg Black TWF-700"]
    assert kind_from_twin(black[1], black + pool, want) is None


def test_twin_kind_drops_the_offer_for_an_automatic_request():
    token = agent.SEEN_TITLES.set(["غسالة هاف فريش 7 كيلو ستار", "Tornado Full Automatic Washing Machine 7 KG",
                                   "Zanussi Washing Machine 7 KG Front Load"])
    try:
        picks = [Product(title="Fresh Washing Machine STAR 7 KG", price=6049, store="Amazon.eg",
                         url="https://www.amazon.eg/dp/B098KPQKH4"),
                 Product(title="Tornado Full Automatic Washing Machine 7 KG", price=9000, store="B.TECH",
                         url="https://btech.com/t")]
        out = agent._label_other_models(picks, "غسالة فوق اوتوماتيك 7 كيلو")
        assert [p.store for p in out] == ["B.TECH"]
    finally:
        agent.SEEN_TITLES.reset(token)


def test_set_kind_without_a_query_gets_one():
    plan = {"need_based": True, "kinds": ["women perfume", "makeup gift set", "makeup palette"],
            "web_queries": ["سعر برفان حريمي اصلي مصر"],
            "suggested_products": ["Lattafa Yara EDP For Women 100ml", "Maybelline New York Nudes Palette",
                                   "Essence Make Up Gift Set"]}
    agent.need_queries(plan)
    assert plan["web_queries"] == ["سعر برفان حريمي اصلي مصر", "Essence Make Up Gift Set"]


def test_note_naming_another_size_goes_when_the_page_offers_the_one_asked():
    p = Product(title="702338-7223380200-44 Vinitto Men Elastic Light sneakers", price=685, store="Amazon.eg",
                url="https://www.amazon.eg/dp/B0FT869B9K", note="المقاس المذكور 44", option_ok=True)
    agent._option_settled(p, "مقاس 43")
    assert "44" not in p.note and "43" in p.note


def test_nothing_in_a_cheaper_budget_shows_the_nearest_found_over_it(monkeypatch):
    import asyncio
    offers = [Product(title="Fresh FTM-8S Fully Automatic Top Load Washing Machine 8kg", price=9500, store="Amazon.eg",
                      url="https://www.amazon.eg/dp/A"),
              Product(title="Zanussi Front Load 8 kg", price=17999, store="Amazon.eg", url="https://www.amazon.eg/dp/B")]

    async def judge(products, *a, **k):
        return products, list(products), "", None, []

    async def checked(picks, *a, **k):
        for p in picks:
            p.verified = True
        return picks, [], 0
    monkeypatch.setattr(agent, "_judge", judge)
    monkeypatch.setattr(agent, "checked_only", checked)
    out = asyncio.run(agent._over_budget_found(offers, {}, "غسالة أوتوماتيك 8 كيلو", None, 8998, [], [], "", ""))
    assert [p.price for p in out] == [9500] and out[0].above_budget == 8998 and out[0].alternative


def test_ledger_keeps_the_latest_showing_of_an_offer():
    seen = agent.Shown("")
    row = {"title": "Dell Latitude E5540 Intel Core i5", "price": 13950, "store": "Amazon.eg",
           "url": "https://www.amazon.eg/dp/B09BBW4G54"}
    seen.note({"results": [row]})
    seen.note({"results": [{**row, "note": agent.OLD_MODEL_NOTE, "condition": "maybe used"}]})
    kept = seen.keep([])
    assert kept[0].condition == "maybe used" and agent.OLD_MODEL_NOTE in kept[0].note


def test_judges_word_reaches_an_offer_shown_before_it():
    seen = agent.Shown("")
    row = {"title": "Dell Latitude E5540 Intel Core i5", "price": 13950, "store": "Amazon.eg",
           "url": "https://www.amazon.eg/dp/B09BBW4G54"}
    seen.note({"results": [row]})
    p = Product(title=row["title"], price=13950, store="Amazon.eg", url=row["url"], note=agent.OLD_MODEL_NOTE,
                condition="maybe used")
    seen.mark([p])
    kept = seen.keep([])
    assert kept[0].condition == "maybe used" and agent._old_or_used(kept[0])


def test_summary_says_used_and_new_below_the_specs():
    used = Product(title="Dell Latitude 5410", price=13000, store="laptopmasr.com", url="https://laptopmasr.com/a",
                   alternative=True, condition="maybe used", note=agent.OLD_MODEL_NOTE)
    new = Product(title="Asus Vivobook Go 15 i3-N305", price=19999, store="B.TECH", url="https://btech.com/a",
                  alternative=True)
    text = agent._honest_summary("", [used, new])
    assert "مفيش تطابق مؤكد" not in text and "مستعمل أو متجدد" in text and "13,000" in text


def test_shoppers_own_words_rule_out_a_kind_the_planner_dropped():
    token = agent.SHOPPER_SAID.set("غسالة فوق أوتوماتيك 7 كيلو | أرخص شوية")
    try:
        picks = [Product(title="غسالة هاف فريش 7 كيلو ستار", price=5580, store="El Boghdady",
                         url="https://elboghdadystore.com/a", variant="نص أوتوماتيك"),
                 Product(title="Fresh Top Load washing Machine , 7 kg , Black - FTM07F12B", price=9709, store="B.TECH",
                         url="https://btech.com/a")]
        out = agent._label_other_models(picks, "washing machine 7 kg semi automatic")
        assert [p.store for p in out] == ["B.TECH"]
    finally:
        agent.SHOPPER_SAID.reset(token)


def test_judge_calling_it_new_overrides_its_old_flag():
    p = Product(title="Asus E410MA-BV001W Laptop ,Intel Celeron N4020", price=15999, store="B.TECH",
                url="https://btech.com/en/p/x")
    agent._judge_flags(p, {"old": True, "note": "لابتوب جديد ببروسيسور سيليرون"})
    assert p.condition is None
    q = Product(title="Dell Latitude 5410", price=13000, store="laptopmasr.com", url="https://laptopmasr.com/x")
    agent._judge_flags(q, {"old": True, "note": "بحالة ممتازة زي الجديد"})
    assert q.condition == "maybe used"


def test_washer_kilos_written_as_liters_is_another_size():
    p = Product(title="Fresh Top Load washing Machine , 6 Liter , Grey - 500022310", price=7300, store="B.TECH",
                url="https://btech.com/en/p/y", best_deal=True)
    agent._label_other_models([p], "غسالة فوق أوتوماتيك 7 كيلو")
    assert p.alternative and not p.best_deal and "7 كيلو" in p.note


def test_judge_note_saying_refurbished_marks_the_offer():
    p = Product(title="لاب توب HP EliteBook 840 G5، معالج Intel Core i5-8350U", price=11800, store="esterad.com.eg",
                url="https://esterad.com.eg/x", best_deal=True)
    agent._judge_flags(p, {"note": "لابتوب ممتاز للجامعة، جيل ثامن، حالة استيراد (مجدد) من متجر موثوق."})
    assert p.condition == "maybe used" and not p.best_deal
    q = Product(title="Asus Vivobook", price=16999, store="B.TECH", url="https://btech.com/x")
    agent._judge_flags(q, {"note": "جهاز جديد تماماً، مش مستعمل"})
    assert q.condition is None


def test_gift_offer_of_no_set_kind_is_off():
    plan = {"kinds": ["makeup gift set", "women perfume"]}
    assert agent._off_set("skincare gift set", plan)
    assert not agent._off_set("perfume gift set", plan) and not agent._off_set("make up kit", plan)


def test_new_device_asked_old_model_marked(monkeypatch):
    import asyncio
    picks = [Product(title="Dell Latitude E5540 Intel Core i5 15.6in Notebook Computer", price=13950,
                     store="Amazon.eg", url="https://www.amazon.eg/dp/B09BBW4G54"),
             Product(title="Asus Vivobook Go 15 E1504GA i3-N305", price=19999, store="B.TECH", url="https://btech.com/a")]

    async def ask(prompt, **k):
        assert "E5540" in prompt
        return {"old": [0]}
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    monkeypatch.setattr(agent.llm, "ask_json", ask)
    asyncio.run(agent._new_only(picks, "لابتوب جديد للكلية في حدود 18 ألف"))
    assert picks[0].condition == "maybe used" and picks[0].alternative and picks[1].condition is None


def test_guessed_feet_leave_a_fridge_note():
    assert "قدم" not in agent._without_guessed_feet("ثلاجة 338 لتر (حوالي 12 قدم)", "Toshiba 338 Liter")


def test_follow_up_of_uses_keeps_the_earlier_product():
    from app.query import another_product
    assert not another_product("تجارة، وورد وإكسل وتصفح", "لابتوب للمذاكرة تحت 20 ألف")
    assert another_product("حلة ضغط 6 لتر", "دمبل 10 كيلو")


def test_planner_numbers_the_shopper_never_said_stay_out_of_words_and_searches():
    # live 2026-12-20: "حامل للاب ... اللاب بتاعي كبير وتقيل" was told "يتحمل وزن أكبر من 20 كجم" and searched
    # "20 كجم": when no model could judge, the fallback needed "20" in titles and showed nothing
    said = "عايز حامل للاب بس اللاب بتاعي حجمه كبير وتقيل فا الحامل المعدن الصغير ده مش بيشيله عايز حامل معدن قوي"
    plan = {"requirements": ["metal laptop stand", "weight capacity 20 kg or more"],
            "request": "حامل لاب معدني قوي يتحمل وزن أكبر من 20 كجم",
            "web_queries": ["حامل لاب معدني قوي يتحمل 20 كجم مصر", "metal laptop stand 20kg capacity Egypt"],
            "queries": ["metal laptop stand 20 kg"],
            "understood": "تمام، هدوّر على حامل معدني قوي يقدر يتحمل وزن أكبر من 20 كجم، مع زاوية تعديل ومحمول."}
    agent._soften_guesses(plan, said)
    assert "20" not in plan["understood"] and "أكبر من" not in plan["understood"]
    assert plan["understood"].startswith("تمام، هدوّر على حامل معدني قوي")
    assert not any("20" in q for q in plan["web_queries"] + plan["queries"] + [plan["request"]])
    assert "أكبر من" not in plan["request"]
    assert "weight capacity 20 kg or more" in plan["requirements"]  # (a floor stays for the judge)
    # the shopper's own numbers stay everywhere
    p = {"understood": "تمام، بدوّرلك على تلاجة 14 قدم نو فروست", "requirements": ["14 cubic feet"]}
    agent._soften_guesses(p, "تلاجة ١٤ قدم نو فروست")
    assert p["understood"] == "تمام، بدوّرلك على تلاجة 14 قدم نو فروست" and p["requirements"] == ["14 cubic feet"]
    # and the judge's notes too
    note = agent._without_unsaid_amounts("معدني بس لازم تتأكد من وزن التحمل إنو 20 كيلو أو أكتر", "Stand Laptop Metal", said)
    assert note == "معدني"
    assert agent._without_unsaid_amounts("غسالة 8 كيلو، سعرها كويس", "Fresh 8 KG", "غسالة") == "غسالة 8 كيلو، سعرها كويس"
    assert agent._without_unsaid_amounts("وزن 20 كجم", "x", "") == "وزن 20 كجم"


def test_unsaid_amount_leaves_no_dangling_words_in_the_understood_line():
    # live after #364: "هبحث عن حامل لاب توب قوي يقدر يتحمل 20 كيلو أو أكثر" became "... قوي يقدر أو أكثر"
    for line, want in [("هبحث عن حامل لاب توب قوي يقدر يتحمل 20 كيلو أو أكثر", "هبحث عن حامل لاب توب قوي"),
                       ("هبحث عن حامل لاب توب قوي يقدر 20 كجم أو أكثر.", "هبحث عن حامل لاب توب قوي."),
                       ("تمام، هدوّر على حامل معدني قوي يقدر يتحمل وزن أكبر من 20 كجم، مع زاوية تعديل.",
                        "تمام، هدوّر على حامل معدني قوي، مع زاوية تعديل.")]:
        assert agent._without_amounts(line, {20.0}) == want, line


def test_unsaid_amounts_in_searches_only_and_whole_sentences():
    # live 2026-12-20 after #365: "20 كيلو" only in the web query, and "(15.6 إلى 17 بوصة)" left "(15.6 إلى )"
    said = "عايز حامل للاب بس اللاب بتاعي حجمه كبير وتقيل فا الحامل المعدن الصغير ده مش بيشيله عايز حامل معدن قوي"
    plan = {"requirements": ["heavy-duty metal laptop stand"], "request": "حامل لاب توب معدني قوي",
            "web_queries": ["سعر حامل لاب توب معدني قوي يتحمل 20 كيلو مصر"],
            "understood": "فهمت، اللاب بتاعك كبير وتقيل، فالحاجات الخفيفة مش بتتحمله. هدوّرلك على حاملات معدن "
                          "بتتحمل 20 كيلو، ومتصممة للأجهزة الكبيرة (15.6 إلى 17 بوصة). لو عارف مقاس اللاب بالظبط "
                          "(15.6 ولا 17) قولي وأنا أضيق البحث."}
    agent._soften_guesses(plan, said)
    assert plan["web_queries"] == ["سعر حامل لاب توب معدني قوي مصر"]
    u = plan["understood"]
    assert "20" not in u and "17 بوصة" not in u and "إلى )" not in u and "بتتحمل،" not in u, u
    assert "(15.6 ولا 17) قولي" in u  # (a question with sizes to pick from is no claim)
    assert "هدوّرلك على حاملات معدن، ومتصممة للأجهزة الكبيرة." in u and u.startswith("فهمت، اللاب بتاعك كبير وتقيل")


def test_busy_judge_fallback_finds_the_kind_in_english_titles():
    # live 2026-12-20: every model busy, Arabic request, English titles, suggested brands rare in the pool: 0 kept
    import asyncio
    from app import llm
    from app.models import Product
    titles = ["Adjustable Laptop Stand, Portable Aluminium Laptop Riser for Desk", "AOEVI Adjustable Laptop Stand with 360 Rotating Base",
              "Metal Laptop Stand, 7 Height Levels, Foldable", "UGREEN Foldable Laptop Stand", "Asymmetric Long-Sleeve Top",
              "Aura Long Chemise", "Confidence Oversized Tee", "Olive & Off-White Striped Polo", "Basic Sawa Tee",
              "Boxy Heavyweight T-shirt", "Foldable Ironing Board with Adjustable Height and Sturdy Metal Legs",
              "HAVIT F2076 Gaming Laptop Cooling Pad with 5 Quiet Fans", "VOVO V-06 Laptop Cooling Pad with 4 Fans",
              "Uniq Cyprus Neoprene Laptop Sleeve Up to 14", "Incase Go Sleeve for Up to 14 Laptop",
              "16-inch MacBook Pro Apple M5 Pro chip", "ST-Standard ICE-08 RGB Gaming Laptop Cooling Pad",
              "STM Blazer Laptop Sleeve 14 Black", "HAVIT PC series Laptop cooling pad Black F2069"]
    ps = [Product("Amazon.eg", t, 150 + i, f"https://www.amazon.eg/dp/B0{i:02d}XXXXXX") for i, t in enumerate(titles)]

    async def busy(*a, **k):
        raise llm.LLMError("busy", details="every model is resting")
    req = "حامل لاب توب معدن قوي"
    plan = {"product": {"kind": "laptop stand"}, "request": req, "queries": ["metal laptop stand"],
            "suggested_products": ["V VOLT Ergonomic Aluminum Laptop Stand", "Wec-Tech Portable Laptop Stand",
                                   "Generic 7-Angle Aluminum Laptop Stand"],
            "web_queries": [req + " مصر"]}
    real = llm.ask_json
    llm.ask_json = busy
    try:
        info = {}
        _, picks, _, _, _ = asyncio.run(agent._judge(ps, plan, req, None, None, [], plan["web_queries"], "", info=info))
    finally:
        llm.ask_json = real
    assert info["failed"] and len(picks) >= 4, [p.title for p in picks]
    assert all("Stand" in p.title for p in picks)
