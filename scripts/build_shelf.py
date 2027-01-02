"""Reads the shelf's shops (app/shelf.py SHOPS and PAGES) into one SQLite file: python -m scripts.build_shelf out/shelf.db.gz

Run by .github/workflows/shelf.yml. Each shop's public product data only (WooCommerce's Store API, Shopify's
products.json), or the category pages of a shop that has none, robots.txt first, our own crawler name, one page at a time per shop with a pause. The shops are read
side by side. A shop that fails keeps the products it had in the previous file for a day."""
import asyncio
import gzip
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from urllib.robotparser import RobotFileParser

import httpx

from app import catalog, shelf, trust
from app.stores import shopify, woo

PAUSE = 1.5
MAX_PAGES = 60
KEEP_HOURS = 24
MIN_ITEMS = 20       # fewer than this from a shop that had more: a broken answer
UA = catalog.BOT_HEADERS["User-Agent"]


async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response | None:
    for wait in (0, 6, 20):
        await asyncio.sleep(wait)
        try:
            r = await client.get(url)
            if r.status_code < 500 and r.status_code != 429:
                return r
        except httpx.HTTPError:
            pass
    return None


async def _read_pages(client: httpx.AsyncClient, rules: RobotFileParser, addresses: list[str]) -> tuple[list, list[str]]:
    """The products of a shop's category pages, each category until a page brings nothing new, and the pages that
    didn't answer (the shop is then given a longer rest before its next page)."""
    found: dict = {}
    failed: list[str] = []
    for address in addresses:
        seen: set[str] = set()  # of this category (a product can be in two of them)
        for n in range(1, MAX_PAGES + 1 if "{n}" in address else 2):
            url = address.replace("{n}", str(n))
            if not rules.can_fetch(UA, url):
                break
            r = await _get(client, url)
            if r is None or r.status_code != 200:
                failed.append(f"{r.status_code if r is not None else 'no answer'} {url}")
                await asyncio.sleep(PAUSE * 10)
                break
            got = await asyncio.to_thread(catalog.read_listing, r.text, str(r.url))
            await asyncio.sleep(PAUSE)
            if not got and n == 1:  # a category's first page always has products: say what came instead
                title = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.S | re.I)
                failed.append(f"no products in {len(r.text)} chars ({' '.join(title.group(1).split())[:60] if title else 'no title'}) {url}")
            if not {p.url for p in got} - seen:
                break
            seen.update(p.url for p in got)
            for p in got:
                found.setdefault(p.url, p)
    return list(found.values()), failed


async def _with_trust(client: httpx.AsyncClient, base: str, kind: str, products: list) -> dict:
    home = await _get(client, base + "/")
    if home is None or home.status_code != 200:
        return {"error": "home page not read"}
    score, signals = trust.page_signals(home.text, str(home.url), True)
    return {"kind": kind, "products": products, "trust": score, "signals": signals}


async def read_shop(client: httpx.AsyncClient, domain: str) -> dict:
    """{"products", "trust", "signals"} of one shop, or {"error"}."""
    base = f"https://{domain}"
    r = await _get(client, base + "/robots.txt")
    if r is None:
        return {"error": "no answer"}
    rules = RobotFileParser()
    rules.parse(r.text.splitlines() if r.status_code == 200 else [])
    kinds = {
        "woo": (base + woo.API + "?per_page=100&page={n}", 100, lambda t, u: woo.parse(t, trust.store_name(base))),
        "shopify": (base + "/products.json?limit=250&page={n}", 250,
                    lambda t, u: shopify.parse_collection(t, u, trust.store_name(base), name_option=False)
                    if t.lstrip().startswith('{"products"') else None),
    }
    if domain in shelf.PAGES:
        products, failed = await _read_pages(client, rules, shelf.PAGES[domain])
        if failed:
            print(f"{domain:28} {len(failed)} pages not read: {'; '.join(failed[:3])}")
        return await _with_trust(client, base, "pages", products) if products else {"error": "no products read"}
    why = "no public product data"
    for kind, (address, size, parse) in kinds.items():
        if not rules.can_fetch(UA, address.format(n=1)):
            why = "robots.txt"
            continue
        products, n = [], 1
        while n <= MAX_PAGES:
            url = address.format(n=n)
            r = await _get(client, url)
            got = parse(r.text, str(r.url)) if r is not None and r.status_code == 200 else None
            if got is None:
                break
            products += got
            listed = r.json()
            listed = listed.get("products", []) if isinstance(listed, dict) else listed
            if len(listed) < size:
                break
            n += 1
            await asyncio.sleep(PAUSE)
        if products:
            return await _with_trust(client, base, kind, products)
    return {"error": why}


def _kept(path: str, domain: str) -> tuple | None:
    """The shop's rows in the previous file, while they are fresh enough."""
    if not os.path.exists(path):
        return None
    c = sqlite3.connect(path)
    try:
        read = c.execute("SELECT value FROM info WHERE key=?", (f"read:{domain}",)).fetchone()
        shop = c.execute("SELECT trust, signals, kind FROM shops WHERE domain=?", (domain,)).fetchone()
        if not read or not shop or time.time() - float(read[0]) > KEEP_HOURS * 3600:
            return None
        rows = c.execute("SELECT title, price, old_price, url, image FROM items WHERE domain=?", (domain,)).fetchall()
        return float(read[0]), shop, [shelf.Product(store="", title=t, price=p, old_price=o, url=u, image=i)
                                      for t, p, o, u, i in rows]
    except sqlite3.Error:
        return None
    finally:
        c.close()


HISTORY_DAYS = 40


