"""Temporary: CPU of each page-reading step on real store pages (run on a GitHub runner)."""
import asyncio, cProfile, pstats, sys, time
import httpx
from app import agent, extract as ex, buybox, recipes
from app.models import Product
from app.stores.base import HEADERS

URLS = sys.argv[1:]


def T(rows, name, f, *a):
    t = time.thread_time()
    try:
        out = f(*a)
    except Exception as e:
        out = e
    rows[name] = rows.get(name, 0) + time.thread_time() - t
    return out


async def main():
    tot = {}
    prof = cProfile.Profile()
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=20) as c:
        for url in URLS:
            try:
                r = await c.get(url)
            except Exception as e:
                print("fail", url, e); continue
            rows = {}
            prof.enable()
            got = T(rows, "parse_page", agent._parse_page, url, r)
            if isinstance(got, Exception):
                prof.disable(); print("parse error", url, type(got).__name__); continue
            prods, h = got
            T(rows, "visible_text", ex._visible_text, h)
            T(rows, "shown_numbers", agent._shown_numbers, h)
            T(rows, "main_product", ex.main_product, h)
            T(rows, "buybox", buybox.read, h, url)
            T(rows, "recipes", recipes.read, url, h)
            T(rows, "listed_products", agent._listed_products, h, url, "men sneakers size 42")
            T(rows, "page_image", ex.page_image, h, url)
            p = Product(store="s", title=(prods[0].title if prods else (ex.page_title(h) or "Product")),
                        price=(prods[0].price if prods else 999), url=url)
            T(rows, "settled_without_llm", agent._settled_without_llm, p, h, set(), "", True)
            T(rows, "settled_with_size", agent._settled_without_llm, p, h, set(), "مقاس 42", True)
            T(rows, "main_price_text", agent._main_price_text, url, h, p.title, "men sneakers size 42")
            T(rows, "settled_again", agent._settled_without_llm, p, h, set(), "", True)
            prof.disable()
            print(f"{len(r.text)//1000:5d}K -> {len(h)//1000:5d}K prods {len(prods):2d} | " + " ".join(f"{k} {v:.3f}" for k, v in rows.items()) + f" | {url[:70]}")
            for k, v in rows.items():
                tot[k] = tot.get(k, 0) + v
    print("TOTAL", " ".join(f"{k} {v:.2f}" for k, v in sorted(tot.items(), key=lambda kv: -kv[1])))
    pstats.Stats(prof).sort_stats("tottime").print_stats(30)
    pstats.Stats(prof).sort_stats("cumulative").print_stats(40)

asyncio.run(main())
