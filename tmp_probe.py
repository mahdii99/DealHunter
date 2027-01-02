import asyncio,sys

import httpx
from scripts import build_shelf as b
from app import shelf,catalog
shelf.PAGES={k:v[:2] for k,v in shelf.PAGES.items()}; b.MAX_PAGES=1
orig=b._get
async def g(c,u):
    r=await orig(c,u)
    if 'aghezty' in u: print(u,r and (r.status_code,len(r.text),str(r.url),r.headers.get('content-type')),repr(r.text[:80]) if r else '')
    return r
b._get=g
async def m():
    async with httpx.AsyncClient(headers={"User-Agent":b.UA},timeout=40,follow_redirects=True) as c:
        for d,a in zip(sys.argv[1:],await asyncio.gather(*(b.read_shop(c,d) for d in sys.argv[1:]),return_exceptions=True)):
            print('##',d,len(a.get('products',[])) if isinstance(a,dict) else repr(a),a.get('error') if isinstance(a,dict) else '')
asyncio.run(m())
from urllib.robotparser import RobotFileParser
rp=RobotFileParser(); rp.parse(httpx.get("https://aghezty.com/robots.txt",headers={"User-Agent":b.UA}).text.splitlines())
print("## robots",[rp.can_fetch(b.UA,u) for u in ("https://aghezty.com/en/TVs/?page=1","https://aghezty.com/en/TVs/")],b.UA)
