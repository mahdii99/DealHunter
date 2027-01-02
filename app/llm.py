"""LLM client, free tiers only.

Tries, in order, until one answers:
  1. Google Gemini (GEMINI_API_KEY, https://aistudio.google.com/apikey), several models
  2. Groq (GROQ_API_KEY, https://console.groq.com/keys), optional backup
  (and the other OpenAI-style free tiers in COMPAT; Gemma models come free with the Gemini key, with a much bigger
  daily quota than the Gemini models themselves, so bulk work goes there)
Each model's calls are counted per day (saved in the database: a restart doesn't forget them). Background work (the
deals list, reading new titles, learning store pages) stops at BACKGROUND_SHARE of a model's free daily requests, so
shoppers' searches always find quota left.
A model that is busy (429/5xx) or times out is skipped for a few minutes (longer each time it keeps timing out); one whose free DAILY quota is used up is
skipped until the quota resets (midnight US Pacific time). The last model that worked is tried first.
Both are saved to debug/llm_state.json, so a server restart (--reload) doesn't retry dead models again.
"""
import asyncio
import contextvars
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from . import problems

RETRY_STATUS = {429, 500, 502, 503, 504}
log = logging.getLogger("uvicorn.error")
TOTAL_BUDGET = float(os.getenv("LLM_BUDGET_SECONDS", "25"))  # give up and use the simple fallback after this
ONLY_SECONDS = 60  # a model comparison call (only()) waits this long


_TEMPERATURE: contextvars.ContextVar = contextvars.ContextVar("temperature", default=0.0)  # set per ask_json call
# How long a reasoning model (Groq's gpt-oss) thinks before it answers. Its thinking is output tokens on the same
# per-minute (8K) and daily (200K) limits as the answer; copying a page's names and prices or picking words needs
# little of it, so those steps think "low". Planning and judging decide what the shopper sees: provider default.
_EFFORT: contextvars.ContextVar = contextvars.ContextVar("reasoning_effort", default=None)
DEEP_STEPS = {"plan", "plan_market", "judge", "check", "widen"}
# Live searches first: the free models' per-minute limits are shared by everything. Work nobody is waiting for (the
# deals list, reading new titles, checking followed products, learning a store's page) waits while a shopper's search
# is running, so twice a day the cron jobs don't make shoppers' searches slow or empty (live test 2026-11-24).
_LIVE = 0
_BACKGROUND: contextvars.ContextVar = contextvars.ContextVar("llm_background", default=False)
# A photo sent with the prompt (ask_image_json): (mime type, base64 text). Only models that see pictures are asked.
_IMAGE: contextvars.ContextVar = contextvars.ContextVar("llm_image", default=None)
# One model only (provider, model), for the owner's model comparison (main /api/cron/plan-compare): every call in
# this task goes to that model, with a longer time limit, and nothing else is tried.
_ONLY: contextvars.ContextVar = contextvars.ContextVar("llm_only", default=None)


def only(provider: str, model: str) -> contextvars.Token:
    """Sends this task's LLM calls to one model (undo with only_end(token))."""
    return _ONLY.set((provider, model))


def only_end(token: contextvars.Token) -> None:
    _ONLY.reset(token)
# Model names that take a picture with the prompt, on the OpenAI-style providers (each lists dozens of models and
# says nothing of what they read; Groq's picture models change often: llama-4-scout, then qwen3.8, docs 2026-12).
# Every Gemini flash model and the bigger Gemma models see pictures too.
VISION_NAMES = re.compile(r"llama-4|vision|[-/]vl\b|-vl-|qwen3\.[5-9]|muse|pixtral|mistral-small|mistral-medium|gemma-3")
BACKGROUND_WAIT = 90  # seconds a background call waits at most for the live searches to end


class _Live:
    def __enter__(self):
        global _LIVE
        _LIVE += 1

    def __exit__(self, *exc):
        global _LIVE
        _LIVE -= 1


def live() -> _Live:
    """`with llm.live():` around a shopper's search: background LLM work waits meanwhile."""
    return _Live()


def background() -> contextvars.Token:
    """Marks this task's LLM calls (and the tasks it starts) as background work; undo with background_end(token)."""
    return _BACKGROUND.set(True)


def background_end(token: contextvars.Token) -> None:
    _BACKGROUND.reset(token)


def in_background() -> bool:
    return bool(_BACKGROUND.get())


def live_searches() -> int:
    return _LIVE


SHOPPER_FIRST_WAIT = 90  # seconds background work waits at most, before each piece of CPU work, for live searches


async def shopper_first() -> None:
    """Background work (cron jobs: price pages, deals, store prices, followed products, learning a store) waits here
    while a shopper's search runs. The free server has a tenth of a CPU: a job parsing store pages at the same time
    took most of it, and the shopper's search waited frozen (live 2026-12-10: 21-35 s of a 43-50 s search frozen by
    the CPU quota with only 4-6 CPU-s used)."""
    if not _BACKGROUND.get():
        return
    waited = 0.0
    while _LIVE > 0 and waited < SHOPPER_FIRST_WAIT:
        await asyncio.sleep(0.5)
        waited += 0.5
    while time.monotonic() - LOOP_LATE["at"] < LATE_REST and waited < SHOPPER_FIRST_WAIT + LATE_WAIT:
        await asyncio.sleep(0.5)
        waited += 0.5
    await memory_room()


# When the event loop last ran late (main._watch_event_loop): background work starts no new page for LATE_REST seconds
# after it, LATE_WAIT at most, so the requests that waited are answered first. On 2027-01-02 11:05 UTC a page of 40
# pictures came while the deals' pages were being checked, and Render's health check waited over 5 s: restarted.
LOOP_LATE = {"at": -1e9}
LATE_REST = 3
LATE_WAIT = 20


MEMORY_SOFT_MB = float(os.getenv("MEMORY_SOFT_MB", "400"))  # the free server has 512 MB: background work waits above
MEMORY_WAIT = 120  # seconds a piece of background work waits at most for memory to come back
_MEM_NOTE = {"at": 0.0}


async def memory_room() -> None:
    """Background work waits here while the server is near its memory limit: what's already running finishes and
    gives its memory back before the next page is opened or read (Render: "exceeded its memory limit", the
    instance restarted, 2026-12-22). Never longer than MEMORY_WAIT: then it goes on."""
    from .utils import give_back_memory, rss_mb
    if not MEMORY_SOFT_MB or rss_mb() < MEMORY_SOFT_MB:
        return
    t = time.monotonic()
    await asyncio.get_running_loop().run_in_executor(None, give_back_memory)
    while (mb := rss_mb()) >= MEMORY_SOFT_MB and time.monotonic() - t < MEMORY_WAIT:
        await asyncio.sleep(1)
    if time.time() - _MEM_NOTE["at"] > 60:
        _MEM_NOTE["at"] = time.time()
        log.warning("background work waited %.0f s for memory (%.0f MB now, soft limit %.0f MB)",
                    time.monotonic() - t, mb, MEMORY_SOFT_MB)


BUSY_TEXT = "الموديلات المجانية مشغولة دلوقتي"


class LLMError(Exception):
    """No model answered. str(e) is safe to show a shopper; e.details (which models failed, how) is for the log."""
    def __init__(self, message: str = BUSY_TEXT, details: str = ""):
        super().__init__(message)
        self.details = details


_USAGE: contextvars.ContextVar = contextvars.ContextVar("llm_usage", default=None)
_IDLE_USAGE = {"calls": 0, "tokens": 0, "by_step": {}}  # calls made outside any search (tests, scripts)


def usage() -> dict:
    """LLM use of the current search (its own count: searches running at the same time don't mix)."""
    return _USAGE.get() or _IDLE_USAGE


class _UsageView:
    """llm.USAGE["calls"] reads the current search's count (kept for older callers)."""
    def __getitem__(self, key):
        return usage()[key]

    def get(self, key, default=None):
        return usage().get(key, default)


USAGE = _UsageView()


def reset_usage() -> None:
    """A new count for this search. Tasks it starts later share it (they copy the context, not the dict)."""
    _USAGE.set({"calls": 0, "tokens": 0, "by_step": {}})


def _failed(step: str, model: str, why: str) -> None:
    """A model that didn't answer this step, kept with the search's count: a slow step can be traced to its models
    (the live search check prints them)."""
    s = usage()["by_step"].setdefault(step, {"calls": 0, "tokens": 0})
    fails = s.setdefault("fails", {})
    key = f"{model}: {why}"
    fails[key] = fails.get(key, 0) + 1


def _fail(provider: str, model: str, why: str) -> None:
    """A request to this model that brought no answer (timeout, 429, 503, bad reply...), counted per day for the
    owner's /admin page and saved with the day's calls: a model that fails every time (Gemma timing out all day,
    live 2026-12-07) must not look "working" just because its daily count is 0."""
    day = quota_day(model)
    _load_day(day)
    if provider:
        _PROVIDER[model] = provider
    why = why[:18]
    for book in (_FAILS, _FAILS_UNSAVED):
        got = book.setdefault((day, model), {})
        got[why] = got.get(why, 0) + 1
    if len(_FAILS) > 500:
        _FAILS.clear()
    if PERSIST and time.time() - _last_flush[0] >= FLUSH_EVERY:
        _last_flush[0] = time.time()
        threading.Thread(target=flush_usage, daemon=True).start()


def fails_today(model: str) -> dict[str, int]:
    """{why: n} of today's failed requests to this model."""
    _load_day(quota_day(model))
    return dict(_FAILS.get((quota_day(model), model)) or {})


def used_tokens(provider: str, r: httpx.Response) -> tuple[int, int]:
    """(tokens this answer counts on the free limits, prompt tokens the provider had cached). Groq doesn't count
    cached prompt tokens on its limits (console.groq.com/docs/prompt-caching, gpt-oss models, 2026-12): our prompts
    put their long fixed instructions first and the shopper's words last, so most of a plan or a judge call is cached
    from the previous search and only the rest is counted here (as it is by Groq)."""
    try:
        data = r.json()
    except ValueError:
        return 0, 0
    if not isinstance(data, dict):
        return 0, 0
    if provider == "gemini":
        meta = data.get("usageMetadata") or {}
        # (Gemini's free limits count requests, cached or not: the whole total counts here. The prompt tokens Gemini
        # found in its implicit cache are reported too: on a paid plan they cost a fraction of the others, so the
        # live check and /admin show how much of each step the fixed instructions first already save)
        return int(meta.get("totalTokenCount") or 0), int(meta.get("cachedContentTokenCount") or 0)
    u = data.get("usage") or {}
    total = int(u.get("total_tokens") or 0)
    cached = int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    if provider != "groq":  # other providers count the whole prompt on their limits
        return total, cached
    return max(0, total - cached), cached


def _count(provider: str, r: httpx.Response, step: str, model: str = "") -> None:
    u, cached = used_tokens(provider, r)
    now = usage()
    now["calls"] += 1
    now["tokens"] += u
    now["cached"] = now.get("cached", 0) + cached
    s = now["by_step"].setdefault(step, {"calls": 0, "tokens": 0})
    s["calls"] += 1
    s["tokens"] += u
    if cached:
        s["cached"] = s.get("cached", 0) + cached
    if model:
        s["model"] = model  # which model answered this step last (e.g. who judged)
        _tally(provider, model, step, u)
        _note_reported(provider, model, r)


def last_model() -> str:
    return _LAST_GOOD[0] if _LAST_GOOD else "?"


def available() -> bool:
    return bool(os.getenv("GEMINI_API_KEY") or any(_configured(p) for p in COMPAT))


# Gemma (open models, free on the same Gemini key): ~14,400 requests a day each, against 20-500 for the Gemini
# models (free limits as of 2026-11). Slower and weaker than Gemini Flash, so they read pages and titles; planning
# and judging keep using the strong models. They don't take JSON mode or a thinking setting.
GEMMA_BACKGROUND_TIMEOUT = 30  # seconds a Gemma answer may take in background work (no one waits; a page read
                               # takes it ~19 s even without thinking, live 2026-12-08, against 10 s for shoppers)
