"""Each store learns how its pages show the shopper's size from the LLM's reads, then its next pages are read for
that size without the LLM (app/optionlearn.py)."""
import asyncio

import pytest

from app import agent, db, llm, optionlearn


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(optionlearn, "ENABLED", True)
    yield
    db.close()


def _page(sizes: str, price=1290, title="Runner Pro Men Sneakers"):
    return f"""<html><body><main><div id="product-main"><h1 class="product-title">{title}</h1>
<div class="price-box"><span class="price current-price">EGP {price:,}</span></div>
<select name="size">{sizes}</select>
<button class="btn add-to-cart" type="button">Add to cart</button></div>
<section class="related">{'<p>more</p>' * 50}</section></main></body></html>"""


def _reads(monkeypatch, answers):
    calls = []

    async def fake_ask(prompt, step="other", **kw):
        calls.append(step)
        return {"same_product": True, "price": 1290, "currency": "EGP", "choice_needed": False, "in_stock": True,
                "option": answers.pop(0)}
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "ask_json", fake_ask)
    return calls


def _read(i, html, wanted="مقاس 43"):
    return asyncio.run(agent._read_main_price(f"https://shoes.example.com/p/{i}", html, "Runner Pro Men Sneakers",
                                              wanted=wanted))


def test_a_store_whose_menu_greys_sold_out_sizes_is_learned(monkeypatch):
    menu = '<option>42</option><option>43</option><option class="disabled">44</option>'
    calls = _reads(monkeypatch, [{"offered": True, "available": True, "price": None}] * 3)
    for i in range(3):
        assert _read(i, _page(menu)).option_ok is True
    assert calls == ["read_price"] * 3
    got = _read(3, _page(menu))  # learned: no LLM call, the listed size is in stock
    assert calls == ["read_price"] * 3 and got.option_ok is True and got.price == 1290
    gone = _read(4, _page('<option>42</option><option class="disabled">43</option>'))
    assert gone.option_ok is False and calls == ["read_price"] * 3  # greyed out: never needed the LLM


def test_a_menu_that_never_greys_anything_is_not_trusted_for_stock(monkeypatch):
    menu = '<option>42</option><option>43</option><option>44</option>'
    calls = _reads(monkeypatch, [{"offered": True, "available": True, "price": None}] * 5)
    for i in range(5):
        _read(i, _page(menu))
    assert calls == ["read_price"] * 5  # the store never showed it greys sizes: each page is read


def test_a_store_whose_pages_never_say_the_size_is_learned(monkeypatch):
    calls = _reads(monkeypatch, [{"offered": True, "available": None, "price": None}] * 4)
    menu = '<option>42</option><option>43</option>'
    for i in range(3):
        assert _read(i, _page(menu)).option_ok is None
    got = _read(3, _page(menu))
    assert calls == ["read_price"] * 3 and got.option_ok is None and got.price == 1290 and got.option == "مقاس 43"


def test_a_page_that_disagrees_sends_the_store_back_to_the_llm(monkeypatch):
    calls = _reads(monkeypatch, [{"offered": True, "available": None, "price": None}] * 3
                   + [{"offered": True, "available": True, "price": None}]
                   + [{"offered": True, "available": None, "price": None}] * 3)
    menu = '<option>42</option><option>43</option>'
    for i in range(3):
        _read(i, _page(menu))
    row = db.get_recipe("opt:silent:page:shoes.example.com")
    for _ in range(optionlearn.SPOT_CHECK - 1 - row["uses"]):  # up to just before the next spot check
        db.recipe_result("opt:silent:page:shoes.example.com", None)
    n = len(calls)
    _read(10, _page(menu))  # a spot check: the LLM reads it, and now finds the size in stock
    assert len(calls) == n + 1
    _read(11, _page(menu))
    assert len(calls) == n + 2  # not trusted any more: read by the LLM until it agrees again


def test_no_learned_shortcut_without_a_free_price(monkeypatch):
    calls = _reads(monkeypatch, [{"offered": True, "available": None, "price": None}] * 5)
    for i in range(3):
        _read(i, _page('<option>43</option>'))
    no_box = "<html><body><h1>Runner Pro Men Sneakers</h1><p>from EGP 1,290 or EGP 1,490</p>" \
             "<select><option>43</option></select>" + "<p>x</p>" * 300 + "</body></html>"
    _read(3, no_box)
    assert len(calls) == 4  # the price isn't clear without it: the LLM reads the page
