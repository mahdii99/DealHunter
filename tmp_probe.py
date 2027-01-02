import asyncio, httpx
from app import catalog
from scripts import build_shelf
async def main():
    async with httpx.AsyncClient(headers={"User-Agent":build_shelf.UA},timeout=40,follow_redirects=True) as c:
        for u in ("https://aghezty.com/robots.txt","https://aghezty.com/en/TVs/?page=1","https://aghezty.com/en/TVs/"):
            for h in ({}, catalog.BOT_HEADERS):
                try:
                    r=await c.get(u,headers=h); print("##",u,bool(h),r.status_code,len(r.text),r.headers.get("server"),len(catalog.read_listing(r.text,str(r.url))),repr(r.text[:150]))
                except Exception as e: print("##",u,bool(h),type(e).__name__,e)
asyncio.run(main())
