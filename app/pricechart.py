"""A product's price history, drawn and judged: the chart and the "is this discount real?" label.

Used by every page that shows a product (search results through /api/history, /deals, product pages). Everything is
server-side and returns plain text, so a page made by the server (search engines read it) shows it with no script.

Points are what db.history() / db.histories() return, oldest first: [{"price", "in_stock", "seen_at"}]. A price
holds until the next point (we save a price again only when it changes or a day later), so the chart is a step line
running to now.

The label compares the price shown now with what the same store page asked over the last 30 days, never with the
store's own "old price" alone: stores often show a "before" price the product never sold at.
"""
import time
from datetime import datetime, timedelta, timezone
from html import escape
from .money import text_ar

DAYS = 30            # the window the label speaks about
MIN_DAYS = 7         # less history than this: no label (we don't know yet)
TODAY = 20 * 3600    # points this recent are "now", not history (the price we just checked)
REAL_DROP = 0.03     # 3% under the lowest price of the window = a real drop
CLAIM = 0.10         # the store says at least 10% off
NEVER_SOLD = 0.95    # ...but its highest price in the window stayed 5% under that "before" price
LEVEL = 1.02         # readings this close to a price are that price
RECENT_DAYS = 7      # a drop this recent is still a drop; an older one only while the higher price lasted longer
HELD_READINGS = 2    # the higher price was read this often...
HELD_DAYS = 7        # ...over this many days before the drop
CAIRO = timezone(timedelta(hours=2))


def _money(n: float) -> str:  # (a chart's guides and a usual-price band: whole pounds; an exact price: text_ar)
    return f"{n:,.0f}"


