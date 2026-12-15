"""The answer in the shopper's language: a request written in English (or sent from the site in English) gets its
reply, summary, questions, tap answers and each card's line in English. The agent's own lines are written in Egyptian
Arabic all over the search; they are put into English once, at the end, by one light model call for the whole answer
(each line is kept, so the same line costs nothing the next time). When no model answers, the Arabic stays: the
shopper still gets the answer (outside review 2026-12-15: an English request on the English site got every line in
Arabic)."""
from __future__ import annotations

import contextvars
import logging
import re

from . import llm

log = logging.getLogger("answer_lang")

ARABIC = re.compile(r"[؀-ۿ]")
_LATIN_WORD = re.compile(r"[A-Za-z]{2,}")
# everyday English words a shopper writes around a product's name ("a phone WITH a big battery UNDER 10000"): a
# product's name alone ("iphone 15 pro max") is no sign of the shopper's language
_ENGLISH = {"a", "an", "the", "i", "im", "i'm", "me", "my", "for", "with", "without", "under", "below", "less", "than",
            "over", "above", "around", "about", "between", "and", "or", "to", "in", "of", "on", "is", "are", "it",
            "want", "need", "looking", "find", "show", "get", "buy", "please", "best", "good", "great", "cheap",
            "cheapest", "cheaper", "big", "large", "small", "long", "budget", "price", "prices", "pounds", "egp", "le",
            "what", "which", "who", "where", "how", "can", "you", "any", "some", "new", "used", "gift", "kids", "men",
            "women", "girls", "boys", "my", "your", "that", "this", "these", "those", "do", "does", "should", "would",
            "max", "maximum", "up", "from", "battery", "camera", "screen", "fast", "work", "school", "home", "gaming"}

LANG: contextvars.ContextVar[str] = contextvars.ContextVar("answer_lang", default="ar")


def wants_english(text: str, page_lang: str = "") -> bool:
    """The answer goes in English: the shopper wrote no Arabic, and either the site is in English or the message
    reads as an English sentence (two or more everyday English words). Arabic words anywhere: Arabic."""
    if not text or ARABIC.search(text):
        return False
    words = [w.lower() for w in _LATIN_WORD.findall(text)]
    if not words:
        return False
    if page_lang == "en":
        return True
    return len(words) >= 3 and sum(w in _ENGLISH for w in words) >= 2


def english() -> bool:
    return LANG.get() == "en"


PLAN_LINE = ("The shopper writes in English: write every text the shopper reads (reply, understood, question, options, "
             "answer, suggestions, table) in plain, friendly English, never Arabic.\n")

_TEXT_KEYS = ("summary", "understood", "question", "answer", "ask_after", "region_note", "note")
_LIST_KEYS = ("options", "suggestions", "suggested_products", "over_budget")
_CARD_KEYS = ("note", "option", "branch")

_SEEN: dict[str, str] = {}  # Arabic line -> its English (lines repeat: the agent's fixed sentences)
_SEEN_MAX = 3000

PROMPT = """Translate each numbered text from Egyptian Arabic into short, natural English for shoppers on a price
comparison site in Egypt. Keep product names, model numbers, numbers, store names and prices exactly as they are
(write a price as "EGP 1,599"). Same meaning, nothing added or left out. Text that is already English stays as it is.
{items}
Reply JSON: {{"t": ["the English of 1", "the English of 2", ...]}} with exactly {n} items, in the same order."""


def _texts(d: dict) -> list[str]:
    out = []
    for k in _TEXT_KEYS:
        if isinstance(d.get(k), str):
            out.append(d[k])
    for k in _LIST_KEYS:
        out += [x for x in d.get(k) or [] if isinstance(x, str)]
    table = d.get("table") if isinstance(d.get("table"), dict) else {}
    out += [x for x in table.get("columns") or [] if isinstance(x, str)]
    out += [x for row in table.get("rows") or [] if isinstance(row, list) for x in row if isinstance(x, str)]
    for r in d.get("results") or []:
        if isinstance(r, dict):
            out += [r[k] for k in _CARD_KEYS if isinstance(r.get(k), str)]
    return out