GEMMA_MIN_SIZE = 12  # billions of parameters: the small Gemma models get product names and prices wrong

# lite first: it answers in ~3s; the full flash model often times out on the free tier (mahdy's check, 2026-11-10)
GEMINI_PREFERRED = ("gemini-flash-lite-latest", "gemini-flash-latest")
GEMINI_MODELS = 5  # Gemini models asked (lite and newest first), besides Gemma
# (each Groq model has its own per-minute and daily limits; llama-4-scout and llama-3.1-8b have the biggest ones,
# so page reading spreads over them while gpt-oss-120b is kept for planning and judging)
GROQ_PREFERRED = ("openai/gpt-oss-120b", "llama-3.3-70b-versatile", "openai/gpt-oss-20b",
                  "meta-llama/llama-4-scout-17b-16e-instruct", "qwen/qwen3-32b", "llama-3.1-8b-instant",
                  "meta-llama/llama-4-maverick-17b-128e-instruct")
FAST_BULK = ("groq", "cerebras", "cloudflare", "zai")  # answer in ~1-3 s: page reading goes here first, spread over their models
# Other free tiers with the same (OpenAI-style) API. Each one added = more requests per minute/day for free.
# provider -> (base url, key in .env, preferred models; the rest are discovered from the provider's list)
COMPAT = {
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", GROQ_PREFERRED),
    "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY",
                ("mistral-small-latest", "mistral-medium-latest", "mistral-large-latest")),
    "cloudflare": ("https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/v1", "CLOUDFLARE_API_KEY",
                   ("@cf/openai/gpt-oss-120b", "@cf/meta/llama-3.3-70b-instruct-fp8-fast")),
    # (@cf/qwen/qwen3-30b-a3b-fp8 left out: Cloudflare retired it on 2026-11-20, AI models check 2026-12-19)
    "nvidia": ("https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY",
               ("openai/gpt-oss-120b", "meta/llama-3.3-70b-instruct", "qwen/qwen3-next-80b-a3b-instruct",
                "deepseek-ai/deepseek-v3.1")),
    # only free models (50/day); "openrouter/free" lets OpenRouter route to whichever free model is up
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", ("openrouter/free",)),
    "cerebras": ("https://api.cerebras.ai/v1", "CEREBRAS_API_KEY", ("gpt-oss-120b", "llama-3.3-70b", "qwen-3-32b")),
    # Z.ai's GLM Flash models: free with an e-mail sign-up, no card (z.ai, ~1,000 requests a day, ~1 a second)
    "zai": ("https://api.z.ai/api/paas/v4", "ZAI_API_KEY", ("glm-4.7-flash", "glm-4.5-flash")),
}


def _base(provider: str) -> str:
    return COMPAT[provider][0].replace("{CLOUDFLARE_ACCOUNT_ID}", os.getenv("CLOUDFLARE_ACCOUNT_ID", ""))


def _configured(provider: str) -> bool:
    return bool(os.getenv(COMPAT[provider][1])) and (provider != "cloudflare" or bool(os.getenv("CLOUDFLARE_ACCOUNT_ID")))
_MODEL_CACHE: dict[str, tuple[float, list[str]]] = {}
_COOLDOWN: dict[str, float] = {}  # model -> time until which we skip it (it was busy / timed out)
_LAST_GOOD: list[str] = []        # the model that answered last time is tried first
_SLOW_COUNT: dict[str, int] = {}  # model -> timeouts in a row
_SLOW_AT: dict[str, float] = {}   # model -> when it last timed out (an old streak starts over)
# Models resting only because they were slow or failed oddly (timeout, network error, cut off): they still CAN answer,
# just not first. They go last in the queue, but they never make a request say "every model is busy" (live 2026-12-01:
# shoppers got the busy answer while every model had most of its free quota left, because one search's slow or
# hedged-away calls put model after model to rest for minutes). Only a provider's own "no" (429/503, used-up daily
# quota, not allowed, retired) is a hard rest.
_SOFT: set[str] = set()
COOLDOWN_SECONDS = 180   # timed out (busy right now, or the prompt was big): try others for a few minutes
GONE_SECONDS = 30 * 86400  # 410: the provider retired the model
UNPAID_SECONDS = 1800   # 402 (no active plan on the key): ask again after this
BUSY_SECONDS = 60        # 429 per-minute limit / 503 overloaded: usually fine again within a minute
SLOW_MAX = 900          # a model that keeps timing out rests longer each time (3, 6, 12 min), up to 15 min
SLOW_FORGET = 3600      # a timeout this long after the last one starts a new streak
HEDGE_MIN = 4           # a model that hasn't answered after this long (or 40% of its timeout): ask the next one too,
HEDGE_SHARE = 0.4       # and take whichever answers first, so one slow model can't use up the whole budget
MAX_PARALLEL = 3        # at most this many models asked at once for one call
HEDGE_TOKENS = 3000     # a prompt bigger than this isn't hedged to a model with a daily token limit
# A hedge (a second model asked while the first is still answering) is only worth it when someone is waiting, and
# the loser's request still counts on its provider's quota even when we cancel it. So background work (deals, the
# price list, nightly checks) never hedges, and a hedge never goes to a model with a small free daily quota
# (gemini flash 20/day, flash-lite 500/day, openrouter 50/day): those are kept for the calls that need them, and
# are still asked when the models before them fail.
SCARCE_DAILY = 100  # (flash 20, OpenRouter 50; the flash-lite models have ~500 each and may be hedged to: a plan
                   # whose hedges skipped every Gemini model ran out of time on slow ones, live 2026-12-10)
STRONG_WAIT = 15         # the judge waits up to this for a strong model to free up before using a weaker one (planning: 3 s)
STATE_FILE = Path(__file__).resolve().parent.parent / "debug" / "llm_state.json"


def _load_state() -> None:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    now = time.time()
    _COOLDOWN.update({m: t for m, t in data.get("cooldown", {}).items() if isinstance(t, (int, float)) and t > now})
    _SOFT.update(m for m in data.get("soft", []) if isinstance(m, str) and m in _COOLDOWN)
    if isinstance(data.get("last_good"), str):
        _LAST_GOOD[:] = [data["last_good"]]


def _save_state() -> None:
    now = time.time()
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps({"cooldown": {m: t for m, t in _COOLDOWN.items() if t > now},
                                          "soft": sorted(m for m in _SOFT if _COOLDOWN.get(m, 0) > now),
                                          "last_good": last_model() if _LAST_GOOD else None}), encoding="utf-8")
    except OSError:
        pass


# ---------- daily budget ----------
# Free requests per day (RPD) of each model, from the providers' free-tier pages (2026-11). The first matching
# (provider, part of the model name) wins; a model not listed has no known daily count (it rests when it says so).
# "*" counts every model of that provider together (OpenRouter: 50 free requests a day per account).
DAILY_LIMITS = [
    ("gemini", "gemma", 14400), ("gemini", "flash-lite", 500), ("gemini", "flash", 20),
    ("groq", "", 1000),  # (Groq dropped llama-3.1-8b's 14,400/day: its free models are gpt-oss and qwen now)
    ("openrouter", "*", 50),
]
# Free tokens per day: Groq's real daily cap (200K a model on its free plan, console.groq.com/docs/rate-limits,
# 2026-12-08). A search spends ~16,600 tokens, so a Groq model carries ~12 searches a day: far fewer than its 1,000
# requests suggest (the /admin page showed "10 of 1,000 used" while the day's tokens were nearly gone).
DAILY_TOKENS = [("groq", "", 200_000)]
FAILING_AFTER = 3  # failed requests today, with no answer at all, after which /admin says "trying and failing"
BACKGROUND_SHARE = float(os.getenv("LLM_BACKGROUND_SHARE", "0.4"))  # the rest of each daily quota is kept for shoppers
# Page reads (a size check reads up to 24 pages a search) may use only this share of a model's day: the rest is kept
# for planning searches and judging offers, which a shopper's answer can't do without (live 2026-12-10: shoe searches'
# size checks spent 11-16 Gemini flash-lite requests each while Gemma was overloaded, out of its 500 a day)
BULK_SHARE = float(os.getenv("LLM_BULK_SHARE", "0.5"))
PERSIST = True        # save the day's counts in the database (off in tests)
FLUSH_EVERY = 30      # seconds between saves
_DAY: dict[tuple[str, str, str], list[int]] = {}    # (day, model, step) -> [calls, tokens], today's (and the db's)
_UNSAVED: dict[tuple[str, str, str], list[int]] = {}
_FAILS: dict[tuple[str, str], dict[str, int]] = {}  # (day, model) -> {why: failed requests}, saved as step "!why"
_FAILS_UNSAVED: dict[tuple[str, str], dict[str, int]] = {}
FAIL_STEP = "!"
_PROVIDER: dict[str, str] = {}  # model -> provider, for the limits and /admin
_loaded_days: set[str] = set()
_last_flush = [0.0]


def quota_day(model: str = "") -> str:
    """The free-quota day a call counts on: it starts at midnight US Pacific (08:00 UTC), Cloudflare's at 00:00 UTC."""
    shift = 0 if model.startswith("@cf/") else 8
    return (datetime.now(timezone.utc) - timedelta(hours=shift)).strftime("%Y-%m-%d")


def _limit_entry(provider: str, model: str) -> tuple[str, str, int] | None:
    """The DAILY_LIMITS line this model counts on (the first that matches), or None."""
    name = model.lower()
    for prov, part, rpd in DAILY_LIMITS:
        if prov == provider and (part == "*" or part in name):
            return prov, part, rpd
    return None


def daily_tokens(provider: str, model: str) -> int | None:
    """Free tokens a day of this model, or None when not known (or none)."""
    name = model.lower()
    return next((n for prov, part, n in DAILY_TOKENS if prov == provider and part in name), None)


def daily_limit(provider: str, model: str) -> tuple[str, int] | None:
    """(what is counted: the model or 'provider:*', its free requests a day), or None when not known."""
    if not (entry := _limit_entry(provider, model)):
        return None
    return (f"{provider}:*" if entry[1] == "*" else model), entry[2]


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _load_day(day: str) -> None:
    """Today's counts saved before a restart (Render's free service sleeps and restarts often)."""
    if day in _loaded_days or not PERSIST:
        return
    _loaded_days.add(day)
    if _on_event_loop():  # the database can be slow: never wait for it on the event loop (the server stops answering)
        threading.Thread(target=_load_day_now, args=(day,), daemon=True).start()
        return
    _load_day_now(day)


def _load_day_now(day: str) -> None:
    try:
        from . import db
        for row in db.llm_usage_day(day):
            if row["step"].startswith(FAIL_STEP):  # failed requests, not calls of the quota
                got = _FAILS.setdefault((day, row["model"]), {})
                why = row["step"][len(FAIL_STEP):]
                got[why] = got.get(why, 0) + row["calls"]
                if row.get("provider"):
                    _PROVIDER.setdefault(row["model"], row["provider"])
                continue
            key = (day, row["model"], row["step"])
            got = _DAY.setdefault(key, [0, 0])
            got[0] += row["calls"]
            got[1] += row["tokens"]
            if row.get("provider"):
                _PROVIDER[row["model"]] = row["provider"]
    except Exception as e:  # database down: count from zero, the providers' own 429s still stop us
        log.warning("llm usage: could not load %s: %s", day, e)


def calls_today(provider: str, model: str) -> tuple[int, int | None]:
    """(requests used today, free requests a day or None) for what this model's daily limit counts."""
    day = quota_day(model)
    _load_day(day)
    lim = daily_limit(provider, model)
    if lim and lim[0].endswith(":*"):
        used = sum(v[0] for (d, m, _), v in _DAY.items() if d == day and _PROVIDER.get(m) == provider)
    else:
        used = sum(v[0] for (d, m, _), v in _DAY.items() if d == day and m == model)
    return used, (lim[1] if lim else None)


