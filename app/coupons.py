"""Store promo codes: only real ones, from a source that has the right to give them.

Where coupon apps get their codes: the stores hand them to affiliate networks (Admitad, ArabClicks, Boostiny, DCM...)
for their partners to publish, and the network pays the partner when a shopper uses the code. So a code is shown
here only when it comes from:
  - Admitad's coupon feed for our website (ADMITAD_CLIENT_ID / ADMITAD_CLIENT_SECRET / ADMITAD_WEBSITE_ID, all from
    the Admitad account; read after each price run by .github/workflows/scrape-prices.yml), or
  - the store's own site: a code the store itself shows shoppers on its home page or its own "promo codes" page
    ("Free shipping on your first order, use code FIRST"), read after each price run. Each run reads the pages again
    and keeps only what they still show, so a code the store took down is gone by the next run, and one not seen
    for STORE_CODE_HOURS is never shown, or
  - the owner, from /admin: a code a network gave us (ArabClicks / Boostiny send theirs by dashboard or email) or one
    the store itself publishes on its own site. The owner writes where it came from, and the page shows it.
Codes copied from other coupon sites are never added: we can't know they work, and they aren't ours to give.
An expired code is never shown.
"""
import asyncio
import base64
import html as htmllib
import logging
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from . import affiliate, db, fetchers, market
from .utils import join_url

log = logging.getLogger("uvicorn.error")

ADMITAD = "https://api.admitad.com"
FEED_SOURCE = "admitad"
NO_CODE = {"", "not required", "not needed", "no code", "none"}
STORE_NAMES = {"amazon.eg": "أمازون", "noon.com": "نون", "jumia.com.eg": "جوميا", "btech.com": "بي تك", "rayashop.com": "راية شوب",
               "2b.com.eg": "2B", "shein.com": "شي إن", "namshi.com": "نمشي", "carrefouregypt.com": "كارفور",
               "kimostore.net": "كيمو ستور", "compumarts.com": "كمبيومارتس", "cairosales.com": "كايرو سيلز",
               "dreamstores-eg.com": "دريم ستورز", "tradelinestores.com": "تريدلاين", "sourcebeauty.com": "سورس بيوتي",
               "bloompharmacy.com": "بلوم فارمسي", "drdawoodstore.com": "دكتور داوود", "eg.feel22.com": "فيل 22",
               "dream2000.com": "دريم 2000", "pinkngreens.com": "بينك آند جرينز",
               "kaza.com.eg": "كازا", "elghazawy.com": "الغزاوي", "myxprs.com": "XPRS", "ennap.com": "ENNAP",
               "alfouadpharmacies.com": "صيدليات الفؤاد"}


def store_name(domain: str) -> str:
    return STORE_NAMES.get(domain, domain)


def domain_of(url_or_domain: str) -> str:
    text = (url_or_domain or "").strip().lower()
    host = urlsplit(text if "://" in text else "https://" + text).hostname or ""
    return host.removeprefix("www.")


def _when(text) -> float | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def from_admitad(item: dict, now: float | None = None) -> dict | None:
    """One coupon of Admitad's feed as our row, or None when it isn't usable (ended, no link, no store)."""
    now = now or time.time()
    camp = item.get("campaign") or {}
    store = domain_of(camp.get("site_url") or "")
    link = item.get("goto_link") or ""
    ends = _when(item.get("date_end"))
    if not store or not link.startswith("https://") or (ends and ends <= now):
        return None
    code = str(item.get("promocode") or "").strip()
    if code.lower() in NO_CODE:
        code = ""
    title = " ".join(str(item.get("name") or item.get("description") or "").split())[:200]
    if item.get("discount") and str(item["discount"]) not in title:
        title = f"{title} ({item['discount']})" if title else str(item["discount"])
    if not title:
        return None
    return {"store": store, "code": code[:60], "title": title, "link": link, "expires_at": ends,
            "ext_id": str(item.get("id") or "")}


