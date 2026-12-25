"""What our emails look like: one card per product (picture, name, price, store) with a button to that product.

Mail apps drop <style> blocks, flex and web fonts, so everything is tables and inline styles. English product names sit
in their own left-to-right line: written inside an Arabic sentence, the name, the prices and the store ran into each
other (mahdy, 2026-12-25). Every email also has a plain-text copy and a link that stops the alert emails.
"""
import hashlib
import hmac
import re
from html import escape
from urllib.parse import quote

from . import accounts, affiliate, coupons
from .money import text_ar
from .theme import LIGHT as C

FONT = "font-family:'Segoe UI',Tahoma,Arial,sans-serif"
NAME_CHARS = 90
NOTE = "الأسعار اتشيّكت من صفحة المتجر قبل الميل بشوية وممكن تتغير، فبص على السعر قبل ما تطلب."


# ---------- the "stop these emails" link ----------

def _sign(user_id: str) -> str:
    return hmac.new(accounts._secret(), f"mail-stop|{user_id}".encode(), hashlib.sha256).hexdigest()


def stop_token(user_id: str) -> str:
    """Works without signing in and never expires, and can only turn that account's alert emails off."""
    return f"{user_id}|{_sign(user_id)}"


def read_stop_token(token: str) -> str | None:
    user_id, _, sig = (token or "").rpartition("|")
    return user_id if user_id and hmac.compare_digest(sig.encode(), _sign(user_id).encode()) else None


# ---------- the parts ----------

def _name(title: str) -> str:
    title = " ".join((title or "").split())
    if len(title) <= NAME_CHARS:
        return title
    return title[:NAME_CHARS].rsplit(" ", 1)[0].rstrip(" -,،") + "…"


def _store(d: dict) -> str:
    return coupons.STORE_NAMES.get(coupons.domain_of(d.get("url") or "")) or d.get("store") or ""


def _card(d: dict) -> str:
    """d: title, price and was as text, pct, store, link, image, note (all optional but title, price, link)."""
    link, name = escape(d["link"]), escape(_name(d["title"]))
    way = "rtl" if re.search("[\u0600-\u06ff]", name) else "ltr"
    pic = (f'<td width="104" valign="top" style="padding:14px 14px 14px 0"><a href="{link}"><img src="{escape(d["image"])}" '
           f'width="104" height="104" alt="" style="display:block;width:104px;height:104px;object-fit:contain;'
           f'background:#ffffff;border:0;border-radius:8px"></a></td>') if d.get("image") else ""
    was = (f'<span style="color:{C["muted"]};font-size:14px;text-decoration:line-through;white-space:nowrap">'
           f'{escape(d["was"])}</span>') if d.get("was") else ""
    pct = (f'&nbsp; <span dir="ltr" style="background:{C["deal-soft"]};color:{C["deal"]};font-size:13px;font-weight:bold;'
           f'padding:2px 8px;border-radius:10px;white-space:nowrap">-{d["pct"]}%</span>') if d.get("pct") else ""
    store = f'<div style="color:{C["muted"]};font-size:13px;padding-top:4px">من {escape(d["store"])}</div>' if d.get("store") else ""
    note = f'<div style="color:{C["muted"]};font-size:13px;padding-top:4px">{escape(d["note"])}</div>' if d.get("note") else ""
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#ffffff;'
            f'border:1px solid {C["border"]};border-radius:12px;margin:0 0 12px"><tr>{pic}'
            f'<td valign="top" align="right" style="padding:14px">'
            f'<div dir="{way}" style="text-align:right;font-size:15px;line-height:1.45"><a href="{link}" '
            f'style="color:{C["text"]};text-decoration:none">{name}</a></div>'
            f'<div style="padding-top:8px"><span style="color:{C["deal"]};font-size:20px;font-weight:bold;'
            f'white-space:nowrap">{escape(d["price"])}</span></div>'
            f'<div style="padding-top:2px">{was}{pct}</div>{store}{note}'
            f'<table role="presentation" cellpadding="0" cellspacing="0" align="right" style="margin-top:12px"><tr>'
            f'<td style="background:{C["accent"]};border-radius:8px"><a href="{link}" style="display:inline-block;'
            f'padding:9px 18px;color:#ffffff;font-size:14px;font-weight:bold;text-decoration:none">افتح المنتج</a></td>'
            f'</tr></table></td></tr></table>')


