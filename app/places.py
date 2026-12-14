"""Where a store has a branch or showroom, for a shopper who wants to see or buy in a place ("معرض في دمياط او
الزقازيق"). A place is never a word in the product's title: it is a fact about the store, read from the store's own
pages (home page and its contact / branches page) once and kept for STORE_PLACES_DAYS, so each store is learned once
and every later search knows it with no page read (mahdy 2026-12-14).

The places are Egypt's governorates and big cities, as data (Arabic spellings and English names), not rules for any
product or store."""
from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urlparse

import httpx

from . import db, market, trust
from .utils import join_url, strip_tags, drop_blocks

log = logging.getLogger(__name__)

# key (how it is shown) -> (Arabic spellings, English names). Folded when matched (ة->ه, أ/إ/آ->ا, ى->ي).
PLACES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "القاهرة": (("القاهره", "قاهره", "مصر الجديده", "مدينه نصر", "المعادي", "التجمع", "التجمع الخامس", "القاهره الجديده",
                 "الرحاب", "مدينتي", "الشروق", "العبور", "حلوان", "المقطم", "شبرا", "وسط البلد", "عين شمس"),
                ("cairo", "nasr city", "heliopolis", "maadi", "new cairo", "fifth settlement", "rehab", "madinaty",
                 "el shorouk", "obour", "helwan", "mokattam", "shubra")),
    "الجيزة": (("الجيزه", "جيزه", "6 اكتوبر", "السادس من اكتوبر", "مدينه اكتوبر", "الشيخ زايد", "شارع الهرم", "شارع فيصل", "الدقي",
                "المهندسين", "حدائق الاهرام"), ("giza", "6th of october", "october city", "sheikh zayed",
                                                "dokki", "mohandessin")),
    "الإسكندرية": (("الاسكندريه", "اسكندريه", "سموحه", "سيدي جابر", "العجمي", "ميامي", "المنتزه"),
                    ("alexandria", "smouha", "agami")),
    "دمياط": (("دمياط", "دمياط الجديده", "راس البر", "كفر سعد", "فارسكور"),
              ("damietta", "new damietta", "ras el bar")),
    "الشرقية": (("الشرقيه", "الزقازيق", "العاشر من رمضان", "بلبيس", "منيا القمح", "ابو حماد", "فاقوس"),
                ("sharqia", "sharkia", "zagazig", "10th of ramadan", "tenth of ramadan", "belbeis")),
    "الدقهلية": (("الدقهليه", "المنصوره", "ميت غمر", "طلخا", "السنبلاوين"), ("dakahlia", "mansoura", "mit ghamr")),
    "الغربية": (("الغربيه", "طنطا", "المحله", "المحله الكبري", "كفر الزيات", "زفتي"),
                ("gharbia", "tanta", "mahalla", "el mahalla")),
    "القليوبية": (("القليوبيه", "بنها", "شبرا الخيمه", "قليوب", "الخانكه"), ("qalyubia", "banha", "benha", "shubra el kheima")),
    "المنوفية": (("المنوفيه", "شبين الكوم", "منوف", "مدينه السادات"), ("monufia", "menoufia", "shebin el kom", "sadat city")),
    "البحيرة": (("البحيره", "دمنهور", "كفر الدوار"), ("beheira", "damanhour", "kafr el dawar")),
    "كفر الشيخ": (("كفر الشيخ", "دسوق", "بلطيم"), ("kafr el sheikh", "kafr elsheikh", "desouk")),
    "بورسعيد": (("بورسعيد", "بور سعيد", "بورفؤاد"), ("port said", "portsaid", "port fouad")),
    "الإسماعيلية": (("الاسماعيليه", "اسماعيليه"), ("ismailia",)),
    "السويس": (("السويس",), ("suez",)),
    "الفيوم": (("الفيوم",), ("fayoum", "faiyum")),
    "بني سويف": (("بني سويف", "بنى سويف"), ("beni suef", "beni sweif")),
    "المنيا": (("المنيا",), ("minya", "el minya")),
    "أسيوط": (("اسيوط",), ("assiut", "asyut")),
    "سوهاج": (("سوهاج",), ("sohag",)),
    "قنا": (("قنا",), ("qena",)),
    "الأقصر": (("الاقصر",), ("luxor",)),
    "أسوان": (("اسوان",), ("aswan",)),
    "البحر الأحمر": (("الغردقه", "البحر الاحمر", "سفاجا"), ("hurghada", "red sea")),
    "جنوب سيناء": (("شرم الشيخ", "جنوب سيناء"), ("sharm el sheikh", "dahab", "south sinai")),
    "مطروح": (("مرسي مطروح", "مطروح", "الساحل الشمالي", "العلمين"), ("marsa matrouh", "matrouh", "north coast", "alamein")),
}

STORE_PLACES_PREFIX = "__storeplaces__:"  # `searches` rows: the places a store's own pages give an address in
STORE_PLACES_DAYS = 30
ONLINE_ONLY = ("amazon.eg", "noon.com", "jumia.com.eg")  # marketplaces: sellers ship, no showroom of their own
MAX_STORES = 12        # stores looked up for one answer
PAGE_SECONDS = 6       # one store page
EXTRA_PAGES = 2        # contact / branches pages followed from the home page
# an address, a branch or a showroom said within this many characters of the place: "شحن لكل المحافظات: دمياط، ..."
# is not a branch there
NEAR = 80
_ADDRESS = re.compile(r"فرع|فروع|معرض|معارض|عنوان|العنوان|مقر|المقر|شارع|ش\.|branch|showroom|address|location|"
                      r"visit us|our store|street|st\.|mall|مول|ابراج|برج|عمارة|عماره", re.I)
