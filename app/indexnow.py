"""IndexNow (Bing, Yandex, Seznam, Naver): after the product pages are checked again, the site tells the search engines
which page addresses are new or changed, so they come back for them within hours instead of whenever they next crawl.
Free, no account: the key below is public by design (search engines read it at /<key>.txt to see that the site sent
the list). Only once the site has its own domain (SITE_URL, not onrender.com), and each address at most once a day."""
from __future__ import annotations

import logging
import os
import time
from urllib.parse import urlparse

import httpx

log = logging.getLogger("uvicorn.error")

KEY = os.getenv("INDEXNOW_KEY", "d9a87eb72ffebc7b4cb558596e36251c").strip()
ENDPOINT = "https://api.indexnow.org/indexnow"
MAX_URLS = 10_000  # one request holds at most this many addresses
RESEND_HOURS = 20  # an address sent less than this long ago isn't sent again (search engines dislike repeats)

_SENT: dict[str, float] = {}


def home() -> str:
    """https://catchna.com, or "" while the site lives on onrender.com (IndexNow is for the site's own domain)."""
    site = os.getenv("SITE_URL", "").strip().rstrip("/")
    host = (urlparse(site).hostname or "").lower()
    return "" if not host or host.endswith(".onrender.com") else site


def page_urls(listed: list[dict], index_paths: list[str]) -> list[str]:
    """The search pages a product-page run touches: each product page and price index page, Arabic and English."""
    site = home()
    if not site:
        return []
    paths = ["/p", "/en/p", "/prices", "/en/prices"]
    paths += [f"{lang}/p/{p['slug']}" for p in listed for lang in ("", "/en")]
    paths += [f"{lang}/prices/{path}" for path in index_paths for lang in ("", "/en")]
    return [site + p for p in paths]


async def submit(urls: list[str], now: float | None = None) -> dict:
    """Sends the addresses not sent in the last RESEND_HOURS. Never raises: a refused ping only waits for the next run."""
    site, now = home(), now or time.time()
    fresh = [u for u in dict.fromkeys(urls) if u not in _SENT or now - _SENT[u] >= RESEND_HOURS * 3600][:MAX_URLS]
    if not site or not KEY or not fresh:
        return {"sent": 0}
    body = {"host": urlparse(site).hostname, "key": KEY, "keyLocation": f"{site}/{KEY}.txt", "urlList": fresh}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(ENDPOINT, json=body, headers={"Content-Type": "application/json; charset=utf-8"})
    except httpx.HTTPError as e:
        log.warning("indexnow: %s", type(e).__name__)
        return {"sent": 0, "error": type(e).__name__}
    if r.status_code in (200, 202):
        _SENT.update(dict.fromkeys(fresh, now))
        log.info("indexnow: %d addresses sent (%s)", len(fresh), r.status_code)
        return {"sent": len(fresh), "status": r.status_code}
    log.warning("indexnow: refused %s: %s", r.status_code, r.text[:200])
    return {"sent": 0, "status": r.status_code}
