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
    async with httpx.AsyncClient() as client:
        sem = asyncio.Semaphore(4)
        for u in ["https://www.jumia.com.eg/mobile-phones/samsung/", "https://www.jumia.com.eg/ar/mobile-phones/samsung/",
                  "https://www.jumia.com.eg/mobile-phones/samsung/?page=2", "https://www.jumia.com.eg/ar/mobile-phones/samsung/?page=2"]:
            try:
                prods, html = await agent._fetch_page(client, sem, u, patient=True)
                if not prods:
                    prods = agent._search_page_cards(html, u)
                print("list", u, len(prods), len(html))
                for x in prods:
                    x.trusted = True
                found += prods
            except Exception as e:
                print("list ERR", u, repr(e))
    want = english_words(q).split()
    code = [w for w in want if any(c.isdigit() for c in w) and any(c.isalpha() for c in w)]
    picks = [p for p in found if "jumia" in p.url and all(c in agent.normalize(p.title) for c in code)][:8]
    print("jumia picks", len(picks), [p.title[:60] for p in picks])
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
            print("   recipe", await asyncio.to_thread(recipes.read, p.url, html))
            print("   shown", agent.shows(agent._shown_numbers(html), p.price))
            sold = set()
            print("   settled", await asyncio.to_thread(agent._settled_without_llm, p, html, sold, options), p.verified)
            print("   size?", [(o, agent.shows_size(agent.strip_tags(h1.group(1)) if h1 else "", "256", "gb")) for o in [options]])
            for key in ('-prc', 'data-simples', '"simples"', 'variation', 'add to cart', 'ADD TO CART', 'أضف إلى'):
                i = html.find(key)
                print("   ", key, i, re.sub(r"\s+", " ", agent.strip_tags(html[i:i+600]))[:250] if i >= 0 else "")
            try:
                print("   by_model", await asyncio.to_thread(agent._by_model, p.url, html, p.title))
            except Exception as e:
                print("   by_model err", e)
            print("   read_why", agent.read_why(html, p.title) if "<" not in html[:2000] else "-")

asyncio.run(main(sys.argv[1], sys.argv[2]))
