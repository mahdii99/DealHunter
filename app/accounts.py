"""Shopper accounts: Google sign-in, saved preferences and region, followed products, notifications.

Stored with the prices (app/db.py): Postgres when DATABASE_URL is set (free Supabase, survives Render restarts),
else the local SQLite file.

Sign-in: the page shows Google's "Sign in with Google" button (GOOGLE_CLIENT_ID), Google gives it a signed ID token,
we check that token with Google and keep the shopper signed in with a signed cookie (SESSION_SECRET). No passwords
are ever stored here.

Price-drop alerts: a shopper follows a product (one product page at one store). Whenever we see that page's price
again lower than the last price we saw (in anyone's search, or in the scheduled re-check, see main.check_watches),
the shopper gets a notification on the site, and an email when they allowed it and BREVO_API_KEY is set.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import time

import httpx

from . import db
from .money import text_ar

log = logging.getLogger("uvicorn.error")

COOKIE = "dh_session"
SESSION_DAYS = 30
MAX_WATCHES = 50          # followed products per shopper
MAX_CHATS = 30            # saved conversations per shopper: the oldest goes when a new one is saved
REGIONS = ("EG", "SA", "AE")
# Preferences a shopper can save, with their defaults. Unknown keys sent by the page are ignored.
PREFS = {
    "hide_unsure_shops": False,  # show only famous / trusted shops (trust 60+)
    "interests": [],             # sections the shopper picked (app/interests.py INTEREST_GROUPS keys)
    "deal_alerts": "daily",      # how often deals in those sections are sent: instant / daily / weekly / off
    "interests_asked": False,    # the interests tiles were shown once (picked or skipped): not asked again
}

# The tables (users, watches, notifications) live in the same database as the prices: see app/db.py.


class Unavailable(Exception):
    """DATABASE_URL is set but Postgres can't be reached right now, so db.py is on its temporary local file.
    That's fine for prices, but accounts written there would be lost: account requests fail until it's back."""


class _Accounts:
    def run(self, sql: str, args: tuple = ()) -> list[tuple]:
        rows = db._db.run(sql, args)
        if os.getenv("DATABASE_URL") and not db._db.pg:
            raise Unavailable()
        return rows


_db = _Accounts()


def close() -> None:
    db.close()


# ---------- sign-in ----------

class AuthError(Exception):
    pass


def google_client_id() -> str:
    return os.getenv("GOOGLE_CLIENT_ID", "").strip()


def enabled() -> bool:
    return bool(google_client_id())


async def verify_google(credential: str, client: httpx.AsyncClient | None = None) -> dict:
    """Google's ID token from the sign-in button -> {"id", "email", "name", "picture"}. Google checks the signature;
    we check it was made for OUR site (aud), by Google (iss), is still valid and the email is verified."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=10)
    try:
        r = await client.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": credential})
    except httpx.HTTPError as e:
        raise AuthError(f"google unreachable: {type(e).__name__}")
    finally:
        if own:
            await client.aclose()
    if r.status_code != 200:
        raise AuthError("invalid token")
    d = r.json()
    if d.get("aud") != google_client_id():
        raise AuthError("token for another site")
    if d.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise AuthError("not issued by google")
    if int(d.get("exp", 0)) < time.time():
        raise AuthError("token expired")
    if str(d.get("email_verified")).lower() != "true" or not d.get("email") or not d.get("sub"):
        raise AuthError("email not verified")
    return {"id": "g:" + d["sub"], "email": d["email"], "name": d.get("name") or d["email"].split("@")[0],
            "picture": d.get("picture") or ""}


def _secret() -> bytes:
    s = os.getenv("SESSION_SECRET", "")
    if not s:  # fine on your own PC; on a server set SESSION_SECRET or everyone is signed out on each restart
        s = _secret.fallback  # type: ignore[attr-defined]
    return s.encode()


