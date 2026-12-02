"""A shopper names a model ("Samsung Galaxy A15") and only other models are found ("A16", "A07"): the answer says
first there's no confirmed match for that model, and every other model is marked as an alternative, after the exact
offers (live 2026-12-01: A16/A07 shown as if they were the A15)."""
from app import agent
from app.models import Product
from app.query import english_words, other_variant, why_not

A15 = english_words("Samsung Galaxy A15 128GB")


def _p(title, price, store="B.TECH"):
    return Product(store=store, title=title, price=price, url=f"https://example.eg/{price}")


def test_letter_model_codes_are_checked():
    assert other_variant("Samsung Galaxy A16 128GB", A15)
    assert other_variant("Samsung Galaxy A07 4GB 128GB", A15)
    assert other_variant("Samsung Galaxy M15 5G", A15)  # the same number, another letter
    assert other_variant("Samsung Galaxy A155", A15)
    assert not other_variant("Samsung Galaxy A15 5G 128GB Black", A15)
    assert not other_variant("Samsung Galaxy A 15 LTE", A15)  # written apart
    assert not other_variant("سامسونج جالاكسي ايه 15 128 جيجا", A15)  # the letter in Arabic
    assert other_variant("Samsung Galaxy S24 FE", english_words("سامسونج s24"))  # its variant words still count
    assert not other_variant("Lenovo IdeaPad Core i7-1355U 16GB", english_words("لابتوب لينوفو i7"))
    # numbers that are sizes or the network are no model
    assert not other_variant("Samsung 55 Inch Crystal UHD TV", "tv samsung 55")
    assert not other_variant("Oppo A78 5G 256GB", english_words("oppo a78 5g 256gb"))


def test_alternative_still_passes_when_the_model_is_left_out():
    assert why_not("Samsung Galaxy A16 128GB", A15) == "model"
    assert why_not("Samsung Galaxy A16 128GB", A15, model=False) is None
    assert why_not("Samsung Galaxy A16 silicone case", A15, model=False) == "accessory"


def test_other_models_are_marked_and_shown_after_the_exact_ones():
    picks = [_p("Samsung Galaxy A16 128GB", 11660), _p("Samsung Galaxy A15 128GB", 12999, "Jumia"),
             _p("Samsung Galaxy A07 128GB", 6999)]
    agent._label_other_models(picks, "Samsung Galaxy A15 128GB")
    shown = agent._ordered(picks)
    assert [p.title[15:18] for p in shown] == ["A15", "A07", "A16"]
    assert not shown[0].alternative and all(p.alternative and p.other_model for p in shown[1:])
    assert shown[1].note.startswith(agent.OTHER_MODEL_NOTE)
    summary = agent._honest_summary("", shown)
    assert "12,999" in summary and "بدائل" in summary  # the cheapest exact one, not the cheaper A07


def test_no_exact_model_says_so_first():
    picks = agent._label_other_models([_p("Samsung Galaxy A16 128GB", 11660), _p("Samsung Galaxy A07", 6999)],
                                      "سامسونج جالاكسي A15 128 جيجا")
    assert all(p.alternative for p in picks)
    assert agent._honest_summary("", picks).startswith("مفيش تطابق مؤكد للموديل ده")


def test_a_request_without_a_model_marks_nothing():
    picks = agent._label_other_models([_p("Samsung 55 Inch Crystal UHD TV", 20000)], "شاشة سامسونج 55 بوصة")
    assert not picks[0].alternative


def test_alternatives_are_not_price_outliers_of_the_exact_ones():
    picks = agent._label_other_models([_p("Samsung Galaxy A15 128GB", 12000), _p("Samsung Galaxy A15 4G", 12500),
                                       _p("Samsung Galaxy A15 5G", 12900), _p("Samsung Galaxy A05", 4000)],
                                      "Samsung Galaxy A15")
    agent._flag_price_outliers(picks)
    a05 = next(p for p in picks if "A05" in p.title)
    assert a05.note.startswith(agent.OTHER_MODEL_NOTE) and not a05.unconfirmed


def test_a_number_alone_is_never_called_another_model():
    """A size the rules can't tell from a model number ("مقاس 46", "16 قدم") never marks an offer: the judge reads
    those; only model codes with a letter are checked on every answer."""
    picks = agent._label_other_models([_p("Nike Air Force 1", 2699), _p("Sharp NoFrost Refrigerator 384 Liter", 31000)],
                                      "كوتشي نايكي مقاس 46 / ثلاجة شارب 16 قدم")
    assert not any(p.alternative for p in picks)


def test_nothing_for_the_named_model_offers_the_brands_other_models_checked_and_marked(monkeypatch):
    """Live 2026-12-02: "A15" checked 16 products, showed 0 and no alternative. Now the same brand's other models
    from our price list, each checked on its page, are shown marked as alternatives."""
    import asyncio
    a16, a07 = _p("Samsung Galaxy A16 128GB", 11660), _p("Samsung Galaxy A07 128GB", 6999)
    case, gone = _p("Samsung Galaxy A16 silicone case", 300), _p("Samsung Galaxy A26 256GB", 15999)
    other_brand = _p("Xiaomi Redmi 15C 128GB", 6500)
    asked = []
    monkeypatch.setattr(agent, "_shelf_offers", lambda raw, request, exact=True: asked.append(exact) or
                        [a16, a07, case, gone, other_brand])

    async def checked(picks, options="", **kw):
        return [p for p in picks if p is not gone], [], 1
    monkeypatch.setattr(agent, "checked_only", checked)
    got = asyncio.run(agent._other_models_instead("سامسونج A15", "سامسونج جالاكسي A15", None, None))
    assert asked == [False] and got == [a16, a07]
    assert all(p.alternative and p.other_model for p in got)
    assert agent._honest_summary("", got).startswith("مفيش تطابق مؤكد للموديل ده")
    assert asyncio.run(agent._other_models_instead("سامسونج A15", "سامسونج A15", None, 10000)) == [a07]  # budget
    asked.clear()
    assert asyncio.run(agent._other_models_instead("شاشة سامسونج 55", "شاشة سامسونج 55 بوصة", None, None)) == []
    assert asked == []  # no model code named: nothing to fall back on
