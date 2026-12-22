"""Paid spots ("إعلان"): a store or brand pays to be shown on /deals and the store pages, the way deal and price sites
in Europe sell them (hotukdeals "Sponsored", Ceneo promoted offers, idealo Ads).

Ready before anyone pays, so a store that asks can be on the page the same day. Rules that keep the shopper's trust:
- every spot says "إعلان" on it, its link is rel="sponsored", and it sits in its own box above the page's list;
- it never changes the order, the prices or the "deal" labels of anything else on the page;
- only the owner adds one (/admin), each with an end date, and at most MAX_SHOWN are shown at a time;
- no price is written on a spot: a price shown on this site is one we read on the store page (the shop's own words
  go in `note`, which says what's on offer without a number we didn't check).
Kept in the settings table (one small JSON list); nothing is shown while it's empty.
"""
from __future__ import annotations

import secrets
import time

from . import db

KEY = "sponsored"
MAX_SHOWN = 3
PLACES = ("deals", "stores")
_CACHE: dict = {}
CACHE_SECONDS = 60


def items() -> list[dict]:
    return list((db.get_setting(KEY) or {}).get("items") or [])


def add(title: str, url: str, store: str, note: str, image: str, places: list[str], until: float) -> dict:
    item = {"id": secrets.token_hex(4), "title": title, "url": url, "store": store, "note": note, "image": image,
            "places": [p for p in places if p in PLACES] or list(PLACES), "until": until, "added": time.time()}
    db.set_setting(KEY, {"items": items() + [item]})
    _CACHE.clear()
    return item


def remove(item_id: str) -> bool:
    now = items()
    kept = [i for i in now if i.get("id") != item_id]
    db.set_setting(KEY, {"items": kept})
    _CACHE.clear()
    return len(kept) < len(now)


def shown(place: str, now: float | None = None, every: list[dict] | None = None) -> list[dict]:
    """The spots running now on this page, newest first, at most MAX_SHOWN."""
    now = now or time.time()
    if every is None:
        if time.time() - _CACHE.get("at", 0) > CACHE_SECONDS:
            try:
                _CACHE.update(items=items(), at=time.time())
            except Exception:  # a busy database: the page goes out without spots, never waits for them
                _CACHE.setdefault("items", [])
        every = _CACHE.get("items") or []
    live = [i for i in every if place in (i.get("places") or PLACES) and (i.get("until") or 0) > now]
    return sorted(live, key=lambda i: -(i.get("added") or 0))[:MAX_SHOWN]
