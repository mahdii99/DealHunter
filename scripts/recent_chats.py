"""Shoppers' recent chats for the owner's review: what each visitor wrote, what the agent did (search / ask / answer,
how many results), the errors they saw, wrong-result reports and feedback, plus the full saved chats of signed-in
shoppers (their answers included). Reads the site database (DATABASE_URL), changes nothing.

Usage: python -m scripts.recent_chats [--days N] [--out file.json]

The output holds what shoppers wrote, so the workflow (recent-chats.yml) encrypts it with the reviewer's public key
before uploading: the repository is public and so are its run files. Only what a review needs leaves the database
(outside review 2026-12-19): no emails or names; visitors and signed-in shoppers get numbers that hold for this file
only (never the site's visitor cookie id or account id, so nothing links back to a person or across exports); emails
and phone numbers typed in messages, feedback and saved chats are blanked; at most MAX_DAYS back.
"""
import json
import os
import re
import sys
import time

from app import db


def _arg(name: str, default: str) -> str:
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


MAX_DAYS = 7
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<!\d)(?:\+|00)?\d(?:[\s-]?\d){9,13}(?!\d)")  # 10+ digits: phones, cards, national ids
_URL_OR_PRIVATE = re.compile(rf"(https?://\S+)|{_EMAIL.pattern}|{_PHONE.pattern}")


_OUR_TIMES = {"at", "updated", "since"}


def _scrub(v):
    """Strings with emails and phone-like numbers blanked, in nested data too."""
    if isinstance(v, str):  # (links kept whole: product ids in store addresses are long numbers too)
        return _URL_OR_PRIVATE.sub(lambda m: m.group(0) if m.group(1) else "[إيميل]" if "@" in m.group(0) else "[رقم]", v)
    if isinstance(v, list):
        return [_scrub(x) for x in v]
    if isinstance(v, dict):  # (our own times "2026-12-19 10:20" are 12 digits: never blanked)
        return {k: x if k in _OUR_TIMES else _scrub(x) for k, x in v.items()}
    return v


class _Alias:
    """The same person gets the same number in this file, and a different one in the next export."""

    def __init__(self, prefix: str):
        self.prefix, self.ids = prefix, {}

    def __call__(self, key) -> str | None:
        if key in (None, ""):
            return None
        return self.ids.setdefault(key, f"{self.prefix}{len(self.ids) + 1}")


def _when(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(t + 2 * 3600))  # Cairo time (UTC+2)


def collect(days: float) -> dict:
    days = min(max(days, 0.0), MAX_DAYS)
    visitor, member_of = _Alias("v"), _Alias("u")
    since = time.time() - days * 86400
    run = db._db.run
    hidden = {c for (c,) in run("SELECT client FROM hidden_visitors")}
    events = run("SELECT at, kind, client, member, detail, request, store, title, action, results, cached FROM events "
                 "WHERE at > ? AND kind IN ('visit', 'turn', 'chat_error', 'problem', 'llm', 'click') ORDER BY at", (since,))
    visitors: dict[str, list] = {}
    errors, problems = [], []
    for at, kind, client, member, detail, request, store, title, action, results, cached in events:
        row = {"at": _when(at)}
        if kind == "turn":
            row.update(type="turn", said=detail, searched=request, did=action, results=results, cached=cached,
                       member=bool(member))
        elif kind == "chat_error":
            row.update(type="error", kind=action, where=title, store=store, status=results, detail=detail,
                       request=request)
            errors.append(_scrub(row))
        elif kind == "problem":
            problems.append(_scrub({"at": row["at"], "kind": action, "detail": detail, "request": request}))
            continue
        elif kind == "llm":
            if action != "turn":
                continue
            row.update(type="llm", calls=results, request=request)
        elif kind == "visit":  # where the visitor came from (a site's host name, "self" = another page of ours)
            row.update(type="visit", came_from=detail, page=request, device=action)
        elif kind == "click":
            row.update(type="click", store=store, product=title, request=request, place=results)
        visitors.setdefault(client, []).append(_scrub(row))
    real = set(db.real_clients(since, time.time()))  # browsers that ran the page (not our checks), owner hidden
    chats = []
    for user, cid, title, data, updated in run("SELECT user_id, id, title, data, updated_at FROM chats "
                                                 "WHERE updated_at > ? ORDER BY updated_at", (since,)):
        try:
            data = json.loads(data)
        except ValueError:
            pass
        chats.append(_scrub({"user": member_of(user), "title": title, "updated": _when(updated), "data": data}))
    reports = [_scrub(dict(zip(("at", "reason", "request", "url", "store", "title", "price", "client"),
                               (_when(r[0]),) + r[1:-1] + (visitor(r[-1]),))))
               for r in run("SELECT at, reason, request, url, store, title, price, client FROM reports WHERE at > ? "
                            "ORDER BY at", (since,))]
    feedback = [_scrub(dict(zip(("at", "kind", "message", "lang", "client"), (_when(r[0]),) + r[1:-1] + (visitor(r[-1]),))))
                for r in run("SELECT at, kind, message, lang, client FROM feedback WHERE at > ? ORDER BY at", (since,))]
    # the answers saved for the same requests (kept for the next shopper who asks the same): what a visitor with no
    # account was shown, which the events only count (mahdy 2026-12-28: were a pizza search's 3 results right?)
    asked = {(r.get("searched") or "").strip().lower() for rows in visitors.values() for r in rows if r["type"] == "turn"}
    answers = []
    for key, saved_at, payload in run("SELECT key, saved_at, payload FROM searches WHERE saved_at > ? AND payload LIKE ? "
                                      "ORDER BY saved_at", (since, '%"results"%')):
        try:
            data = json.loads(payload)
        except ValueError:
            continue
        request = str(data.get("request") or data.get("query") or "").strip().lower() if isinstance(data, dict) else ""
        if isinstance(data, dict) and (request in asked or any(a and a in key.lower() for a in asked)):
            answers.append(_scrub({"at": _when(saved_at), "key": key, "answer": {k: data.get(k) for k in (
                "request", "understood", "summary", "count", "results", "follow_ups", "unchecked")}}))
    return {"since": _when(since), "days": days, "answers": answers,
            "visitors": [{"client": visitor(c), "hidden": c in hidden, "real": c in real, "rows": rows}
                         for c, rows in visitors.items() if any(r["type"] in ("turn", "error", "visit") for r in rows)],
            "errors": errors, "problems": problems, "chats": chats, "reports": reports, "feedback": feedback}


def main():
    out = collect(float(_arg("--days", "3")))
    if os.getenv("DATABASE_URL") and not db._db.pg:
        sys.exit("can't reach DATABASE_URL")
    path = _arg("--out", "recent_chats.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, default=str)
    turns = sum(1 for v in out["visitors"] for r in v["rows"] if r["type"] == "turn")
    print(f"{len(out['visitors'])} visitors, {turns} messages, {len(out['errors'])} errors, {len(out['chats'])} saved "
          f"chats, {len(out['reports'])} reports, {len(out['feedback'])} feedback since {out['since']} Cairo")


if __name__ == "__main__":
    main()