def _apply(d: dict, tr) -> dict:
    """The answer with every text it shows put through tr (unchanged when tr has nothing for it)."""
    d = dict(d)
    for k in _TEXT_KEYS:
        if isinstance(d.get(k), str):
            d[k] = tr(d[k])
    for k in _LIST_KEYS:
        if isinstance(d.get(k), list):
            d[k] = [tr(x) if isinstance(x, str) else x for x in d[k]]
    if isinstance(d.get("table"), dict):
        t = dict(d["table"])
        t["columns"] = [tr(x) if isinstance(x, str) else x for x in t.get("columns") or []]
        t["rows"] = [[tr(x) if isinstance(x, str) else x for x in row] if isinstance(row, list) else row
                     for row in t.get("rows") or []]
        d["table"] = t
    if isinstance(d.get("results"), list):
        d["results"] = [{**r, **{k: tr(r[k]) for k in _CARD_KEYS if isinstance(r.get(k), str)}}
                        if isinstance(r, dict) else r for r in d["results"]]
    return d


async def to_english(d: dict, timeout: float = 8) -> dict:
    """The answer with its Arabic lines in English: one light model call for the lines not put into English before.
    The answer as it was when no model answers."""
    todo = list(dict.fromkeys(x.strip() for x in _texts(d) if ARABIC.search(x) and x.strip() not in _SEEN))
    if todo and llm.available():
        items = "\n".join(f"{i}. {x[:600]}" for i, x in enumerate(todo, 1))
        try:
            got = await llm.ask_json(PROMPT.format(items=items, n=len(todo)), timeout=timeout, prefer="bulk",
                                     step="english")
            out = got.get("t") if isinstance(got, dict) else None
            if isinstance(out, list) and len(out) == len(todo):
                if len(_SEEN) > _SEEN_MAX:
                    _SEEN.clear()
                for ar, en in zip(todo, out):
                    if isinstance(en, str) and en.strip() and not ARABIC.search(en):
                        _SEEN[ar] = en.strip()
            else:
                log.info("answer_lang: the model gave %s lines for %d", None if out is None else len(out), len(todo))
        except Exception as e:  # (llm.LLMError, a time-out) the Arabic answer still goes
            log.info("answer_lang: no English this time: %s", e)
    return _apply(d, lambda x: _SEEN.get(x.strip(), x))


def without_arabic(d: dict) -> dict:
    """A preview sent while the search runs, for a shopper reading English: its lines in English when they were put
    into English before, else left out (its offers, prices and stores show; the full answer comes in English)."""
    def tr(x: str) -> str:
        if not ARABIC.search(x):
            return x
        return _SEEN.get(x.strip(), "")
    d = _apply(d, tr)
    for k in _LIST_KEYS:
        if isinstance(d.get(k), list):
            d[k] = [x for x in d[k] if x != ""]
    if isinstance(d.get("results"), list):
        d["results"] = [{k: (None if v == "" and k in _CARD_KEYS else v) for k, v in r.items()}
                        if isinstance(r, dict) else r for r in d["results"]]
    return d


STATUS = [("بفتح صفحة", "Opening each result's store page to confirm its price and stock..."),
          ("بقارن", "Comparing the offers and leaving out the ones that don't match..."),
          ("لقيت", "Found store pages, reading their prices..."),
          ("جمعت", "Collecting prices from the stores..."),
          ("بدور", "Searching more stores...")]


def status(text: str) -> str:
    """A progress line in English: the agent's own Arabic progress lines, said in English."""
    if not ARABIC.search(text or ""):
        return text
    if (seen := _SEEN.get(text.strip())) is not None:
        return seen
    return next((en for ar, en in STATUS if ar in text), "Searching Egypt's online stores and checking prices...")
