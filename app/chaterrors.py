"""Errors shoppers see in the chat (the red "حصلت مشكلة عندنا، جرّب تاني بعد شوية" line), on the site and in the
phone app, saved for the owner's /admin card "أخطاء شات العملاء".

Two ways in:
- the server's own failures (a search that raised, a refused turn such as the daily limit): saved where they happen
  in /api/chat/stream and /api/more/stream, with the step the shopper was reading and the code line it broke on;
- what only the shopper's device sees (the connection dropped, the host answered 502 while the server restarted, the
  stream ended with no answer): the page and the app send it to /api/chat/error.

Kept: when, the request text, site or app, which part (chat, more stores, photo), the step, a short error, the store if
the error names one, the HTTP status. Not kept: the IP (client is the same salted hash as every other event), names,
emails, cookies, the rest of the chat. Rows live in the events table (kind 'chat_error') and go with it after
db.EVENTS_DAYS days.

Light on the free server: the database write is off the event loop, at most GLOBAL_MAX rows per GLOBAL_WINDOW in all
(a broken hour can't flood the table), and a device can report at most CLIENT_MAX errors per CLIENT_WINDOW. Never
raises: bookkeeping must not break a search."""
import json
import logging
import os
import re
import time
import traceback

log = logging.getLogger("uvicorn.error")

KIND = "chat_error"
GLOBAL_MAX, GLOBAL_WINDOW = 120, 600
CLIENT_MAX, CLIENT_WINDOW = 6, 600
_saved: list[float] = []
_by_client: dict[str, list[float]] = {}

KINDS = {  # the error kinds (events.action), as the /admin page names them
    "server": "خطأ في السيرفر",
    "http": "السيرفر مردّش (اتقفل أو بيصحى)",
    "network": "النت قطع عند العميل",
    "no_answer": "البحث وقف من غير رد",
    "limit": "وصل لحد البحث",
    "refused": "الطلب اترفض",
}
WHERE = ("chat", "more", "image")
_APP = os.path.dirname(os.path.abspath(__file__))
_URL = re.compile(r"https?://(?:www\.)?([a-z0-9.-]+\.[a-z]{2,})", re.I)
_DOMAIN = re.compile(r"\b(?:www\.)?((?:[a-z0-9-]+\.)+(?:com|net|org|shop|store|eg|io|co)(?:\.eg)?)\b", re.I)
_SECRETS = re.compile(r"(key|token|secret|password|auth)=[^&\s'\"]+", re.I)


def source_of(user_agent: str) -> str:
    """'app' for the phone app (its own User-Agent, mobile/lib/api.dart), else 'site'."""
    return "app" if re.match(r"(Catchna|ScoutMM)-App/", user_agent or "") else "site"


def store_of(*texts: str) -> str:
    """The store a text names (an address in an error, or a store's site in the step line), '' if none."""
    for t in texts:
        if not t:
            continue
        m = _URL.search(t) or _DOMAIN.search(t)
        if m:
            return m.group(1).lower()
    return ""


def code_line(e: BaseException) -> str:
    """Where in our own code it broke: the deepest frame under app/ ('agent.py:812 judge')."""
    try:
        frames = [f for f in traceback.extract_tb(e.__traceback__)
                  if os.path.abspath(f.filename).startswith(_APP + os.sep)]
    except Exception:
        return ""
    if not frames:
        return ""
    f = frames[-1]
    return f"{os.path.relpath(f.filename, _APP)}:{f.lineno} {f.name}"


def short_error(e: BaseException) -> str:
    text = f"{type(e).__name__}: {e}".strip().rstrip(":")
    return _SECRETS.sub(r"\1=…", text)[:300]


def allow_client(client: str, now: float | None = None) -> bool:
    """A device's report counts unless it already sent CLIENT_MAX in the last CLIENT_WINDOW seconds."""
    now = now or time.time()
    if len(_by_client) > 5000:
        _by_client.clear()
    recent = [t for t in _by_client.get(client, []) if now - t < CLIENT_WINDOW]
    if len(recent) >= CLIENT_MAX:
        _by_client[client] = recent
        return False
    _by_client[client] = recent + [now]
    return True


def _room(now: float) -> bool:
    _saved[:] = [t for t in _saved if now - t < GLOBAL_WINDOW]
    if len(_saved) >= GLOBAL_MAX:
        return False
    _saved.append(now)
    return True


def row(*, kind: str, where: str, source: str, request: str = "", status: int | None = None, error: str = "",
        step: str = "", code: str = "", store: str = "") -> dict:
    """The events fields for one error (db.add_event)."""
    kind = kind if kind in KINDS else "server"
    where = where if where in WHERE else "chat"
    detail = {"step": (step or "")[:200], "error": _SECRETS.sub(r"\1=…", error or "")[:300], "code": (code or "")[:120]}
    return {"action": kind, "title": f"{source}:{where}", "request": (request or "")[:600],
            "store": (store or store_of(error, step))[:100], "results": status,
            "detail": json.dumps({k: v for k, v in detail.items() if v}, ensure_ascii=False)}


def _save(client: str, member: bool, fields: dict) -> None:
    from . import db
    try:
        db.add_event(KIND, client or "server", member, **fields)
    except Exception as e:
        log.warning("chat errors: could not save: %s", type(e).__name__)


def note(client: str | None, member: bool, **kw):
    """Saves one error the shopper saw (row()'s fields), off the event loop when there is one (then the returned
    future can be awaited; nothing needs to). Never raises."""
    try:
        if not _room(time.time()):
            return None
        fields = row(**kw)
        log.warning("CHAT ERROR %s %s: %s", fields["title"], fields["action"], fields["detail"][:300])
    except Exception:
        return None
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _save(client or "", member, fields)
        return None
    return loop.run_in_executor(None, _save, client or "", member, fields)  # the database may be far
