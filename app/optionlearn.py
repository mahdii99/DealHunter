"""What each store's product pages say about the shopper's size or color, learned from the LLM's reads, so the next
pages of that store are read without it.

Why: a search with a size ("كوتشي مقاس 43", "جاكيت XL") reads every result's page for that size, and the price readers
that work without the LLM (buy box, store recipes, the learned price model) only read prices. So every such page went
to the LLM (~3,300 tokens each, up to 24 a search), and for many stores it can only answer "the page doesn't say".

Two things a store's pages are learned to do (no code per store), each kept per store and per page kind (the page
itself, or the reader service's text copy of it):
  - "silent": its pages never say whether one size is in stock (the LLM answered "available: null" page after page).
    The offer gets the same "check the size" mark the LLM's read gave it, its price read the free way.
  - "marks": its size menu greys out the sizes that are sold out (the page had a choice marked unavailable) and the
    LLM agreed with the menu: a size listed without that mark is in stock, one with it isn't.
Like store recipes (app/recipes.py): used alone only after TRUST_AFTER pages in a row agreed with the LLM, every
SPOT_CHECK-th page is still read by the LLM, and one page that disagrees sends the store back to the LLM until it
agrees again. Kept in the recipes table under "opt:<kind>:<page kind>:<domain>".
"""
import json
import logging

from . import db, trust

log = logging.getLogger("uvicorn.error")

TRUST_AFTER = 3
SPOT_CHECK = 10
ENABLED = True  # (tests turn it off unless they check it)


def _key(kind: str, url: str, html_page: bool) -> str:
    return f"opt:{kind}:{'page' if html_page else 'copy'}:{trust.domain(url)}"


def _row(key: str) -> dict | None:
    try:
        return db.get_recipe(key)
    except Exception as e:  # the database is down: the LLM reads the page
        log.warning("optionlearn: database: %s", e)
        return None


def _safe(fn, *args) -> None:
    try:
        fn(*args)
    except Exception as e:
        log.warning("optionlearn: database: %s", e)


def trusted(kind: str, url: str, html_page: bool) -> bool:
    """This store's pages of this kind are trusted to say (or not say) the option like the LLM reads them; False on
    a spot-check page (the LLM reads it, and must agree)."""
    if not ENABLED:
        return False
    key = _key(kind, url, html_page)
    row = _row(key)
    if not row or row["ok"] < TRUST_AFTER or row["fails"]:
        return False
    if (row["uses"] + 1) % SPOT_CHECK == 0:
        _safe(db.recipe_result, key, None)
        return False
    return True


def used(kind: str, url: str, html_page: bool) -> None:
    _safe(db.recipe_result, _key(kind, url, html_page), None)


def _agree(kind: str, url: str, html_page: bool, right: bool, start: bool = True) -> None:
    key = _key(kind, url, html_page)
    row = _row(key)
    if row is None:
        if right and start:
            _safe(db.save_recipe, key, json.dumps({"kind": kind}))
        return
    _safe(db.recipe_result, key, right)


def after_llm_read(url: str, html_page: bool, state: str, any_off: bool, offered, available) -> None:
    """The LLM just read this page for the shopper's option. `state`: the option in the page's own choice menu:
    "on" (listed), "off" (listed, marked unavailable), "absent" (the menu doesn't list it), "none" (no menu read).
    `any_off`: the menu marks some choice unavailable (so this store's menus do show stock)."""
    if not ENABLED or offered is False:  # (not offered: says nothing about how the store shows stock)
        return
    try:
        if state != "absent":  # (a menu without the option: the LLM may have missed it there, says nothing here)
            _agree("silent", url, html_page, available is None)
        if html_page and state in ("on", "off"):
            right = (state == "on" and available is True) or (state == "off" and available is False)
            _agree("marks", url, html_page, right, start=any_off)  # learned only on a store whose menu greys sizes
    except Exception as e:  # (learning never breaks a search)
        log.info("optionlearn: %s: %s", url[:100], e)
