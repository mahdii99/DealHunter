"""Temporary probe: open store search + product pages for a model request and show why each page's option check
needs the LLM. Saves pages under probe_out/."""
import asyncio, json, os, re, sys
import httpx
from app import agent, extract as ex, buybox, recipes
from app.query import english_words

async def main(q: str, options: str):
    os.makedirs("probe_out", exist_ok=True)
    found, errs = await agent._store_search([q])
    print("search errors", errs, "found", len(found))
    want = english_words(q).split()
    picks = [p for p in found if all(w.lower() in agent.normalize(p.title) for w in want if not w.isdigit())][:10]
    async with httpx.AsyncClient() as client:
        sem = asyncio.Semaphore(4)
        for i, p in enumerate(picks):
            try:
                prods, html = await agent._fetch_page(client, sem, p.url, patient=True)
            except Exception as e:
                print("ERR", p.url, e); continue
            fn = f"probe_out/{i}_{agent.trust.domain(p.url)}.html"
            open(fn, "w").write(html)
            print("====", p.store, p.price, p.title[:90]); print("  ", p.url[:150])
            print("   tags", "<" in html[:2000], "len", len(html), "products", [(x.price, x.title[:50]) for x in prods][:3])
            h1 = agent.first_block(html, "h1")
            print("   h1", (agent.strip_tags(h1.group(1)).split() if h1 else None))
            print("   variant_stock", ex.variant_stock(html)[:6])
            print("   size_option_shown", agent._size_option_shown(options, p.title, html))
            print("   buybox", buybox.read(html, p.url))
            print("   recipe", recipes.read(p.url, html))
            print("   shown", agent.shows(agent._shown_numbers(html), p.price))
            sold = set()
            print("   settled", agent._settled_without_llm(p, html, sold, options), p.verified)

asyncio.run(main(sys.argv[1], sys.argv[2]))