def scarce(provider: str, model: str) -> bool:
    """A model with a small free daily quota (SCARCE_DAILY): never asked only as a hedge."""
    return (entry := _limit_entry(provider, model)) is not None and entry[2] < SCARCE_DAILY


def over_budget(provider: str, model: str, background: bool, bulk: bool = False) -> bool:
    """True when this call should skip the model: its free daily requests are used up, or (background work) the
    share kept for shoppers is all that's left, or (bulk work: reading pages) the share kept for understanding
    requests and judging offers. What the provider itself said wins over our own count."""
    used, rpd = real_use(provider, model)
    if used is None:
        return True  # the provider said it's used up
    share = min(BACKGROUND_SHARE if background else 1.0, BULK_SHARE if bulk else 1.0)
    # Groq's free daily TOKENS run out long before its requests (200K a model ~ a dozen searches): background work
    # stops at its share of them too, and nobody asks a model whose tokens are gone (it only answers 429 all day)
    if (tpd := daily_tokens(provider, model)) and tokens_today(model) >= tpd * share - TOKENS_MARGIN:
        return True
    if rpd is None:
        return False
    return used >= rpd * share


TOKENS_MARGIN = 3000  # a call's own tokens: a model this close to its daily token limit can't take one more


def tokens_today(model: str) -> int:
    """Tokens this model used today on its free limits (cached prompt tokens not counted, see used_tokens)."""
    day = quota_day(model)
    _load_day(day)
    return sum(v[1] for (d, m, _), v in _DAY.items() if d == day and m == model)


def real_use(provider: str, model: str) -> tuple[int | None, int | None]:
    """(requests used today, the daily limit) by our count, or by the provider's word when it said more. None used =
    the provider said it's used up (until its renewal)."""
    load_reported()
    used, rpd = calls_today(provider, model)
    if got := reported(provider, model):
        if (got.get("out_until") or 0) > time.time():
            return None, got.get("lim") or rpd
        rpd = got.get("lim") or rpd
        if rpd is not None and got.get("remaining") is not None:
            used = max(used, rpd - got["remaining"])
    return used, rpd


def _tally(provider: str, model: str, step: str, tokens: int) -> None:
    day = quota_day(model)
    _load_day(day)
    _PROVIDER[model] = provider
    for book in (_DAY, _UNSAVED):
        got = book.setdefault((day, model, step), [0, 0])
        got[0] += 1
        got[1] += tokens
    if PERSIST and time.time() - _last_flush[0] >= FLUSH_EVERY:
        _last_flush[0] = time.time()
        threading.Thread(target=flush_usage, daemon=True).start()


def flush_usage() -> None:
    """Adds the calls counted since the last save to the database."""
    if not PERSIST or not (_UNSAVED or _FAILS_UNSAVED):
        return
    rows = [(d, m, s, _PROVIDER.get(m, ""), v[0], v[1]) for (d, m, s), v in list(_UNSAVED.items())]
    rows += [(d, m, FAIL_STEP + why, _PROVIDER.get(m, ""), n, 0)
             for (d, m), got in list(_FAILS_UNSAVED.items()) for why, n in got.items()]
    _UNSAVED.clear()
    _FAILS_UNSAVED.clear()
    try:
        from . import db
        db.add_llm_usage(rows)
    except Exception as e:  # kept in memory: counted again on the next save
        log.warning("llm usage: could not save: %s", e)
        for d, m, s, _, c, t in rows:
            if s.startswith(FAIL_STEP):
                f = _FAILS_UNSAVED.setdefault((d, m), {})
                f[s[len(FAIL_STEP):]] = f.get(s[len(FAIL_STEP):], 0) + c
                continue
            got = _UNSAVED.setdefault((d, m, s), [0, 0])
            got[0] += c
            got[1] += t


def today_report() -> list[dict]:
    """Today's use per model, for the owner's /admin page: calls, tokens, by step, free daily limit, resting."""
    now, out = time.time(), {}
    days = {quota_day(), quota_day("@cf/")}
    for d in days:
        _load_day(d)
    for (d, m, step), (c, t) in _DAY.items():
        if d != quota_day(m):
            continue
        row = out.setdefault(m, {"model": m, "provider": _PROVIDER.get(m, ""), "calls": 0, "tokens": 0, "steps": {}})
        row["calls"] += c
        row["tokens"] += t
        row["steps"][step] = row["steps"].get(step, 0) + c
    for row in out.values():
        used, rpd = calls_today(row["provider"], row["model"])
        row["limit"] = rpd
        row["used_of_limit"] = used
        row["resting_until"] = _COOLDOWN.get(row["model"]) if _COOLDOWN.get(row["model"], 0) > now else None
    return sorted(out.values(), key=lambda r: -r["calls"])


def quota_report() -> list[dict]:
    """Each free daily limit, for the owner's /admin page: what it counts, used today of its limit, left, when it
    renews, and whether we skip the model now. Known limits of a configured provider show up even unused; a model
    with no known daily limit shows up only once it was used today. Where the provider itself said how much is left
    (or that it's used up), that wins over our own count (source 'provider')."""
    load_reported()
    now, rows = time.time(), {}
    for r in today_report():
        lim = daily_limit(r["provider"], r["model"])
        key = lim[0] if lim else r["model"]
        row = rows.setdefault(key, {"name": key, "provider": r["provider"], "used": 0, "limit": lim[1] if lim else None,
                                    "resting_until": None})
        row["used"] = r["used_of_limit"] if lim else row["used"] + r["calls"]
        if r["resting_until"] and (row["resting_until"] or 0) < r["resting_until"]:
            row["resting_until"] = r["resting_until"]
    for key, got in list(_REPORTED.items()):  # models the provider spoke about that we haven't used today
        if key not in rows and (got.get("reset_at") or 0) > now:
            lim = daily_limit(got.get("provider", ""), key)
            rows[key] = {"name": key, "provider": got.get("provider", ""), "used": 0, "limit": lim[1] if lim else None,
                         "resting_until": None}
    for provider, part, rpd in DAILY_LIMITS:
        configured = bool(os.getenv("GEMINI_API_KEY")) if provider == "gemini" else _configured(provider)
        if not configured:
            continue
        entry = (provider, part, rpd)
        if not any(r["provider"] == provider and _limit_entry(provider, r["name"]) == entry for r in rows.values()):  # nothing used yet: still show the limit, named by what it covers
            name = f"{provider}:*" if part == "*" else f"{provider} {part or 'other models'}"
            rows[name] = {"name": name, "provider": provider, "used": 0, "limit": rpd, "resting_until": None}
    for row in rows.values():
        if not (row["name"].endswith(":*") or row["name"].startswith(row["provider"] + " ")):
            m = misses_today(row["name"])
        else:  # a limit covering several models ("gemini gemma"): their refusals together
            part = row["name"].split(" ", 1)[1] if " " in row["name"] else ""
            m = {"busy": 0, "slow": 0}
            for (d, model), got in _MISSES.items():
                if _PROVIDER.get(model) == row["provider"] and (row["name"].endswith(":*") or part in model.lower()) \
                        and d == quota_day(model):
                    m = {k: m[k] + got.get(k, 0) for k in m}
            listed = _MODEL_CACHE.get(row["provider"])
            if listed and part and part != "other models" and not any(part in x.lower() for x in listed[1]):
                row["not_offered"] = True  # the provider's model list has no such model any more
        row["busy_today"], row["slow_today"] = m["busy"], m["slow"]
        _usage_of_row(row)
        row["resets_at"] = _daily_quota_reset(row["name"].startswith("@cf/"))
        row["source"] = "ours"
        got = _REPORTED.get(row["name"])
        if got and (got.get("reset_at") or 0) > now:
            row["limit"] = got.get("lim") or row["limit"]
            row["resets_at"] = got.get("reset_at") or row["resets_at"]
            if (got.get("out_until") or 0) > now:
                row["used"], row["out_until"], row["source"] = row["limit"] or row["used"], got["out_until"], "provider"
                row["resets_at"] = got["out_until"]
            elif row["limit"] is not None and got.get("remaining") is not None:
                row["used"], row["source"] = max(row["used"], row["limit"] - got["remaining"]), "provider"
        row["left"] = None if row["limit"] is None else max(0, row["limit"] - row["used"])
        if row.get("out_until"):
            row["left"] = 0
        if row["resting_until"] and row["resting_until"] <= now:
            row["resting_until"] = None
    return sorted(rows.values(), key=lambda r: (not r.get("out_until"), r["limit"] is None,
                                                -(r["used"] / r["limit"] if r["limit"] else 0), -r["used"], r["name"]))


def _row_models(row: dict) -> set[str]:
    """The models a quota_report row covers: itself, or ("gemini gemma", "openrouter:*") every model of that kind."""
    name, provider = row["name"], row["provider"]
    if not (name.endswith(":*") or name.startswith(provider + " ")):
        return {name}
    part = "" if name.endswith(":*") or name.endswith(" other models") else name.split(" ", 1)[1]
    known = set(_PROVIDER) | {m for _, m in _FAILS} | {m for _, m, _ in _DAY}
    out = {m for m in known if _PROVIDER.get(m) == provider and part in m.lower()}
    if name.endswith(" other models"):  # "groq other models": the provider's models no other row of it covers
        out = {m for m in out if _limit_entry(provider, m) == (provider, "", row.get("limit"))}
    return out


def _usage_of_row(row: dict) -> None:
    """Adds today's answered requests, failed requests (and why) and tokens of a quota_report row's models."""
    ok = tokens = 0
    fails: dict[str, int] = {}
    for m in _row_models(row):
        day = quota_day(m)
        for (d, model, _), (c, t) in _DAY.items():
            if d == day and model == m:
                ok += c
                tokens += t
        for why, n in (_FAILS.get((day, m)) or {}).items():
            fails[why] = fails.get(why, 0) + n
    row["ok_today"], row["tokens_today"] = ok, tokens
    row["fails_today"], row["fail_why"] = sum(fails.values()), dict(sorted(fails.items(), key=lambda x: -x[1])[:3])
    row["token_limit"] = daily_tokens(row["provider"], row["name"])
    row["tokens_left"] = None if row["token_limit"] is None else max(0, row["token_limit"] - tokens)
    # asked again and again today and never answered: not "working", whatever its daily count says
    row["failing"] = row["fails_today"] >= FAILING_AFTER and ok == 0
    # answers too few of its requests lately: a shopper's step asks it after the models that answer
    row["sick"] = any(sick(m) for m in _row_models(row)) and not row["failing"]


def _daily_quota_reset(utc_midnight: bool = False) -> float:
    """Free daily quotas reset at midnight US Pacific time (08:00 UTC; no time-zone database needed on Windows);
    Cloudflare's at midnight UTC."""
    now = datetime.now(timezone.utc)
    reset = now.replace(hour=0 if utc_midnight else 8, minute=1, second=0, microsecond=0)
    return (reset if reset > now else reset + timedelta(days=1)).timestamp()


def retry_hint(r: httpx.Response) -> float | None:
    """Seconds the provider says to wait before the next request (per-minute limits often free up in a few
    seconds): Retry-After header, Groq/OpenAI 'try again in 1m2.5s / 450ms', Gemini 'retryDelay'."""
    try:
        if (h := r.headers.get("retry-after")) and float(h) >= 0:
            return float(h)
    except ValueError:
        pass
    text = r.text
    if m := re.search(r"try again in (?:(\d+)m)?(\d+(?:\.\d+)?)(ms|s)\b", text):
        secs = float(m.group(2)) / (1000 if m.group(3) == "ms" else 1)
        return secs + 60 * float(m.group(1) or 0)
    if m := re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', text):
        return float(m.group(1))
    return None


