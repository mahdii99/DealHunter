"""A small learned judge: whether a candidate offer fits the shopper's request, learned from the LLM judge's verdicts.

Why: after understanding the request, judging the candidates is the biggest LLM cost of a search (one or two calls of
~5,000 tokens each). The owner wants the LLM kept for understanding the shopper, and the rest learned.

How (the same way as the price reader, app/pricemodel.py):
  1. Every LLM judge call is a lesson: each candidate it saw is saved with its verdict (fits or not) and the request it
     was judged for (table judge_examples). The raw facts are saved, not just numbers, so better features can be
     learned from the same lessons later.
  2. Each candidate is described by plain facts that hold for any product and any store (no rule per product): how
     much of the request its title names, the model number, another model or size than asked, an accessory word, a
     used / copy / price-list mark, its price against the other candidates', the shop's trust...
  3. A small model (logistic regression, weights in app/judge_model.json) is trained on them twice a week
     (scripts/train_judge_model.py, tested on requests it never saw).
  4. SHADOW first: it judges beside the LLM on every search without changing anything, and each answer says how often
     the two agreed (the live check prints it). Only the cases where it is sure and almost never disagrees with the
     LLM may later be decided by it alone.
"""
import hashlib
import json
import logging
import math
import os
import re
import time

log = logging.getLogger("uvicorn.error")

WEIGHTS_FILE = os.path.join(os.path.dirname(__file__), "judge_model.json")
SURE = 0.9          # a prediction this far from undecided (p >= SURE or p <= 1 - SURE) counts as sure
ENABLED = True      # (tests turn it off unless they check it)
MAX_PER_REQUEST = 60

_weights = None
_USED = re.compile(r"\bused\b|refurb|renewed|open.?box|مستعمل|مجدد|استعمال|كسر زيرو", re.I)
_COPY = re.compile(r"\bcopy\b|replica|first copy|master|high copy|inspired|dupe|كوبي|تقليد|هاي كوبي|ماستر", re.I)
_LIST_PAGE = re.compile(r"سعر\s*و?\s*مواصفات|مواصفات\s*و?\s*سعر|price in egypt|prices? list|/blog/|/buying-guides?/|"
                        r"\bvs\.?\b|مقارنة|review", re.I)
_INSTALL = re.compile(r"install|/month|شهري|قسط|مقدم", re.I)


def _load():
    global _weights
    if _weights is None:
        try:
            with open(WEIGHTS_FILE, encoding="utf-8") as f:
                _weights = json.load(f)
        except (OSError, ValueError):
            _weights = {}
    return _weights


_UNIT = re.compile(r"(\d)\s+(gb|tb|inch|kg|ml|mah|hp|ft|w|l|g)\b")


def _words(text: str) -> set[str]:
    from .utils import normalize
    text = _UNIT.sub(r"\1\2", normalize(text or "").lower())  # "256 gb" and "256GB" are one word
    return {w for w in re.split(r"[^a-z0-9؀-ۿ]+", text) if len(w) > 1}