# a sentence about where they ship or deliver names places with no branch there
_SHIPPING = re.compile(r"شحن|نشحن|توصيل|نوصل|التوصيل|الشحن|deliver|shipping|ship to", re.I)
_PLACE_LINK = re.compile(r"contact|branch|location|store-?locator|showroom|about|فروع|اتصل|معارض|عنوان|من-نحن",
                         re.I)
_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي"})


def _fold(text: str) -> str:
    return (text or "").translate(_FOLD).lower()


_PATTERNS = [(key, re.compile(r"(?<![\w؀-ۿ])(?:" + "|".join(
    [re.escape(_fold(a)) for a in ar] + [re.escape(e) for e in en]) + r")(?![\w؀-ۿ])", re.I))
    for key, (ar, en) in PLACES.items()]


def places_in(text: str) -> list[str]:
    """The places a text names (the shopper's message, a requirement), in the order PLACES has them."""
    t = _fold(text)
    return [key for key, rx in _PATTERNS if rx.search(t)]


def store_places(page_text: str) -> list[str]:
    """The places a store's own page gives an address, a branch or a showroom in (a place said near such a word)."""
    parts = [x for x in re.split(r"[.!؟?\n|•]+", _fold(page_text)) if x.strip() and not _SHIPPING.search(x)]
    out = []
    for key, rx in _PATTERNS:
        if any(_ADDRESS.search(x[max(0, m.start() - NEAR):m.end() + NEAR]) for x in parts for m in rx.finditer(x)):
            out.append(key)
    return out


def drop_places(plan: dict, places: list[str]) -> None:
    """A place is about the store, never the product: out of the requirements, preferences and store searches the
    judge and the store search use (live 2026-12-14: "showroom in Damietta or Zagazig" as a product requirement, and
    every offer judged against it). The web searches keep it: they find the shops there."""
    if not places:
        return
    for k in ("requirements", "preferences"):
        if isinstance(plan.get(k), list):
            plan[k] = [r for r in plan[k] if not (isinstance(r, str) and set(places_in(r)) & set(places))]
    if isinstance(plan.get("queries"), list):
        plan["queries"] = [q for q in (_without_places(q) for q in plan["queries"] if isinstance(q, str)) if q]


def _without_places(text: str) -> str:
    t = text
    for _, (ar, en) in PLACES.items():
        for w in en:
            t = re.sub(rf"(?<![\w]){re.escape(w)}(?![\w])", " ", t, flags=re.I)
    t = re.sub(r"\b(?:in|or|showroom|store|branch)\b(?=\s*(?:or|in)?\s*$)", " ", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip()


def _page_text(html: str) -> str:
    return re.sub(r"\s+", " ", strip_tags(drop_blocks(html, ("script", "style")), " "))


async def _learn(client: httpx.AsyncClient, url: str, headers: dict) -> list[str] | None:
    """A store's places from its home page and the contact / branches pages it links to. None when the home page
    can't be read now (tried again next time)."""
    p = urlparse(url)
    home = f"{p.scheme}://{p.netloc}/"
    try:
        r = await client.get(home, headers=headers, timeout=PAGE_SECONDS, follow_redirects=True)
    except Exception:
        return None
    if r.status_code != 200:
        return None
    html = r.text
    links = []
    for href in re.findall(r"""<a\b[^>]*href=["']([^"'#]+)["']""", html, re.I)[:400]:
        u = join_url(str(r.url), href)
        if u and urlparse(u).netloc == urlparse(str(r.url)).netloc and _PLACE_LINK.search(u) and u not in links:
            links.append(u)
    pages = [html]
    got = await asyncio.gather(*(client.get(u, headers=headers, timeout=PAGE_SECONDS, follow_redirects=True)
                                 for u in links[:EXTRA_PAGES]), return_exceptions=True)
    pages += [x.text for x in got if not isinstance(x, Exception) and x.status_code == 200]
    texts = await asyncio.to_thread(lambda: " ".join(_page_text(h)[:200_000] for h in pages))
    return await asyncio.to_thread(store_places, texts)


def _kept(domain: str) -> list[str] | None:
    try:
        row = db.cached_search(STORE_PLACES_PREFIX + domain, STORE_PLACES_DAYS * 86400)
    except Exception:
        return None
    return list(row.get("places") or []) if isinstance(row, dict) else None


def _keep(domain: str, places: list[str]) -> None:
    try:
        db.save_search(STORE_PLACES_PREFIX + domain, market.current().code, {"places": places})
    except Exception as e:
        log.info("places: couldn't keep %s: %s", domain, e)


async def branches(urls: list[str], headers: dict) -> dict[str, list[str]]:
    """domain -> the places that store has a branch / showroom in, for the stores of these offers: what we learned
    before, else read now (big marketplaces have no showroom of their own: skipped)."""
    domains = list(dict.fromkeys(trust.domain(u) for u in urls if u))[:MAX_STORES]
    out: dict[str, list[str]] = {}
    todo = []
    for d, u in zip(domains, [next(x for x in urls if trust.domain(x) == d) for d in domains]):
        if any(trust._match(d, m) for m in ONLINE_ONLY):
            continue
        kept = await asyncio.to_thread(_kept, d)
        if kept is not None:
            out[d] = kept
        else:
            todo.append((d, u))
    if todo:
        async with httpx.AsyncClient() as client:
            got = await asyncio.gather(*(_learn(client, u, headers) for _, u in todo), return_exceptions=True)
        for (d, _), places in zip(todo, got):
            if isinstance(places, list):
                out[d] = places
                await asyncio.to_thread(_keep, d, places)
                log.info("places: %s has a branch / address in %s", d, places or "no place we know")
    return out


def label(places: list[str]) -> str:
    return "فرع في " + " و".join(places)
