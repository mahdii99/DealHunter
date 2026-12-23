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
async def check(c,cat):
    r=await c.get(cat,headers=catalog.BOT_HEADERS,follow_redirects=True,timeout=40)
    out=[f"\n## CHECK {cat}"]
    g=catalog.read_listing(r.text,str(r.url))
    if 'elghazawy' in cat:
        L=sorted(set(re.findall(r'href="(https://elghazawy.com/ar/(?:sub-)?category/[^"]+)"',r.text)))
        out.append("  cats: "+" ".join(x.rsplit('/',1)[1] for x in L)[:2500])
    for p in [g[0],g[len(g)//3],g[len(g)//2],g[-1]] if g else []:
        try:
            q=await c.get(p.url,headers=catalog.BOT_HEADERS,follow_redirects=True,timeout=40)
        except Exception as e: out.append(repr(e)); continue
        t=q.text
        ld=re.findall(r'"(?:price|lowPrice|priceCurrency|availability)"\s*:\s*"?([^",}]+)',t)[:9]
        vis=re.findall(r'(?:EGP|LE|\u062c\.?\u0645|\u062c\u0646\u064a\u0647)[^<]{0,12}[\d,.]{3,}|[\d,.]{4,}[^<\d]{0,12}(?:EGP|LE|\u062c\.?\u0645|\u062c\u0646\u064a\u0647)',re.sub(r'<script.*?</script>|<[^>]+>',' ',t,flags=re.S))[:7]
        n=f"{p.price:,.0f}"
        out.append(f"  {p.price} http={q.status_code} KB={q.num_bytes_downloaded//1024} found={t.count(n)+t.count(str(int(p.price)))} ld={ld} vis={[' '.join(v.split()) for v in vis]} {p.title[:60]}")
    # what stands around the first price in the listing
    if g and 'products.json' not in cat:
        n=f"{g[0].price:,.0f}"; i=r.text.find(n)
        out.append("  AROUND "+" ".join(re.sub(r'<script.*?</script>|<svg.*?</svg>|<[^>]+>',' ',r.text[max(0,i-1500):i+900],flags=re.S).split())[:500])
    return "\n".join(out)
async def main():
    sem=asyncio.Semaphore(8)
    async with httpx.AsyncClient() as c:
        for x in await asyncio.gather(*[one(c,u.strip(),sem) for u in open('tmp_probe.txt') if u.strip()]): print(x)
        for x in await asyncio.gather(*[check(c,u) for u in ["https://elghazawy.com/offers","https://www.amanstores.com/en/mobiles/","https://www.amanstores.com/en/large-appliances/","https://wazen.eg/large-home-appliances/refrigerators/","https://aghezty.com/en/TVs/","https://ennap.com/collections/laptops-notebooks/products.json?limit=50","https://myxprs.com/collections/mobile-phones-egypt/products.json?limit=50","https://alfouadpharmacies.com/en/collections/special-offers/products.json?limit=50"]]): print(x)
asyncio.run(main())
