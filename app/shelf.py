"""The shelf: the full product lists of many small stores, read ahead of time and searched here in milliseconds.

Why (mahdy 2026-12-24, comparing us with another Egyptian price site): a search opened stores only once the shopper
asked, so the first offer took 5-24 s and shops with much lower prices were never seen (an RTX 5060 at 25,999 while
our cheapest was 60,089).

How it stays free: the lists are read by a GitHub Actions job (scripts/build_shelf.py), not by the server, into one
small SQLite file kept as a release file of the repository. The server only downloads that file when it changed: no
database rows, no database traffic, no page parsing on its 0.1 CPU.

What is read: the public product data that WooCommerce and Shopify shops publish themselves (app/stores/woo.py,
app/stores/shopify.py), robots.txt first and with our own crawler name. A shop is added by its address alone (SHOPS);
nothing about how to read it is written per shop.

A price from the shelf is never shown as it is: every offer is opened on its own shop first (agent.checked_only).
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import re
import sqlite3
import statistics
import threading
import time

import httpx

from . import market, trust
from .models import Product
from .query import AR_VOCAB, is_accessory
from .stores import shopify, woo

log = logging.getLogger("uvicorn.error")

# Shops whose own public product data can be read. Which platform a shop runs is found out by the job.
SHOPS = [
    "softlink-eg.com", "elhodatell.com", "techmartme.com", "pctech-eg.com", "solidhardware.store", "evotecheg.com",
    "compunilestore.com", "compu-station.com", "tpc-store.com", "vstore1.com", "barakacomputer.net", "meststores.com",
    "alarabiya-computer.com", "wifigroup.shop", "shikostore.com", "tharaastore.com", "planetgate.net",
    "moreshopping.com", "smartkoshk.com", "ahw.store", "compumarts.com", "ennap.com", "kimostore.net", "dream2000.com",
    "myxprs.com", "wazen.eg", "shaheeneg.com", "ehabgroup.com", "alfouadpharmacies.com", "tradelinestores.com",
]

# Shops with no public product data: their category pages, read with the price list's own reader (catalog.read_listing).
# {n} = every page of the category. Read by the job too, so they cost the server's monthly traffic nothing.
PAGES = {
    "elghazawy.com": [f"https://elghazawy.com/en/sub-category/{s}?page={{n}}" for s in (
        "smart-phone", "tablet", "laptop", "smart-tv", "refrigerators-and-freezers", "washing-machines", "dishwasher",
        "air-conditioners", "cooker", "water-heaters", "kitchen-appliances", "small-home-appliances")],
    "aghezty.com": [f"https://aghezty.com/en/{s}/?page={{n}}" for s in (
        "TVs", "Refrigerator", "Freezers", "washing-machines", "Dish-washer", "Air-Conditioner", "cookers", "Water-Heater",
        "MICROWAVE", "Air-Fryer", "Coffee-Espresso-Makers")],
    "amanstores.com": [f"https://www.amanstores.com/en/{s}/" for s in (  # (one page each: it answers no page number)
        "mobiles", "laptops", "headphones-and-headsets", "large-appliances", "large-appliances/washing-machines")],
}

URL = os.getenv("SHELF_URL", "https://github.com/mahdii99/dealhunter/releases/download/shelf-latest/shelf.db.gz")
PATH = os.getenv("SHELF_PATH", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "shelf.db"))
FRESH_HOURS = 36     # an older list isn't searched
CHECK_EVERY = 7200   # seconds between two looks for a newer file (it is built twice a day)
MAX_BYTES = 80_000_000
ROWS = 400           # matches read for one request
MIN_TRUST = 35       # the same bar as the price list's (catalog.MIN_TRUST)
LOW_SHARE = 0.35     # far under the middle price of the matches: a part or an accessory whose title doesn't say so

_UNITS = "gb|tb|mb|hz|khz|mhz|ghz|w|mah|mm|cm|inch|kg|g|l|ml"
_JOIN_UNIT = re.compile(rf"(?<![a-z0-9])(\d+(?:\.\d+)?)[\s-]+({_UNITS})(?![a-z0-9])")
_TOKEN = re.compile(r"[a-z0-9]+(?:\.[0-9]+[a-z]*)?|[\u0621-\u064a]+")
_GLUED = re.compile(r"^([a-z]*\d{3,})([a-z]{2,5})$")   # 9060xt = 9060 xt
_UNIT_TOKEN = re.compile(rf"^\d+(?:\.\d+)?(?:{_UNITS})$")
# a word right after the model number that makes it another product ("5060 Ti", "16 Pro Max")
_VERSIONS = {"ti", "super", "xt", "xtx", "gre", "plus", "pro", "max", "ultra", "mini", "lite", "fe", "air", "slim",
             "neo", "edge", "fold", "flip", "note"}
# what a thing is called in general: a title with the model number often leaves it out ("RTX 5060", no "graphics card")
_KIND_WORDS = {w for v in AR_VOCAB.values() for w in v.split()} | {"graphics", "card", "gpu", "cpu", "processor"}
_FOR = {"for", "compatible", "fits", "لجهاز", "متوافق"}


def words(text: str) -> list[str]:
    """A title's or a request's words, written one way: '128 GB' and '128gb' are the same word."""
    t = (text or "").lower().replace("gigabytes", "gb").replace("™", " ").replace("®", " ")
    t = re.sub(r"[أإآ]", "ا", t).replace("ة", "ه").replace("ى", "ي")
    return _TOKEN.findall(_JOIN_UNIT.sub(r"\1\2", t))


def index_text(title: str) -> str:
    """The words a title is found by: '9060XT' is found by '9060 xt' too, and the other way round."""
    ws = words(title)
    more = []
    for w in ws:
        if (m := _GLUED.match(w)) and not _UNIT_TOKEN.match(w):
            more += [m.group(1), m.group(2)]
    for a, b in zip(ws, ws[1:]):
        if a.isdigit() and len(a) >= 3 and re.fullmatch(r"[a-z]{2,5}", b):
            more.append(a + b)
    return " ".join(ws + more)


def create(path: str) -> sqlite3.Connection:
    """An empty shelf file (scripts/build_shelf.py fills it)."""
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE info(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE shops(domain TEXT PRIMARY KEY, trust INTEGER, signals TEXT, kind TEXT);
        CREATE TABLE items(id INTEGER PRIMARY KEY, domain TEXT, title TEXT, price REAL, old_price REAL, url TEXT UNIQUE,
                           image TEXT);
        CREATE TABLE drops(url TEXT PRIMARY KEY, hist TEXT);
        CREATE VIRTUAL TABLE found USING fts5(words, content='', tokenize="unicode61 remove_diacritics 0 tokenchars '.'");
    """)
    return c


