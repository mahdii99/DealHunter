import asyncio, json, sys
import httpx
from app import agent, catalog, extract, fetchers, trust
from app.stores import shopify
URLS = sys.argv[1:]
async def main():
    async with httpx.AsyncClient(headers=catalog.BOT_HEADERS, follow_redirects=True, timeout=20) as c:
        for coll in URLS:
            r = await c.get(coll)
            items = shopify.parse_collection(r.text, coll, trust.store_name(coll))[:3]
            print("==", coll, r.status_code, len(items))
            for p in items:
                print("  list:", p.price, p.old_price, p.in_stock, p.url)
                sem = asyncio.Semaphore(4)
                try:
                    products, html = await agent._fetch_page(c, sem, p.url)
                except Exception as e:
                    print("   page error", type(e).__name__, e); continue
                for q in products[:4]:
                    print("   page:", q.price, q.in_stock, q.url, agent._page_id(q.url) == agent._page_id(p.url))
                print("   says sold out:", extract._page_says_sold_out(html, extract._visible_text(html), p.title))
                i = html.lower().find("sold out")
                print("   'sold out' at", i, repr(html[max(0,i-200):i+60]) if i >= 0 else "")
asyncio.run(main())
