"""Products side by side ("قارن"), like Geizhals' and Árukereső's compare lists (European study, 2026-12-23): each
product's cheapest checked price and store, its price range and store count, whether today's price is low or high
for it (pricechart.market), and the specs its name states (size or storage, RAM, screen). Nothing is guessed: a spec
the name doesn't state is left empty."""
import re

from . import pages, priceindex, pricechart

MAX = 4

_RAM = re.compile(r"(?:(?<!\d)(\d{1,2})\s*GB\s*(?:of\s*)?RAM|RAM\s*:?\s*(\d{1,2})\s*GB|(?<!\d)(\d{1,2})\s*GB\s*/\s*\d{2,4}\s*GB|رام(?:ات)?\s*(\d{1,2}))", re.I)
_SCREEN = re.compile(r"(?<![\d.])(\d{1,2}(?:\.\d)?)\s*(?:inch|in\b|بوصة|\")", re.I)


def specs(page: dict, offers: list[dict]) -> dict[str, str]:
    """{"المقاس/المساحة": ..., "الرامات": ..., "الشاشة": ...} from the product's name and its store titles."""
    text = " ".join([page.get("name") or ""] + [o.get("title") or "" for o in offers[:4]])
    out = {}
    if size := priceindex.size_of(page.get("name") or ""):
        out["size"] = size[1]
    if m := _RAM.search(text):
        out["ram"] = f"{next(g for g in m.groups() if g)} جيجا"
    if page.get("category") in ("phones", "tablets", "laptops") and (m := _SCREEN.search(text)):
        out["screen"] = f"{m.group(1)} بوصة"
    return out


LABELS = {"size": "المقاس / المساحة", "ram": "الرامات", "screen": "الشاشة"}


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
