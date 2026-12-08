"""What the shopper wrote in their own words is a condition: a size or storage with no model, genuine and new
items before doubtful ones, one kind of product at a time, and something to see when nothing fits the budget."""
from app import agent, trust
from app.models import Product


def _p(title, price, **kw):
    return Product(store=kw.pop("store", "shop.com"), title=title, price=price,
                   url=kw.pop("url", f"https://shop.com/p/{abs(hash(title))}"), **kw)


def test_storage_in_a_description_is_checked():
    """Live 2026-12-07: "موبايل 256 جيجا بكاميرا كويسة تحت 15000" showed 64 and 128 GB phones first."""
    picks = [_p("Xiaomi Redmi A7 4GB RAM 64GB", 7450), _p("Samsung Galaxy A16 8GB 256GB", 11000),
             _p("Realme C75 8GB 512GB", 12000), _p("Honor X6c 128 جيجا", 8000), _p("Oppo A5 phone", 9000)]
    agent._label_other_models(picks, "موبايل 256 جيجا بكاميرا كويسة تحت 15000")
    alt = {p.title for p in picks if p.alternative}
    assert alt == {"Xiaomi Redmi A7 4GB RAM 64GB", "Honor X6c 128 جيجا"}
    assert "64GB" in picks[0].note and "256 جيجا" in picks[0].note
    shown = agent._show_order(picks)
    assert [p.title for p in shown[:3]] == ["Oppo A5 phone", "Samsung Galaxy A16 8GB 256GB", "Realme C75 8GB 512GB"]


def test_size_off_other_units_and_memory():
    eng = agent.english_words("شاشة 55 بوصة")
    assert agent._size_off("TCL 43 inch 4K TV", eng) == ("55 بوصة", None)
    assert agent._size_off('TCL 55" 4K', eng) is None
    assert agent._size_off("TCL 4K Smart TV", eng) is None  # says no size: may be it
    # a few GB is memory: "8GB RAM 512GB SSD" names both, never read as the wrong size
    assert agent._size_off("HP 8GB RAM 512GB SSD", agent.english_words("لابتوب 16 جيجا رام")) is None


def test_a_page_that_offers_the_size_keeps_the_offer():
    p = _p("Samsung Galaxy A16 128GB", 9000, option_ok=True)
    agent._label_other_models([p], "موبايل 256 جيجا")
    assert not p.alternative


def test_doubtful_offers_go_after_whatever_their_price():
    """Live 2026-12-07: a 103 EGP cream marked "may be a copy" was the first result."""
    copy = _p("كريم مرطب", 103, suspect=True)
    real = _p("CeraVe Moisturizing Cream", 900)
    assert agent._show_order([copy, real]) == [real, copy]
    copy.fit_rank, real.fit_rank = 0, 1  # a need ranked by the judge: still after
    assert agent._show_order([copy, real]) == [real, copy]


def test_judge_flags_copy_and_other_kind():
    p, q = _p("La Roche-Posay Anthelios SPF50", 1200), _p("Cream", 300)
    agent._judge_flags(p, {"other": True})
    agent._judge_flags(q, {"copy": True})
    assert p.variant == agent.OTHER_KIND_LABEL and not p.suspect
    assert q.suspect and not q.best_deal and agent.COPY_NOTE in q.note
    plain = _p("Nivea Soft", 200)
    assert agent._show_order([p, q, plain])[0] is plain


def test_a_shop_that_sells_used_goods_is_flagged():
    assert trust.sells_used(trust.page_signals("<p>لابتوبات مستعملة استيراد</p>", "https://x.com/a", True)[1])
    assert trust.sells_used(trust.page_signals("<a>Refurbished laptops</a>", "https://x.com/a", True)[1])
    for text in ("<p>حاول مجددا</p>", "<p>can be used every day</p>", "<p>للاستعمال اليومي</p>"):
        assert not trust.sells_used(trust.page_signals(text, "https://x.com/a", True)[1])
    # big known stores aren't read
    assert not trust.sells_used(trust.page_signals("Refurbished", "https://www.amazon.eg/x", True)[1])


def test_used_shop_offers_are_marked_unless_used_was_asked():
    sig = ["⚠ " + trust.USED_SHOP, "رقم تليفون مصري"]
    a = _p("Dell Latitude E7450 i5", 9000, trust_signals=list(sig))
    b = _p("Dell Latitude 5440 i5 New Sealed", 19000, trust_signals=list(sig))
    c = _p("HP 250 G9", 15000)
    d = _p("Lenovo IdeaPad 3 Refurbished", 8000, condition="refurbished")
    agent._label_other_models([a, b, c, d], "لابتوب تحت 20000")
    assert a.condition == "maybe used" and agent.USED_SHOP_NOTE in a.note and not a.best_deal
    assert b.condition is None and c.condition is None
    assert d.alternative
    assert agent._show_order([a, b, c, d]) == [c, b, a, d]
    e = _p("Dell Latitude E7450 i5", 9000, trust_signals=list(sig))
    agent._label_other_models([e], "لابتوب مستعمل كسر زيرو")
    assert e.condition is None and not e.alternative


def test_nothing_in_the_budget_shows_the_nearest_over_it(monkeypatch):
    """Live 2026-12-07: "لابتوب للدراسة والبرمجة تحت 25000" answered 0 with nothing else to see."""
    shelf = [_p("HP 250 G10 i5", 24000), _p("Lenovo V15 i5", 27000), _p("Asus Vivobook 15", 31000),
             _p("Acer Aspire 5", 29000)]
    seen = {}

    def fake_shelf(plan, raw, minp, maxp):
        seen["range"] = (minp, maxp)
        return list(shelf)
    monkeypatch.setattr(agent, "budget_shelf", fake_shelf)
    got = agent._over_budget_shelf({}, "لابتوب تحت 25000", 25000)
    assert seen["range"] == (None, 25000 * agent.OVER_STRETCH)
    assert [p.price for p in got] == [27000, 29000, 31000]
    assert all(p.alternative and p.above_budget == 25000 and not p.best_deal for p in got)


def test_a_need_keeps_kinds_together_a_set_takes_turns():
    cooler1, fan, cooler2 = _p("Cooler A", 2000), _p("Fan", 1000), _p("Cooler B", 2500)
    for i, p in enumerate((cooler1, cooler2, fan)):
        p.fit_rank = i  # (a need: no kind kept, the judge's order)
    assert agent._show_order([fan, cooler2, cooler1]) == [cooler1, cooler2, fan]
