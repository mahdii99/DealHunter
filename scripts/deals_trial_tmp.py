import asyncio, collections, json, sys, time
from app import agent, catalog, deals, trust
from app.models import Product
NEW = sys.argv[1].split(",")
async def main():
    rep = await catalog.scrape(NEW)
    print(json.dumps(rep.get("report", rep), ensure_ascii=False)[:3000])
    found = deals.fair_share(deals.candidates())[:deals.CHECK]
    print("candidates", len(found), collections.Counter(d["store"] for d in found))
    by = collections.defaultdict(lambda: [0, 0, 0])
    for i in range(0, len(found), deals.BATCH):
        b = found[i:i + deals.BATCH]
        ps = [Product(store=d["store"], title=d["title"], price=d["price"], url=d["url"], image=None,
                      old_price=d.get("old_price"), trusted=True, trust_score=100) for d in b]
        t = time.time()
        shown, unchecked, gone = await agent.checked_only(ps, patient=True, use_llm=False)
        print(f"batch {i//25}: {len(shown)} ok {len(unchecked)} no {gone} gone, {time.time()-t:.0f}s")
        for p in shown: by[p.store][0] += 1; print("   ok", p.store, p.price, (p.image or "")[:80])
        for u in unchecked: by[u["store"]][1] += 1; print("   no", u["url"][:110])
    print(json.dumps(by, ensure_ascii=False))
asyncio.run(main())