def _daily_429(r: httpx.Response | None) -> bool:
    """The provider said a DAILY limit is used up (not just its per-minute one)."""
    body = r.text.lower() if r is not None else ""
    return r is not None and r.status_code == 429 and any(x in body for x in (
        "perday", "per day", "per-day", "(rpd)", "(tpd)",
        "daily free allocation", "daily limit", "daily quota"))  # Cloudflare: "used up your daily free allocation"


# ---------- what the providers themselves say about their limits ----------
# Our own count misses calls made with the same key elsewhere (the owner's computer, another copy of the site), so
# whatever a provider tells us wins: the daily request headers (Groq, Cerebras), the limit in a daily 429 (Gemini's
# quotaValue, OpenRouter's X-RateLimit-* on its free-models-per-day 429), and "used up" itself. Kept in the database
# (quota_state), so a restart doesn't forget a used-up model and ask it again all day.
_REPORTED: dict[str, dict] = {}   # what a limit counts (daily_limit name, else the model) -> what the provider said
_reported_loaded = [False]
_last_saved: dict[str, float] = {}
SAVE_REPORTED_EVERY = 120         # seconds: the same model's header numbers are saved at most this often


def _int(v) -> int | None:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _limit_key(provider: str, model: str) -> str:
    lim = daily_limit(provider, model)
    return lim[0] if lim else model


def _note_reported(provider: str, model: str, r: httpx.Response) -> None:
    """Keep what this reply says about the model's daily limit."""
    h, now = r.headers, time.time()
    key = _limit_key(provider, model)
    got = dict(_REPORTED.get(key) or {})
    lim = remaining = reset = None
    if provider in ("groq", "cerebras"):  # daily requests: Groq's x-ratelimit-*-requests, Cerebras' *-requests-day
        lim = _int(h.get("x-ratelimit-limit-requests-day") or h.get("x-ratelimit-limit-requests"))
        remaining = _int(h.get("x-ratelimit-remaining-requests-day") or h.get("x-ratelimit-remaining-requests"))
        # (their reset header is when the next request frees up, a rolling window: the numbers hold for today)
    daily = _daily_429(r)
    if daily and provider == "gemini":  # "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier", "quotaValue": "20"
        if m := re.search(r'PerDay[^"]*"[^}]*?"quotaValue"\s*:\s*"?(\d+)', r.text):
            lim = int(m.group(1))
    if daily and provider == "openrouter":
        lim = _int(h.get("x-ratelimit-limit"))
        if (ms := _int(h.get("x-ratelimit-reset"))) and ms > now * 1000:
            reset = ms / 1000
    if lim is None and remaining is None and not daily:
        return
    if lim is not None:
        got["lim"] = lim
    if remaining is not None:
        got["remaining"] = remaining
    if daily:
        got["remaining"] = 0
        got["out_until"] = reset or _daily_quota_reset(utc_midnight=model.startswith("@cf/"))
    got["reset_at"] = reset or _daily_quota_reset(utc_midnight=model.startswith("@cf/"))
    got.update(provider=provider, at=now)
    _REPORTED[key] = got
    if PERSIST and (daily or now - _last_saved.get(key, 0) >= SAVE_REPORTED_EVERY):
        _last_saved[key] = now
        threading.Thread(target=_save_reported, args=([key],), daemon=True).start()


def _save_reported(keys: list[str]) -> None:
    rows = [(k, v.get("provider", ""), v.get("lim"), v.get("remaining"), v.get("reset_at"), v.get("out_until"),
             v.get("at", time.time())) for k in keys if (v := _REPORTED.get(k))]
    try:
        from . import db
        db.save_quota_state(rows)
    except Exception as e:
        log.warning("llm limits: could not save: %s", e)


def load_reported() -> None:
    """What the providers said before a restart: used-up models stay skipped until they renew."""
    if _reported_loaded[0] or not PERSIST:
        return
    _reported_loaded[0] = True
    try:
        from . import db
        rows = db.quota_states()
    except Exception as e:
        log.warning("llm limits: could not load: %s", e)
        return
    now = time.time()
    for row in rows:
        if row["name"].startswith("search:") or (row["reset_at"] or 0) <= now:
            continue  # renewed since
        _REPORTED.setdefault(row["name"], {k: row[k] for k in ("provider", "lim", "remaining", "reset_at",
                                                               "out_until", "at")})
        if (until := row["out_until"] or 0) > now and not row["name"].endswith(":*"):
            _COOLDOWN[row["name"]] = max(_COOLDOWN.get(row["name"], 0), until)
            _SOFT.discard(row["name"])


def _retired(model: str) -> None:
    """Keep a retired model (410) in the database too: the cooldown file is lost when the free server restarts, and
    the model was asked again after every restart (live 2026-12-08: @cf/qwen/qwen3-30b-a3b-fp8, 410 in each search)."""
    until = time.time() + GONE_SECONDS
    _REPORTED[model] = {"provider": _PROVIDER.get(model, ""), "lim": None, "remaining": 0, "reset_at": until,
                        "out_until": until, "at": time.time()}
    if PERSIST:
        threading.Thread(target=_save_reported, args=([model],), daemon=True).start()


def reported(provider: str, model: str) -> dict | None:
    """What the provider last said about this model's daily limit, while it's still today's."""
    got = _REPORTED.get(_limit_key(provider, model))
    return got if got and (got.get("reset_at") or 0) > time.time() else None


# Today's refusals per model (in memory): the daily counts on /admin show what was USED, but most failures at busy
# hours are per-minute limits (Groq's gpt-oss models allow 8,000 tokens a minute: two page reads) and slow answers,
# which leave the daily count low (live 2026-11-28: 4% of Groq's daily quota used, yet 429 at nearly every step).
_MISSES: dict[tuple[str, str], dict[str, int]] = {}  # (quota day, model) -> {"busy": n, "slow": n}


def _missed(model: str, kind: str) -> None:
    row = _MISSES.setdefault((quota_day(model), model), {"busy": 0, "slow": 0})
    row[kind] = row.get(kind, 0) + 1
    if len(_MISSES) > 500:
        _MISSES.clear()


def misses_today(model: str) -> dict[str, int]:
    return dict(_MISSES.get((quota_day(model), model)) or {"busy": 0, "slow": 0})


# ---------- model health: who is asked first ----------
# A shopper's step (plan, judge) has 12-20 s and room for 3-4 models. Asking them in a fixed order by name sent every
# judge to the same few that were failing all day, while models with most of their quota left and no failure were
# never reached (live 2026-12-23/25: 31 "every model busy" steps, each one gemini-flash-latest (2 answers / 21
# failures that day) and Cloudflare's gpt-oss-120b out of time, never gemini-3.1-flash-lite (10/0), Groq's
# gpt-oss-20b (50/0) or Cloudflare's llama-3.3-70b (12/0)). So the order follows how each model really did: today's
# answers and failures (kept in the database, so a restart doesn't forget them) and the last hour's, and how fast it
# answers each step.
HEALTH_WINDOW = 3600     # seconds: the outcomes that count as "lately"
HEALTH_KEEP = 12         # outcomes kept per model for "lately"
SICK_SHARE = 0.35        # a model answering fewer than this share of its requests (of at least SICK_MIN) goes after
SICK_MIN = 4             # the healthy ones, never left out: it is still asked when they all fail
TYPICAL_SECONDS = {"groq": 2.0, "cerebras": 2.0, "cloudflare": 5.0, "gemini": 5.0, "zai": 6.0, "nvidia": 8.0,
                   "openrouter": 8.0}  # until a model has answered a step: a guess by provider
RESCUE_LEFT = 7.0        # seconds left in a step with no answer yet: one more fast healthy model is asked, even with
                         # every slot taken by slow ones (those took the whole time of a judge, live 2026-12-24)
RESCUE_AFTER = 2.0       # ...but only once the last model asked had this long to answer
_RECENT: dict[str, list[tuple[float, bool]]] = {}   # model -> [(when, answered)] newest last
_SPEED: dict[tuple[str, str], float] = {}           # (model, step) -> seconds an answer takes (moving average)


def _note_outcome(model: str, ok: bool, seconds: float | None = None, step: str = "") -> None:
    row = _RECENT.setdefault(model, [])
    row.append((time.time(), ok))
    del row[:-HEALTH_KEEP]
    if ok and seconds is not None and step:
        old = _SPEED.get((model, step))
        _SPEED[(model, step)] = seconds if old is None else 0.6 * old + 0.4 * seconds
    if len(_RECENT) > 300:
        _RECENT.clear()
        _SPEED.clear()


def _today_counts(model: str) -> tuple[int, int]:
    """(answers, failed requests) of this model today."""
    day = quota_day(model)
    _load_day(day)
    ok = sum(v[0] for (d, m, step), v in _DAY.items() if d == day and m == model)
    return ok, sum((_FAILS.get((day, model)) or {}).values())


def health(model: str) -> tuple[float, int]:
    """(share of requests this model answered, how many requests that share is from): the last hour's when it has a
    few, blended with today's; with none at all it counts as healthy (a new model gets its chance)."""
    ok, failed = _today_counts(model)
    today = (ok + 1) / (ok + failed + 2)
    now = time.time()
    recent = [good for at, good in _RECENT.get(model, ()) if now - at < HEALTH_WINDOW]
    if len(recent) >= 3:
        lately = sum(recent) / len(recent)
        return 0.6 * lately + 0.4 * today, max(len(recent), ok + failed)
    return today, ok + failed


def sick(model: str) -> bool:
    share, n = health(model)
    return n >= SICK_MIN and share < SICK_SHARE


def speed(provider: str, model: str, step: str) -> float:
    """Seconds this model usually takes to answer this step (a guess by provider until it has answered it)."""
    if (got := _SPEED.get((model, step))) is not None:
        return got
    same = [v for (m, _), v in _SPEED.items() if m == model]
    return max(same) if same else TYPICAL_SECONDS.get(provider, 6.0)


def expected_wait(provider: str, model: str, step: str) -> float:
    """Seconds until an answer from this model, failures counted (one that answers half the time costs twice)."""
    return speed(provider, model, step) / max(0.05, health(model)[0])


def capable(model: str, provider: str = "") -> bool:
    """Good enough to plan or judge when the strong models fail: a big general chat model (gpt-oss-20b, llama-3.3-70b,
    GLM-4, qwen ~30B), not a small one that lets wrong items through."""
    return strong(model, provider) or _big_model(model)


def _duration(text: str | None) -> float | None:
    """Groq's reset times: "7.66s", "2m59.56s", "120ms", "1h2m3s"."""
    if not text:
        return None
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", text)
    if not parts:
        return None
    return sum(float(n) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[u] for n, u in parts)


# Answers that weren't JSON, per (day, model, step): the reply's tokens still count on the free limits, and a model
# that answers one step this way keeps doing it (live 2026-12-08: gpt-oss-20b on every plan, ~8K tokens each time).
# After BAD_REPLIES of them it goes last for that step for the rest of the day.
_BAD: dict[tuple[str, str, str], int] = {}
BAD_REPLIES = 2
_MINUTE_LEFT: dict[str, tuple[int, float]] = {}  # model -> (tokens left this minute, when the minute renews)
CHARS_PER_TOKEN = 2.7  # our prompts (English instructions + Arabic chat): a plan of ~19K characters was ~7K tokens
ANSWER_TOKENS = 800    # what an answer (and a gpt-oss model's thinking) adds to the prompt


def need_tokens(prompt: str) -> int:
    return int(len(prompt) / CHARS_PER_TOKEN) + ANSWER_TOKENS


