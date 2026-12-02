"""Temporary: saves real store pages (search pages, product pages and the web search's store pages for a few
requests) and times how long each step of reading them takes, to find what makes "pages" slow on the free server."""
import asyncio
import cProfile
import json
import pstats
import sys
import time
from pathlib import Path

import httpx

from app import agent, extract as ex, buybox, recipes, trust, websearch
from app.utils import slim_page

OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "pages_out")
REQUESTS = ["Samsung Galaxy A56 256GB", "Toshiba washing machine 10 kg", "LG 55 inch 4K TV", "Lenovo IdeaPad i5 laptop",
            "سعر سامسونج A56", "سعر غسالة توشيبا 10 كيلو"]


async def collect() -> list[str]:
    urls: list[str] = []
    async with httpx.AsyncClient() as client:
        for q in REQUESTS[:4]:
            for tpl in agent.STORE_SEARCHES["EG"]:
                urls.append(tpl.format(q=q.replace(" ", "+")))
        if websearch.available():
            for q in REQUESTS:
                try:
                    hits = await websearch.search(client, q + " مصر", max_results=10)
                except Exception as e:  # noqa: BLE001
                    print("search failed", q, e)
                    continue
                urls += [h["url"] for h in hits if trust.is_shop_candidate(h["url"])]
    return list(dict.fromkeys(urls))


async def fetch(urls: list[str]) -> dict[str, str]:
    pages: dict[str, str] = {}
    sem = asyncio.Semaphore(6)
    async with httpx.AsyncClient() as client:
        async def one(u):
            try:
                products, html = await asyncio.wait_for(agent._open_page(client, sem, u, timeout=15), 20)
                pages[u] = html
                for p in products[:3]:
                    if p.url and agent._page_id(p.url) and p.url != u:
                        more.append(p.url)
            except Exception as e:  # noqa: BLE001
                print("failed", u[:90], type(e).__name__)
        more: list[str] = []
        await asyncio.gather(*(one(u) for u in urls))
        await asyncio.gather(*(one(u) for u in list(dict.fromkeys(more))[:30]))
    return pages


def results(url: str, html: str) -> dict:
    want = "samsung galaxy a56 toshiba washing machine lg tv lenovo laptop"
    r = httpx.Response(200, text=html, request=httpx.Request("GET", url))
    out = {}
    for name, call in [("parse_page", lambda: [(p.title, p.price, p.url, p.in_stock, p.image) for p in agent._parse_page(url, r)[0]]),
                       ("main_product", lambda: ex.main_product(html)),
                       ("buybox", lambda: buybox.read(html, url)),
                       ("listed", lambda: [(p.title, p.price, p.url) for p in agent._listed_products(html, url, want)]),
                       ("is_article", lambda: agent._is_article(html)),
                       ("foreign", lambda: ex.foreign_currency(html)),
                       ("page_title", lambda: ex.page_title(html)),
                       ("page_image", lambda: ex.page_image(html, url)),
                       ("sold_out", lambda: ex._page_says_sold_out(html, ex._visible_text(html), "Samsung Galaxy A56")),
                       ("signals", lambda: agent.trust.page_signals(html, url, True))]:
        t = time.perf_counter()
        try:
            v = call()
        except Exception as e:  # noqa: BLE001
            v = "error " + type(e).__name__
        out[name] = (repr(v), time.perf_counter() - t)
    return out


def steps(url: str, html: str) -> dict:
    want = "samsung galaxy a56 toshiba washing machine lg tv lenovo laptop"
    r = httpx.Response(200, text=html, request=httpx.Request("GET", url))
    out = {}
    for name, call in [("parse_page", lambda: agent._parse_page(url, r)),
                       ("main_product", lambda: ex.main_product(html)),
                       ("recipes", lambda: recipes.read(url, html)),
                       ("buybox", lambda: buybox.read(html, url)),
                       ("listed", lambda: agent._listed_products(html, url, want)),
                       ("is_article", lambda: agent._is_article(html)),
                       ("foreign", lambda: ex.foreign_currency(html)),
                       ("visible_text", lambda: ex._visible_text(html)),
                       ("page_title", lambda: ex.page_title(html)),
                       ("page_image", lambda: ex.page_image(html, url))]:
        t = time.perf_counter()
        try:
            call()
        except Exception as e:  # noqa: BLE001
            out[name + "_error"] = type(e).__name__
        out[name] = round(time.perf_counter() - t, 3)
    return out


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    recipes.ENABLED = True
    urls = asyncio.run(collect())
    print(len(urls), "urls")
    pages = asyncio.run(fetch(urls))
    index = []
    for i, (u, h) in enumerate(pages.items()):
        name = f"{i:03d}_{trust.domain(u)}.html"
        (OUT / name).write_text(h, encoding="utf-8")
        index.append({"file": name, "url": u, "chars": len(h)})
    (OUT / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    totals: dict[str, float] = {}
    prof = cProfile.Profile()
    for row in index:
        html = (OUT / row["file"]).read_text(encoding="utf-8")
        prof.enable()
        t = steps(row["url"], html)
        prof.disable()
        row["times"] = t
        for k, v in t.items():
            if isinstance(v, float):
                totals[k] = totals.get(k, 0) + v
        print(f'{sum(v for v in t.values() if isinstance(v, float)):6.2f}s {row["chars"]:>9} {row["url"][:80]} '
              + " ".join(f"{k}={v}" for k, v in t.items() if isinstance(v, float) and v >= 0.05))
    full_t = slim_t = 0.0
    diffs = 0
    for row in index:
        html = (OUT / row["file"]).read_text(encoding="utf-8")
        t = time.perf_counter(); slim = slim_page(html); cut = time.perf_counter() - t
        a, b = results(row["url"], html), results(row["url"], slim)
        ft, st = sum(x[1] for x in a.values()), sum(x[1] for x in b.values()) + cut
        full_t += ft
        slim_t += st
        bad = [k for k in a if a[k][0] != b[k][0]]
        diffs += bool(bad)
        print(f"SLIM {len(html):>8} -> {len(slim):>8} {ft:.3f}s -> {st:.3f}s {row['url'][:70]}" + (f" DIFF {bad}" if bad else ""))
        for k in bad:
            print("   full:", a[k][0][:300])
            print("   slim:", b[k][0][:300])
    print(f"SLIM TOTAL {full_t:.2f}s -> {slim_t:.2f}s, pages with a different result: {diffs}")
    print("TOTALS", {k: round(v, 2) for k, v in sorted(totals.items(), key=lambda x: -x[1])})
    pstats.Stats(prof).sort_stats("tottime").print_stats(30)


if __name__ == "__main__":
    main()
