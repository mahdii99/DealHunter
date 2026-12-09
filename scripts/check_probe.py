"""Temporary: profile agent._verify_stock's per-page check on real Amazon fashion pages (GitHub runner)."""
import asyncio, cProfile, pstats, time, io
import httpx
from app import agent
from app.models import Product

URLS = ["https://www.amazon.eg/dp/B0HT4MJH9Y", "https://amazon.eg/-/en/Puffer-Jacket-Quilted-Winter-X-LARGE/dp/B0G8MSCFK1",
        "https://www.amazon.eg/dp/B0BRQ3N1DS"]


async def main():
    agent.VERIFY_PICKS = True
    async with httpx.AsyncClient() as c:
        pages = []
        for u in URLS:
            sem = asyncio.Semaphore(4)
            t = time.monotonic()
            prods, html = await agent._fetch_page(c, sem, u)
            print(u, "fetch+parse", round(time.monotonic() - t, 2), len(html), [(p.title[:40], p.price) for p in prods][:2])
            pages.append((u, prods, html))
    return pages

pages = asyncio.run(main())
for opt in ("", "مقاس XL"):
    for u, prods, html in pages:
        from app import extract
        p = Product("Amazon.eg", extract.page_title(html) or "Jacket", prods[0].price if prods else 1099, u)
        async def fake_fetch(client, sem, url, **kw):
            return [q.model_copy() for q in prods], html
        agent._fetch_page = fake_fetch
        async def no_llm(*a, **k):
            return None
        agent._read_main_price = no_llm
        pr = cProfile.Profile()
        t = time.monotonic()
        pr.enable()
        asyncio.run(agent._verify_stock([p], opt))
        pr.disable()
        print("CHECK", repr(opt), u[-12:], round(time.monotonic() - t, 3))
        s = io.StringIO()
        pstats.Stats(pr, stream=s).sort_stats("cumulative").print_stats(25)
        print(s.getvalue()[:6000])
