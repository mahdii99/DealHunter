import asyncio, sys, time
from scripts import build_shelf as b
from app import shelf, catalog
t0=time.time(); orig=b._get; n=[0]
async def g(c,u):
    r=await orig(c,u)
    if 'aghezty' in u and n[0]<30:
        n[0]+=1
        k=len(catalog.read_listing(r.text,str(r.url))) if r is not None else None
        print('##',round(time.time()-t0),u,r is not None and (r.status_code,len(r.text),str(r.url)),k,repr(r.text[:200]) if r is not None and not k else '',flush=True)
    return r
b._get=g
ot=b._with_trust
async def w(c,base,kind,p):
    a=await ot(c,base,kind,p)
    if kind=='pages': print('##',base,len(p),a.get('error'),flush=True)
    return a
b._with_trust=w
asyncio.run(b.build('/tmp/x.gz',[*shelf.SHOPS,*shelf.PAGES]))
