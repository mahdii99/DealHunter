"""What a shopper is interested in, and deal alerts for those sections (mahdy 2026-12-24).

At sign-up (or once, for accounts made before this) the shopper picks the sections they care about from tiles of
the sections we really carry (INTEREST_GROUPS, made of catalog.CATEGORIES keys). After a new deals list is made
(main._build_deals), each shopper who picked sections gets ONE notification with the best new deals in them: in the
site's bell, on their phone (app/push.py) and by email when they allowed alert emails.

Ideas taken from other sites (see the thread "إشعارات عروض حسب اهتمامات العميل"):
- SHEIN / Pinterest / news apps: a grid of big tiles at sign-up, "pick a few", a skip button, editable later in
  settings (Slickdeals shoppers complain they can't find where to change their categories: here it's in settings).
- Slickdeals deal alerts: only deals that pass a quality bar ("Frontpage" deals), and the shopper chooses how often.
  Our bar: a discount we measured ourselves (deals.sure / deals.proven: below our own 30-day low, or a "before"
  price our history saw the page ask), never a store's unproven claim.
- Deal apps that flood shoppers get muted: one message per run at most, a few deals in it, each product only once
  in SENT_DAYS, and the shopper picks instant / daily / weekly / off.

Prices: only deals whose store page was opened in the last CHECKED_WITHIN are sent. The list also carries deals from
earlier runs whose page didn't answer this time (deals._carried): their price may be hours old, so they wait for a
run that confirms them. The message says prices change.
"""
from __future__ import annotations

import json
import logging
import time

from . import catalog, deals, query
from .money import text_ar
from .utils import count_ar

log = logging.getLogger("uvicorn.error")

# key, Arabic name, English name, the catalog sections it covers. Order = the order of the tiles.
INTEREST_GROUPS: list[dict] = [
    {"key": "phones", "ar": "موبايلات وتابلت", "en": "Phones & tablets", "cats": ["phones", "tablets"]},
    {"key": "computers", "ar": "لابتوب وكمبيوتر", "en": "Laptops & computers", "cats": ["laptops", "computing"]},
    {"key": "electronics", "ar": "شاشات وإلكترونيات", "en": "TVs & electronics",
     "cats": ["tvs", "electronics"]},
    {"key": "appliances", "ar": "أجهزة كهربائية", "en": "Home appliances",
     "cats": ["washers", "fridges", "acs", "heaters", "cookers", "vacuums", "appliances"]},
    {"key": "kitchen", "ar": "البيت والمطبخ", "en": "Home & kitchen", "cats": ["home", "microwaves", "airfryers"]},
    {"key": "accessories", "ar": "إكسسوارات وسماعات", "en": "Accessories & headphones",
     "cats": ["mobile_acc", "headphones", "smartwatches", deals.ACCESSORY]},
    {"key": "fashion", "ar": "ملابس وموضة", "en": "Clothes & fashion", "cats": ["fashion"]},
    {"key": "shoes", "ar": "كوتشيات وأحذية", "en": "Shoes", "cats": ["shoes"]},
    {"key": "perfumes", "ar": "برفانات", "en": "Perfumes", "cats": ["perfumes", "deodorants"]},
    {"key": "beauty", "ar": "ميكب وعناية", "en": "Makeup & care",
     "cats": ["makeup", "skincare", "haircare", "hair_tools", "beauty"]},
    {"key": "kids", "ar": "ألعاب أطفال وبيبي", "en": "Toys & baby", "cats": ["toys", "baby"]},
    {"key": "gaming", "ar": "ألعاب فيديو", "en": "Video games", "cats": ["gaming"]},
    {"key": "sports", "ar": "رياضة", "en": "Sports", "cats": ["sports"]},
    {"key": "grocery", "ar": "سوبر ماركت", "en": "Groceries", "cats": ["grocery"]},
    {"key": "auto", "ar": "مستلزمات العربيات", "en": "Car accessories", "cats": ["auto"]},
]
GROUP_KEYS = [g["key"] for g in INTEREST_GROUPS]
_BY_KEY = {g["key"]: g for g in INTEREST_GROUPS}
_GROUPS_OF: dict[str, list[str]] = {}
for _g in INTEREST_GROUPS:
    for _c in _g["cats"]:
        _GROUPS_OF.setdefault(_c, []).append(_g["key"])

