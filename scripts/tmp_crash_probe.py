"""Temporary: run one price-list job the way the server does, logging memory every 3 s (crash probe)."""
import asyncio, faulthandler, os, sys, threading, time
faulthandler.enable(all_threads=True)
sys.path.insert(0, os.getcwd())
from app import catalog, deals, agent  # noqa

def rss():
    with open("/proc/self/status") as f:
        d = {r.split(":")[0]: int(r.split()[1]) // 1024 for r in f if r.startswith(("VmRSS", "VmHWM"))}
    return d

def watch():
    t0 = time.time()
    while True:
        print(f"[mem] t={time.time()-t0:5.0f}s {rss()} threads={threading.active_count()}", flush=True)
        time.sleep(3)

threading.Thread(target=watch, daemon=True).start()

async def main(job):
    loop = asyncio.get_running_loop()
    from concurrent.futures import ThreadPoolExecutor
    loop.set_default_executor(ThreadPoolExecutor(max_workers=24))
    t = time.time()
    if job == "deals":
        got = await deals.build()
        print({k: v for k, v in got.items() if k != "deals"}, len(got.get("deals", [])))
    else:
        rep = await catalog.scrape(job.split(","))
        for k, v in rep.items():
            print(k, v)
    print(f"[done] {job} in {time.time()-t:.0f}s mem={rss()}", flush=True)

asyncio.run(main(sys.argv[1]))