def minute_short(model: str, need: int, now: float | None = None) -> float:
    """Seconds until this model's tokens-per-minute can take a request this big (0 = now). Groq's gpt-oss models
    allow 8,000 tokens a minute and a plan is ~7,000: right after one, the next plan to it only earns a 429 and
    costs the shopper's time (live 2026-12-08: plan then market plan, both to gpt-oss-120b, the second 429)."""
    got = _MINUTE_LEFT.get(model)
    now = now or time.time()
    if not got or got[1] <= now or got[0] >= need:
        return 0.0
    return got[1] - now


MINUTE_TOKENS_LOW = 3000  # tokens left this minute under which a model rests until its minute renews (a page read
                          # takes ~2,000-4,000): asking it before that only earns a 429


def _note_minute_left(model: str, r: httpx.Response) -> None:
    """A provider that says how many tokens are left this minute (Groq, OpenAI style headers): when too few for the
    next request, rest the model until the minute renews, so the next call starts on a model that can answer."""
    try:
        left = int(float(r.headers.get("x-ratelimit-remaining-tokens", "")))
    except ValueError:
        return
    wait = _duration(r.headers.get("x-ratelimit-reset-tokens"))
    if wait and 0 < wait <= 120:
        _MINUTE_LEFT[model] = (left, time.time() + wait)
    if left < MINUTE_TOKENS_LOW and wait and 0 < wait <= 120:
        _COOLDOWN[model] = max(_COOLDOWN.get(model, 0), time.time() + wait)
        _SOFT.discard(model)


OVERLOAD_SECONDS = 4  # a provider's "overloaded / try again" (503, Z.ai's 1305): it usually answers on the next try
OVERLOAD_MAX = 60     # ...but one that keeps saying it, time after time, rests twice as long each time, up to this:
OVERLOAD_FORGET = 120  # (an overload this long after the last one starts again from OVERLOAD_SECONDS). Live
# 2026-12-18 /admin: Gemma 58 "503" and gemini-flash-latest 12 in a day, asked again every 4 s while Google was full
_OVERLOADS: dict[str, tuple[int, float]] = {}  # model -> (overloads in a row, when the last one was)

# Providers whose free tier takes ONE request at a time per model (z.ai: "1 concurrency" on GLM-4.7-Flash and
# 4.5-Flash): a second request while one is running only earns a 429 (live 2026-12-18 /admin: glm-4.7-flash 54 "429"
# in a day, page reads sent to it side by side). Such a model counts as resting while it is answering.
ONE_AT_A_TIME = ("zai",)
_RUNNING: dict[str, int] = {}  # model -> requests to it running now (only ONE_AT_A_TIME providers' models)

# 413 "Request too large": the prompt is over what the model may take at all in a minute (Groq's free gpt-oss: 8,000
# tokens a minute; a big judge is more). It can never answer that prompt, so it is not asked again for prompts this
# big (live 2026-12-18 /admin: gpt-oss-120b 16 "413" in a day, each one a judge's lost seconds).
_TOO_BIG: dict[str, int] = {}  # model -> the smallest need_tokens() it refused with 413 (in our own estimate)


def too_big(model: str, need: int) -> bool:
    cap = _TOO_BIG.get(model)
    return cap is not None and need >= cap


def _note_too_big(model: str, need: int, r: httpx.Response) -> None:
    """Remember how big a prompt this model refuses. Groq says "Limit 8000, Requested 9472": the cap is our estimate
    scaled by the provider's own count, so a prompt a bit smaller than the refused one is still sent."""
    cap = need
    if m := re.search(r"limit\D{0,4}(\d+)\D{1,20}requested\D{0,4}(\d+)", r.text[:600], re.I):
        lim, asked = int(m.group(1)), int(m.group(2))
        if 0 < lim < asked:
            cap = max(1, int(need * lim / asked))
    _TOO_BIG[model] = min(cap, _TOO_BIG.get(model, cap))


# Groq's free qwen models allow 1,000 OUTPUT tokens a minute, and a request without max_tokens asks for the model's
# whole answer length, so every one came back 413 "Request too large ... output tokens per minute (OTPM): Limit 1000"
# (live 2026-12-27). Such a model is asked with max_tokens at its limit from then on (our JSON answers fit).
_OUT_CAP: dict[str, int] = {}


def _note_output_cap(model: str, r: httpx.Response) -> bool:
    text = r.text[:600]
    if "output tokens per minute" not in text.lower():
        return False
    m = re.search(r"limit\D{0,4}(\d+)", text, re.I)
    if not m or int(m.group(1)) < 200:
        return False
    _OUT_CAP[model] = int(m.group(1))
    return True


def _overload_wait(model: str) -> float:
    """Seconds to rest a model that just said "overloaded": 4 s, then twice as long each time in a row."""
    now = time.time()
    n, at = _OVERLOADS.get(model, (0, 0.0))
    n = 1 if now - at > OVERLOAD_FORGET else n + 1
    _OVERLOADS[model] = (n, now)
    return min(OVERLOAD_MAX, OVERLOAD_SECONDS * 2 ** (n - 1))


def _overloaded(r: httpx.Response | None) -> bool:
    """The provider had no room for this one request (Gemini/Gemma 503 "model is overloaded", Z.ai 429 code 1305
    "temporarily overloaded"): not a limit of ours. Resting such a model a whole minute made every Google model rest
    at once when Google was busy, and the shopper got "every model is busy" with most of the day's quota left (live
    2026-12-10, a sneakers request answered by the quick answer)."""
    if r is None or r.status_code not in (429, 503):
        return False
    body = r.text[:600].lower()
    return r.status_code == 503 or "overloaded" in body or '"1305"' in body


BAD_REQUEST_LIMIT = 3  # 400 answers in a day before a model is skipped until tomorrow
_BAD_REQUESTS: dict[tuple[str, str], int] = {}


def _bad_requests(model: str) -> int:
    """One more 400 from this model today: how many it gave today. (One odd prompt can get a 400; a model that
    refuses every request we send costs each step its time.)"""
    key = (quota_day(model), model)
    _BAD_REQUESTS[key] = _BAD_REQUESTS.get(key, 0) + 1
    return _BAD_REQUESTS[key]


def _rest(model: str, r: httpx.Response | None = None, slow: bool = False) -> None:
    """Skip a model for a while: until tomorrow if its daily quota is gone, else a few minutes (or as long as the
    provider says, when it says). slow=True: it timed out with its full time; each time in a row it rests twice
    as long, so a model that is always too slow on the free tier stops taking time from every request."""
    daily = _daily_429(r)
    busy = r is not None and r.status_code in (429, 503)
    hint = retry_hint(r) if busy and not daily else None
    refused = r is not None and r.status_code in (401, 403, 404)  # not available to us: skip it until tomorrow
    # 402: the key has no active plan yet (e.g. Mistral before its free Experiment plan is turned on). The owner may
    # turn it on any minute, so it is asked again after half an hour, not tomorrow
    unpaid = r is not None and r.status_code == 402
    if r is not None and r.status_code == 410:  # the provider retired this model: don't try it again for a month
        _COOLDOWN[model] = time.time() + GONE_SECONDS
        _retired(model)
        log.warning("LLM %s was retired by its provider, using other models", model)
    else:
        _COOLDOWN[model] = (time.time() + UNPAID_SECONDS if unpaid
                            else _daily_quota_reset(utc_midnight=model.startswith("@cf/")) if daily or refused
                            else time.time() + min(BUSY_SECONDS, hint + 0.5) if hint is not None
                            else time.time() + (BUSY_SECONDS if busy else COOLDOWN_SECONDS))
    overloaded = _overloaded(r) and not daily and hint is None
    if overloaded:  # the provider's servers were full for this one request: asked again in a few seconds
        _COOLDOWN[model] = time.time() + _overload_wait(model)
    if r is None or overloaded:  # timed out, failed oddly or "overloaded": it can still answer, so it never counts
        _SOFT.add(model)         # as "busy" for the shopper
    else:
        _SOFT.discard(model)
    if busy and not daily:
        _missed(model, "busy")
    if slow:
        _missed(model, "slow")
        now = time.time()
        if now - _SLOW_AT.get(model, 0) > SLOW_FORGET:
            _SLOW_COUNT.pop(model, None)
        _SLOW_AT[model] = now
        _SLOW_COUNT[model] = n = _SLOW_COUNT.get(model, 0) + 1
        _COOLDOWN[model] = now + min(SLOW_MAX, COOLDOWN_SECONDS * 2 ** (n - 1))
    if daily:
        log.warning("LLM %s: daily free quota used up, skipping it until it resets", model)
        problems.note("llm_quota", f"{model}: daily free quota used up (429)")
    _save_state()


_load_state()


async def _list_models(client: httpx.AsyncClient, provider: str) -> list[str]:
    """Ask the provider which models exist right now (names change often), cached for 6 hours."""
    if (hit := _MODEL_CACHE.get(provider)) and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    names: list[str] = []
    try:
        if provider == "gemini":
            r = await client.get("https://generativelanguage.googleapis.com/v1beta/models",
                                 headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, params={"pageSize": 200})
            names = [m["name"].removeprefix("models/") for m in r.json().get("models", [])
                     if "generateContent" in m.get("supportedGenerationMethods", [])]
        elif provider == "cloudflare":  # no OpenAI-style model list there: our preferred names are used
            return []
        else:
            key = COMPAT[provider][1]
            r = await client.get(_base(provider) + "/models", headers={"Authorization": f"Bearer {os.environ[key]}"})
            names = [m["id"] for m in r.json().get("data", []) if m.get("active", True)]
            if provider == "openrouter":
                names = [n for n in names if n.endswith(":free") or n == "openrouter/free"]
    except (httpx.HTTPError, ValueError, KeyError) as e:
        log.warning("could not list %s models: %s", provider, e)
    if names:
        _MODEL_CACHE[provider] = (time.time(), names)
    return names


def _size(model: str) -> float:
    """Parameter count in billions from the name (e.g. 'llama-3.3-70b' -> 70), 0 if not written."""
    sizes = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)b\b", model.lower())]
    return max(sizes) if sizes else 0


CHAT_FAMILIES = ("gpt-oss", "deepseek", "llama", "kimi", "glm-4", "qwen", "mistral", "mixtral", "gemma", "nemotron")


def _big_model(model: str) -> bool:
    """A big general chat model, from a provider's long list. Lists also hold special-purpose models with big sizes
    in their names (live test 2026-11-24: NVIDIA's 'ising-calibration-1.5-31b' was picked to read prices), so the
    name must also belong to a known chat model family or say it follows instructions."""
    name = model.lower()
    if any(x in name for x in ("vision", "-vl", "coder", "embed", "guard", "audio", "image", "reasoning", "thinking",
                               "omni", "nano", "reward", "creative", "calibrat", "retriev", "rerank", "safety",
                               "parse", "translate", "math")):  # slow "thinking" models time out on our 10-20 s budget
        return False
    general = any(x in name for x in CHAT_FAMILIES) or "instruct" in name or "chat" in name
    return general and (_size(name) >= 24 or any(x in name for x in ("gpt-oss", "deepseek", "llama-4", "kimi", "glm-4",
                                                                      "qwen3-235")))


GIANT_SIZE = 300  # billions of parameters: too slow on a free tier for a shopper's wait


def _giant(model: str) -> bool:
    """A model too big (or a slow "ultra"/"pro" version) to answer within a shopper's wait on a free tier."""
    name = model.lower()
    return _size(name) >= GIANT_SIZE or bool(re.search(r"\d+(\.\d+)?t\b", name)) \
        or any(x in name for x in ("ultra", "-pro", "kimi"))


def gemma(model: str) -> bool:
    return model.lower().startswith("gemma")


def _gemma_models(available: list[str]) -> list[str]:
    """The biggest Gemma models the Gemini key offers (names change with each Gemma release)."""
    big = [m for m in available if gemma(m) and m.endswith("-it") and _size(m) >= GEMMA_MIN_SIZE and not _gone(m)]
    # a mixture-of-experts one ("-a4b": 4B active) first: it answers a page read in ~2 s, the dense 31B took over 30 s
    # (AI models check, 2026-12-09)
    return sorted(big, key=lambda m: (bool(re.search(r"-a\d+b", m.lower())), _size(m), m), reverse=True)[:2]


