"""Compare how AI models understand vague shopper requests (scripts/vague_requests.json): each request is planned by
every model on the live server (/api/cron/plan-compare), and the plans are printed side by side with the right reading.

  SITE_URL=... CRON_SECRET=... python -m scripts.plan_compare "gemini:gemini-flash-lite-latest,nvidia:..."
  (no models: prints the models each provider offers now)
"""
import json
import os
import sys
import time
import urllib.request
from pathlib import Path


def _post(body: dict) -> dict:
    req = urllib.request.Request(os.environ["SITE_URL"].rstrip("/") + "/api/cron/plan-compare",
                                 data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "x-cron-secret": os.environ["CRON_SECRET"],
                                          "User-Agent": "dealhunter-plan-compare"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.loads(r.read())
        except Exception as e:  # (the server restarting, a slow edge)
            if attempt == 2:
                return {"error": str(e)}
            time.sleep(20)
    return {}


def _short(plan: dict) -> str:
    keys = ("action", "request", "kinds", "product", "queries", "web_queries", "requirements", "budget_min",
            "budget_max", "suggested_products", "question")
    return json.dumps({k: plan[k] for k in keys if k in plan}, ensure_ascii=False)[:700]


def main() -> None:
    models = [m.strip() for m in (sys.argv[1] if len(sys.argv) > 1 else "").split(",") if m.strip()]
    if not models:
        print(json.dumps(_post({"turns": []}), ensure_ascii=False, indent=1))
        return
    cases = json.loads((Path(__file__).parent / "vague_requests.json").read_text(encoding="utf-8"))
    out = []
    for n, case in enumerate(cases, 1):
        got = _post({"turns": case["turns"], "models": models})
        out.append({**case, **got})
        print(f"\n== {n}. {' >> '.join(case['turns'])}\n   right: {case['right']}")
        for r in got.get("results") or [{"error": got.get("error")}]:
            print(f"   [{r.get('model')}] {r.get('seconds')}s " + (f"ERROR {r['error']}" if r.get("error")
                                                                       else _short(r.get("plan") or {})))
    Path("plan_compare.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
