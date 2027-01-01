"""A signed-in shopper asked for "ايفون 15 مستعمل" (2026-12-29): "Apple Used iPhone 15" was badged "check it's new" and
the answer said "make sure it's genuine and new"."""
from app import agent
from app.models import Product


def _used(**kw):
    return Product("Shiko Store", "Apple Used iPhone 15 128G - Blue", 28500, "https://s.example/1", **kw)


def test_a_title_saying_used_is_used_not_maybe():
    p = _used()
    agent._judge_flags(p, {"note": "آيفون 15 مستعمل 128 جيجا أزرق"})
    assert p.condition == "used" and not agent._doubtful(p) and agent._unsure(p) == ""
    q = _used(condition="maybe used")
    agent._label_doubtful([q], "ايفون 15 مستعمل")
    assert q.condition == "used" and not q.alternative
    other = _used()
    agent._label_doubtful([other], "ايفون 15")
    assert other.condition == "used" and other.alternative


def test_an_unsaid_condition_never_asks_for_new():
    p = Product("s", "Apple iPhone 15 128GB", 28500, "https://s.example/2", condition="maybe used")
    assert "جديد ولا مستعمل" in agent._unsure(p)
    lead = f"أرخص سعر اتأكدنا منه من صفحة المتجر دلوقتي: 28,500 في S، بس لسه اتأكد من {agent._unsure(p)} على صفحته."
    assert agent._LEAD.match(lead + " تمام").end() >= len(lead)
