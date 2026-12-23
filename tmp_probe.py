import asyncio, sys, collections, re, httpx
from app import catalog, fetchers
async def one(c,u,sem):
    async with sem:
        try:
            ok=await fetchers.robots_allows(c,u)
            r=await c.get(u,headers=catalog.BOT_HEADERS,follow_redirects=True,timeout=40)
        except Exception as e: return f"\n## {u}\n  ERR {type(e).__name__} {e}"[:300]
        out=[f"\n## {u}",f"  robots={'ok' if ok else 'NO'} http={r.status_code} wireKB={r.num_bytes_downloaded//1024} textKB={len(r.text)//1024} enc={r.headers.get('content-encoding')} final={r.url}"]
        if r.status_code==200 and ok:
            g=catalog.read_listing(r.text,str(r.url))
            old=[(p.price,p.old_price) for p in g if p.old_price and p.old_price>p.price]
            m=collections.Counter(round(o/p,2) for p,o in old).most_common(4)
            out.append(f"  read={len(g)} before={len(old)} ratios={m}")
            for p in g[:5]: out.append(f"   {p.price} (was {p.old_price}) {p.title[:75]} {p.url[:95]}")
            for p in g:
                if re.search(r"\bA1[67]\b|note 15|iphone 1[67]\b",p.title,re.I): out.append(f"   * {p.price} {p.title[:80]}")
            if u.rstrip('/').count('/')<=3:
                l=[]
                for h in re.findall(r'href="([^"#]+)"',r.text):
                    if re.search(r"mobile|phone|laptop|tv|applianc|offer|sale|deal|refrig|wash|skin|makeup|collections|categor",h,re.I) and h not in l and not re.search(r"\.(css|js|png|svg|jpg|webp)|/product",h): l.append(h)
                out+=["   > "+x[:120] for x in l[:28]]
        return "\n".join(out)
async def main():
    sem=asyncio.Semaphore(8)
    async with httpx.AsyncClient() as c:
        for x in await asyncio.gather(*[one(c,u.strip(),sem) for u in open('tmp_probe.txt') if u.strip()]): print(x)
asyncio.run(main())