def facts(cand: dict, ctx: dict) -> dict[str, float]:
    """The facts of one candidate for one request, as numbers. `cand`: store, trusted, trust, condition, price,
    discount, title, link. `ctx`: raw (the shopper's words), request (the planner's), requirements, avoid, codes,
    suggested, median (the candidates' middle price), n (how many candidates)."""
    from . import agent, query
    title = cand.get("title") or ""
    link = cand.get("link") or ""
    raw = ctx.get("raw") or ""
    eng = query.english_words(raw)
    have = _words(title + " " + link.replace("-", " ").replace("_", " "))
    asked = _words(raw) | _words(ctx.get("request") or "")
    eng_words = _words(eng)
    req = _words(" ".join(ctx.get("requirements") or []))
    f: dict[str, float] = {}
    f["asked_share"] = len(asked & have) / len(asked) if asked else 0.0
    f["eng_share"] = len(eng_words & have) / len(eng_words) if eng_words else 0.0
    f["no_eng"] = 0.0 if eng_words else 1.0
    f["req_share"] = len(req & have) / len(req) if req else 0.0
    best = 0.0
    for s in ctx.get("suggested") or []:
        sw = _words(re.sub(r"\([^)]*\)", "", str(s)))
        if sw:
            best = max(best, len(sw & have) / len(sw))
    f["suggested_share"] = best
    codes = [str(c) for c in ctx.get("codes") or []]
    probe = type("P", (), {"title": title, "url": link})()
    f["code_hit"] = 1.0 if codes and agent._names_code(probe, codes) else 0.0
    f["other_model"] = 1.0 if eng and query.other_variant(title, eng, codes_only=True) else 0.0
    f["other_size"] = 1.0 if eng and agent._size_off(title, eng) else 0.0
    brands_asked = {w for w in eng_words if w in query.BRANDS}
    brands_title = {w for w in have if w in query.BRANDS}
    f["brand_hit"] = 1.0 if brands_asked and brands_asked & brands_title else 0.0
    f["brand_other"] = 1.0 if brands_asked and brands_title and not brands_asked & brands_title else 0.0
    f["accessory"] = 1.0 if query.is_accessory(title) and not query.wants_accessory(eng) else 0.0
    f["used"] = 1.0 if _USED.search(title) or (cand.get("condition") or "") not in ("", "new") else 0.0
    f["copy"] = 1.0 if _COPY.search(title) else 0.0
    f["list_page"] = 1.0 if _LIST_PAGE.search(title + " " + link) else 0.0
    f["installment"] = 1.0 if _INSTALL.search(title) else 0.0
    avoid = _words(" ".join(ctx.get("avoid") or []))
    f["avoid_hit"] = 1.0 if avoid & have else 0.0
    price, median = float(cand.get("price") or 0), float(ctx.get("median") or 0)
    ratio = price / median if price > 0 and median > 0 else 1.0
    f["price_ratio"] = math.log(max(ratio, 1e-3))
    f["far_below"] = 1.0 if ratio < 0.35 else 0.0
    f["far_above"] = 1.0 if ratio > 3 else 0.0
    trust = cand.get("trust")
    f["trusted"] = 1.0 if cand.get("trusted") else 0.0
    f["trust"] = (float(trust) / 100) if isinstance(trust, (int, float)) else 0.5
    f["trust_unknown"] = 0.0 if isinstance(trust, (int, float)) or cand.get("trusted") else 1.0
    f["discount"] = min(float(cand.get("discount") or 0), 90) / 100
    f["title_len"] = math.log1p(len(title))
    f["pool"] = math.log1p(float(ctx.get("n") or 0))
    # the kind of product: the request's kinds (its words, the planner's request and picks) against the title's
    kinds_req = query.kinds_in(eng) | query.kinds_in(query.english_words(ctx.get("request") or ""))
    for s in ctx.get("suggested") or []:
        kinds_req |= query.kinds_in(query.english_words(str(s)))
    kinds_have = query.kinds_in(query.english_words(title) + " " + title.lower())
    f["kind_hit"] = 1.0 if kinds_req & kinds_have else 0.0
    f["kind_other"] = 1.0 if kinds_req and kinds_have and not kinds_req & kinds_have else 0.0
    f["kind_unsaid"] = 1.0 if kinds_req and not kinds_have else 0.0
    # the numbers the request names (sizes, models, capacities): how many the title shows, and another one in place
    nums_req = {w for w in asked | eng_words if any(c.isdigit() for c in w) and len(w) <= 12}
    nums_have = {w for w in have if any(c.isdigit() for c in w)}
    f["nums_share"] = len(nums_req & nums_have) / len(nums_req) if nums_req else 1.0
    f["nums_none"] = 0.0 if nums_req else 1.0
    f["sug_best_hit"] = 1.0 if best >= 0.99 else 0.0
    return f


