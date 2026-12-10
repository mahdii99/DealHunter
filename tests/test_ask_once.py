"""One question at most, and none once we know what to look for (live audit 2026-12-11)."""
import asyncio

from app import agent, llm


def _plan(monkeypatch, answers):
    calls = []

    async def fake_ask(prompt, timeout=10, prefer=None, spread=0, budget=None, step=None, **kw):
        calls.append((step, prompt))
        return answers[min(len(calls), len(answers)) - 1]
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    return calls


def test_a_question_with_a_known_product_searches_now(monkeypatch):
    _plan(monkeypatch, [{"action": "ask", "reply": "قصدك مكنسة عمودية؟ ولا حاجة تغسل السجاد؟",
                         "options": ["مكنسة عمودية", "تغسل السجاد"], "request": "حاجة أنضف بيها السجاد",
                         "product": {"kind": "upright vacuum"}, "web_queries": ["مكنسة عمودية لاسلكية"]}])
    plan = asyncio.run(agent.plan_turn([{"role": "user", "text": "حاجة أنضف بيها السجاد من غير ما أوطي"}]))
    assert plan["action"] == "search" and plan["web_queries"] == ["مكنسة عمودية لاسلكية"]
    assert plan["suggestions"][:2] == ["مكنسة عمودية", "تغسل السجاد"] and "مكنسة عمودية" in plan["understood"]


def test_an_open_first_question_stays_a_question(monkeypatch):
    _plan(monkeypatch, [{"action": "ask", "reply": "بتحب إيه؟", "options": ["ميكب", "برفانات"]}])
    plan = asyncio.run(agent.plan_turn([{"role": "user", "text": "هدية لأختي"}]))
    assert plan["action"] == "ask" and plan["question"] == "بتحب إيه؟"


def test_after_the_shopper_answers_we_never_ask_again(monkeypatch):
    calls = _plan(monkeypatch, [
        {"action": "ask", "reply": "تحب نركز على إيه؟", "options": ["برفان", "ميكب"]},
        {"action": "search", "reply": "هجبلك برفانات وميكب", "request": "هدية لخطيبتي برفانات وميكب في حدود 2000",
         "need_based": True, "kinds": ["women perfume", "makeup palette", "perfume gift set"],
         "web_queries": ["برفان حريمي", "باليت ميكب", "طقم هدية برفان"]}])
    msgs = [{"role": "user", "text": "هدية لخطيبتي في حدود 2000 جنيه"},
            {"role": "assistant", "text": "بتحب إيه؟"},
            {"role": "user", "text": "بتحب البرفانات والميكب"}]
    plan = asyncio.run(agent.plan_turn(msgs))
    assert [c[0] for c in calls] == ["plan", "plan_again"] and agent.ANSWERED_NOTE in calls[1][1]
    assert plan["action"] == "search" and len(plan["kinds"]) == 3


def test_still_asking_after_an_answer_searches_the_request(monkeypatch):
    _plan(monkeypatch, [{"action": "ask", "reply": "تحب نركز على إيه؟", "request": "هدية برفانات وميكب"}])
    msgs = [{"role": "user", "text": "هدية لمراتي"}, {"role": "assistant", "text": "بتحب إيه؟"},
            {"role": "user", "text": "بتحب البرفانات"}]
    plan = asyncio.run(agent.plan_turn(msgs))
    assert plan["action"] == "search" and plan["request"] == "هدية برفانات وميكب"


def test_a_shoppers_own_question_isnt_an_answer():
    msgs = [{"role": "assistant", "text": "بتحب إيه؟"}, {"role": "user", "text": "إيه الفرق؟"}]
    assert not agent.answered_question(msgs)
    assert agent.answered_question([{"role": "user", "text": "x"}] + msgs[:1] + [{"role": "user", "text": "ميكب"}])
    assert not agent.answered_question([{"role": "user", "text": "هدية"}])


def test_a_gift_with_one_query_searches_each_suggested_product(monkeypatch):
    _plan(monkeypatch, [{"action": "search", "reply": "تمام", "request": "هدية ميكب وبرفانات", "need_based": True,
                         "web_queries": ["بوكس هدايا مكياج وعطور"],
                         "suggested_products": ["NYX Brow Glue Gift Set (2 pieces)", "Maa Althahab Silk Vanilla Gift Set",
                                                "Revolution Reloaded Palette"]}])
    plan = asyncio.run(agent.plan_turn([{"role": "user", "text": "هدية لمراتي بتحب الميكب والبرفانات"}]))
    assert plan["web_queries"] == ["بوكس هدايا مكياج وعطور", "NYX Brow Glue Gift Set", "Maa Althahab Silk Vanilla Gift Set"]
