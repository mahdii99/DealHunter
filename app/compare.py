"""Products side by side ("قارن"), like Geizhals' and Árukereső's compare lists (European study, 2026-12-23): each
product's cheapest checked price and store, its price range and store count, whether today's price is low or high
for it (pricechart.market), and the specs its stores write (specsheet). Nothing is guessed: a spec no store writes is
left empty."""
from . import pages, pricechart, specsheet

MAX = 4

LABELS = {k: ar for k, (ar, _) in specsheet.LABELS.items()}


def specs(page: dict, offers: list[dict]) -> dict[str, str]:
    """{"size": "128 جيجا", "ram": "8 جيجا", "battery": ...}: the product's spec sheet, as its page shows it."""
    return specsheet.values(specsheet.sheet(page, offers), page.get("category") or "")


def build(got: list[tuple[str, dict | None]], hist: dict) -> list[dict]:
    """One row per product that has a checked price now, in the order asked."""
    rows = []
    for slug, page in got:
        if not page or not pages.named_page(page):
            continue
        offers = sorted(pages.fresh_offers(page), key=lambda o: o["price"])
        if not offers:
            continue
        m = pricechart.market([hist.get(o["url"]) or [] for o in offers], offers[0]["price"])
        rows.append({"slug": slug, "name": page["name"], "brand": page.get("brand") or "",
                     "category": page.get("category") or "", "category_name": pages.category_name(page.get("category") or ""),
                     "image": next((o["image"] for o in offers if str(o.get("image") or "").startswith("https://")), ""),
                     "price": offers[0]["price"], "store": offers[0]["store"], "url": offers[0]["url"],
                     "high": offers[-1]["price"], "offers": len(offers), "stores": len({o["store"] for o in offers}),
                     "market": {"kind": m["kind"], "text": pricechart.market_text(m)} if m else None,
                     "specs": specs(page, offers)})
    if rows:
        low = min(r["price"] for r in rows)
        for r in rows:
            r["cheapest"] = r["price"] == low
    return rows