def strong(model: str, provider: str = "") -> bool:
    """Models good enough to plan and judge (they decide what the shopper sees). Page reading only copies names
    and prices, so it goes to the smaller ones and leaves the strong models' free quota for the judge."""
    name = model.lower()
    return ((provider == "gemini" and not gemma(name)) or "gpt-oss-120b" in name or _size(name) >= 100
            or any(x in name for x in ("deepseek", "kimi")))


def _pick(available: list[str], preferred: tuple[str, ...], custom: str | None, provider: str,
          limit: int = 6) -> list[str]:
    order = ([custom] if custom else []) + list(preferred)
    if not available:  # listing failed: just try our guesses
        return list(dict.fromkeys(order))
    picked = [m for m in order if m in available]
    if provider == "gemini":  # newest flash models first, skip special-purpose ones
        extra = sorted((m for m in available if "flash" in m and not any(
            x in m for x in ("image", "tts", "audio", "live", "embedding", "thinking", "exp", "preview", "omni"))),
            key=lambda m: ("lite" in m, m), reverse=True)  # lite ones first: 25x the daily requests of flash
    elif provider == "nvidia":  # models get retired often (410): fall back to the other big models it lists,
        # the ones that answer in time first: NVIDIA's free tier has no daily cap, but its giant models (550B,
        # 1T, "ultra"/"pro") took longer than a shopper's 12-20 s every time (live 2026-12-08: nemotron-3-ultra-550b,
        # kimi-k3.1-pro, mistral-large-1t out of time on every plan and judge), and as the "biggest" they went first
        extra = sorted((m for m in available if _big_model(m)), key=lambda m: (_giant(m), -min(_size(m), 150)))
    elif provider in ("mistral", "cloudflare", "cerebras", "zai"):  # big catalogs: only our known-good picks
        extra = []
        if not picked:
            picked = list(order)
    elif provider == "openrouter":  # dozens of free models, many tiny: only big general ones
        extra = sorted((m for m in available if _big_model(m)), key=_size, reverse=True)
        if "openrouter/free" not in available:
            picked = ["openrouter/free"] + picked
    else:
        extra = [m for m in available if not any(x in m for x in ("whisper", "guard", "tts", "prompt", "compound", "orpheus",
                                                                  "allam", "gemma", "distil", "safeguard"))]
    return [m for m in dict.fromkeys(picked + extra) if not _gone(m)][:limit]


def hard_wait(model: str, now: float | None = None) -> float:
    """Seconds until this model may be asked because its provider allows it again (0 = now). A model resting only
    for being slow counts as free: it answers, just later than the others."""
    if model in _SOFT:
        return 0.0
    return max(0.0, _COOLDOWN.get(model, 0) - (now or time.time()))


def _gone(model: str) -> bool:
    """Retired by its provider (410): skipped when choosing models, so live ones take its place."""
    return _COOLDOWN.get(model, 0) > time.time() + 2 * 86400


# How each model is told not to "think" before it answers (thinking makes a page read take 20-40 s, so it timed out
# every time, live 2026-12-07: gemma-4-31b-it 40 s with 600 thought tokens, gemini-flash-lite-latest = 3.5 flash-lite
# refuses thinkingBudget with a 400 and then thought by default). Gemini 2.5 takes a budget, Gemini 3 and Gemma 4 a
# level; Gemma 3 neither. The first setting a model accepts is remembered.
_THINK_GEMINI = ({"thinkingBudget": 0}, {"thinkingLevel": "minimal"}, None)
_THINK_GEMMA = ({"thinkingLevel": "minimal"}, None)
_THINKING: dict[str, int] = {}  # model -> the setting (index) it accepted


def _gemma_version(model: str) -> int:
    m = re.match(r"gemma-(\d+)", model.lower())
    return int(m.group(1)) if m else 0


async def _gemini(client: httpx.AsyncClient, model: str, prompt: str) -> httpx.Response:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {"x-goog-api-key": os.environ["GEMINI_API_KEY"]}
    if gemma(model):  # no JSON mode for Gemma: the prompt asks for JSON
        text, base = prompt + "\nReply with JSON only.", {"temperature": _TEMPERATURE.get()}
        options = _THINK_GEMMA if _gemma_version(model) >= 4 else (None,)
    else:
        text, base = prompt, {"responseMimeType": "application/json", "temperature": _TEMPERATURE.get()}
        options = _THINK_GEMINI
    first = min(_THINKING.get(model, 0), len(options) - 1)
    for i in range(first, len(options)):
        config = dict(base, **({"thinkingConfig": options[i]} if options[i] else {}))
        parts = [{"text": text}]
        if image := _IMAGE.get():
            parts.append({"inline_data": {"mime_type": image[0], "data": image[1]}})
        r = await client.post(url, headers=headers, json={"contents": [{"parts": parts}],
                                                          "generationConfig": config})
        if r.status_code != 400 or i == len(options) - 1:
            if r.status_code != 400:
                _THINKING[model] = i
            return r
    return r


async def _compat(provider: str, client: httpx.AsyncClient, model: str, prompt: str, on_text=None) -> httpx.Response:
    url = _base(provider) + "/chat/completions"
    headers = {"Authorization": f"Bearer {os.environ[COMPAT[provider][1]]}"}
    body = {"model": model, "temperature": _TEMPERATURE.get(),
            "messages": [{"role": "user", "content": prompt + "\nReply with JSON only."}]}
    if image := _IMAGE.get():
        body["messages"][0]["content"] = [{"type": "text", "text": prompt + "\nReply with JSON only."},
                                          {"type": "image_url", "image_url": {"url": f"data:{image[0]};base64,{image[1]}"}}]
    if provider != "openrouter":  # not every free OpenRouter model accepts it; the prompt asks for JSON anyway
        body["response_format"] = {"type": "json_object"}
    if provider == "groq" and "gpt-oss" in model and (effort := _EFFORT.get()):
        body["reasoning_effort"] = effort
    if provider == "zai":  # GLM 4.5+ think before answering unless told not to (slow, and the tokens count)
        body["thinking"] = {"type": "disabled"}
    if provider == "cloudflare":  # its default is 256 tokens: a reasoning model (gpt-oss) uses them up thinking and
        body["max_tokens"] = 4096  # returns no answer at all
    if cap := _OUT_CAP.get(model):
        body["max_tokens"] = min(body.get("max_tokens") or cap, cap)
    if on_text:
        r = await _stream(client, url, headers, body, on_text)
        if r.status_code not in (400, 422):
            return r
        # this model can't stream (or not with these settings): one normal request instead
    r = await client.post(url, headers=headers, json=body)
    if r.status_code in (400, 422) and ("reasoning_effort" in body or "thinking" in body):  # (a model without it)
        body.pop("reasoning_effort", None)
        body.pop("thinking", None)
        r = await client.post(url, headers=headers, json=body)
    if r.status_code in (400, 422) and "response_format" in body:  # model without JSON mode: ask in the prompt only
        body.pop("response_format")
        r = await client.post(url, headers=headers, json=body)
    return r


async def _stream(client: httpx.AsyncClient, url: str, headers: dict, body: dict, on_text) -> httpx.Response:
    """The same request, with the answer sent piece by piece (server-sent events): on_text(text so far) is called
    as it grows, so the page can show the reply while it's written. JSON mode is left out because some providers
    (Groq) can't stream with it; the prompt asks for JSON anyway. Returns a normal-looking response with the whole
    answer, so the caller doesn't care that it streamed."""
    body = {k: v for k, v in body.items() if k != "response_format"}
    body.update(stream=True, stream_options={"include_usage": True})
    text, usage = "", None
    async with client.stream("POST", url, headers=headers, json=body) as r:
        if r.status_code != 200:
            return httpx.Response(r.status_code, headers=r.headers, content=await r.aread())
        async for line in r.aiter_lines():
            if not line.startswith("data:") or (data := line[5:].strip()) == "[DONE]":
                continue
            try:
                event = json.loads(data)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            usage = event.get("usage") or (event.get("x_groq") or {}).get("usage") or usage
            for choice in event.get("choices") or []:
                piece = (choice.get("delta") or {}).get("content") if isinstance(choice, dict) else None
                if isinstance(piece, str) and piece:
                    text += piece
                    on_text(text)
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}], "usage": usage or {}})


async def _groq(client: httpx.AsyncClient, model: str, prompt: str, on_text=None) -> httpx.Response:
    return await _compat("groq", client, model, prompt, on_text)


def _caller(provider: str):
    if provider == "groq":
        return _groq

    async def call(client, model, prompt, on_text=None):
        return await _compat(provider, client, model, prompt, on_text)
    return call


def _json(text: str):
    """The reply as JSON, also when a model wraps it in ```json fences or adds a sentence around it, or copies the
    // notes of our format into its answer and leaves a comma before a closing bracket (live 2026-12-08: the plan's
    answers from gpt-oss-20b and Cloudflare's llama were thrown away as "bad reply", ~7K tokens each)."""
    try:
        return json.loads(text)
    except ValueError:
        a, b = text.find("{"), text.rfind("}")
        if a < 0 or b <= a:
            raise
        try:
            return json.loads(text[a:b + 1])
        except ValueError:
            return json.loads(_loose_json(text[a:b + 1]))


def _loose_json(text: str) -> str:
    """// and /* */ notes outside strings removed, and commas before } or ]."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
            out.append(c)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        else:
            out.append(c)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _text(provider: str, r: httpx.Response) -> str:
    data = r.json()
    if provider == "gemini":
        # a thinking model (Gemma 4, Gemini 3) sends its thoughts as parts marked "thought" before the answer: only
        # the answer parts are the reply (live 2026-12-09: Gemma's "bad reply" was its thoughts read as the answer)
        parts = data["candidates"][0]["content"]["parts"]
        return "".join(p.get("text") or "" for p in parts if not p.get("thought")) or parts[-1]["text"]
    content = data["choices"][0]["message"]["content"]
    if isinstance(content, (dict, list)):  # Cloudflare's JSON mode hands the answer back already parsed
        return json.dumps(content)
    return content


def _why_bad(provider: str, r: httpx.Response) -> str:
    """Why a reply wasn't JSON, when the provider says: it stopped at its output limit or a safety filter (/admin
    showed only "bad reply" for the judge's Gemini answers, live 2026-12-19). "" for a normal stop."""
    try:
        data = r.json()
        why = (data["candidates"][0].get("finishReason") if provider == "gemini"
               else data["choices"][0].get("finish_reason"))
    except Exception:
        return ""
    return f" ({str(why).lower()[:20]})" if why and str(why).lower() not in ("stop", "end_turn") else ""


async def _attempts(client: httpx.AsyncClient) -> list[tuple]:
    """Every (provider, model, caller) this server could ask, in no particular order."""
    load_reported()  # (models retired or used up before a restart are skipped from the start)
    attempts = []
    if os.getenv("GEMINI_API_KEY"):
        listed = await _list_models(client, "gemini")
        models = _pick(listed, GEMINI_PREFERRED, os.getenv("GEMINI_MODEL"), "gemini")
        # each Gemini model has its own free daily requests (flash-lite ~500, flash 20): every current one adds some
        attempts += [("gemini", m, _gemini) for m in models[:GEMINI_MODELS] + _gemma_models(listed)]
    for provider, (_, key, preferred) in COMPAT.items():
        if _configured(provider):
            models = _pick(await _list_models(client, provider), preferred,
                           os.getenv(f"{provider.upper()}_MODEL"), provider)
            attempts += [(provider, m, _caller(provider)) for m in models]
    return attempts