def score(f: dict, w: dict) -> float:
    """The chance the candidate fits: the learned trees' sum (weights "_trees"), else the logistic weights."""
    if trees := w.get("_trees"):
        z = w.get("_base", 0.0) + w.get("_rate", 0.1) * sum(_tree(t, f) for t in trees)
    else:
        z = w.get("bias", 0.0) + sum(w.get(k, 0.0) * x for k, x in f.items())
    return 1 / (1 + math.exp(-max(-30, min(30, z))))


def _tree(t: list, f: dict) -> float:
    """One small regression tree as a flat list of nodes: [feature, threshold, left, right] or [value]."""
    i = 0
    while len(node := t[i]) == 4:
        i = node[2] if f.get(node[0], 0.0) <= node[1] else node[3]
    return node[0]


def cut_no(f: dict) -> bool:
    """The small judge is sure enough that this candidate doesn't fit to leave it out of the LLM judge's list: only
    below the trained "_no_cut" (chosen on requests it never saw so that it almost never drops an offer the LLM kept)."""
    w = _load()
    if not ENABLED or not w or not isinstance(w.get("_no_cut"), (int, float)):
        return False
    return score(f, w) <= w["_no_cut"]


def cand_of(p, slug: str, price: float) -> dict:
    return {"store": p.store, "trusted": bool(p.trusted), "trust": p.trust_score, "condition": p.condition or "",
            "price": price, "discount": p.discount_pct or 0, "title": (p.title or "")[:200], "link": slug[:120]}


def context(raw: str, plan: dict, codes: list, prices: list[float]) -> dict:
    ps = sorted(x for x in prices if x and x > 0)
    return {"raw": raw[:300], "request": str(plan.get("request") or "")[:300],
            "requirements": [str(x)[:100] for x in (plan.get("requirements") or [])][:10],
            "avoid": [str(x)[:100] for x in (plan.get("avoid") or [])][:10],
            "codes": [str(x)[:40] for x in (codes or [])][:10],
            "suggested": [str(x)[:100] for x in (plan.get("suggested_products") or [])][:10],
            "median": ps[len(ps) // 2] if ps else 0, "n": len(prices)}


def shadow(cands: list[dict], ctx: dict, fits: list[bool]) -> dict | None:
    """The small judge beside the LLM's verdicts on one call: how often they agree. None without weights."""
    w = _load()
    if not ENABLED or not w or not cands:
        return None
    agree = sure = sure_agree = said_no_wrong = 0
    for cand, fit in zip(cands, fits):
        try:
            p = score(facts(cand, ctx), w)
        except Exception as e:  # (the shadow never breaks a search)
            log.info("judgemodel: %s", e)
            return None
        agree += (p >= 0.5) == fit
        if p >= SURE or p <= 1 - SURE:
            sure += 1
            sure_agree += (p >= 0.5) == fit
            said_no_wrong += p <= 1 - SURE and fit  # it would have dropped an offer the LLM kept
    return {"n": len(cands), "agree": agree, "sure": sure, "sure_agree": sure_agree, "sure_no_but_fit": said_no_wrong}


def remember(cands: list[dict], ctx: dict, fits: list[bool], sures: list[bool], model: str) -> None:
    """The LLM judge's verdicts on one call become lessons (a request's first MAX_PER_REQUEST candidates)."""
    if not ENABLED or not cands:
        return
    from . import db
    rkey = hashlib.sha1(json.dumps([ctx.get("raw"), ctx.get("request")], ensure_ascii=False).encode()).hexdigest()[:16]
    now = time.time()
    rows = []
    for cand, fit, sure in list(zip(cands, fits, sures))[:MAX_PER_REQUEST]:
        key = hashlib.sha1(f"{rkey}|{cand.get('store')}|{cand.get('link')}|{cand.get('title')}".encode()).hexdigest()
        rows.append((key, rkey, json.dumps(cand, ensure_ascii=False), json.dumps(ctx, ensure_ascii=False),
                     1 if fit else 0, 1 if sure else 0, model[:80], now))
    try:
        db.save_judge_examples(rows)
    except Exception as e:  # (learning never breaks a search)
        log.info("judgemodel: saving lessons failed: %s", e)
