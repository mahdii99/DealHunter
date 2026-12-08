"""The owner's private /admin page: how many people visit, what they ask for, which store links they open.

Off unless ADMIN_PASSWORD is set (in Render's environment, never in the code: the repository is public). Signing in
with it gives a signed cookie for ADMIN_DAYS days; changing the password signs every browser out. Too many wrong
passwords from one visitor lock the form for a while.
"""
import calendar
import hashlib
import hmac
import os
import time

COOKIE = "dh_admin"
ADMIN_DAYS = 7
MAX_TRIES = 8          # wrong passwords per visitor per TRY_WINDOW
TRY_WINDOW = 3600
_tries: dict[str, list[float]] = {}


def enabled() -> bool:
    return bool(password())


def password() -> str:
    return os.getenv("ADMIN_PASSWORD", "")


def _key() -> bytes:
    # the password is part of the key: a new password makes every old cookie invalid
    return hashlib.sha256(f"admin|{password()}|{os.getenv('SESSION_SECRET', '')}".encode()).digest()


def make_cookie(now: float | None = None) -> str:
    exp = str(int((now or time.time()) + ADMIN_DAYS * 86400))
    return exp + "|" + hmac.new(_key(), exp.encode(), hashlib.sha256).hexdigest()


def is_admin(token: str | None) -> bool:
    if not enabled() or not token or token.count("|") != 1:
        return False
    exp, sig = token.split("|")
    good = hmac.new(_key(), exp.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, good) and exp.isdigit() and int(exp) > time.time()


def locked(client: str) -> bool:
    now = time.time()
    recent = [t for t in _tries.get(client, []) if now - t < TRY_WINDOW]
    _tries[client] = recent
    return len(recent) >= MAX_TRIES


def check(given: str, client: str) -> bool:
    """The password typed on the form. A wrong one counts towards the lock."""
    if enabled() and hmac.compare_digest(given.encode(), password().encode()):
        _tries.pop(client, None)
        return True
    if len(_tries) > 10_000:
        _tries.clear()
    _tries.setdefault(client, []).append(time.time())
    return False


# ---------- "how many more searches today" (the top number of the page) ----------
DEFAULT_WEB_PER_SEARCH = 4  # web searches per shopper search until this month has enough searches to measure it


def _days_left_in_month(now: float) -> int:
    t = time.gmtime(now)
    nxt = (t.tm_year + (t.tm_mon == 12), t.tm_mon % 12 + 1)
    start = calendar.timegm((nxt[0], nxt[1], 1, 0, 0, 0, 0, 0, 0))
    return max(1, int((start - now) // 86400) + 1)


def capacity(llm_limits: list[dict], search_limits: list[dict], by_action: list[dict],
             web_per_search: float | None, now: float | None = None) -> dict:
    """About how many more shopper searches today's free quotas can carry: the lower of what the models' daily
    requests and tokens allow (a search's average calls and tokens) and what the web search services allow today
    (their daily share, at this month's web searches per search). Gemma isn't counted: it only reads pages, a search
    can't be planned or judged on it. A model that is used up, gone, or failing all day counts 0."""
    now = now or time.time()
    s = next((r for r in by_action if r.get("action") == "search" and r.get("turns")), None)
    calls = s["calls"] / s["turns"] if s and s.get("calls") else None
    tokens = s["tokens"] / s["turns"] if s and s.get("tokens") else None
    llm, models = 0.0, []
    for r in llm_limits:
        if "gemma" in r["name"].lower() or r.get("not_offered"):
            continue
        if r.get("out_until") or r.get("failing") or (r.get("limit") and not r.get("left")):
            continue
        caps = []
        if r.get("limit") and calls:
            caps.append(r["left"] / calls)
        if r.get("token_limit") and tokens:
            caps.append((r.get("tokens_left") or 0) / tokens)
        if caps:
            n = min(caps)
            llm += n
            models.append({"name": r["name"], "searches": int(n),
                           "by": "tokens" if len(caps) > 1 and caps[1] < caps[0] else "requests"})
    per = web_per_search or DEFAULT_WEB_PER_SEARCH
    web, days, counted = 0.0, _days_left_in_month(now), False
    for r in search_limits:
        if r.get("limit") is None:
            continue  # no known limit (keyless services: limited per hour, not counted)
        counted = True
        if r.get("quota_out_until"):
            continue
        if r.get("today_allowance") is not None:
            room = max(0, r["today_allowance"] - (r.get("today") or 0))
        else:
            room = (r.get("left") or 0) / days
        web += room / (r.get("search_cost") or 1)
    web_searches = web / per
    llm_n, web_n = (int(llm) if calls or tokens else None), (int(web_searches) if counted else None)
    known = [x for x in (llm_n, web_n) if x is not None]
    return {"searches": min(known) if known else None, "llm": llm_n, "web": web_n,
            "bound": "web" if web_n is not None and (llm_n is None or web_n < llm_n) else "llm",
            "per_search": {"calls": calls, "tokens": tokens, "web": per, "web_measured": web_per_search is not None},
            "models": sorted(models, key=lambda m: -m["searches"])}
