"""Store pages (/stores, /stores/<slug>): what our own checks say about each store we follow.

Every big price comparison site in Europe has a page per shop (idealo, Geizhals, PriceSpy, PriceRunner), and deal
sites have one per merchant (mydealz "Amazon Angebote", hotukdeals "Argos deals"); shoppers in Egypt search
"عروض بي تك" and "عروض جوميا النهارده" the same way. Theirs show shop ratings from users. Ours shows what we measured
ourselves, the same numbers the rest of the site is built on, never a guess:
- the products we follow there whose price we checked on the store page in the last hours (app/pages.py),
- in how many of the products sold in more than one store it was the cheapest when we checked,
- its deals of today (app/deals.py): price drops we saw ourselves, and the store's own discounts, with how many of
  those our 30-day history backs (a "before" price we saw that page really ask).

Facts only, in neutral words: a store with no backed discount isn't called anything; the page says what we saw.
A store with too little checked (MIN_ITEMS) gets no page of its own (a thin page is no use to a shopper or to Google).
"""
from __future__ import annotations

import re

from . import coupons, deals

MIN_ITEMS = 3        # products + deals checked in a store before it gets its own page
TOP_CHEAPEST = 24    # products where it's the cheapest, shown on its page
TOP_DEALS = 24       # its deals shown on its page


_SUBDOMAINS = {"eg", "egypt", "shop", "store", "ar", "en", "m", "online"}


def slug_of(domain: str) -> str:
    """'btech.com' -> 'btech', 'jumia.com.eg' -> 'jumia', 'dreamstores-eg.com' -> 'dreamstores-eg'."""
    host = re.sub(r"^www\.", "", (domain or "").lower())
    parts = host.split(".")
    # 'eg.feel22.com' -> 'feel22': a country or shop subdomain isn't the store's name ("/stores/eg", live 2027-01-02)
    first = parts[1] if len(parts) > 2 and parts[0] in _SUBDOMAINS else parts[0]
    return re.sub(r"[^a-z0-9-]", "", first) or re.sub(r"[^a-z0-9-]", "-", host)


def name_of(domain: str, fallback: str = "") -> str:
    return coupons.store_name(domain) if domain in coupons.STORE_NAMES else (fallback or domain)


def build(listed: list[dict], shown_deals: list[dict], fresh) -> dict[str, dict]:
    """{slug: store} for every store in the listed product pages (pages.listed) and today's deals (deals.current).
    `fresh(page)` gives a page's offers checked recently enough to show (pages.fresh_offers)."""
    stores: dict[str, dict] = {}

    def entry(url: str, fallback: str) -> dict:
        dom = coupons.domain_of(url)
        s = stores.get(dom)
        if s is None:
            s = stores[dom] = {"domain": dom, "name": name_of(dom, fallback), "products": 0, "compared": 0,
                               "cheapest": 0, "drops": 0, "claims": 0, "backed": 0, "checked_at": 0.0,
                               "cheapest_items": [], "deals": [], "cats": {}}
        return s

    def cat(s: dict, key: str) -> dict:
        return s["cats"].setdefault(key or "other", {"products": 0, "deals": []})

    for page in listed:
        offers = sorted(fresh(page), key=lambda o: o["price"])
        if not offers:
            continue
        seen_here: set[str] = set()
        doms = {coupons.domain_of(o["url"]) for o in offers}
        for o in offers:
            s = entry(o["url"], o.get("store") or "")
            if s["domain"] in seen_here:  # one product counted once per store (its colours/sizes are one product)
                continue
            seen_here.add(s["domain"])
            s["products"] += 1
            cat(s, page.get("category"))["products"] += 1
            s["checked_at"] = max(s["checked_at"], o.get("checked_at") or 0)
            if len(doms) > 1:
                s["compared"] += 1
        if len(doms) > 1:
            best = offers[0]
            s = entry(best["url"], best.get("store") or "")
            rest = [o["price"] for o in offers if coupons.domain_of(o["url"]) != s["domain"]]
            if rest and best["price"] < min(rest):  # cheapest outright (a tie isn't a win for anyone)
                s["cheapest"] += 1
                s["cheapest_items"].append({"slug": page["slug"], "name": page["name"], "category": page["category"],
                                            "price": best["price"], "next": min(rest),
                                            "image": best.get("image") or "", "url": best["url"]})
    for d in shown_deals:
        s = entry(d.get("url") or "", d.get("store") or "")
        s["checked_at"] = max(s["checked_at"], d.get("checked_at") or 0)
        if d.get("kind") == "drop" or deals.sure(d):
            s["drops"] += 1
        else:
            s["claims"] += 1
            s["backed"] += deals.proven(d)
        s["deals"].append(d)
        cat(s, d.get("category"))["deals"].append(d)
    out: dict[str, dict] = {}
    for s in stores.values():
        if not s["domain"] or s["products"] + len(s["deals"]) < MIN_ITEMS:
            continue
        slug = slug_of(s["domain"])
        if slug in out:  # two sites with the same first word: the second keeps its whole address
            slug = re.sub(r"[^a-z0-9-]", "-", s["domain"])
        s["cheapest_items"].sort(key=lambda i: (i["price"] - i["next"]) / i["next"])  # biggest saving first
        cats = {}
        for key, c in s.pop("cats").items():
            if key != "other" and re.fullmatch(r"[a-z_]{1,30}", key) and c["products"] + len(c["deals"]) >= MIN_ITEMS:
                cats[key] = {"key": key, "products": c["products"], "deals": c["deals"][:TOP_DEALS],
                             "cheapest_items": [i for i in s["cheapest_items"] if i["category"] == key][:TOP_CHEAPEST]}
        s["categories"] = dict(sorted(cats.items(), key=lambda kv: -(kv[1]["products"] + len(kv[1]["deals"]))))
        s["cheapest_items"] = s["cheapest_items"][:TOP_CHEAPEST]
        s["deals"] = s["deals"][:TOP_DEALS]
        out[slug] = {**s, "slug": slug}
    return dict(sorted(out.items(), key=lambda kv: (-(kv[1]["products"] + len(kv[1]["deals"])), kv[0])))


def facts(s: dict) -> list[str]:
    """The store's numbers as short Arabic sentences (the page's lead and its description)."""
    from .utils import count_ar
    out = []
    if s["products"]:
        out.append(f"بنتابع سعر {count_ar(s['products'], 'منتج')} فيه")
    if s["compared"]:
        out.append(f"كان الأرخص في {s['cheapest']} من {count_ar(s['compared'], 'منتج')} بيتباعوا في متاجر تانية كمان")
    if s["drops"]:
        out.append(f"{count_ar(s['drops'], 'تخفيض')} النهارده شفناهم بنفسنا")
    if s["claims"]:
        out.append(f"{count_ar(s['claims'], 'خصم')} من المتجر نفسه، تاريخنا بيأكد السعر القديم في {s['backed']} منهم")
    return out


def facts_en(s: dict) -> list[str]:
    """facts() in English."""
    out = []
    if s["products"]:
        out.append(f"we follow {s['products']} product{'s' if s['products'] != 1 else ''} here")
    if s["compared"]:
        out.append(f"cheapest for {s['cheapest']} of {s['compared']} products also sold elsewhere")
    if s["drops"]:
        out.append(f"{s['drops']} price drop{'s' if s['drops'] != 1 else ''} today we saw ourselves")
    if s["claims"]:
        out.append(f"{s['claims']} store discount{'s' if s['claims'] != 1 else ''}, our 30-day history backs the "
                   f"old price of {s['backed']}")
    return out
