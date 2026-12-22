"""Paid spots ("إعلان"): a store or brand pays to be shown on our pages, the way deal and price sites in Europe sell
them (hotukdeals "Sponsored", Ceneo promoted offers, idealo Ads).

Ready before anyone pays, so a store that asks can be on the page the same day. Rules that keep the shopper's trust:
- every spot says "إعلان" on it, its link is rel="sponsored", and it sits in its own box (top or bottom of the page);
- it never changes the order, the prices or the "deal" labels of anything else on the page;
- only the owner adds or edits one (/admin), each with an end date (and an optional start date), at most MAX_SHOWN
  shown at a time in one box;
- no price is written on a spot: a price shown on this site is one we read on the store page (the shop's own words
  go in `title` / `note`, both optional, which say what's on offer without a number we didn't check).

Pictures: a link, a photo the owner uploaded from their phone or computer (kept in the settings table under its own
key, served from /sp-img/<id>), or, when neither is given, the brand's own picture read from its link (the page's
share picture, else its site's, else the site's icon).
Kept in the settings table (one small JSON list); nothing is shown while it's empty.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import secrets
import time
from html import unescape
from urllib.parse import urljoin, urlparse

from . import db

log = logging.getLogger(__name__)

KEY = "sponsored"
STATS_KEY = "sponsored_stats"
IMAGE_KEY = "sponsored_img_"  # + the spot's id: an uploaded photo {"mime", "b64", "v"}
MAX_SHOWN = 3
# where a spot can be shown: our pages that carry a box for it (the app shows the same places)
PLACES = ("deals", "stores", "prices", "product", "coupons", "brands", "guides")
PLACE_NAMES = {"deals": "العروض", "stores": "المتاجر", "prices": "الأسعار ومؤشر الأسعار", "product": "صفحات المنتجات",
               "coupons": "أكواد الخصم", "brands": "البراندات", "guides": "أدلة الشراء"}
SPOTS = ("top", "bottom")  # in the page: under its title, or under its list
MAX_IMAGE_BYTES = 600_000  # the admin page shrinks a photo to ~50-150 KB before sending it
_MAGIC = {"image/jpeg": (b"\xff\xd8\xff",), "image/png": (b"\x89PNG\r\n\x1a\n",), "image/webp": (b"RIFF",)}
_CACHE: dict = {}
CACHE_SECONDS = 60
_IMAGES: dict[str, tuple[str, bytes]] = {}  # id -> (mime, bytes): an uploaded photo is read from the database once
_VIEWS: dict[str, int] = {}  # shown since the last save
_STATS_SAVED = [time.time()]
STATS_SAVE_SECONDS = 600


class BadImage(ValueError):
    pass


def items() -> list[dict]:
    return list((db.get_setting(KEY) or {}).get("items") or [])


def _save(every: list[dict]) -> None:
    db.set_setting(KEY, {"items": every})
    _CACHE.clear()


def _clean(item: dict) -> dict:
    item["places"] = [p for p in item.get("places") or () if p in PLACES] or ["deals", "stores"]
    item["spot"] = item.get("spot") if item.get("spot") in SPOTS else "top"
    return item


def add(title: str, url: str, store: str, note: str, image: str, places: list[str], until: float,
        start: float = 0, spot: str = "top", image_from: str = "", item_id: str | None = None) -> dict:
    item = _clean({"id": item_id or secrets.token_hex(4), "title": title, "url": url, "store": store, "note": note,
                   "image": image, "image_from": image_from if image else "", "places": places, "spot": spot,
                   "start": start or 0, "until": until, "paused": False, "added": time.time()})
    _save(items() + [item])
    return item


def update(item_id: str, **changes) -> dict | None:
    """The owner edits a running spot: any of its words, link, picture, places, place in the page, dates, or pauses it."""
    every = items()
    item = next((i for i in every if i.get("id") == item_id), None)
    if item is None:
        return None
    allowed = {"title", "url", "store", "note", "image", "image_from", "places", "spot", "start", "until", "paused"}
    item.update({k: v for k, v in changes.items() if k in allowed and v is not None})
    if not item.get("image"):
        item["image_from"] = ""
    item["edited"] = time.time()
    _clean(item)
    _save(every)
    return item


def remove(item_id: str) -> bool:
    now = items()
    kept = [i for i in now if i.get("id") != item_id]
    _save(kept)
    if len(kept) < len(now):
        drop_image(item_id)
    return len(kept) < len(now)


def running(item: dict, now: float) -> bool:
    return not item.get("paused") and (item.get("start") or 0) <= now < (item.get("until") or 0)


def shown(place: str, now: float | None = None, every: list[dict] | None = None, spot: str | None = None) -> list[dict]:
    """The spots running now on this page (in that part of it, when `spot` is given), newest first, at most
    MAX_SHOWN in each part."""
    now = now or time.time()
    if every is None:
        if time.time() - _CACHE.get("at", 0) > CACHE_SECONDS:
            try:
                _CACHE.update(items=items(), at=time.time())
            except Exception:  # a busy database: the page goes out without spots, never waits for them
                _CACHE.setdefault("items", [])
        every = _CACHE.get("items") or []
    live = sorted((i for i in every if place in (i.get("places") or PLACES) and running(i, now)),
                  key=lambda i: -(i.get("added") or 0))
    if spot is not None:
        return [i for i in live if (i.get("spot") or "top") == spot][:MAX_SHOWN]
    tops = [i for i in live if (i.get("spot") or "top") == "top"][:MAX_SHOWN]
    bottoms = [i for i in live if i.get("spot") == "bottom"][:MAX_SHOWN]
    return tops + bottoms


# --- how often each spot was seen (clicks are the /go clicks with src "sp-<id>", counted in the events table)

def seen(spots: list[dict]) -> None:
    for i in spots:
        _VIEWS[i["id"]] = _VIEWS.get(i["id"], 0) + 1
    if time.time() - _STATS_SAVED[0] > STATS_SAVE_SECONDS:
        save_stats()


def save_stats() -> None:
    """Adds the views counted in memory to the saved ones (one small write every STATS_SAVE_SECONDS at most)."""
    _STATS_SAVED[0] = time.time()
    if not _VIEWS:
        return
    got = dict(_VIEWS)
    _VIEWS.clear()
    try:
        saved = db.get_setting(STATS_KEY) or {}
        views = saved.get("views") or {}
        for k, n in got.items():
            views[k] = int(views.get(k) or 0) + n
        db.set_setting(STATS_KEY, {"views": views})
    except Exception:  # a busy database: keep counting, save next time
        for k, n in got.items():
            _VIEWS[k] = _VIEWS.get(k, 0) + n


def views() -> dict[str, int]:
    saved = ((db.get_setting(STATS_KEY) or {}).get("views") or {})
    return {k: int(saved.get(k) or 0) + _VIEWS.get(k, 0) for k in set(saved) | set(_VIEWS)}


def click_src(item: dict) -> str:
    return "sp-" + item["id"]


# --- pictures

def read_upload(data_url: str) -> tuple[str, bytes]:
    """(mime, bytes) of a photo the owner picked on their phone or computer, sent by the admin page as a data: URL.
    Raises BadImage when it isn't a small JPEG, PNG or WebP picture."""
    m = re.match(r"data:(image/(?:jpeg|png|webp));base64,(.+)", data_url or "", re.S)
    if not m:
        raise BadImage("الصورة لازم تكون JPG أو PNG أو WebP")
    mime, b64 = m.group(1), re.sub(r"\s+", "", m.group(2))
    if len(b64) * 3 // 4 > MAX_IMAGE_BYTES:
        raise BadImage("الصورة كبيرة قوي")
    try:
        raw = base64.b64decode(b64, validate=True)
    except ValueError:
        raise BadImage("الصورة مش سليمة")
    if not raw.startswith(_MAGIC[mime]) or (mime == "image/webp" and raw[8:12] != b"WEBP"):
        raise BadImage("الملف ده مش صورة")
    return mime, raw


