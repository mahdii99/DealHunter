"""Today's best checked deals posted to the site's Telegram channel (a deals digest, like the newsletters and channels
European deal sites run to bring shoppers back).

Off until the owner sets both TELEGRAM_BOT_TOKEN (from @BotFather) and TELEGRAM_CHANNEL (the channel's @name, with
the bot added as an admin). Then, after a new deals list is made, at most one post every TELEGRAM_EVERY_HOURS
(default 24): the top deals we measured ourselves (a drop below our own 30-day low, or a store discount our history
backs), never a store's unproven claim. Each line links to the store through our /go (counted, our code added) and
says when its price was checked; prices change, so the post says to check the store page.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

import httpx

from . import db, deals
from .money import text_ar

log = logging.getLogger("uvicorn.error")

KEY = "telegram_last_post"
TOP = 6


def enabled() -> bool:
    return bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHANNEL"))


def every_hours() -> float:
    try:
        return max(6.0, float(os.getenv("TELEGRAM_EVERY_HOURS", "24")))
    except ValueError:
        return 24.0


def picks(rows: list[dict], now: float | None = None) -> list[dict]:
    """The deals for a post: measured ones only, the ones we are surest of first, one per store in turn."""
    now = now or time.time()
    good = [d for d in deals.sure_first(rows) if deals.sure(d, now) or deals.proven(d)]
    out, seen = [], set()
    for d in good:  # one per store first, so a post isn't six offers of one shop
        if d.get("store") not in seen:
            out.append(d)
            seen.add(d.get("store"))
    out += [d for d in good if d not in out]
    return out[:TOP]


def message(rows: list[dict], site: str, now: float | None = None) -> str:
    """The post's text (Telegram HTML)."""
    from html import escape as e
    from urllib.parse import quote
    now = now or time.time()
    lines = ["🔥 <b>أحسن عروض النهارده اللي اتأكدنا منها بنفسنا</b>", ""]
    for d in picks(rows, now):
        held = deals.sure(d, now)
        was = held["was"] if held else d.get("was")
        pct = held["pct"] if held else d.get("pct")
        url = f"{site}/go?src=telegram&u={quote(d['url'], safe='')}"
        # Telegram keeps an href as written (it doesn't turn &amp; back into &), and the URL is already encoded
        lines.append(f"• <a href=\"{url}\">{e((d.get('title') or '')[:90])}</a>")
        lines.append(f"  {text_ar(d['price'])}" + (f" بدل {text_ar(was)} (-{pct}%)" if was and pct else "")
                     + f" · {e(d.get('store') or '')}")
    lines += ["", "الأسعار اتشيّكت من صفحة المتجر في آخر ساعات وبتتغير، فبص على السعر في صفحة المتجر قبل ما تطلب.",
              f"كل العروض: {site}/deals"]
    return "\n".join(lines)


async def maybe_post(rows: list[dict], site: str) -> bool:
    """Posts today's digest when it's on, due, and there are at least 3 measured deals. True when it posted."""
    if not enabled():
        return False
    now = time.time()
    last = (await asyncio.to_thread(db.get_setting, KEY) or {}).get("at") or 0
    if now - last < every_hours() * 3600 or len(picks(rows, now)) < 3:
        return False
    token, channel = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHANNEL"]
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                  json={"chat_id": channel, "text": message(rows, site, now), "parse_mode": "HTML",
                                        "disable_web_page_preview": True})
        if r.status_code != 200:
            log.warning("telegram: post refused (%s)", r.status_code)  # (never the token in the log)
            return False
    except httpx.HTTPError as err:
        log.warning("telegram: %s", type(err).__name__)
        return False
    await asyncio.to_thread(db.set_setting, KEY, {"at": now})
    return True
