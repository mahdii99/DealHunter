"""Times real searches on the live site, the way the chat page sees them (the streamed /api/chat/stream answer).

    SITE_URL=https://catchna.com python -m scripts.live_site "غسالة توشيبا 10 كيلو" "ريلمي 12 برو"

For each request it prints when the first checked offers came, when the 25-second answer came, when the full
answer came, the results, the LLM calls per step, the time per step and the stores that failed. Only the standard
library: it also runs in the GitHub workflow "live search check" (the site's free server can't be reached from
everywhere). "first message >> next message" sends a chat of several turns (each answered before the next).
A request that is in the site's answer cache comes back at once: use new words to time a real search.
"""
import json
import os
import sys
import time
import urllib.request

TIMEOUT = 300


def search(site: str, text: str, no_llm: bool = False, raw: bool = False) -> dict:
    if raw:  # (a chat's earlier turns, already as messages)
        return _stream(site, json.loads(text), no_llm)
    # "first message >> next message": a chat of several turns, each answered before the next is sent
    turns = [t.strip() for t in text.split(">>") if t.strip()]
    messages: list[dict] = []
    current, shown = "", []  # sent with each turn as the site's page sends them (its request and the offers on screen)
    for said in turns[:-1]:
        messages.append({"role": "user", "text": said})
        got = _stream(site, messages, no_llm, current, shown)["final"]
        messages.append({"role": "assistant", "text": got.get("question") or got.get("answer") or got.get("understood")
                         or got.get("summary") or "..."})
        current = str(got.get("request") or got.get("query") or current)[:600]
        if got.get("action") == "search" and got.get("results"):
            shown = [_shown(p) for p in got["results"][:12]]
    messages.append({"role": "user", "text": turns[-1] if turns else text})
    return _stream(site, messages, no_llm, current, shown)


def _shown(p: dict) -> dict:
    """One offer on screen, the fields the page sends back (static/index.html lastResults)."""
    return {"title": str(p.get("title") or "")[:300], "price": p.get("price"), "old_price": p.get("old_price"),
            "store": str(p.get("store") or "")[:100], "trusted": bool(p.get("trusted")),
            "trust_score": p.get("trust_score"), "verified": p.get("verified"), "condition": p.get("condition"),
            "unconfirmed": bool(p.get("unconfirmed"))}


def _stream(site: str, messages: list[dict], no_llm: bool = False, current: str = "",
            shown: list[dict] | None = None) -> dict:
    body = json.dumps({"messages": messages, "request": current, "shown": shown or []}).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "dealhunter-live-check"}
    if no_llm:  # the answer the site gives when every model rests (needs our CRON_SECRET)
        headers.update({"x-cron-secret": os.environ.get("CRON_SECRET", ""), "x-no-llm": "1"})
    req = urllib.request.Request(site.rstrip("/") + "/api/chat/stream", data=body, method="POST", headers=headers)
    start, seen = time.monotonic(), {}
    final = None
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        for raw in r:
            if not raw.strip():
                continue
            e = json.loads(raw)
            kind = e.get("type")
            at = round(time.monotonic() - start, 1)
            if kind == "status":
                seen.setdefault("first_status", at)
            elif kind == "partial":
                seen.setdefault("first_partial", at)
                seen.setdefault("first_partial_results", len((e.get("data") or {}).get("results") or []))
            elif kind == "done" and (e.get("data") or {}).get("pending"):
                seen["interim"] = at
                seen["interim_results"] = len(e["data"].get("results") or [])
            elif kind in ("done", "update"):
                seen["full"] = at
                final = e.get("data") or {}
            elif kind == "error":
                seen["error"] = e.get("status")
            seen["lines"] = seen.get("lines", 0) + 1
    if final is None and "error" not in seen:  # the stream ended with no answer: the server likely restarted
        seen["error"] = f"stream ended after {round(time.monotonic() - start, 1)}s with no answer ({seen.get('lines', 0)} lines)"
    return {"seen": seen, "final": final or {}}


