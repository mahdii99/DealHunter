"""Reads the shelf's shops (app/shelf.py SHOPS) into one SQLite file: python -m scripts.build_shelf out/shelf.db.gz

Run by .github/workflows/shelf.yml. Each shop's public product data only (WooCommerce's Store API, Shopify's
products.json), robots.txt first, our own crawler name, one page at a time per shop with a pause. The shops are read
side by side. A shop that fails keeps the products it had in the previous file for a day."""
import asyncio
import gzip
import os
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
            home = await _get(client, base + "/")
            if home is None or home.status_code != 200:
                return {"error": "home page not read"}
            score, signals = trust.page_signals(home.text, str(home.url), True)
            return {"kind": kind, "products": products, "trust": score, "signals": signals}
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


async def build(out: str, shops: list[str]) -> int:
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
    c.execute("VACUUM")
    c.close()
    with open(raw, "rb") as src, gzip.open(out, "wb", compresslevel=9) as dst:
        shutil.copyfileobj(src, dst)
    print(f"{total} products, {os.path.getsize(raw) / 1e6:.1f} MB, {os.path.getsize(out) / 1e6:.1f} MB packed")
    return total


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "shelf.db.gz"
    if asyncio.run(build(path, sys.argv[2:] or shelf.SHOPS)) < 1000 and not sys.argv[2:]:
        sys.exit("too few products: the last file stays")