async def read_admitad(client: httpx.AsyncClient | None = None) -> list[dict] | None:
    """Our website's coupons from Admitad, for this market's country. None = not set up (or the network failed)."""
    cid, secret, site = (os.getenv(k, "").strip() for k in
                         ("ADMITAD_CLIENT_ID", "ADMITAD_CLIENT_SECRET", "ADMITAD_WEBSITE_ID"))
    if not (cid and secret and site.isdigit()):
        return None
    own = client is None
    client = client or httpx.AsyncClient(timeout=30)
    try:
        basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
        r = await client.post(f"{ADMITAD}/token/", headers={"Authorization": f"Basic {basic}"},
                              data={"grant_type": "client_credentials", "client_id": cid,
                                    "scope": "coupons_for_website"})
        r.raise_for_status()
        token = r.json()["access_token"]
        out, offset = [], 0
        while offset < 2000:
            r = await client.get(f"{ADMITAD}/coupons/website/{site}/",
                                 params={"region": market.current().code, "limit": 500, "offset": offset},
                                 headers={"Authorization": f"Bearer {token}"})
            r.raise_for_status()
            page = r.json().get("results") or []
            out += [c for c in (from_admitad(i) for i in page) if c]
            if len(page) < 500:
                break
            offset += 500
        return out
    except (httpx.HTTPError, KeyError, ValueError) as e:
        log.warning("coupons: Admitad feed failed: %s", type(e).__name__)
        return None
    finally:
        if own:
            await client.aclose()


async def refresh() -> dict:
    """Reads the networks' feeds and the stores' own pages again (the cron job). The owner's own codes stay as
    they are."""
    mk = market.current().code
    sites = await read_store_sites()
    for dom, codes in sites.items():  # what a store's pages no longer show is gone
        await asyncio.to_thread(db.replace_feed_coupons, mk, SITE_SOURCE + dom, codes)
    report: dict = {"store_sites": {d: len(c) for d, c in sites.items()}}
    got = await read_admitad()
    if got is None:
        return report | {"admitad": "off" if not os.getenv("ADMITAD_WEBSITE_ID") else "failed"}
    await asyncio.to_thread(db.replace_feed_coupons, mk, FEED_SOURCE, got)
    return report | {"admitad": len(got)}


# The stores whose own pages we read for the codes they publish: the stores of our price list (app/catalog.py).
STORE_HOMES = ["https://btech.com/en/", "https://kimostore.net/", "https://www.compumarts.com/",
               "https://cairosales.com/en/", "https://dreamstores-eg.com/", "https://tradelinestores.com/",
               "https://sourcebeauty.com/", "https://bloompharmacy.com/", "https://drdawoodstore.com/",
               "https://eg.feel22.com/", "https://dream2000.com/",
               "https://www.pinkngreens.com/", "https://www.jumia.com.eg/",
               "https://www.amazon.eg/"]
SITE_SOURCE = "site:"       # + the store's domain
STORE_CODE_HOURS = 30       # a code is shown this long after its page last showed it (runs are twice a day)
_PROMO_LINK = re.compile(r"""<a\b[^>]*href=["']([^"'#]+)["'][^>]*>(.{0,200}?)</a>""", re.I | re.S)
_PROMO_WORDS = re.compile(r"promo|coupon|voucher|discount code|كوبون|كوبونات|اكواد|أكواد|كود خصم|قسيم", re.I)
# a code the page names: "Use Code: FIRST", "promo code SAVE10", "كود الخصم: BF25"
_CODE_TEXT = re.compile(r"(?i:(?:promo|discount|coupon|voucher)\s*code|use\s*code|apply\s*code|code|كود(?:\s*الخصم)?|"
                        r"كوبون|الكود)\s*[:：\-]?\s*[\"'“«]?([A-Z][A-Z0-9]{2,19}|[0-9]+[A-Z][A-Z0-9]{1,18})\b(?![a-z])")
_COPY_BUTTON = re.compile(r"""data-(?:code|coupon|discount-code|clipboard-text)=["']([A-Za-z0-9_-]{3,20})["']""", re.I)
_NOT_CODES = {"CODE", "HERE", "NOW", "SHOP", "COPY", "COPIED", "APPLY", "EGP", "USD", "OFF", "FREE", "THE", "AND",
              "FOR", "NEW", "SALE", "VAT", "SKU", "PROMO", "COUPON", "VOUCHER", "LE", "QR", "OTP", "PIN", "SMS"}
_BOUNDARY = re.compile(r"[.!?|•\n]|Copied to clipboard|تم النسخ")


def _visible(page: str) -> str:
    page = re.sub(r"<(script|style|noscript|template)\b[^>]*>.*?</\1>", " ", page, flags=re.S | re.I)
    page = re.sub(r"<(br|p|div|li|h\d|section|button|a)\b[^>]*>", "\n", page, flags=re.I)
    return htmllib.unescape(re.sub(r"<[^>]+>", " ", page))