def report(text: str, got: dict) -> str:
    s, d = got["seen"], got["final"]
    used = d.get("llm_usage") or {}
    lines = [f"== {text}",
             "  first status {first_status}s | first offers {first_partial}s ({first_partial_results}) | "
             "25s answer {interim}s ({interim_results}) | full {full}s".format(**{
                 k: s.get(k, "-") for k in ("first_status", "first_partial", "first_partial_results", "interim",
                                            "interim_results", "full")}),
             f"  said: {(d.get('question') or d.get('answer') or d.get('understood') or '')[:300]}",
             f"  summary: {(d.get('summary') or '')[:300]}",
             f"  searched for: {', '.join(d.get('suggested_products') or []) or '-'} | queries: {d.get('queries') or '-'}",
             (f"  action {d.get('action')} | cached {d.get('cached')} | results {len(d.get('results') or [])} | "
              f"checked {d.get('candidates_checked')} | error {s.get('error', '-')}"),
             f"  LLM calls {used.get('calls')}, tokens {used.get('tokens')} (+{used.get('cached') or 0} cached): " + ", ".join(
                 f"{k} {v.get('calls')} ({v.get('tokens')} t{', ' + str(v['cached']) + ' cached' if v.get('cached') else ''}"
                 f"{', ' + v['model'] if v.get('model') else ''})" for k, v in (used.get("by_step") or {}).items()),
             "  failed models: " + ("; ".join(f"{k}: " + ", ".join(f"{m} x{n}" for m, n in v["fails"].items())
                                          for k, v in (used.get("by_step") or {}).items() if v.get("fails")) or "-"),
             "  time per step: " + ", ".join(f"{k} {v}" for k, v in (d.get("timings") or {}).items()),
             "  timeline (ended at s | cpu s; box = whole container, frozen = waited for the CPU quota, jobs = background jobs' CPU, loop = the event loop thread's CPU): " + (", ".join(
                 f"{k} {v.get('wall')}|{v.get('cpu')}" + (f"|box {v['box_cpu']}" if "box_cpu" in v else "")
                 + (f"|frozen {v['frozen']}" if "frozen" in v else "")
                 + (f"|jobs {v['other']}" if v.get("other") else "") + (f"|loop {v['loop']}" if "loop" in v else "")
                 for k, v in sorted((d.get("timeline") or {}).items(), key=lambda kv: kv[1].get("wall", 0))) or "-"),
             "  thread CPU (s, calls): " + (", ".join(f"{k} {v[0]}/{v[1]}" for k, v in (d.get("work_cpu") or {}).items()) or "-"),
             "  server: " + (", ".join(f"{k} {v}" for k, v in (d.get("server") or {}).items()) or "-"),
             "  web searches: " + (", ".join(f"{k} {v}" for k, v in (d.get("web_searches") or {}).items()) or "-"),
             f"  store errors: {d.get('store_errors') or '-'}",
             "  stores (found > cut > opened > offers > fit > checked > shown): " + ("; ".join(
                 f"{k} " + "/".join(str(v.get(st, 0)) for st in ("found", "cut", "opened", "offers", "fit", "checked",
                                                                 "shown"))
                 for k, v in (d.get("store_funnel") or {}).items()) or "-"),
             f"  index asked: {d.get('index') or '-'}",
             f"  from our price list {d.get('from_catalog', '-')} | price not shown on its page {len(d.get('unchecked') or [])}"
             + "".join(f"\n      unchecked: {u.get('store')} | {(u.get('title') or '')[:60]}" for u in (d.get('unchecked') or [])[:6]),
             "".join(f"\n      judged out: {u.get('store')} | {u.get('price')} | {(u.get('title') or '')[:70]}"
                     for u in (d.get('judged_out') or [])),
             "  store pages read: %s without the LLM, %s by the LLM" % (
                 (d.get("page_reads") or {}).get("without_llm", "?"), (d.get("page_reads") or {}).get("llm", "?")),
             "  pages the LLM read: " + (", ".join(d.get("llm_pages") or []) or "-"),
             "  results checks: " + ("; ".join(", ".join(f"{k} {v}" for k, v in r.items())
                                               for r in d.get("verify_rounds") or []) or "-")]
    lines.append("  small judge beside the LLM: " + ("; ".join(
        (f"left out {r['cut']} of {r['n']} before the LLM judge" if r.get("cut") else
         f"{r['agree']}/{r['n']} agree, sure {r['sure']} ({r['sure_agree']} agree, {r['sure_no_but_fit']} dropped what the LLM kept)")
        for r in d.get("judge_shadow") or []) or "-"))
    if d.get("no_llm_funnel"):
        lines.append("  no-model steps: " + ", ".join(f"{k} {v}" for k, v in d["no_llm_funnel"].items()))
    for p in (d.get("results") or [])[:12]:
        coupon = f" (coupon {p['coupon_price']})" if p.get("coupon_price") else ""
        tag = (" [alternative]" if p.get("alternative") else "") + (f" [{p['kind']}]" if p.get("kind") else "")
        lines.append(f"    {p.get('price')}{coupon} | {p.get('store')} | {(p.get('title') or '')[:70]}{tag}")
        lines.append(f"        {p.get('url')}")
        size = (f"{p['option']} " + {True: "confirmed", False: "NOT offered", None: "unconfirmed"}[p.get("option_ok")]
                if p.get("option") else "")
        marks = [m for m in (p.get("variant"), size, "copy?" if p.get("suspect") else "",
                             "alternative" if p.get("alternative") else "",
                             "best deal" if p.get("best_deal") else "",
                             f"other sellers from {p['other_sellers_from']:g}" if p.get("other_sellers_from") else "") if m]
        if marks or p.get("note"):
            lines.append(f"        [{', '.join(marks)}] {(p.get('note') or '')[:120]}")
    if d.get("summary"):
        lines.append(f"  summary: {d['summary'][-300:]}")
    noon = d.get("noon") or []
    lines.append(f"  noon links (no price): {len(noon)}")
    for n in noon:
        lines.append(f"    noon | {(n.get('title') or '')[:70]}")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    site = os.environ.get("SITE_URL") or "https://catchna.com"
    no_llm = os.environ.get("NO_LLM") == "1" or "--no-llm" in argv
    texts = [t for t in argv if t.strip() and t != "--no-llm"]
    if not texts:
        print(__doc__)
        return 2
    try:  # the free server sleeps: wake it first, so the first search isn't timed with the wake-up
        urllib.request.urlopen(site.rstrip("/") + "/health", timeout=120).read()
    except OSError as e:  # (urllib's errors and timeouts)
        print("wake-up:", e)
    for text in texts:
        try:
            print(report(text, search(site, text, no_llm)), flush=True)
        except (OSError, ValueError) as e:  # the site down, a timeout or a broken line
            print(f"== {text}\n  failed: {type(e).__name__}: {e}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