def sees_images(provider: str, model: str) -> bool:
    """This model takes a picture with the prompt."""
    name = model.lower()
    if any(x in name for x in ("guard", "embed", "tts", "audio", "whisper", "image-generation")):
        return False
    if provider == "gemini":
        return not gemma(name) or not name.startswith("gemma-2")
    return bool(VISION_NAMES.search(name))


async def _vision_attempts(client: httpx.AsyncClient) -> list[tuple]:
    """Every (provider, model, caller) that can read a photo: the Gemini key's models (flash ones and Gemma), and
    the picture models the other providers list (not only the few text models we pick from them)."""
    load_reported()
    out = [a for a in await _attempts(client) if a[0] == "gemini" and sees_images(a[0], a[1])]
    for provider in COMPAT:
        if provider in ("openrouter", "cloudflare") or not _configured(provider):
            continue  # (openrouter/free routes to any model, often a text-only one; Cloudflare lists none)
        names = await _list_models(client, provider)
        out += [(provider, m, _caller(provider)) for m in names if sees_images(provider, m) and not _gone(m)][:3]
    return out


async def ask_image_json(prompt: str, image_b64: str, mime: str = "image/jpeg", timeout: float = 15,
                         step: str = "image", budget: float | None = 30) -> dict:
    """ask_json with a photo (base64 of a small JPEG/PNG/WebP): only the models that see pictures are asked,
    the strong ones (Gemini) first. Used to understand what product a shopper's photo shows."""
    token = _IMAGE.set((mime, image_b64))
    try:
        return await ask_json(prompt, timeout=timeout, prefer="strong", budget=budget, step=step)
    finally:
        _IMAGE.reset(token)


async def free_in() -> float | None:
    """Seconds until some model can answer a shopper again (0 = one can now); None = none today (every model is at
    its free daily limit, retired, or there is no key). No model is asked: the cooldowns and daily counts we keep."""
    if not available():
        return None
    async with httpx.AsyncClient(timeout=8) as client:
        listed = await _attempts(client)
    if not listed:  # the providers' model lists couldn't be read: unknown, so the normal search tries
        return 0.0
    attempts = [a for a in listed if not over_budget(a[0], a[1], False) and not _gone(a[1])]
    if not attempts:
        return None
    now = time.time()
    return min(hard_wait(a[1], now) for a in attempts)


async def ask_json(prompt: str, timeout: float = 10, prefer: str | None = None, spread: int = 0,
                   budget: float | None = None, step: str = "other", on_text=None, temperature: float = 0) -> dict:
    """prefer="bulk": try the fast non-Gemini providers' smaller models first (bulk work like reading pages, so the
    strong models' daily quota is kept for understanding the request and judging the results);
    prefer="strong": the strongest models first (the judge), never just whichever model answered last;
    prefer="groq" etc.: that provider.
    spread=n: start from the n-th model of that provider, so calls running at the same time go to different
    models (each model has its own per-minute limit).
    on_text(text so far): called while the answer arrives (OpenAI-style providers stream it; Gemini answers at once).
    temperature: 0 (default) = the same answer every time, for planning searches and judging; a bit more for talk."""
    if not available():
        raise LLMError(details="no LLM key in .env")
    if _BACKGROUND.get():
        waited = 0.0
        while _LIVE > 0 and waited < BACKGROUND_WAIT:
            await asyncio.sleep(1)
            waited += 1
    if _ONLY.get():  # (a comparison waits for slower, stronger models)
        timeout, budget = max(timeout, ONLY_SECONDS), max(budget or 0, ONLY_SECONDS)
    token = _TEMPERATURE.set(temperature)
    effort = _EFFORT.set(None if step in DEEP_STEPS else "low")
    try:
        return await _ask_json(prompt, timeout, prefer, spread, budget, step, on_text)
    finally:
        _EFFORT.reset(effort)
        _TEMPERATURE.reset(token)