def add(c: sqlite3.Connection, domain: str, products: list[Product]) -> int:
    n = 0
    for p in products:
        cur = c.execute("INSERT OR IGNORE INTO items(domain, title, price, old_price, url, image) VALUES(?,?,?,?,?,?)",
                        (domain, p.title, p.price, p.old_price, p.url, p.image))
        if cur.rowcount:
            c.execute("INSERT INTO found(rowid, words) VALUES(?,?)", (cur.lastrowid, index_text(p.title)))
            n += 1
    return n


# ---- the server's side ----
_lock = threading.Lock()
_state: dict = {"looked": 0.0, "etag": "", "built": 0.0}


def _built(path: str) -> float:
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return float(c.execute("SELECT value FROM info WHERE key='built'").fetchone()[0])
    finally:
        c.close()


def refresh(force: bool = False) -> bool:
    """Downloads the shelf file when there is a newer one. Run in a worker thread; True when a new one is in use."""
    if not URL or (not force and time.time() - _state["looked"] < CHECK_EVERY) or not _lock.acquire(blocking=False):
        return False
    part = f"{PATH}.part"
    try:
        _state["looked"] = time.time()
        os.makedirs(os.path.dirname(PATH), exist_ok=True)
        headers = {"If-None-Match": _state["etag"]} if _state["etag"] else {}
        with httpx.stream("GET", URL, headers=headers, follow_redirects=True, timeout=60) as r:
            if r.status_code != 200:
                if r.status_code != 304:
                    log.info("shelf: no file (%s)", r.status_code)
                return False
            size = 0
            with open(part + ".gz", "wb") as f:
                for chunk in r.iter_bytes(65536):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ValueError("shelf file too big")
                    f.write(chunk)
            etag = r.headers.get("etag", "")
        with gzip.open(part + ".gz", "rb") as src, open(part, "wb") as dst:
            size = 0
            while chunk := src.read(262144):
                size += len(chunk)
                if size > MAX_BYTES * 4:
                    raise ValueError("shelf file too big")
                dst.write(chunk)
        built = _built(part)
        os.replace(part, PATH)
        _state.update(etag=etag, built=built)
        log.info("shelf: new list in use, read %.1f h ago", (time.time() - built) / 3600)
        return True
    except Exception as e:  # searches go on without it
        log.warning("shelf: not refreshed: %s: %s", type(e).__name__, e)
        return False
    finally:
        for f in (part, part + ".gz"):
            try:
                os.remove(f)
            except OSError:
                pass
        _lock.release()


def ready() -> bool:
    if not _state["built"] and os.path.exists(PATH):
        try:
            _state["built"] = _built(PATH)
        except Exception:
            return False
    return time.time() - _state["built"] < FRESH_HOURS * 3600


DROPS_PER_SHOP = 15  # of one shop's real drops, the biggest: each is a page the server opens