def _page(n: dict, site: str, intro: str, cards: list[dict], more: tuple[str, str] | None = None) -> tuple[str, str]:
    """The whole email: (html, plain text)."""
    stop = f"{site}/email/stop?t={quote(stop_token(n['user_id']), safe='')}"
    hello = f"أهلاً {n['name']}،" if n.get("name") else "أهلاً،"
    all_link = (f'<p style="text-align:center;margin:18px 0 6px"><a href="{escape(more[1])}" style="color:{C["accent"]};'
                f'font-size:15px;font-weight:bold">{escape(more[0])}</a></p>') if more else ""
    small = f'style="color:{C["muted"]};font-size:12px;line-height:1.7;margin:10px 0 0;text-align:center"'
    grey = f'style="color:{C["muted"]}"'
    html = (f'<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
            f'<body style="margin:0;padding:0;background:{C["bg"]}">'
            f'<table role="presentation" dir="rtl" width="100%" cellpadding="0" cellspacing="0" style="background:{C["bg"]};{FONT}">'
            f'<tr><td align="center" style="padding:20px 12px"><table role="presentation" dir="rtl" width="100%" '
            f'cellpadding="0" cellspacing="0" style="max-width:560px"><tr><td align="right" style="color:{C["text"]};{FONT}">'
            f'<p style="margin:0 0 16px"><a href="{escape(site)}" style="color:{C["accent"]};font-size:20px;'
            f'font-weight:bold;text-decoration:none">Catchna</a></p>'
            f'<p style="font-size:16px;line-height:1.7;margin:0 0 16px">{escape(hello)}<br>{escape(intro)}</p>'
            f'{"".join(map(_card, cards))}{all_link}'
            f'<p {small}>{escape(NOTE)}</p>'
            f'<p {small}>وصلك الميل ده عشان إيميلات التنبيه شغالة في حسابك على Catchna. الرد عليه مبيوصلناش، '
            f'<a href="{escape(site)}/contact" {grey}>كلمنا من هنا</a> أو '
            f'<a href="{escape(stop)}" {grey}>وقّف إيميلات التنبيه</a>.</p>'
            f'</td></tr></table></td></tr></table></body></html>')
    lines = [hello, intro, ""]
    for d in cards:
        lines += [_name(d["title"]), d["price"] + (f" بدل {d['was']}" if d.get("was") else "")
                  + (f" من {d['store']}" if d.get("store") else "")]
        lines += [d["note"]] if d.get("note") else []
        lines += [d["link"], ""]
    lines += [f"{more[0]}: {more[1]}", ""] if more else []
    lines += [NOTE, f"عشان توقّف إيميلات التنبيه: {stop}"]
    return html, "\n".join(lines)


def _link(url: str, site: str) -> str:
    """Through /go, so the click is counted; straight to the store where its program forbids a redirect (Amazon)."""
    return affiliate.direct_link(url) or f"{site}/go?u={quote(url, safe='')}&src=email"


# ---------- the emails ----------

def interest_deals(n: dict, site: str) -> tuple[str, str, str]:
    """(subject, html, text) of the deals in the sections a shopper picked. n: from interests.make_all."""
    cards = [{"title": d["title"], "price": text_ar(d["price"]), "was": text_ar(d["was"]) if d.get("was") else "",
              "pct": d.get("pct"), "store": _store(d), "link": _link(d["url"], site),
              "image": f"{site}/img?f=jpg&u={quote(d['image'], safe='')}"
              if str(d.get("image") or "").startswith("https://") else ""} for d in n["rows"]]
    best = cards[0]
    # the first product itself: "54 عرض في..." says nothing about what is inside
    subject = f"نزل لـ {best['price']}" + (f" بدل {best['was']}" if best["was"] else "") + f": {_name(best['title'])[:60].rstrip()}"
    intro = "لقينالك العرض ده في الأقسام اللي اخترتها:" if len(cards) == 1 else "دي أحسن العروض النهارده في الأقسام اللي اخترتها:"
    return subject, *_page(n, site, intro, cards, ("شوف كل العروض", site + n["url"]))


def price_drop(n: dict, site: str) -> tuple[str, str, str]:
    """(subject, html, text) for a followed product that got cheaper. n: from accounts.prices_seen."""
    d = n["drop"]
    card = {**d, "store": _store({"url": n["url"], "store": d.get("store")}), "link": affiliate.link(n["url"])}
    return n["title"], *_page(n, site, "المنتج اللي بتتابعه سعره نزل:", [card])