def _unpack(packed: str, raw: str) -> None:
    for f in (raw, raw + "-journal"):
        if os.path.exists(f):
            os.remove(f)
    if os.path.exists(packed):
        with gzip.open(packed, "rb") as src, open(raw, "wb") as dst:
            shutil.copyfileobj(src, dst)


def record(shelf_file: str, packed: str) -> tuple[int, int]:
    """Adds this run's prices to the price readings (`packed`: one a day for each product, HISTORY_DAYS of them, kept on
    the release and never downloaded by the server), and writes the deals among the shelf's products into
    its file (deals.shelf_deals). Returns (products with readings, real drops)."""
    from app import deals
    raw = packed.removesuffix(".gz")
    _unpack(packed, raw)  # a broken file stops here: a new one would throw the past weeks away
    h, c, now = sqlite3.connect(raw), sqlite3.connect(shelf_file), time.time()
    h.execute("CREATE TABLE IF NOT EXISTS readings(url TEXT PRIMARY KEY, points TEXT, last REAL) WITHOUT ROWID")
    had = {u: json.loads(p) for u, p in h.execute("SELECT url, points FROM readings")}
    read = {k[5:]: float(v) for k, v in c.execute("SELECT key, value FROM info WHERE key LIKE 'read:%'")}
    rows = [dict(zip(("store", "url", "title", "price", "old_price"), r))
            for r in c.execute("SELECT domain, url, title, price, old_price FROM items").fetchall()]
    readings = {}
    for r in rows:
        domain, url, price = r["store"], r["url"], r["price"]
        at, points = round(read.get(domain, 0)), had.get(url, [])
        # a shop that didn't answer keeps its last products: those are not a new reading
        if at and (not points or at > points[-1][0]):
            same_day = points and time.gmtime(points[-1][0])[:3] == time.gmtime(at)[:3]
            points = (points[:-1] if same_day else points) + [[at, price]]  # (the day's last reading)
            points = [p for p in points if p[0] >= now - HISTORY_DAYS * 86400]
            h.execute("INSERT OR REPLACE INTO readings VALUES(?,?,?)", (url, json.dumps(points, separators=(",", ":")), at))
        readings[url] = points
    h.execute("DELETE FROM readings WHERE last < ?", (now - HISTORY_DAYS * 86400,))
    h.commit()
    n = h.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
    h.execute("VACUUM")
    h.close()
    got = deals.shelf_deals(rows, readings, now)
    keep = ("category", "kind", "was", "pct", "sure", "real", "hist")
    c.executemany("INSERT OR REPLACE INTO deals VALUES(?,?)",
                  [(d["url"], json.dumps({k: d[k] for k in keep if k in d}, separators=(",", ":"))) for d in got])
    drops = sum(d["kind"] == "drop" for d in got)
    c.commit()
    c.close()
    with open(raw, "rb") as src, gzip.open(packed + ".part", "wb", compresslevel=9) as dst:
        shutil.copyfileobj(src, dst)
    os.replace(packed + ".part", packed)
    print(f"price readings: {n} products, {os.path.getsize(packed) / 1e6:.1f} MB packed; {drops} real drops, {len(got) - drops} of the stores' own discounts")
    return n, drops


async def build(out: str, shops: list[str], readings: str = "") -> int:
    raw = out.removesuffix(".gz")
    before = raw + ".before"
    for f in (raw, before):
        if os.path.exists(f):
            os.remove(f)
    if os.path.exists(out):  # the last file, downloaded by the job
        try:
            with gzip.open(out, "rb") as src, open(before, "wb") as dst:
                shutil.copyfileobj(src, dst)
        except OSError:
            os.path.exists(before) and os.remove(before)
    async with httpx.AsyncClient(headers={"User-Agent": UA}, timeout=40, follow_redirects=True) as client:
        answers = await asyncio.gather(*(read_shop(client, d) for d in shops), return_exceptions=True)
    c, total, now = shelf.create(raw), 0, time.time()
    for domain, a in zip(shops, answers):
        a = {"error": f"{type(a).__name__}: {a}"} if isinstance(a, BaseException) else a
        old = _kept(before, domain)
        if old and len(a.get("products") or []) < min(MIN_ITEMS, len(old[2])):
            read, shop, products = old
            note = f"kept from the last run ({a.get('error', 'too few products')})"
        elif a.get("products"):
            read, shop, products = now, (a["trust"], "|".join(a["signals"]), a["kind"]), a["products"]
            note = f"{a['kind']}, trust {a['trust']}"
        else:
            print(f"{domain:28} -- {a.get('error')}")
            continue
        c.execute("INSERT INTO shops VALUES(?,?,?,?)", (domain, *shop))
        c.execute("INSERT INTO info VALUES(?,?)", (f"read:{domain}", str(read)))
        n = shelf.add(c, domain, products)
        total += n
        print(f"{domain:28} {n:6} products  {note}")
    c.execute("INSERT INTO info VALUES('built', ?)", (str(now),))
    c.commit()
    c.close()
    if readings:
        record(raw, readings)
    c = sqlite3.connect(raw)
    c.execute("VACUUM")
    c.close()
    with open(raw, "rb") as src, gzip.open(out, "wb", compresslevel=9) as dst:
        shutil.copyfileobj(src, dst)
    print(f"{total} products, {os.path.getsize(raw) / 1e6:.1f} MB, {os.path.getsize(out) / 1e6:.1f} MB packed")
    return total


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "shelf.db.gz"
    if asyncio.run(build(path, sys.argv[2:] or [*shelf.SHOPS, *shelf.PAGES],
                         os.getenv("SHELF_READINGS", ""))) < 1000 and not sys.argv[2:]:
        sys.exit("too few products: the last file stays")
