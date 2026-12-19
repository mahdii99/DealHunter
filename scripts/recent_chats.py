"""Shoppers' recent chats for the owner's review: what each visitor wrote, what the agent did (search / ask / answer,
how many results), the errors they saw, wrong-result reports and feedback, plus the full saved chats of signed-in
shoppers (their answers included). Reads the site database (DATABASE_URL), changes nothing.

Usage: python -m scripts.recent_chats [--days N] [--out file.json]

The output holds what shoppers wrote, so the workflow (recent-chats.yml) encrypts it with the reviewer's public key
before uploading: the repository is public and so are its run files. No emails or names: visitors are the hashed ids
the events table already keeps, signed-in shoppers their account id.
"""
import json
import os
import sys
import time

from app import db


def _arg(name: str, default: str) -> str:
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def _when(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(t + 2 * 3600))  # Cairo time (UTC+2)


def collect(days: float) -> dict:
    since = time.time() - days * 86400
    run = db._db.run
    hidden = {c for (c,) in run("SELECT client FROM hidden_visitors")}
    events = run("SELECT at, kind, client, member, detail, request, store, title, action, results, cached FROM events "
                 "WHERE at > ? AND kind IN ('turn', 'chat_error', 'problem', 'llm', 'click') ORDER BY at", (since,))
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
            errors.append(row)
        elif kind == "problem":
            problems.append({"at": row["at"], "kind": action, "detail": detail, "request": request})
            continue
        elif kind == "llm":
            if action != "turn":
                continue
            row.update(type="llm", calls=results, request=request)
        elif kind == "click":
            row.update(type="click", store=store, product=title, request=request, place=results)
        visitors.setdefault(client, []).append(row)
    chats = []
    for user, cid, title, data, updated in run("SELECT user_id, id, title, data, updated_at FROM chats "
                                                 "WHERE updated_at > ? ORDER BY updated_at", (since,)):
        try:
            data = json.loads(data)
        except ValueError:
            pass
        chats.append({"user": user, "id": cid, "title": title, "updated": _when(updated), "data": data})
    reports = [dict(zip(("at", "reason", "request", "url", "store", "title", "price", "client"), (_when(r[0]),) + r[1:]))
               for r in run("SELECT at, reason, request, url, store, title, price, client FROM reports WHERE at > ? "
                            "ORDER BY at", (since,))]
    feedback = [dict(zip(("at", "kind", "message", "lang", "client"), (_when(r[0]),) + r[1:]))
                for r in run("SELECT at, kind, message, lang, client FROM feedback WHERE at > ? ORDER BY at", (since,))]
    return {"since": _when(since), "days": days,
            "visitors": [{"client": c, "hidden": c in hidden, "rows": rows} for c, rows in visitors.items()
                         if any(r["type"] in ("turn", "error") for r in rows)],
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