# "save" / "saving" as words: "is saved to your account" (the store's message after a click) says no discount
_OFFER = re.compile(r"%|\boff\b|free|discount|\bsave\b|\bsavings?\b|cashback|gift|egp|pounds?\b|خصم|شحن|مجان|وفر|"
                    r"هدية|جنيه|ج\.م", re.I)
# the page telling what happened to a code ("is saved to your account", "has been applied"), not what it gives
_STATUS = re.compile(r"(?i)^(?:is|was|has been|have been|will be|successfully|got)\b|"
                     r"\b(?:saved|applied|added|copied|redeemed)\s+(?:to|in|on)\s+(?:your|the)\b|تم\s+(?:حفظ|تطبيق|النسخ)")
# a page's small print, not what a code gives ("راجع الشروط والأحكام", "Terms and conditions apply", a footer)
_FINE_PRINT = re.compile(r"(?i)^\W*(?:راجع|اطلع على|اقرأ|تطبق|تنطبق)\s+(?:ال)?شروط|الشروط\s+والأحكام|"
                         r"terms\s*(?:&|and)\s*conditions|\bt\s*&\s*c|conditions\s+apply|all\s+rights\s+reserved|"
                         r"جميع\s+الحقوق|©|copyright")
_NOT_PROMO = re.compile(r"(?i)(product|item|model|zip|postal|verification|country|area|sku|qr|otp|security|"
                        r"reference|order)\s*$")


def _offer_text(text: str, start: int, end: int) -> str:
    """What the code gives, in the store's words: the sentence around it ("Free Shipping on your First Order").
    Empty when those words don't say any discount, free shipping or gift (then it's no promo code)."""
    said = ""
    # "Use code: OHJBF : Get EGP 30 OFF on all Home items": the words right after the code say what it gives
    if m := re.match(r"\s*[:：\-–]\s*([^\n|•]{8,160})", text[end:end + 170]):
        after = " ".join(_BOUNDARY.split(m.group(1))[0].split()).strip(" :-–,")
        if _OFFER.search(after) and not _STATUS.search(after):
            return after[:160]
    pieces = [p for p in _BOUNDARY.split(text[max(0, start - 240):start]) if p.strip()]
    for piece in reversed(pieces[-3:]):
        piece = " ".join(piece.split())
        piece = re.sub(r"(?i)\s*\b(?:using|with|use|apply|enter)?\s*(?:a|the)?\s*(?:promo|discount|coupon)?\s*(?:code)?\s*[:：]?$",
                       "", piece)
        piece = re.sub(r"\s*(?:استخدم|باستخدام|بكود|كود|ب)?\s*$", "", piece).strip(" :-–,")
        if len(piece) >= 8:
            said = piece
            break
    if not _OFFER.search(said):  # "Use Code: FIRST" alone: the words after it may say what it does
        said = " ".join(_BOUNDARY.split(text[end:end + 160])[0].split()).strip(" :-–,")
    return said[:160] if _OFFER.search(said) and not _STATUS.search(said) and not _FINE_PRINT.search(said) else ""


def codes_on_page(page: str, url: str, now: float | None = None) -> list[dict]:
    """The promo codes a store's own page shows shoppers, with what each gives. A code must be written in capitals
    or digits right after "code"/"كود" (or be the page's own copy-the-code button); a page that only says "use a
    promo code at checkout" has none."""
    now = now or time.time()
    store = domain_of(url)
    text = _visible(page)
    found: dict[str, str] = {}
    for m in _CODE_TEXT.finditer(text):
        code = m.group(1)
        if code.upper() in _NOT_CODES or code in found or _NOT_PROMO.search(text[max(0, m.start() - 20):m.start()]):
            continue
        if said := _offer_text(text, m.start(), m.end()):
            found[code] = said
    for m in _COPY_BUTTON.finditer(page):  # a "copy code" button: its code is in the page, its words around it
        code = m.group(1).upper()
        if code in found or code in _NOT_CODES or not re.search(r"[A-Z]", code):
            continue
        at = text.find(m.group(1))
        if at >= 0 and (said := _offer_text(text, at, at + len(code))):
            found[code] = said
    return [{"store": store, "code": code, "title": said, "link": url, "expires_at": now + STORE_CODE_HOURS * 3600,
             "ext_id": code} for code, said in found.items()]


