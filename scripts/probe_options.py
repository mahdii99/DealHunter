"""Temporary probe: open store search + product pages for a model request and show why each page's option check
needs the LLM. Saves pages under probe_out/."""
import asyncio, json, os, re, sys
import httpx
from app import agent, extract as ex, buybox, recipes
from app.query import english_words

async def main(q: str, options: str):
    os.makedirs("probe_out", exist_ok=True)
    from app.models import Product
    found, errs = [], {}
    try:
        for u in json.load(open("urls.json")):
            if u and ("jumia" in u or "/dp/" in u):
                found.append(Product(store=agent.trust.store_name(u), title=q, price=1.0, url=u, trusted=True))
    except Exception as e:
        print("urls", e)
    print("search errors", errs, "found", len(found))
    async with httpx.AsyncClient() as client:
        sem = asyncio.Semaphore(4)
        for u in []:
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
    picks = [p for p in found if "jumia" in p.url][:1] + [p for p in found if "/dp/" in p.url][:1]
    print("jumia picks", len(picks), [p.title[:60] for p in picks])
    async with httpx.AsyncClient() as client:
        sem = asyncio.Semaphore(4)
        for i, p in enumerate(picks):
            try:
                prods, html = await agent._fetch_page(client, sem, p.url, patient=True)
            except Exception as e:
                print("ERR", p.url, e); continue
            import base64, gzip
            print("PAGEB64", i, base64.b64encode(gzip.compress(html.encode())).decode())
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
            for m in list(re.finditer(r'"price"|"rawPrice"|"lowPrice"|priceCurrency|-fs24|"prices"', html))[:12]:
                print("    @", m.start(), html[max(0, m.start()-80):m.start()+160].replace("\n", " "))
            for key in ():
                i = html.find(key)
                print("   ", key, i, re.sub(r"\s+", " ", agent.strip_tags(html[i:i+600]))[:250] if i >= 0 else "")
            try:
                print("   by_model", await asyncio.to_thread(agent._by_model, p.url, html, p.title))
            except Exception as e:
                print("   by_model err", e)
            print("   read_why", agent.read_why(html, p.title) if "<" not in html[:2000] else "-")

asyncio.run(main(sys.argv[1], sys.argv[2]))
