"""Launch audit 2026-12-18 fixes."""
from app import agent
from app.models import Product


def _p(title, kind=None, price=1000):
    p = Product("Amazon.eg", title, price, f"https://www.amazon.eg/dp/{abs(hash(title)) % 10**8}")
    p.kind = kind
    return p


def test_missing_kinds_of_a_gift():
    plan = {"kinds": ["women perfume", "makeup palette", "perfume gift set"]}
    perfumes = [_p("Guess Marciano EDP", "women perfume"), _p("Yara Candy", "women perfume")]
    assert agent._missing_kinds(perfumes, plan) == ["makeup palette"]
    assert agent._missing_kinds(perfumes + [_p("Maybelline palette", "eyeshadow palette")], plan) == []
    assert agent._missing_kinds(perfumes, {"kinds": []}) == []
    assert agent._missing_kinds([], plan) == []


def test_mostly_one_brand():
    open_plan = {"product": {"kind": "men perfume", "brand": None, "model": None}}
    picks = [_p(f"Lattafa Khamrah {i} EDP 100ml") for i in range(8)] + [_p("French Avenue Exotic Rose EDP")]
    assert agent._one_brand(picks, open_plan) == "lattafa"
    assert agent._one_brand(picks[:2] + picks[-1:] * 2, open_plan) == ""


def test_feature_confirmed_by_own_description():
    page = ('<html><head><meta name="description" content="ثلاجة بيكو نوفروست 2 باب 420 لتر"></head><body>'
            '<a href="/p/2">ثلاجة فريش 329 لتر نوفروست</a></body></html>')
    plain = ('<html><head><meta name="description" content="ثلاجة فريش 329 لتر ديفروست"></head><body>'
             '<a href="/p/1">ثلاجة بيكو 390 لتر نوفروست اسود</a></body></html>')
    token = agent.FEATURES_WANTED.set(agent._features_wanted("تلاجة في حدود 22 ألف نو فروست"))
    try:
        sure, unsure = _p("ثلاجة بيكو 390 لتر سيلفر"), _p("ثلاجة فريش 329 لتر اسود")
        sure.unconfirmed = unsure.unconfirmed = True
        agent._feature_on_page(sure, page)
        agent._feature_on_page(unsure, plain)  # the other product listed under it never counts
        assert sure.unconfirmed is False and "نو فروست" in sure.note
        assert unsure.unconfirmed is True
    finally:
        agent.FEATURES_WANTED.reset(token)


def test_statement_adding_need_is_not_a_question():
    assert agent._asks("الفرق بين الاتنين ايه") and agent._asks("عليها ضمان؟")
    assert not agent._asks("بشرتي جافة")
    assert agent._adds_words("كريم سيرافي مرطب للبشرة الجافة", "كريم مرطب سيرافي")
    assert not agent._adds_words("كريم مرطب سيرافي", "كريم مرطب سيرافي")