# Codes the stores print on their own product pages ("Use code: OHJBF : Get EGP 30 OFF on all Home items" on a
# Jumia page), noted while today's deals and searches open those pages anyway (no extra request), and saved after
# the deals run. A code stays shown STORE_CODE_HOURS after a page last showed it.
PAGE_SOURCE = "page:"       # + the store's domain
_PAGE_HINT = re.compile(r"(?i)(?:use|promo|discount|coupon|voucher)\s*code|كود")
_NOTED: dict[str, dict[str, dict]] = {}


_NOTED_AT: dict[str, float] = {}  # when a search last read a store's page for codes
NOTE_AGAIN = 30 * 60


def note_page(page: str, url: str, often: bool = True) -> None:
    """Called for each store page opened to check a price (in a worker thread): remembers the codes it shows.
    `often` False: (a shopper is waiting) one page of a store each half hour: a store prints its codes on all its
    pages, and reading them cost as much CPU as half the price check. The background checks read every page."""
    if not page:
        return
    store = domain_of(url)
    if not often and time.time() - _NOTED_AT.get(store, 0) < NOTE_AGAIN:
        return
    _NOTED_AT[store] = time.time()
    if not _PAGE_HINT.search(page):
        return
    try:
        home = "https://" + (urlsplit(url).hostname or "") + "/"  # a store-wide code: its link is the store
        for c in codes_on_page(page, url):
            _NOTED.setdefault(c["store"], {})[c["code"]] = {**c, "link": home}
    except Exception as e:  # never let a code reader break a price check
        log.warning("coupons: page codes not read: %s", type(e).__name__)


def save_noted() -> dict[str, int]:
    """Saves the codes noted on product pages: each store's still-fresh codes with today's added (newest words)."""
    if not _NOTED:
        return {}
    mk = market.current().code
    now = time.time()
    live = db.live_coupons(mk, now)
    out = {}
    for store, noted in list(_NOTED.items()):
        src = PAGE_SOURCE + store
        keep = {c["code"]: c for c in live if c["source"] == src}
        keep.update(noted)
        db.replace_feed_coupons(mk, src, [{"store": c["store"], "code": c["code"], "title": c["title"],
                                           "link": c["link"], "expires_at": c.get("expires_at") or now + STORE_CODE_HOURS * 3600}
                                          for c in keep.values()])
        out[store] = len(keep)
    _NOTED.clear()
    return out


def promo_pages(page: str, url: str) -> list[str]:
    """The store's own "promo codes" pages its home page links to (same site), at most two."""
    host = domain_of(url)
    out = []
    for href, label in _PROMO_LINK.findall(page):
        if not _PROMO_WORDS.search(_visible(label)) and not _PROMO_WORDS.search(href):
            continue
        link = join_url(url, htmllib.unescape(href))
        if domain_of(link) == host and link.startswith("https://") and link not in out and link.rstrip("/") != url.rstrip("/"):
            out.append(link)
    return out[:2]


async def read_store_sites(client: httpx.AsyncClient | None = None) -> dict[str, list[dict]]:
    """Each store's codes from its own home page and promo pages: {domain: codes}. A store whose page didn't open
    isn't in it (its codes from the last run stay until they're STORE_CODE_HOURS old)."""
    from .catalog import BOT_HEADERS
    own = client is None
    client = client or httpx.AsyncClient(timeout=25)
    out: dict[str, list[dict]] = {}

    async def get(url: str) -> str | None:
        try:
            if not await fetchers.robots_allows(client, url):
                return None
            r = await client.get(url, headers=BOT_HEADERS, follow_redirects=True, timeout=25)
            return r.text if r.status_code == 200 else None
        except httpx.HTTPError:
            return None

    async def one(home: str):
        page = await get(home)
        if page is None:
            return
        got = await asyncio.to_thread(codes_on_page, page, home)
        for extra in promo_pages(page, home):
            if (more := await get(extra)) is not None:
                got += [c for c in await asyncio.to_thread(codes_on_page, more, extra)
                        if c["code"] not in {g["code"] for g in got}]
        out[domain_of(home)] = got
    try:
        await asyncio.gather(*(one(h) for h in STORE_HOMES))
    finally:
        if own:
            await client.aclose()
    return out


