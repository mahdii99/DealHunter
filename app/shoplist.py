"""The shopper's list ("قايمة مشترياتك", like PriceRunner's lists): several products at once, each at its cheapest
checked store, the whole list's total, and the stores that sell everything on it (one order, one delivery).

The list itself stays on the shopper's device (the site's localStorage, the app's phone storage): no account needed,
nothing saved on our server. Only product pages we follow can go on it, and only offers checked recently enough to
show (pages.fresh_offers) are priced: the same rule as everywhere else on the site.
"""
from __future__ import annotations

from . import coupons

MAX_ITEMS = 40


def build(listed: list[tuple[str, dict | None]], fresh) -> dict:
    """listed: (slug, product page or None) in the shopper's order. `fresh(page)` = its offers that can be shown."""
    items, missing = [], []
    for slug, page in listed:
        offers = sorted(fresh(page), key=lambda o: o["price"]) if page else []
        if not offers:
            missing.append({"slug": slug, "name": (page or {}).get("name") or ""})
            continue
        by_store: dict[str, dict] = {}
        for o in offers:  # a store's cheapest offer of this product
            dom = coupons.domain_of(o["url"])
            by_store.setdefault(dom, {"domain": dom, "store_name": _name(dom, o.get("store") or ""),
                                      "price": o["price"], "url": o["url"], "checked_at": o.get("checked_at")})
        stores = sorted(by_store.values(), key=lambda s: s["price"])
        items.append({"slug": slug, "name": page["name"], "category": page.get("category") or "",
                      "image": next((o.get("image") for o in offers if o.get("image")), ""),
                      "best": stores[0], "stores": stores})
    total = sum(i["best"]["price"] for i in items)
    common = set.intersection(*({s["domain"] for s in i["stores"]} for i in items)) if len(items) > 1 else set()
    one_store = sorted(({"domain": d, "store_name": next(s["store_name"] for s in items[0]["stores"] if s["domain"] == d),
                         "total": sum(next(s["price"] for s in i["stores"] if s["domain"] == d) for i in items)}
                        for d in common), key=lambda s: s["total"])
    return {"items": items, "missing": missing, "total": total, "one_store": one_store[:3],
            "stores_needed": len({i["best"]["domain"] for i in items})}


def _name(domain: str, fallback: str) -> str:
    return coupons.store_name(domain) if domain in coupons.STORE_NAMES else (fallback or domain)
