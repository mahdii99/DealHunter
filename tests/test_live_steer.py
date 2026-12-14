"""What the shopper writes while their search runs is added to that search (live 2026-12-01: "11 و 13" after
"غسالة توشيبا فوق اوتوماتيك", answering the question in the reply line, did nothing until the search ended)."""
import asyncio
import json
import re

from fastapi.testclient import TestClient

from app import agent, llm, main, websearch
from app.models import Product

WASHERS = [Product("A", "Toshiba Top Load Washing Machine 9KG", 17000, "https://a.com/p/toshiba-9"),
           Product("B", "Toshiba Top Load Washing Machine 11KG", 21000, "https://b.com/p/toshiba-11"),
           Product("C", "Toshiba Top Load Washing Machine 13KG", 24000, "https://c.com/p/toshiba-13")]
PLAN = {"action": "search", "request": "غسالة توشيبا فوق اوتوماتيك", "web_queries": ["غسالة توشيبا فوق اوتوماتيك"],
        "product": {"kind": "washing machine", "brand": "Toshiba"}, "requirements": ["top load", "automatic"],
        "simple": True}
ADDED = {**PLAN, "request": "غسالة توشيبا فوق اوتوماتيك 11 أو 13 كيلو", "web_queries": ["should not be searched"],
         "requirements": ["top load", "automatic", "capacity 11 or 13 kg"],
         "product": {"kind": "top load washing machine", "brand": "Toshiba", "size": "11 or 13 kg"}}


def _judge_by_capacity(prompts: list):
    async def fake_ask(prompt, **kw):
        prompts.append((kw.get("step"), prompt))
        ids = [int(m.group(1)) for m in re.finditer(r"^(\d+)\. .*$", prompt, re.M)
               if "11 or 13 kg" not in prompt or re.search(r"1[13]KG", m.group(0))]
        return {"matches": [{"id": i, "sure": True} for i in ids], "summary": ""}
    return fake_ask


def _setup(monkeypatch, during_search=None):
    prompts, searched = [], []

    async def fake_find(queries, seed=None, famous=None, want="", named=None):
        searched.append(queries)
        if during_search:
            during_search()
        return list(WASHERS), {}
    monkeypatch.setattr(websearch, "available", lambda: True)
    monkeypatch.setattr(agent, "_web_find", fake_find)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", _judge_by_capacity(prompts))
    monkeypatch.setattr(agent, "_verdicts", lambda key: {})  # every test's judge really runs
    monkeypatch.setattr(agent, "_save_verdicts", lambda key, new: None)
    return prompts, searched


def _run(steer: agent.Steer) -> dict:
    async def go():
        agent.STEER.set(steer)
        return await agent.run(PLAN["request"], plan=dict(PLAN))
    return asyncio.run(go())


def test_an_addition_during_the_search_is_judged_into_the_same_search(monkeypatch):
    steer = agent.Steer()
    prompts, searched = _setup(monkeypatch, lambda: steer.add("11 و 13", dict(ADDED)))
    out = _run(steer)
    assert searched == [["غسالة توشيبا فوق اوتوماتيك"]]  # nothing searched twice, the old searches kept
    assert sorted(r["store"] for r in out["results"]) == ["B", "C"]
    assert out["request"] == ADDED["request"] and out["steered"] == ["11 و 13"]
    judge = [p for step, p in prompts if step == "judge"]
    assert len(judge) == 1 and "capacity 11 or 13 kg" in judge[0] and ADDED["request"] in judge[0]
    assert steer.closed and not steer.waiting()


def test_an_addition_before_anything_was_searched_changes_the_searches_too(monkeypatch):
    steer = agent.Steer()
    steer.add("11 و 13", dict(ADDED))
    _, searched = _setup(monkeypatch)
    out = _run(steer)
    assert searched == [["should not be searched"]]  # (named so for the other test: here it is the new search)
    assert sorted(r["store"] for r in out["results"]) == ["B", "C"]