async def _ask_json(prompt: str, timeout: float, prefer: str | None, spread: int, budget: float | None, step: str,
                    on_text) -> dict:
    errors, start = [], time.monotonic()
    behind = _BACKGROUND.get()
    async with httpx.AsyncClient(timeout=max(timeout, GEMMA_BACKGROUND_TIMEOUT) if behind else timeout) as client:
        # a model whose free daily requests are used up (or, for background work, all but the shoppers' share) is
        # not asked: a 429 would only cost time, and background work must leave the rest of the day to shoppers
        if only_model := _ONLY.get():
            every = [(only_model[0], only_model[1], _gemini if only_model[0] == "gemini" else _caller(only_model[0]))]
            attempts = list(every)
        else:
            every = await (_vision_attempts(client) if _IMAGE.get() else _attempts(client))
            attempts = [a for a in every if not over_budget(a[0], a[1], behind, prefer == "bulk")]
        skipped = {a[1]: "daily limit" for a in every if a not in attempts}
        need = need_tokens(prompt)
        if len(attempts) > 1:  # a model that refused a prompt this big (413) can't take this one either
            fits = [a for a in attempts if not too_big(a[1], need)]
            skipped.update({a[1]: "prompt too big" for a in attempts if a not in fits})
            attempts = fits or attempts
        if not attempts:
            _failed(step, "every model", "daily budget used")
            problems.note("llm_budget", f"step {step}: every model is at its daily "
                          + ("background share" if behind else "free limit"))
            raise LLMError(BUSY_TEXT, details="daily budget used" + (" (background share)" if behind else ""))
        # last model that worked goes first; models that just failed go last (or are skipped)
        now = time.time()
        bulk = prefer == "bulk"

        def resting(a) -> bool:
            t = time.time()
            return _COOLDOWN.get(a[1], 0) > t or minute_short(a[1], need, t) > 0 or _RUNNING.get(a[1], 0) > 0

        def bad(a) -> bool:  # gave non-JSON answers to this step today: asked after the others, never left out
            return _BAD.get((quota_day(a[1]), a[1], step), 0) >= BAD_REPLIES

        def tier(a) -> int:
            """Bulk work (reading pages, light steps): the fast providers' smaller models (the biggest daily
            quotas), then the smaller models elsewhere, then Gemini (fast, but a small daily quota), then the
            fast strong models, then the rest. The strong models' daily quota is kept for planning and judging,
            which decide what the shopper sees."""
            small = not strong(a[1], a[0])
            if gemma(a[1]):  # the biggest daily quota of all (14,400 requests): page reads go there first, but the
                # dense big one takes 10-30 s a read (AI models check 2026-12-10): background work only, else late
                return 0 if behind or re.search(r"-a\d+b", a[1].lower()) else 3
            if small:
                return 0 if a[0] in FAST_BULK else 1
            return 2 if a[0] == "gemini" else 3 if a[0] in FAST_BULK else 4

        def preferred(a) -> bool:
            if bulk:
                return tier(a) == 0
            if prefer == "strong":
                return strong(a[1], a[0])
            return bool(prefer) and a[0] == prefer
        def rank(a) -> tuple:
            return (resting(a), bad(a),
                    not behind and _giant(a[1]),  # too slow for a shopper: only when all else fails
                    tier(a) if bulk else 0,
                    # bulk work leaves Groq's few free tokens a day (200K a model) to plans and judges
                    bulk and daily_tokens(a[0], a[1]) is not None,
                    bulk and behind and not gemma(a[1]),
                    not bulk and gemma(a[1]),  # planning/talk: Gemma only when nothing else answers
                    # failing most of its requests lately (overloaded, out of time, bad replies): after the healthy
                    # ones, still before nothing
                    not bulk and sick(a[1]),
                    # the judge and the planner: strong models, then the other big ones, then small ones
                    (0 if strong(a[1], a[0]) else 1 if capable(a[1], a[0]) else 2) if prefer == "strong"
                    else not preferred(a),
                    # fast + strong judge: Groq's gpt-oss-120b (Cloudflare's copy of it timed out on most plans and
                    # judges, live 2026-12-10, and went first because of its name)
                    prefer == "strong" and not (a[0] == "groq" and "gpt-oss-120b" in a[1]),
                    # then whoever answers soonest, failures counted, rather than the order of the names
                    0 if bulk else round(expected_wait(a[0], a[1], step)),
                    a[1] not in _LAST_GOOD)
        attempts.sort(key=rank)
        ready = [a for a in attempts if not resting(a)]
        if not ready:
            # every model is resting: only the ones free again within this call's time are worth waiting for. A model
            # retired (410) or out of its daily quota can't answer now; asking it again only adds another failure
            # (live 2026-11-25: one search asked a retired model 8 times while the shopper waited)
            # A model resting only for being slow is asked too (soonest free first): slow beats "busy"
            ready = sorted((a for a in attempts if hard_wait(a[1], now) < (budget or TOTAL_BUDGET)),
                           key=lambda a: (hard_wait(a[1], now), a[1] in _SOFT))
            if not ready:
                for a in attempts[:12]:
                    _failed(step, a[1], f"skipped: resting {hard_wait(a[1], now):.0f}s")
                _failed(step, "every model", "resting")
                problems.note("llm_busy", f"step {step}: every model is resting")
                raise LLMError(BUSY_TEXT, details="every model is resting")
        if spread and prefer:
            mine = [a for a in ready if preferred(a)]
            if mine:
                k = spread % len(mine)
                ready = mine[k:] + mine[:k] + [a for a in ready if a not in mine]

        queue, tries, busy = list(ready), {}, set()
        budget_s = budget or TOTAL_BUDGET
        hedge = max(HEDGE_MIN, timeout * HEDGE_SHARE)
        leader: list = [None]  # with two models answering at once, only one of them types the live reply

        def left_now() -> float:
            return budget_s - (time.monotonic() - start)

        async def choose(idle: bool):
            """The next model to try, or None. Waits for a resting model only when nothing else is running.
            A hedge (idle False: another model is still answering) skips the models with a small daily quota."""
            left = left_now()
            # a one-at-a-time model already answering (this call's hedge or another search's) waits in the wings
            queue[:] = [x for x in queue if not _RUNNING.get(x[1])]
            # models that were resting when the call started and are free now join the queue in their place: a
            # few-seconds rest (an overloaded answer) must not keep the best models out of the whole call while slow
            # ones use up its time (live 2026-12-10: a plan asked 6 slow models, never the Gemini ones, then "busy")
            freed = [a for a in attempts if a not in queue and a[1] not in tries and not resting(a)]
            if freed:
                queue.extend(freed)
                queue.sort(key=rank)
            if queue and not idle:
                # a hedge's tokens count even when its answer is thrown away: a big prompt (a plan, a judge) is never
                # sent twice to a model whose free tokens a day are few (Groq: 200K, ~30 such calls)
                ok = [x for x in queue if not scarce(x[0], x[1]) and not (need > HEDGE_TOKENS and daily_tokens(x[0], x[1]))]
                # a hedge goes to another provider than the ones still answering: a slow model is mostly its provider
                # being overloaded, and its other models hang the same way (live 2026-12-10 at night: a judge asked
                # three Gemini flash-lite models one after the other, all out of time, while Z.ai and NVIDIA were
                # never reached, and the shopper got offers sorted by price only)
                running_providers = {a[0] for a in attempts if any(a[1] == m for m, _ in running.values())}
                plenty = next((x for x in ok if x[0] not in running_providers), ok[0] if ok else None)
                if plenty is None:
                    return None
                if plenty is not queue[0]:
                    queue.remove(plenty)
                    return plenty
            if queue:
                a = queue.pop(0)
                if prefer == "strong" and not preferred(a):
                    # the judge: a strong model that is only resting a few seconds (per-minute limit) beats a weak
                    # model right now, which lets wrong or no-name items through
                    now = time.time()
                    soon = [x for x in attempts if preferred(x) and tries.get(x[1], 0) < 2
                            and 0 < _COOLDOWN.get(x[1], 0) - now < min(STRONG_WAIT if step == "judge" else 3, left - 5)]
                    if soon:
                        queue.insert(0, a)
                        if not idle:
                            return None
                        a = min(soon, key=lambda x: _COOLDOWN.get(x[1], 0))
                        wait = _COOLDOWN.get(a[1], 0) - now
                        log.info("LLM: waiting %.1fs for strong model %s instead of a weaker one", wait, a[1])
                        await asyncio.sleep(wait)
                return a
            if not idle:
                return None
            # Every model is resting. Per-minute limits free up within seconds, so wait for the one that is
            # free soonest (if it is within our time) instead of giving up while there's time left.
            now = time.time()
            soon = [x for x in attempts if (x[1] not in tries or (x[1] in busy and tries[x[1]] < 2))
                    and hard_wait(x[1], now) < left - 3]
            while soon and all(_RUNNING.get(x[1]) for x in soon) and left_now() > 3:
                await asyncio.sleep(0.2)  # only one-at-a-time models answering someone else: wait for one to finish
            soon = [x for x in soon if not _RUNNING.get(x[1])]
            if not soon:
                return None
            a = min(soon, key=lambda x: (hard_wait(x[1], now), x[1] in _SOFT, not preferred(x)))
            wait = hard_wait(a[1], now)
            if wait > 0:
                log.info("LLM: all models busy, waiting %.1fs for %s", wait, a[1])
                await asyncio.sleep(wait)
            return a

        async def attempt(provider, model, call):
            """One model, one request. Never raises (except when cancelled): the result says what happened."""
            def typed(text: str) -> None:
                if leader[0] in (None, model):
                    leader[0] = model
                    on_text(text)
            own = GEMMA_BACKGROUND_TIMEOUT if behind and gemma(model) else timeout  # nobody waits: let Gemma finish
            limit = max(1.0, min(max(timeout, own), left_now()))
            t = time.monotonic()
            try:
                r = await asyncio.wait_for(call(client, model, prompt, typed) if on_text and provider != "gemini"
                                           else call(client, model, prompt), timeout=limit)
                return provider, model, r, None, time.monotonic() - t, limit
            except Exception as e:  # timeout, network, a provider's odd reply: just try another model
                return provider, model, None, e, time.monotonic() - t, limit

        running: dict[asyncio.Task, tuple[str, float]] = {}
        last_launch, exhausted, answered, rescued = -1e9, False, False, False
        next_hedge = hedge
        parallel = 1 if behind else MAX_PARALLEL  # nobody waits for background work: one model at a time

        def launch(nxt) -> None:
            nonlocal last_launch, next_hedge
            provider, model, call = nxt
            tries[model] = tries.get(model, 0) + 1
            if running:
                log.info("LLM: %s is slow, also asking %s", ", ".join(m for m, _ in running.values()), model)
            last_launch = time.monotonic()
            # a model known to answer this step in 2 s that hasn't after 4 s is stuck: the next one is asked then,
            # not only after 40% of the step's time
            if (took := _SPEED.get((model, step))) is not None:
                next_hedge = min(hedge, max(HEDGE_MIN, 2 * took))
            else:
                next_hedge = hedge
            task = asyncio.ensure_future(attempt(provider, model, call))
            if provider in ONE_AT_A_TIME:  # counted now, before its task starts: the next choice sees it
                _RUNNING[model] = _RUNNING.get(model, 0) + 1
                task.add_done_callback(lambda _t, m=model: _RUNNING.__setitem__(m, max(0, _RUNNING.get(m, 0) - 1)))
            running[task] = (model, last_launch)

        def rescue_pick(left: float):
            """With every slot taken by models that haven't answered and little time left: the healthy model that
            answers soonest and can still make it, never one with a small daily quota."""
            cands = [x for x in attempts if x[1] not in tries and not resting(x) and not scarce(x[0], x[1])
                     and not sick(x[1]) and not _giant(x[1]) and speed(x[0], x[1], step) <= left - 1
                     and not (need > HEDGE_TOKENS and daily_tokens(x[0], x[1]))]
            if prefer == "strong" and any(capable(x[1], x[0]) for x in cands):
                cands = [x for x in cands if capable(x[1], x[0])]
            return min(cands, key=lambda x: expected_wait(x[0], x[1], step)) if cands else None

        try:
            while True:
                left = left_now()
                if left <= 0.5 or (not running and (left < 2 or exhausted)):
                    break
                if (not behind and not rescued and running and len(running) >= parallel and left <= RESCUE_LEFT
                        and time.monotonic() - last_launch >= RESCUE_AFTER):
                    rescued = True
                    if (pick := rescue_pick(left)) is not None:
                        log.info("LLM: %.1fs left and no answer: also asking %s", left, pick[1])
                        launch(pick)
                        continue
                can_launch = (not running or (len(running) < parallel and not exhausted
                                              and time.monotonic() - last_launch >= next_hedge)) and left >= 2
                if can_launch:
                    nxt = await choose(idle=not running)
                    if nxt is not None:
                        launch(nxt)
                        continue
                    if not running:
                        break
                    # nothing more to start for now (or only small-quota models, never a hedge): wait for the ones running
                    exhausted = all(scarce(x[0], x[1]) for x in queue)
                wait = (left if len(running) >= parallel or exhausted
                        else max(0.05, last_launch + next_hedge - time.monotonic()))
                if not behind and not rescued and running:  # (wake up for the last-seconds rescue)
                    wait = min(wait, max(0.05, left - RESCUE_LEFT, last_launch + RESCUE_AFTER - time.monotonic()))
                done, _ = await asyncio.wait(list(running), timeout=min(wait, left_now()),
                                             return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    running.pop(task)
                    provider, model, r, err, took, limit = task.result()
                    if err is not None:
                        if leader[0] == model:
                            leader[0] = None
                        errors.append(f"{model}: {type(err).__name__}")
                        _failed(step, model, type(err).__name__)
                        _fail(provider, model, type(err).__name__)
                        timed_out = isinstance(err, (asyncio.TimeoutError, httpx.TimeoutException))
                        log.warning("LLM %s failed after %.1fs: %s", model, took, type(err).__name__)
                        _rest(model, slow=timed_out and limit >= timeout - 0.5)
                        _note_outcome(model, False)
                        exhausted, last_launch = False, -1e9  # failed fast: ask the next one right away
                        continue
                    log.info("LLM %s -> %s in %.1fs", model, r.status_code, took)
                    if r.status_code == 200:
                        _count(provider, r, step, model)
                        _note_minute_left(model, r)
                        try:
                            data = _json(_text(provider, r))
                        except (KeyError, IndexError, ValueError, TypeError):  # TypeError: no text in the reply (cut off)
                            _BAD[(quota_day(model), model, step)] = _BAD.get((quota_day(model), model, step), 0) + 1
                            errors.append(f"{model}: bad reply{_why_bad(provider, r)}")
                            _failed(step, model, "bad reply")
                            _fail(provider, model, "bad reply")
                            _note_outcome(model, False)
                            exhausted, last_launch = False, -1e9
                            continue
                        if not isinstance(data, dict):  # e.g. a bare list: callers expect an object
                            data = {"products": data} if isinstance(data, list) else {}
                        _SLOW_COUNT.pop(model, None)
                        _OVERLOADS.pop(model, None)
                        _note_outcome(model, True, took, step)
                        if _LAST_GOOD != [model] and not bulk:  # page reads don't decide who judges next
                            _LAST_GOOD[:] = [model]
                            _save_state()
                        answered = True
                        return data
                    errors.append(f"{model}: {r.status_code}")
                    _failed(step, model, str(r.status_code))
                    _fail(provider, model, str(r.status_code))
                    _note_outcome(model, False)
                    log.warning("LLM %s said: %s", model, r.text[:200].replace("\n", " "))
                    if r.status_code == 413 and _note_output_cap(model, r):
                        pass  # asked again later with an answer that fits (max_tokens), not counted as too big
                    elif r.status_code == 413:
                        _note_too_big(model, need, r)
                    if r.status_code in RETRY_STATUS or r.status_code in (401, 402, 403, 404, 410):  # busy/quota/not allowed/gone
                        _note_reported(provider, model, r)
                        _rest(model, r)
                        if r.status_code in (429, 503):
                            busy.add(model)
                    elif r.status_code == 400 and _bad_requests(model) >= BAD_REQUEST_LIMIT:
                        # the model refuses our requests themselves (live 2026-12-20: nemotron-3-ultra answered 400 to
                        # every step all day, and every step waited on it first): rested until tomorrow
                        log.warning("LLM %s refused %d requests today (400): skipping it until tomorrow", model,
                                    BAD_REQUEST_LIMIT)
                        _COOLDOWN[model] = _daily_quota_reset(utc_midnight=model.startswith("@cf/"))
                        _save_state()
                    exhausted, last_launch = False, -1e9
        finally:
            for task, (model, since) in running.items():
                task.cancel()
                errors.append(f"{model}: out of time")
                _failed(step, model, "out of time")
                if time.monotonic() - since >= hedge:  # it was slow too: let the others go first next time
                    _missed(model, "slow")
                    if not answered:  # beaten by a faster model is no failure; no answer in the whole time is
                        _fail(_PROVIDER.get(model, ""), model, "out of time")
                        _note_outcome(model, False)
                    if not answered:  # (a model only beaten by a faster one is not put to rest: it wasn't failing)
                        _rest(model)
            if running:
                await asyncio.gather(*running, return_exceptions=True)  # let them stop before the client closes
    # why the models that weren't asked were left out (the live check prints them with the failures): a busy
    # answer must show whether quota was really gone or our own rests kept models out
    now = time.time()
    for a in every:
        if a[1] in tries or a[1] in skipped:
            continue
        wait = _COOLDOWN.get(a[1], 0) - now
        skipped[a[1]] = (f"resting {wait:.0f}s" + (" (soft)" if a[1] in _SOFT else "") if wait > 0
                         else "minute tokens" if minute_short(a[1], need, now) else "not reached in time")
    for model, why in list(skipped.items())[:12]:
        _failed(step, model, "skipped: " + why)
    problems.note("llm_busy", f"step {step}: " + ", ".join(errors[-8:] or ["timeout"]))
    raise LLMError(BUSY_TEXT, details=", ".join(errors[-8:] or ["timeout"]))


PROBE_PROMPT = """This is the text of a store page. Reply JSON {"title": "...", "price": number}.
PAGE:
Samsung Galaxy A16 128GB 4GB RAM - Black
Price: EGP 10,999 (was 12,500) | In stock | Add to cart"""


async def probe() -> list[dict]:
    """Every model this server could ask, asked once with a small page read (owner's check, /api/cron/llm-probe):
    whether it answers, how fast, whether the answer is right, and its tokens. One request of each model's quota."""
    out = []
    async with httpx.AsyncClient(timeout=30) as client:
        attempts = await _attempts(client)

        async def one(provider, model, call):
            t, row = time.monotonic(), {"provider": provider, "model": model}
            token = _EFFORT.set("low")
            try:
                r = await asyncio.wait_for(call(client, model, PROBE_PROMPT), timeout=30)
                row.update(status=r.status_code, seconds=round(time.monotonic() - t, 1))
                if r.status_code == 200:
                    _count(provider, r, "probe", model)
                    row["tokens"], row["cached"] = used_tokens(provider, r)
                    try:
                        got = _json(_text(provider, r))
                        row["ok"] = isinstance(got, dict) and float(got.get("price") or 0) == 10999
                    except (KeyError, IndexError, ValueError, TypeError):
                        row["ok"], row["reply"] = False, r.text[:200]
                else:
                    row["error"] = r.text[:200]
            except Exception as e:
                row.update(seconds=round(time.monotonic() - t, 1), error=type(e).__name__)
            finally:
                _EFFORT.reset(token)
            return row
        out = await asyncio.gather(*(one(*a) for a in attempts))
    return sorted(out, key=lambda r: (not r.get("ok"), r.get("seconds") or 99))