def drops() -> list[dict]:
    """The products whose price really fell, by the job's own readings of the shop (scripts/build_shelf.py keeps them,
    at most one a day): store, title, price, url, image, old_price, hist ([time, price], oldest first). None until a
    shop was read for a week. The price is still checked on the product's page before anyone sees it."""
    if market.current().code != "EG" or not ready():
        return []
    c = sqlite3.connect(f"file:{PATH}?mode=ro", uri=True)
    try:
        rows = c.execute("SELECT i.domain, i.title, i.price, i.old_price, i.url, i.image, d.hist, s.trust, s.kind FROM drops d "
                         "JOIN items i ON i.url = d.url JOIN shops s ON s.domain = i.domain").fetchall()
    except sqlite3.Error as e:  # (a file made before this table)
        log.info("shelf: no drops read: %s", e)
        return []
    finally:
        c.close()
    out: dict[str, list[dict]] = {}
    for domain, title, price, old, url, image, hist, score, kind in rows:
        if not trust.is_known(url) and (score or 0) < MIN_TRUST:
            continue
        if kind == "shopify":
            shopify.remember(url)
        elif kind == "woo":
            woo.remember(url, True)
        hist = json.loads(hist)
        out.setdefault(domain, []).append({"store": trust.store_name(url), "title": title, "price": price, "old_price": old,
                                           "url": url, "image": image, "hist": hist, "cut": 1 - price / max(p for _, p in hist)})
    return [d for shop in out.values() for d in sorted(shop, key=lambda d: -d["cut"])[:DROPS_PER_SHOP]]


def model_words(ws: list[str]) -> list[str]:
    """The request's words that name one model: with a digit, and not a size ('128gb')."""
    return [w for w in ws if any(ch.isdigit() for ch in w) and not _UNIT_TOKEN.match(w)]


def _same_version(title: list[str], want: list[str]) -> bool:
    """No word after the model number makes it another version than the one asked for, and it isn't a thing 'for' it."""
    for m in model_words(want):
        for i, w in enumerate(title):
            if w == m or (_GLUED.match(w) and w.startswith(m)):
                after = title[i + 1:i + 2] + ([w[len(m):]] if w != m else [])
                if any(a in _VERSIONS and a not in want and m + a not in want for a in after):
                    return False
                if any(b in _FOR for b in title[max(0, i - 4):i]):
                    return False
                break
    return True


def find(request: str, limit: int = 40, minp: float | None = None, maxp: float | None = None) -> list[Product]:
    """The shelf's products whose titles have every word of the request (in any order), cheapest first. Accessories
    and other versions of the model are left out unless asked for."""
    want = list(dict.fromkeys(w for w in words(request) if len(w) > 1 or w.isdigit()))
    if not want or market.current().code != "EG" or not ready():
        return []
    out = _find(want, is_accessory(request), minp, maxp)
    if not out and model_words(want) and (fewer := [w for w in want if w not in _KIND_WORDS]) != want:
        out = _find(fewer, is_accessory(request), minp, maxp)
    return out[:limit]


def _find(want: list[str], part: bool, minp: float | None, maxp: float | None) -> list[Product]:
    c = sqlite3.connect(f"file:{PATH}?mode=ro", uri=True)
    try:
        rows = c.execute(
            "SELECT i.title, i.price, i.old_price, i.url, i.image, s.trust, s.signals, s.kind FROM found f "
            "JOIN items i ON i.id = f.rowid JOIN shops s ON s.domain = i.domain "
            "WHERE found MATCH ? AND i.price BETWEEN ? AND ? ORDER BY i.price LIMIT ?",
            (" AND ".join(f'"{w}"' for w in want), minp or 0, maxp or 1e12, ROWS)).fetchall()
    except sqlite3.Error as e:
        log.warning("shelf: search failed: %s", e)
        return []
    finally:
        c.close()
    out = []
    for title, price, old, url, image, score, signals, kind in rows:
        if not part and is_accessory(title) or not _same_version(words(title), want):
            continue
        p = Product(store=trust.store_name(url), title=title, price=price, url=url, image=image or None, old_price=old)
        p.trusted, p.trust_score = trust.is_known(url), 100 if trust.is_known(url) else score
        p.trust_signals = [s for s in (signals or "").split("|") if s]
        if p.trusted or (p.trust_score or 0) >= MIN_TRUST:
            # its price is then checked with the shop's own small product data, not its whole page
            # (a shop read from its category pages has no such data: its page is opened)
            if kind == "shopify":
                shopify.remember(url)
            elif kind == "woo":
                woo.remember(url, True)
            out.append(p)
    if len(out) >= 4 and not part:
        middle = statistics.median(p.price for p in out)
        out = [p for p in out if p.price >= LOW_SHARE * middle]
    return out