def test_an_addition_while_the_offers_are_checked_re_judges_the_picks(monkeypatch):
    steer = agent.Steer()
    prompts, _ = _setup(monkeypatch)
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)

    async def checked(picks, options="", **kw):
        if not steer.texts:
            steer.add("11 و 13", dict(ADDED))
        return picks, [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    out = _run(steer)
    assert sorted(r["store"] for r in out["results"]) == ["B", "C"] and out["steered"] == ["11 و 13"]
    assert [step for step, _ in prompts].count("judge") == 2


def test_the_answer_waits_a_little_for_an_addition_still_being_read(monkeypatch):
    steer = agent.Steer()
    steer.planning = 1
    _setup(monkeypatch)

    async def go():
        agent.STEER.set(steer)

        async def planner():
            await asyncio.sleep(0.05)
            steer.planning = 0
            steer.add("11 و 13", dict(ADDED))
        task = asyncio.create_task(planner())
        out = await agent.run(PLAN["request"], plan=dict(PLAN))
        await task
        return out
    out = asyncio.run(go())
    assert sorted(r["store"] for r in out["results"]) == ["B", "C"]


def test_same_product_tells_a_refinement_from_another_product():
    assert agent.same_product({"kind": "washing machine"}, {"kind": "top load washing machine"})
    assert agent.same_product(None, {"kind": "fridge"})
    assert not agent.same_product({"kind": "washing machine"}, {"kind": "refrigerator"})


def _stream_with_steer(monkeypatch, plan_for_steer: dict):
    """A search whose turn waits until the shopper's addition reaches it, then returns what it got."""
    async def fake_turn(turn, client=None, user=None):
        steer = agent.STEER.get()
        steer.product = {"kind": "washing machine", "brand": "Toshiba"}  # (run() sets it from the first plan)
        steer.planned = True  # (main._settle_steer, once the turn is understood)
        for _ in range(200):
            if steer.waiting():
                break
            await asyncio.sleep(0.01)
        new = steer.take()
        return {"action": "search", "request": (new or {}).get("request") or turn.request, "results": [],
                "steered": list(steer.texts) if new else []}

    async def fake_plan(messages, current="", shown=None, price=(None, None), hits=None, hits_for="",
                        market_check=True):
        assert market_check is False and messages[-1]["text"] == "11 و 13"
        assert messages[-2] == {"role": "assistant", "text": "السعة أهم ولا السعر؟"}
        return dict(plan_for_steer)
    monkeypatch.setattr(main, "_chat_turn", fake_turn)
    monkeypatch.setattr(agent, "plan_turn", fake_plan)
    monkeypatch.setattr(llm, "available", lambda: True)


def _steer_body(run_id: str) -> dict:
    return {"run_id": run_id, "request": "", "messages": [
        {"role": "user", "text": "غسالة توشيبا فوق اوتوماتيك"}, {"role": "assistant", "text": "السعة أهم ولا السعر؟"},
        {"role": "user", "text": "11 و 13"}]}


def _both(body_stream: dict, body_steer: dict):
    async def go():
        import httpx
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            stream = asyncio.create_task(c.post("/api/chat/stream", json=body_stream))
            await asyncio.sleep(0.05)
            steered = await c.post("/api/chat/steer", json=body_steer)
            return (await stream).text, steered.json()
    return asyncio.run(go())


def test_the_steer_endpoint_adds_to_the_running_search(monkeypatch):
    _stream_with_steer(monkeypatch, {**ADDED, "reply": "تمام، هدور على 11 و13 كيلو"})
    run_id = "ab" * 12
    text, steered = _both({"run_id": run_id, "messages": [{"role": "user", "text": "غسالة توشيبا فوق اوتوماتيك"}]},
                          _steer_body(run_id))
    assert steered == {"live": True, "applied": True, "reply": "تمام، هدور على 11 و13 كيلو",
                       "request": ADDED["request"]}
    events = [json.loads(x) for x in text.splitlines() if x.strip()]
    assert events[-1]["type"] == "done" and events[-1]["data"]["steered"] == ["11 و 13"]
    assert any(e["type"] == "steer" for e in events)
    assert run_id not in main._STEERS  # the search ended: nothing kept


def test_another_product_while_searching_is_a_new_turn_with_its_plan_kept(monkeypatch):
    fridge = {**ADDED, "request": "تلاجة توشيبا", "product": {"kind": "refrigerator"}}
    _stream_with_steer(monkeypatch, fridge)
    run_id = "cd" * 12
    _, steered = _both({"run_id": run_id, "messages": [{"role": "user", "text": "غسالة توشيبا فوق اوتوماتيك"}]},
                       _steer_body(run_id))
    assert steered == {"live": False, "reason": "new"}
    key = next(k for k in main._PLANNED if k[1] == "11 و 13")  # the next turn reuses this plan: no second planner call
    assert main._planned(key[0], "11 و 13")["request"] == "تلاجة توشيبا" and key not in main._PLANNED


def test_no_running_search_means_a_normal_message():
    r = TestClient(main.app).post("/api/chat/steer", json=_steer_body("ef" * 12))
    assert r.json() == {"live": False}


def test_the_next_turn_reuses_the_plan_made_while_the_last_search_ran(monkeypatch):
    async def no_planner(*a, **kw):
        raise AssertionError("planned already")
    monkeypatch.setattr(agent, "plan_turn", no_planner)
    monkeypatch.setattr(llm, "available", lambda: True)
    main._PLANNED[main._planned_key("visitor", "لا خليها تلاجة")] = (__import__("time").time(), {
        "action": "ask", "question": "تلاجة كام قدم؟", "options": ["14", "16"], "reply": "تلاجة كام قدم؟",
        "max_price": None, "min_price": None})
    turn = main.ChatTurn(messages=[{"role": "user", "text": "غسالة"}, {"role": "user", "text": "لا خليها تلاجة"}])
    d = asyncio.run(main._chat_turn_in_market(turn, "visitor", 0))
    assert d["action"] == "ask" and d["question"] == "تلاجة كام قدم؟"


def test_the_planner_says_another_product_of_the_same_kind_word_is_a_new_request(monkeypatch):
    """mahdy 2026-12-08: the shopper doesn't notice they start a new request; the planner decides (new_request), not
    a rule on product kinds: same kind word, still a new search."""
    new = {**ADDED, "request": "غسالة اطباق", "product": {"kind": "washing machine"}, "new_request": True}
    _stream_with_steer(monkeypatch, new)
    run_id = "ce" * 12
    _, steered = _both({"run_id": run_id, "messages": [{"role": "user", "text": "غسالة توشيبا فوق اوتوماتيك"}]},
                       _steer_body(run_id))
    assert steered == {"live": False, "reason": "new"}


def test_a_question_about_a_new_request_while_searching_is_the_next_turn(monkeypatch):
    """Live 2026-12-09: "حلة ضغط 6 لتر" while dumbbells were searched: the planner asked what the pot is for, the page
    showed the question as an answer beside the running search, and the dumbbell search kept "comparing offers" for
    good. A new request, even one asked about first, stops the old search and is the next turn with this plan."""
    ask = {"action": "ask", "reply": "هتستخدمها في إيه؟", "question": "هتستخدمها في إيه؟", "options": ["للمطبخ"],
           "request": "حلة ضغط 6 لتر", "new_request": True, "max_price": None, "min_price": None}
    _stream_with_steer(monkeypatch, ask)
    run_id = "cf" * 12
    _, steered = _both({"run_id": run_id, "messages": [{"role": "user", "text": "غسالة توشيبا فوق اوتوماتيك"}]},
                       _steer_body(run_id))
    assert steered == {"live": False, "reason": "new"}
    key = next(k for k in main._PLANNED if k[1] == "11 و 13")
    assert main._planned(key[0], "11 و 13")["action"] == "ask"
    # a question for the running search itself still answers right away, the search goes on
    _stream_with_steer(monkeypatch, {**ask, "new_request": False})
    run_id = "d0" * 12
    _, steered = _both({"run_id": run_id, "messages": [{"role": "user", "text": "غسالة توشيبا فوق اوتوماتيك"}]},
                       _steer_body(run_id))
    assert steered["live"] is True and steered["answer"]["action"] == "ask"


def test_a_message_no_model_can_read_while_searching_uses_the_word_rules(monkeypatch):
    """Live 2026-12-09: "عايز حاجة أتمرن بيها في البيت" written 13 s into a dumbbell search, models busy: it waited
    for the old search to end. Another product by the word rules is the next turn now; an addition still waits."""
    async def busy(*a, **kw):
        raise llm.LLMError(details="busy (test)")
    monkeypatch.setattr(agent, "plan_turn", busy)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(main, "client_id", lambda request: None)
    steer = agent.Steer(None)
    steer.request = "دمبل 10 كيلو"
    main._STEERS["e1" * 12] = steer
    try:
        client = TestClient(main.app)

        def body(text):
            return {"run_id": "e1" * 12, "request": "دمبل 10 كيلو",
                    "messages": [{"role": "user", "text": "دمبل 10 كيلو"}, {"role": "user", "text": text}]}
        assert client.post("/api/chat/steer", json=body("عايز حاجة أتمرن بيها في البيت")).json() == {
            "live": False, "reason": "new"}
        assert client.post("/api/chat/steer", json=body("حاجة رخيصة")).json() == {"live": False}
        monkeypatch.setattr(llm, "available", lambda: False)  # no model at all: the same
        assert client.post("/api/chat/steer", json=body("حلة ضغط 6 لتر")).json() == {"live": False, "reason": "new"}
    finally:
        main._STEERS.pop("e1" * 12, None)