_secret.fallback = hashlib.sha256(os.urandom(32)).hexdigest()  # type: ignore[attr-defined]


def make_session(user_id: str, now: float | None = None) -> str:
    exp = int((now or time.time()) + SESSION_DAYS * 86400)
    body = f"{user_id}|{exp}"
    return body + "|" + hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()


def read_session(token: str | None) -> str | None:
    """The signed cookie -> the user id, or None when missing, edited or expired."""
    if not token or token.count("|") != 2:
        return None
    user_id, exp, sig = token.split("|")
    good = hmac.new(_secret(), f"{user_id}|{exp}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, good) or not exp.isdigit() or int(exp) < time.time():
        return None
    return user_id


# ---------- users and preferences ----------

_USER_COLS = "id, email, name, picture, market, email_alerts, prefs, created_at"


def _user(row) -> dict:
    uid, email, name, picture, mk, alerts, prefs, created = row
    saved = json.loads(prefs or "{}")
    return {"id": uid, "email": email, "name": name, "picture": picture, "market": mk,
            "email_alerts": bool(alerts), "prefs": {k: _pref(k, saved.get(k, v)) for k, v in PREFS.items()},
            "created_at": created}


def _pref(key: str, value):
    """A preference as its default's type; a bad value (an unknown section, a frequency we don't have) is dropped."""
    default = PREFS[key]
    if key == "interests":
        from . import interests
        return interests.clean(value if isinstance(value, (list, tuple)) else [])
    if key == "deal_alerts":
        from . import interests
        return value if value in interests.FREQUENCIES else default
    if isinstance(default, bool):
        return bool(value)
    return value


def upsert_user(info: dict) -> dict:
    """First sign-in creates the account (region not chosen yet); later ones refresh the name and photo."""
    now = time.time()
    _db.run("INSERT INTO users (id, email, name, picture, created_at, last_login) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET email = excluded.email, name = excluded.name, "
            "picture = excluded.picture, last_login = excluded.last_login",
            (info["id"], info["email"][:200], info["name"][:100], info["picture"][:500], now, now))
    return get_user(info["id"])


def get_user(user_id: str | None) -> dict | None:
    if not user_id:
        return None
    rows = _db.run(f"SELECT {_USER_COLS} FROM users WHERE id = ?", (user_id,))
    return _user(rows[0]) if rows else None


def update_user(user_id: str, market: str | None = None, email_alerts: bool | None = None,
                prefs: dict | None = None) -> dict | None:
    user = get_user(user_id)
    if not user:
        return None
    if market is not None:
        if market not in REGIONS:
            raise ValueError("unknown region")
        _db.run("UPDATE users SET market = ? WHERE id = ?", (market, user_id))
    if email_alerts is not None:
        _db.run("UPDATE users SET email_alerts = ? WHERE id = ?", (int(bool(email_alerts)), user_id))
    if prefs:
        from . import interests
        merged = {**user["prefs"], **{k: _pref(k, v) for k, v in prefs.items() if k in PREFS
                                      and (k != "deal_alerts" or v in interests.FREQUENCIES)}}  # a bad one: kept as it was
        _db.run("UPDATE users SET prefs = ? WHERE id = ?", (json.dumps(merged), user_id))
    return get_user(user_id)


def delete_user(user_id: str) -> None:
    """Everything we keep about a shopper goes (the "delete my account" button)."""
    for table, col in (("notifications", "user_id"), ("watches", "user_id"), ("chats", "user_id"),
                       ("push_tokens", "user_id"), ("visitor_accounts", "user_id"), ("interest_sent", "user_id"),
                       ("users", "id")):
        _db.run(f"DELETE FROM {table} WHERE {col} = ?", (user_id,))


# ---------- saved conversations ----------

def save_chat(user_id: str, chat_id: str, title: str, data: dict) -> None:
    now = time.time()
    _db.run("INSERT INTO chats (id, user_id, title, data, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (user_id, id) DO UPDATE SET title = excluded.title, data = excluded.data, "
            "updated_at = excluded.updated_at",
            (chat_id, user_id, title[:200], json.dumps(data, ensure_ascii=False), now))
    old = _db.run("SELECT id FROM chats WHERE user_id = ? ORDER BY updated_at DESC LIMIT 1000 OFFSET ?",
                  (user_id, MAX_CHATS))
    for (cid,) in old:
        _db.run("DELETE FROM chats WHERE user_id = ? AND id = ?", (user_id, cid))


def list_chats(user_id: str) -> list[dict]:
    """Newest first, without the conversations themselves (the sidebar list)."""
    return [{"id": i, "title": t, "updated_at": u} for i, t, u in
            _db.run("SELECT id, title, updated_at FROM chats WHERE user_id = ? ORDER BY updated_at DESC", (user_id,))]


def get_chat(user_id: str, chat_id: str) -> dict | None:
    rows = _db.run("SELECT id, title, data, updated_at FROM chats WHERE user_id = ? AND id = ?", (user_id, chat_id))
    if not rows:
        return None
    i, t, d, u = rows[0]
    return {"id": i, "title": t, "data": json.loads(d), "updated_at": u}


def delete_chat(user_id: str, chat_id: str) -> bool:
    found = _db.run("SELECT id FROM chats WHERE user_id = ? AND id = ?", (user_id, chat_id))
    _db.run("DELETE FROM chats WHERE user_id = ? AND id = ?", (user_id, chat_id))
    return bool(found)


# ---------- followed products ----------

_WATCH_COLS = "id, url, title, store, image, market, first_price, price, target_price, created_at, wanted"


def _watch(row) -> dict:
    return dict(zip(("id", "url", "title", "store", "image", "market", "first_price", "price", "target_price",
                     "created_at", "wanted"), row))


def add_watch(user_id: str, url: str, title: str, store: str, price: float, market: str, image: str = "",
              target_price: float | None = None, wanted: str = "") -> dict:
    """`wanted`: the option the shopper searched for (e.g. "مقاس 46"): the scheduled check reads the page for it and
    alerts only when that option is in stock, at that option's price."""
    if not get_watch(user_id, url) and len(list_watches(user_id)) >= MAX_WATCHES:
        raise ValueError("too many")
    now = time.time()
    _db.run("INSERT INTO watches (user_id, url, title, store, image, market, first_price, price, target_price, "
            "created_at, checked_at, wanted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (user_id, url) DO UPDATE SET target_price = excluded.target_price, wanted = excluded.wanted",
            (user_id, url[:1000], title[:300], store[:100], (image or "")[:1000], market, price, price,
             target_price, now, now, (wanted or "").strip()[:80]))
    return get_watch(user_id, url)


def get_watch(user_id: str, url: str) -> dict | None:
    rows = _db.run(f"SELECT {_WATCH_COLS} FROM watches WHERE user_id = ? AND url = ?", (user_id, url))
    return _watch(rows[0]) if rows else None


def list_watches(user_id: str) -> list[dict]:
    return [_watch(r) for r in _db.run(f"SELECT {_WATCH_COLS} FROM watches WHERE user_id = ? ORDER BY created_at DESC",
                                       (user_id,))]


def remove_watch(user_id: str, watch_id: int) -> bool:
    found = _db.run("SELECT id FROM watches WHERE id = ? AND user_id = ?", (watch_id, user_id))
    _db.run("DELETE FROM watches WHERE id = ? AND user_id = ?", (watch_id, user_id))
    return bool(found)


def urls_to_check(older_than: float, limit: int) -> list[str]:
    """Followed product pages not seen for a while (oldest first), for the scheduled re-check."""
    rows = _db.run("SELECT url, MIN(checked_at) AS c FROM watches GROUP BY url HAVING MIN(checked_at) < ? "
                   "ORDER BY c LIMIT ?", (time.time() - older_than, limit))
    return [r[0] for r in rows]


def followed(url: str) -> tuple[str, dict[str, set[float]]]:
    """A followed page's title and, for each option its followers want ("" = none), the prices they last saw
    (for the scheduled re-check)."""
    rows = _db.run("SELECT title, price, wanted FROM watches WHERE url = ?", (url,))
    wanted: dict[str, set[float]] = {}
    for _, price, w in rows:
        wanted.setdefault(w or "", set()).add(price)
    return (rows[0][0] if rows else ""), wanted


def _money(n: float, mk: str) -> str:
    cur = {"EG": "ج.م", "SA": "ر.س", "AE": "د.إ"}.get(mk, "")
    return text_ar(n, sign=cur or None, mk=mk)  # (piasters in words: "44 جنيه و95 قرش", never "44,95")


def prices_seen(results: list[dict]) -> list[dict]:
    """New prices of product pages (from the re-check). Each follower whose last seen price is higher gets a
    notification (when at/below their target, if they set one). A result is for the followers who want its
    option ("wanted", "" = none): a page's price for one size isn't news to someone waiting for another size.
    Returns the notifications made."""
    made = []
    now = time.time()
    urls = list({r["url"] for r in results if r.get("url") and r.get("price")})
    if not urls:
        return made
    # one query to find which of these pages anyone follows (most searches: none), not one per result
    followed = {row[0] for row in _db.run(f"SELECT DISTINCT url FROM watches WHERE url IN ({','.join('?' * len(urls))})",
                                          tuple(urls))}
    for r in results:
        url, price = r.get("url"), r.get("price")
        if url not in followed or not price or r.get("in_stock") is False:
            continue
        rows = _db.run("SELECT w.id, w.user_id, w.title, w.store, w.market, w.price, w.target_price, w.first_price, "
                       "w.image, u.email, u.name, u.email_alerts FROM watches w JOIN users u ON u.id = w.user_id "
                       "WHERE w.url = ? AND w.wanted = ?", (url, r.get("wanted") or ""))
        for wid, uid, title, store, mk, last, target, first, image, email, name, alerts in rows:
            if price < last - 0.5 and (target is None or price <= target):
                body = f"نزل من {_money(last, mk)} لـ {_money(price, mk)} في {store}"
                if r.get("wanted"):
                    body += f"، و{r['wanted']} متاح"
                if first > price:
                    body += f" (أقل بـ {round((first - price) / first * 100)}% من وقت ما تابعته)"
                n = notify(uid, "price_drop", f"السعر نزل: {title[:80]}", body, url,
                           [{"title": title, "price": price, "was": last, "pct": round((last - price) / last * 100),
                             "store": store, "url": url, "image": image,
                             "note": f"{r['wanted']} متاح" if r.get("wanted") else ""}])
                made.append(n | {"email": email, "name": name, "email_alerts": bool(alerts),
                                 "drop": {"title": title, "price": _money(price, mk), "was": _money(last, mk), "store": store,
                                          "note": f"{r['wanted']} متاح" if r.get("wanted") else ""}})
            _db.run("UPDATE watches SET price = ?, checked_at = ? WHERE id = ?", (price, now, wid))
    return made


def checked(url: str) -> None:
    """The re-check looked at this page (even if no price was found), so it isn't retried right away."""
    _db.run("UPDATE watches SET checked_at = ? WHERE url = ?", (time.time(), url))


# ---------- notifications ----------

CARD_KEYS = ("title", "price", "was", "pct", "store", "url", "image", "note")


def notify(user_id: str, kind: str, title: str, body: str, url: str = "", cards: list[dict] | None = None) -> dict:
    """cards: the products it names (CARD_KEYS), drawn as product cards in the site's and the app's list. The body says
    the same in plain text, for the phone's own notification and for older app versions."""
    now = time.time()
    kept = json.dumps([{k: d[k] for k in CARD_KEYS if d.get(k)} for d in cards], ensure_ascii=False) if cards else ""
    _db.run("INSERT INTO notifications (user_id, kind, title, body, url, created_at, deals) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, kind, title[:200], body[:500], url[:1000], now, kept))
    # its id goes to the phone with the push notification (app/push.py), so the app never shows it twice
    nid = _db.run("SELECT MAX(id) FROM notifications WHERE user_id = ?", (user_id,))[0][0]
    return {"id": nid, "user_id": user_id, "kind": kind, "title": title, "body": body, "url": url, "created_at": now}


# price-drop alerts sent before 2026-11-15 15:30 UTC (this fix going live) could carry another item's price (read anywhere on the page):
# they're removed once; the followed products stay as they are
LOOSE_ALERTS_BEFORE = 1794756600


def drop_loose_price_alerts() -> int:
    rows = _db.run("SELECT COUNT(*) FROM notifications WHERE kind = 'price_drop' AND created_at < ?",
                   (LOOSE_ALERTS_BEFORE,))
    if rows[0][0]:
        _db.run("DELETE FROM notifications WHERE kind = 'price_drop' AND created_at < ?", (LOOSE_ALERTS_BEFORE,))
    return rows[0][0]


def list_notifications(user_id: str, limit: int = 30) -> list[dict]:
    rows = _db.run("SELECT id, kind, title, body, url, created_at, seen, deals FROM notifications WHERE user_id = ? "
                   "ORDER BY created_at DESC LIMIT ?", (user_id, limit))
    return [dict(zip(("id", "kind", "title", "body", "url", "created_at", "seen", "deals"),
                     r[:6] + (bool(r[6]), json.loads(r[7]) if r[7] else _cards_in(r[3])))) for r in rows]


_OLD_LINE = re.compile(r"^• (.+): ([\d,]+) ج\.م(?: بدل ([\d,]+) ج\.م \(-(\d+)%\))? من (.+)$", re.M)


def _cards_in(body: str) -> list[dict]:
    """The products in a deals message saved before 2026-12-25, when it was only text (no address or picture)."""
    def num(s):
        return int(s.replace(",", "")) if s else None
    return [{"title": t, "price": num(p), "was": num(w), "pct": num(pct), "store": store}
            for t, p, w, pct, store in _OLD_LINE.findall(body)]


def unseen_count(user_id: str) -> int:
    return _db.run("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND seen = 0", (user_id,))[0][0]


def mark_seen(user_id: str) -> None:
    _db.run("UPDATE notifications SET seen = 1 WHERE user_id = ? AND seen = 0", (user_id,))


def users_in(market: str) -> list[str]:
    return [r[0] for r in _db.run("SELECT id FROM users WHERE market = ?", (market,))]


# ---------- email (optional) ----------

def email_enabled() -> bool:
    return bool(os.getenv("BREVO_API_KEY") and os.getenv("MAIL_FROM"))


async def send_email(client: httpx.AsyncClient, to: str, name: str, subject: str, html: str, text: str) -> bool:
    """Through Brevo's free plan (300 emails/day, no card). Render's free plan blocks SMTP ports, so Gmail SMTP
    won't work there; an HTTP email API does. The content is written in app/mail.py; Brevo adds the List-Unsubscribe
    header itself."""
    if not email_enabled():
        return False
    try:
        r = await client.post("https://api.brevo.com/v3/smtp/email", timeout=15,
                              headers={"api-key": os.environ["BREVO_API_KEY"], "accept": "application/json"},
                              json={"sender": {"name": "Catchna", "email": os.environ["MAIL_FROM"]},
                                    "to": [{"email": to, "name": name}], "subject": subject,
                                    "htmlContent": html, "textContent": text})
    except httpx.HTTPError as e:
        log.warning("email to user failed: %s", type(e).__name__)
        return False
    if r.status_code >= 300:
        log.warning("email failed: %s %s", r.status_code, r.text[:200])
    return r.status_code < 300