# Bank-card codes ("10% off with NBE credit cards", "400DECABC"): only that bank's cards get the discount
BANKS = {"NBE": "البنك الأهلي", "AAIB": "البنك العربي الأفريقي", "ABC": "بنك ABC", "CIB": "CIB", "QNB": "QNB",
         "HSBC": "HSBC", "ADIB": "مصرف أبوظبي الإسلامي", "ENBD": "الإمارات دبي الوطني", "NBK": "بنك الكويت الوطني",
         "FAB": "بنك أبوظبي الأول", "SAIB": "بنك saib", "AIB": "المصرف العربي الدولي", "BDC": "بنك القاهرة",
         "BM": "بنك مصر", "ALEXBANK": "بنك الإسكندرية", "MASHREQ": "بنك المشرق", "CITI": "سيتي بنك"}
_BANK_WORDS = [(re.compile(r"(?i)banque\s+misr|بنك\s+مصر"), "بنك مصر"),
               (re.compile(r"(?i)national\s+bank\s+of\s+egypt|الأهلي|الاهلي"), "البنك الأهلي"),
               (re.compile(r"(?i)banque\s+du\s+caire|بنك\s+القاهرة"), "بنك القاهرة"),
               (re.compile(r"(?i)emirates\s+nbd"), "الإمارات دبي الوطني"), (re.compile(r"(?i)credit\s+agricole"), "كريدي أجريكول")]
_CODE_BANKS = ("NBE", "AAIB", "ABC", "CIB", "QNB", "HSBC", "ADIB", "ENBD", "NBK", "SAIB")  # unlike FAB/BM, no word
_BANK_HINT = re.compile(r"(?i)\bbank\b|\bcards?\b|credit|debit|بنك|كارت|بطاق|فيزا|visa|mastercard")


def bank_of(code: str, title: str) -> str | None:
    """The bank whose cards a code is for, from the store's words or the code itself, None for any shopper."""
    for word, name in _BANK_WORDS:
        if word.search(title or ""):
            return name
    for short, name in BANKS.items():  # "NBE credit cards": the bank's short name as a word
        if re.search(rf"\b{short}\b", title or "") and (len(short) >= 3 or _BANK_HINT.search(title or "")):
            return name
    up = (code or "").upper()
    if not re.search(r"\d", up):  # "FABULOUS" is no bank code: theirs carry an amount or a number
        return None
    for short in _CODE_BANKS:  # "400DECABC", "NBE15": the short name at the code's start or end
        if re.search(rf"^{short}(?=\d)|(?<=\d){short}$|(?<=\d[A-Z]{{3}}){short}$", up):
            return BANKS[short]
    return None


def source_label(source: str) -> str:
    if source == FEED_SOURCE:
        return "من شبكة Admitad الرسمية للمتجر"
    if source.startswith(SITE_SOURCE):
        return "من موقع المتجر نفسه (بنراجعه مرتين في اليوم)"
    if source.startswith(PAGE_SOURCE):
        return "مكتوب في صفحات منتجات المتجر نفسه (اتشاف آخر مرة في آخر يوم)"
    where = source.partition(":")[2].strip()
    return f"من {where}" if where else "من المتجر"


def current() -> list[dict]:
    """Codes that still work, with the link the shopper opens (ours on it when the store has an affiliate code)."""
    out, seen = [], set()
    for c in db.live_coupons(market.current().code):
        link = c["link"] if c["source"] == FEED_SOURCE else affiliate.link(c["link"])
        if (_STATUS.search(c["title"] or "") or _FINE_PRINT.search(c["title"] or "")) \
                and c["source"].startswith((SITE_SOURCE, PAGE_SOURCE)):
            continue  # an old row read before the page's status line or small print was told apart from an offer
        key = (domain_of(c["store"]), (c["code"] or "").upper() or c["link"])
        if key in seen:  # the same code read from the store's site and from its product pages: shown once
            continue
        seen.add(key)
        out.append({**c, "link": link, "store_name": store_name(c["store"]), "from": source_label(c["source"]),
                    "bank": bank_of(c["code"], c["title"])})
    # the codes anyone can use first, one of each store in turn; the ones for one bank's cards after them
    # (live 2027-01-02: the page opened with three codes for two banks' gold cards)
    turn: dict[tuple, int] = {}
    def place(c: dict) -> tuple:
        k = (bool(c["bank"]), c["store"])
        turn[k] = turn.get(k, 0) + 1
        return k[0], turn[k]
    return [c for _, c in sorted(((place(c), c) for c in out), key=lambda x: x[0])]