def window(points: list[dict], now: float | None = None, days: int = DAYS) -> tuple[list[float], int]:
    """The prices the page asked during the last `days` days, before today (the price that held when the window
    began counts too), and how many days of history that is."""
    now = now or time.time()
    start, end = now - days * 86400, now - TODAY
    past = [p for p in points if p["seen_at"] < end]
    if not past:
        return [], 0
    held = [p for p in past if p["seen_at"] < start][-1:]  # the price at the window's start
    inside = [p for p in past if p["seen_at"] >= start]
    first = start if held else inside[0]["seen_at"]
    return [p["price"] for p in held + inside], int((now - first) // 86400)


def drop(pts: list[tuple[float, float]], price: float, now: float | None = None) -> tuple[list, float] | None:
    """(the readings before the drop to `price`, when it dropped) from a page's (time, price) readings, oldest first.
    None when today's price isn't a drop: the page was cheaper some time in these readings, asked today's price before
    the higher one, or has asked it for longer since (its usual price now). The price label (verdict) and the deals
    (deals.sure, deals.low_before) judge a drop by this one rule: a card said "real deal" while its history sheet said
    "its usual price", only because the drop was a day old (live 2026-12-24)."""
    now = now or time.time()
    if not pts or min(p for _, p in pts) < price / LEVEL:
        return None
    i = len(pts)
    while i and pts[i - 1][1] <= price * LEVEL:  # the readings already at today's price
        i -= 1
    if not i or min(p for _, p in pts[:i]) <= price * LEVEL:  # (raised for some days and put back: no drop)
        return None
    at = pts[i][0] if i < len(pts) else now
    if now - at > max(RECENT_DAYS * 86400, at - pts[0][0]):
        return None
    return pts[:i], at


def _dropped_from(points: list[dict], price: float, now: float) -> tuple[list[float], int] | None:
    """The prices before a drop we can vouch for in the last DAYS days, and the days since the first reading."""
    start = now - DAYS * 86400
    held = [p for p in points if p["seen_at"] < start][-1:]  # the price at the window's start
    pts = [(max(p["seen_at"], start), p["price"]) for p in held + [p for p in points if p["seen_at"] >= start] if p["price"]]
    got = drop(pts, price, now)
    if not got or len(got[0]) < HELD_READINGS or got[1] - pts[0][0] < HELD_DAYS * 86400:
        return None
    return [p for _, p in got[0]], int((now - pts[0][0]) // 86400)


def verdict(points: list[dict], price: float | None, old_price: float | None = None,
            now: float | None = None) -> dict | None:
    """{"kind", "text", "low", "high", "days"} or None when we don't have enough history to say anything.
    kind: "real" = cheaper than any price of the last 30 days; "fake" = the store shows a discount from a price this
    page never asked in that time; "higher" = it was clearly cheaper lately; "usual" = its usual price."""
    if not price:
        return None
    now = now or time.time()
    fell = _dropped_from(points, price, now)  # (a drop of some days ago is one too, not only today's)
    prices, days = fell or window(points, now)
    if not prices or days < MIN_DAYS:
        return None
    low, high = min(prices), max(prices)
    base = {"low": low, "high": high, "days": days}
    if price <= low * (1 - REAL_DROP):
        return {**base, "kind": "real", "text": f"خصم حقيقي: أرخص من أي سعر شفناه في آخر {days} يوم"}
    if old_price and old_price >= price * (1 + CLAIM) and high < old_price * NEVER_SOLD and price >= low * 0.97:
        return {**base, "kind": "fake",
                "text": f"الخصم مش حقيقي: ماشفناش سعره {text_ar(old_price)} في آخر {days} يوم، ده سعره العادي"}
    if price > low * 1.05:
        return {**base, "kind": "higher", "text": f"كان أرخص: {text_ar(low)} في آخر {days} يوم"}
    return {**base, "kind": "usual", "text": f"ده سعره العادي في آخر {days} يوم"}


def _day(t: float) -> str:
    d = datetime.fromtimestamp(t, CAIRO)
    return f"{d.day}/{d.month}"


STYLE = ("<style>.pc{display:block;width:100%;height:auto;overflow:visible;direction:ltr}.pc .ln{fill:none;stroke:var(--accent,#0F766E);"
         "stroke-width:2;stroke-linejoin:round}.pc .ar{fill:var(--accent,#0F766E);opacity:.10}.pc .gd{stroke:var(--border,#DCE4E1);"
         "stroke-width:1}.pc .vt{stroke-dasharray:2 3;opacity:.7}.pc .tx{fill:var(--muted,#56665F);font:11px system-ui,sans-serif}.pc .lo{fill:var(--ok,#047857)}"
         ".pc .dt{fill:var(--accent,#0F766E);stroke:var(--card,#fff);stroke-width:2}.pc .hit{fill:transparent}</style>")


def _days_axis(t0: float, t1: float, x, top: float, bottom: float, y: float) -> list[str]:
    """Dates under the chart, at a steady step a shopper can count (every day for a week, every 5 days up to ~6
    weeks, else every 10), each with a faint line up the chart; the last one is "النهارده"."""
    span = (t1 - t0) / 86400
    step = 1 if span <= 8 else 5 if span <= 45 else 10
    today = datetime.fromtimestamp(t1, CAIRO).replace(hour=0, minute=0, second=0, microsecond=0)
    out, k = [], 0
    while True:
        t = (today - timedelta(days=k)).timestamp()
        if t < t0:
            break
        tx = x(max(t, t0)) if k else x(t1)
        label = "النهارده" if k == 0 else _day(t)
        if k == 0 or (tx - x(t0) >= 14 and x(t1) - tx >= 44):  # no date squeezed against the ends or "النهارده"
            out.append(f'<line class="gd vt" x1="{tx:.1f}" x2="{tx:.1f}" y1="{top}" y2="{bottom:.1f}"/>'
                       f'<text class="tx" x="{tx:.1f}" y="{y}" text-anchor="{"end" if k == 0 else "middle"}">{label}</text>')
        k += step
    return out


def svg(points: list[dict], now: float | None = None, days: int = 90, width: int = 320, height: int = 120,
        compact: bool = False, title: str = "تاريخ السعر", style: bool = True) -> str:
    """The price over the last `days` days as an inline SVG (a step line to now), or "" with fewer than 2 points.
    compact: a sparkline (no labels) for small cards. Colors come from the page's --accent/--border/--muted/--ok, so it
    follows the page's light and dark themes (style=False: the page already holds STYLE once). Every point has a native tooltip (date and price)."""
    now = now or time.time()
    pts = [p for p in points if p.get("price") and p["seen_at"] >= now - days * 86400]
    older = [p for p in points if p.get("price") and p["seen_at"] < now - days * 86400][-1:]
    if older:  # the price that held when the chart's time begins
        pts = [{**older[0], "seen_at": now - days * 86400}] + pts
    if not pts or (len(pts) < 2 and compact):
        return ""
    # one saved price (a product we only started following): its line runs from then to now, at least two days wide
    t0, t1 = min(pts[0]["seen_at"], now - 2 * 86400), now
    lo, hi = min(p["price"] for p in pts), max(p["price"] for p in pts)
    pad = (hi - lo) * 0.15 or hi * 0.05 or 1
    y0, y1 = lo - pad, hi + pad
    left, right, top, bottom = (2, 2, 4, 4) if compact else (6, 56, 10, 22)
    w, h = width - left - right, height - top - bottom

    def x(t):
        return left + (t - t0) / ((t1 - t0) or 1) * w

    def y(v):
        return top + (y1 - v) / ((y1 - y0) or 1) * h

    line = [f"M{x(pts[0]['seen_at']):.1f},{y(pts[0]['price']):.1f}"]
    for a, b in zip(pts, pts[1:]):
        line.append(f"H{x(b['seen_at']):.1f}V{y(b['price']):.1f}")
    line.append(f"H{x(t1):.1f}")
    d = "".join(line)
    base = top + h
    area = f"{d}V{base:.1f}H{x(pts[0]['seen_at']):.1f}Z"
    parts = [f'<svg class="pc" direction="ltr" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" '
             f'aria-label="{escape(title)}: من {_money(lo)} لـ {_money(hi)}">', STYLE if style else "",
             f'<path class="ar" d="{area}"/><path class="ln" d="{d}"/>']
    last = pts[-1]
    if not compact:
        for v in sorted({lo, hi}):  # recessive guides at the lowest and highest price, labelled on the side
            parts.append(f'<line class="gd" x1="{left}" x2="{left + w}" y1="{y(v):.1f}" y2="{y(v):.1f}"/>'
                         f'<text class="tx{" lo" if v == lo and lo != hi else ""}" x="{left + w + 4}" '
                         f'y="{y(v) + 4:.1f}">{_money(v)}</text>')
        parts += _days_axis(t0, t1, x, top, top + h, height - 6)
        for p in pts[1:] if older else pts:  # tooltips: a wide invisible target per point
            parts.append(f'<circle class="hit" cx="{x(p["seen_at"]):.1f}" cy="{y(p["price"]):.1f}" r="9">'
                         f'<title>{_day(p["seen_at"])}: {text_ar(p["price"])}</title></circle>')
    parts.append(f'<circle class="dt" cx="{x(t1):.1f}" cy="{y(last["price"]):.1f}" r="{3 if compact else 4.5}"/></svg>')
    return "".join(parts)


def market(hists: list[list[dict]], price: float | None, now: float | None = None, days: int = DAYS) -> dict | None:
    """Is today's cheapest price low, usual or high for this product? (like Google Shopping's price insights): the
    cheapest price across the stores we check now, day by day over the last `days` days, against today's cheapest.
    {"kind": "lowest" | "low" | "usual" | "high", "low", "high" (the usual band: the middle half of the daily
    cheapest prices), "min", "days", "points" (one per day, for the chart)}, or None with under MIN_DAYS of history."""
    now = now or time.time()
    if not price:
        return None
    start = now - days * 86400
    lows: list[tuple[float, float]] = []
    for d in range(days):
        t = start + (d + 1) * 86400
        held = []
        for pts in hists:
            before = [p for p in pts if p.get("price") and p["seen_at"] <= t]
            if before:
                held.append(before[-1]["price"])
        if held:
            lows.append((t, min(held)))
    first = min((p["seen_at"] for pts in hists for p in pts if p.get("price")), default=now)
    known = int((now - max(first, start)) // 86400)
    if known < MIN_DAYS or len(lows) < MIN_DAYS:
        return None
    vals = sorted(v for _, v in lows)
    q1, q3 = vals[len(vals) // 4], vals[min(len(vals) - 1, (3 * len(vals)) // 4)]
    if price <= vals[0] * 1.005:
        kind = "lowest"
    elif price < q1:
        kind = "low"
    elif price > q3 * 1.01:
        kind = "high"
    else:
        kind = "usual"
    return {"kind": kind, "low": q1, "high": q3, "min": vals[0], "days": min(known, days),
            "points": [{"price": v, "seen_at": t} for t, v in lows if t < now - 1] + [{"price": price, "seen_at": now}]}


def market_text(m: dict, en: bool = False) -> str:
    band = (f"{_money(m['low'])}–{_money(m['high'])}" if m["high"] > m["low"] else _money(m["low"]))
    one = m["high"] <= m["low"]  # the same price all along: "it was X", not "between X"
    was_ar, was_en = (f"كان {band}", f"{band}") if one else (f"كان بين {band}", f"between {band}")
    if en:
        return {"lowest": f"Today's price is the lowest we've seen in the last {m['days']} days",
                "low": f"Today's price is lower than usual (usually {was_en} EGP over the last {m['days']} days)",
                "usual": f"Today's price is usual for this product ({band} EGP over the last {m['days']} days)",
                "high": f"Today's price is higher than usual: it was {was_en} EGP over the last {m['days']} days, "
                        "following the price may pay"}[m["kind"]]
    return {"lowest": f"أقل سعر شفناه للمنتج ده في آخر {m['days']} يوم",
            "low": f"السعر النهارده أقل من المعتاد ({was_ar} ج.م في آخر {m['days']} يوم)",
            "usual": f"السعر النهارده هو المعتاد للمنتج ده ({band} ج.م في آخر {m['days']} يوم)",
            "high": f"السعر النهارده أعلى من المعتاد: {was_ar} ج.م في آخر {m['days']} يوم، "
                    "تابع السعر ونقولك لما ينزل"}[m["kind"]]