def save_image(item_id: str, mime: str, raw: bytes) -> str:
    """Keeps an uploaded photo and gives the address the pages show it from (a new address for a new photo, so
    browsers that kept the old one fetch it again)."""
    v = hashlib.sha1(raw).hexdigest()[:10]
    db.set_setting(IMAGE_KEY + item_id, {"mime": mime, "b64": base64.b64encode(raw).decode(), "v": v})
    _IMAGES[item_id] = (mime, raw)
    return f"/sp-img/{item_id}?v={v}"


def image(item_id: str) -> tuple[str, bytes] | None:
    if item_id not in _IMAGES:
        got = db.get_setting(IMAGE_KEY + item_id) or {}
        if not got.get("b64"):
            return None
        _IMAGES[item_id] = (got["mime"], base64.b64decode(got["b64"]))
    return _IMAGES[item_id]


def drop_image(item_id: str) -> None:
    _IMAGES.pop(item_id, None)
    try:
        if db.get_setting(IMAGE_KEY + item_id):
            db.set_setting(IMAGE_KEY + item_id, {})
    except Exception:
        log.warning("sponsored: old picture of %s not cleared", item_id)


_META = r"<meta[^<>]+(?:property|name)=[\"']{p}[\"'][^<>]*content=[\"']([^\"']+)|<meta[^<>]+content=[\"']([^\"']+)[\"'][^<>]*(?:property|name)=[\"']{p}[\"']"
_ICON = re.compile(r"<link[^<>]+rel=[\"'][^\"']*(apple-touch-icon|icon)[^\"']*[\"'][^<>]*>", re.I)


def picture_in(html: str, base: str) -> str:
    """The page's own share picture (og:image / twitter:image), else its biggest icon: the brand's picture."""
    for prop in ("og:image", "og:image:secure_url", "twitter:image"):
        m = re.search(_META.format(p=re.escape(prop)), html, re.I)
        if m and (got := (m.group(1) or m.group(2) or "").strip()):
            return urljoin(base, unescape(got))
    icons = []
    for tag in _ICON.finditer(html):
        href = re.search(r"href=[\"']([^\"']+)", tag.group(0), re.I)
        if not href:
            continue
        size = re.search(r"sizes=[\"'](\d+)", tag.group(0), re.I)
        score = (2 if tag.group(1).lower() == "apple-touch-icon" else 1) * 1000 + int(size.group(1) if size else 0)
        icons.append((score, urljoin(base, unescape(href.group(1).strip()))))
    return max(icons)[1] if icons else ""


async def find_picture(url: str, client=None) -> str:
    """The brand's own picture for a spot added with none: read from its link, else from its site's home page,
    else its site's icon. "" when nothing was found (the page then shows the shop icon)."""
    from . import netguard
    host = urlparse(url).hostname or ""
    home = f"https://{host}/"
    own = client is None
    client = client or netguard.guarded_client(timeout=8, follow_redirects=True,
                                               headers={"User-Agent": "Mozilla/5.0 (compatible; CatchnaBot/1.0)"})
    try:
        for page in dict.fromkeys((url, home)):
            try:
                r = await client.get(page)
            except Exception as e:
                log.info("sponsored picture: %s %s", host, type(e).__name__)
                continue
            if r.status_code < 400:
                got = picture_in(r.text[:400_000], str(r.url))
                if got.startswith("https://"):
                    return got
        return f"https://{host}/favicon.ico" if host else ""
    finally:
        if own:
            await client.aclose()