# how often a shopper hears from us, and the least time between two messages
FREQUENCIES = {"instant": 0.0, "daily": 20 * 3600.0, "weekly": 6.5 * 86400, "off": None}
DEFAULT_FREQUENCY = "daily"
PER_MESSAGE = 3   # deals named in one message (the link opens the rest)
SENT_DAYS = 14    # a product named to a shopper isn't named to them again for this long
CHECKED_WITHIN = 2 * 3600  # a price in a message was read on its store page at most this long ago
KIND = "deal"     # notifications.kind of these messages


def clean(keys) -> list[str]:
    """Only known groups, each once, in the tiles' order."""
    if isinstance(keys, str):
        keys = [keys]
    got = {str(k) for k in keys or []}
    return [k for k in GROUP_KEYS if k in got]


def groups_of(d: dict) -> list[str]:
    """The interest groups a deal belongs to: its section, and for the mixed sections (accessories, flash deals,
    the broad store sections) also the kind of product its title names (a TV in "flash" is for TV shoppers)."""
    cat = d.get("category") or ""
    out = list(_GROUPS_OF.get(cat, []))
    if not out or cat in ("flash", deals.ACCESSORY) or catalog.CATEGORIES.get(cat, {}).get("broad"):
        for kind in query.kinds_in(d.get("title") or ""):
            out += [g for g in _GROUPS_OF.get(deals.KIND_CATEGORY.get(kind, ""), []) if g not in out]
    return out


def good(d: dict, now: float) -> bool:
    """A discount we measured ourselves (the Telegram digest's bar), with a title, a price and a store to name."""
    if not (d.get("title") and d.get("price") and d.get("url") and d.get("store")):
        return False
    return bool(deals.sure(d, now) or deals.proven(d))


def _sendable(d: dict, sent: set[str], now: float) -> bool:
    return d.get("url") not in sent and now - (d.get("checked_at") or 0) <= CHECKED_WITHIN and good(d, now)


def counts(rows: list[dict], now: float | None = None) -> dict[str, int]:
    """How many measured deals each group has in today's list (shown on the tiles: "12 عرض النهارده")."""
    now = now or time.time()
    out = dict.fromkeys(GROUP_KEYS, 0)
    for d in rows:
        if good(d, now):
            for g in groups_of(d):
                out[g] += 1
    return out


def _named(d: dict, now: float) -> dict:
    """What a message says about a deal: its price, and the "before" price and percent we measured ourselves."""
    held = deals.sure(d, now) or d
    return {k: d.get(k) for k in ("title", "price", "store", "url", "image")} | {"was": held.get("was"), "pct": held.get("pct")}


def _line(d: dict) -> str:
    was, pct = d["was"], d["pct"]
    title = " ".join((d.get("title") or "").split())[:70]
    off = f" بدل {text_ar(was)}، خصم {pct}%" if was and pct else ""
    # the name on its own line: English inside an Arabic line mixes the name, the prices and the store (mahdy, 2026-12-25)
    return f"{title}\n{text_ar(d['price'])}{off}، من {d.get('store')}\n"


