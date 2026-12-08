"""mahdy 2026-12-08: a second message in the same chat continues the request when it's related and is a new request
when it isn't; the LLM decides (the planner's new_request), and a new request takes nothing from the old one."""
import asyncio

from app import agent, llm, main


def _planner(monkeypatch, reply: dict):
    async def ask(prompt, **kw):
        assert "new_request" in prompt
        return dict(reply)
    monkeypatch.setattr(llm, "ask_json", ask)


def test_new_request_needs_an_earlier_request(monkeypatch):
    _planner(monkeypatch, {"action": "search", "new_request": True, "request": "حلة ضغط 6 لتر", "reply": "تمام"})
    first = asyncio.run(agent.plan_turn([{"role": "user", "text": "حلة ضغط 6 لتر"}], "", []))
    assert first["new_request"] is False  # the first message is new anyway: nothing to drop
    msgs = [{"role": "user", "text": "دمبل 10 كيلو تحت 500"}, {"role": "user", "text": "حلة ضغط 6 لتر"}]
    second = asyncio.run(agent.plan_turn(msgs, "دمبل 10 كيلو تحت 500", []))
    assert second["new_request"] is True


def test_a_new_recommend_does_not_keep_the_old_request(monkeypatch):
    _planner(monkeypatch, {"action": "recommend", "new_request": True, "request": "هدية لمامتي",
                           "reply": "دي أفكار", "recommendations": [{"name": "Philips Air Fryer"}]})
    msgs = [{"role": "user", "text": "دمبل 10 كيلو"}, {"role": "user", "text": "عايز هدية لمامتي"}]
    plan = asyncio.run(agent.plan_turn(msgs, "دمبل 10 كيلو", []))
    assert plan["request"] == "هدية لمامتي"
    _planner(monkeypatch, {"action": "recommend", "new_request": False, "request": "x",
                           "reply": "دي أفكار", "recommendations": [{"name": "Hex Dumbbell"}]})
    assert asyncio.run(agent.plan_turn(msgs, "دمبل 10 كيلو", []))["request"] == "دمبل 10 كيلو"


def test_a_new_request_takes_no_budget_from_the_old_one():
    turn = main.ChatTurn(messages=[{"role": "user", "text": "دمبل 10 كيلو تحت 500"},
                                   {"role": "user", "text": "حلة ضغط 6 لتر"}], budget_max=500)
    msgs = [m.model_dump() for m in turn.messages]
    shown = [{"price": 357}]
    said, prices, earlier = main._budget_context({"new_request": True}, msgs, "حلة ضغط 6 لتر", "", shown, turn)
    assert said == "حلة ضغط 6 لتر" and prices == [] and earlier == (None, None)
    plan = {"max_price": 500, "budget_kind": "under", "new_request": True}
    assert agent.settle_budget(plan, said, prices, earlier) == (None, None)
    # related: the budget from earlier carries on
    said, prices, earlier = main._budget_context({}, msgs, "حلة ضغط 6 لتر", "", shown, turn)
    assert "تحت 500" in said and prices == [357] and earlier == (None, 500)
    plan = {"max_price": 500, "budget_kind": "under"}
    assert agent.settle_budget(plan, said, prices, earlier) == (None, 500)
