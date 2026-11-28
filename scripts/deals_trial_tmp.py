import asyncio, json, re, sys
import httpx
from app import catalog
async def main():
    async with httpx.AsyncClient(headers=catalog.BOT_HEADERS, follow_redirects=True, timeout=20) as c:
        for u in sys.argv[1:]:
            h = (await c.get(u)).text
            j = (await c.get(u.split("?")[0] + ".js")).json()
            print("==", u, "product.js available:", j.get("available"), [(v["title"], v["available"], v["price"]) for v in j["variants"]][:4])
            for m in re.finditer(r'<script[^>]+ld\+json[^>]*>(.*?)</script>', h, re.S):
                t = m.group(1)
                if "Offer" in t: print("  ld:", re.sub(r"\s+", " ", t)[:700])
            for m in list(re.finditer(r'"available"\s*:\s*(true|false)|InStock|OutOfStock', h))[:8]:
                print("  at", m.start(), repr(h[max(0, m.start()-120):m.end()+20]))
asyncio.run(main())