def message_for(user: dict, rows: list[dict], sent: set[str], now: float) -> dict | None:
    """The one message this shopper gets from this list, or None (nothing new and good in their sections).
    user: {"interests": [...]}; sent: product pages already named to them in the last SENT_DAYS."""
    wanted = clean(user.get("interests"))
    if not wanted:
        return None
    # each section the shopper picked, its best deal first, in turn (so 3 phone deals don't hide the perfume one)
    queues: dict[str, list[dict]] = {g: [] for g in wanted}
    for d in rows:  # rows come in the page's order (best of each section first)
        if not _sendable(d, sent, now):
            continue
        g = next((g for g in groups_of(d) if g in queues), None)
        if g:
            queues[g].append(d)
    found = {g: len(q) for g, q in queues.items()}
    picked: list[tuple[str, dict]] = []
    seen: set[str] = set()
    while len(picked) < PER_MESSAGE and any(queues.values()):
        for g in wanted:
            while queues[g] and queues[g][0]["url"] in seen:
                queues[g].pop(0)
            if queues[g] and len(picked) < PER_MESSAGE:
                d = queues[g].pop(0)
                picked.append((g, d))
                seen.add(d["url"])
    if not picked:
        return None
    names = []
    for g, _ in picked:
        if _BY_KEY[g]["ar"] not in names:
            names.append(_BY_KEY[g]["ar"])
    shown = " و".join(names) if len(names) <= 2 else "، ".join(names[:-1]) + " و" + names[-1]
    title = f"{count_ar(sum(found[g] for g in {g for g, _ in picked}), 'عرض')} في {shown}"
    named = [_named(d, now) for _, d in picked]
    body = "\n".join(_line(d) for d in named)
    body += "\nالأسعار اتشيّكت من صفحة المتجر من شوية وممكن تتغير، فبص على السعر قبل ما تطلب."
    cats = {d.get("category") for _, d in picked}
    url = f"/deals?cat={next(iter(cats))}" if len(cats) == 1 else "/deals"
    return {"title": title, "body": body, "url": url, "deals": [d["url"] for d in named], "rows": named}


def due(prefs: dict, last: float | None, now: float) -> bool:
    gap = FREQUENCIES.get(prefs.get("deal_alerts") or DEFAULT_FREQUENCY, FREQUENCIES[DEFAULT_FREQUENCY])
    if gap is None:
        return False
    return not last or now - last >= gap


# ---------- database ----------

def subscribers(market: str = "EG") -> list[dict]:
    """Accounts in this market that picked at least one section and didn't turn deal alerts off."""
    from . import accounts
    out = []
    for uid, email, name, alerts, prefs in accounts._db.run(
            "SELECT id, email, name, email_alerts, prefs FROM users WHERE market = ?", (market,)):
        p = json.loads(prefs or "{}")
        if clean(p.get("interests")) and p.get("deal_alerts", DEFAULT_FREQUENCY) != "off":
            out.append({"id": uid, "email": email, "name": name, "email_alerts": bool(alerts),
                        "interests": clean(p.get("interests")), "prefs": p})
    return out


def history(user_id: str, now: float) -> tuple[set[str], float | None]:
    """(product pages named to this shopper in the last SENT_DAYS, when the last deals message went)."""
    from . import accounts
    rows = accounts._db.run("SELECT url, sent_at FROM interest_sent WHERE user_id = ? AND sent_at > ?",
                            (user_id, now - SENT_DAYS * 86400))
    last = accounts._db.run(f"SELECT MAX(created_at) FROM notifications WHERE user_id = ? AND kind = '{KIND}'",
                            (user_id,))[0][0]
    return {r[0] for r in rows}, last


def remember(user_id: str, urls: list[str], now: float) -> None:
    from . import accounts
    for u in urls:
        accounts._db.run("INSERT INTO interest_sent (user_id, url, sent_at) VALUES (?, ?, ?)", (user_id, u, now))
    accounts._db.run("DELETE FROM interest_sent WHERE user_id = ? AND sent_at < ?", (user_id, now - SENT_DAYS * 86400))


def make_all(rows: list[dict], market: str = "EG", now: float | None = None) -> list[dict]:
    """Every message due from this deals list, saved in each shopper's notifications (the bell). Returns them, with
    the shopper's email and email choice, for main to send by push and email."""
    from . import accounts
    now = now or time.time()
    out = []
    for user in subscribers(market):
        sent, last = history(user["id"], now)
        if not due(user["prefs"], last, now):
            continue
        m = message_for(user, rows, sent, now)
        if not m:
            continue
        n = accounts.notify(user["id"], KIND, m["title"], m["body"], m["url"], m["rows"])
        remember(user["id"], m["deals"], now)
        out.append({**n, "rows": m["rows"], "email": user["email"], "name": user["name"], "email_alerts": user["email_alerts"]})
    if out:
        log.info("interest deal alerts: %d shoppers", len(out))
    return out
