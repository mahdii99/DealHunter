import asyncio
import faulthandler
from concurrent.futures import ThreadPoolExecutor
import calendar
import contextlib
import copy
import base64
import hashlib
import hmac
import html as htmllib
import io
import ipaddress
import json
import logging
import os
import random
import re
import secrets
import sys
import threading
import time
import zlib
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path

from urllib.parse import quote, quote_plus, urlparse

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi import Path as UrlPart
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

ROOT = Path(__file__).resolve().parent.parent


def _load_env_file(path: Path):
    """Read KEY=VALUE lines from .env (so the API key isn't typed every time)."""
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env_file(ROOT / ".env")

from . import accounts, admin, affiliate, compare, push, agent, answer_lang, brands, guides, catalog, chaterrors, choices, coupons, db, deals, delivery, english, extract, indexnow, fetchers, imagesearch, interests, netguard, lookalike, mail, market, noon_index, pages, priceindex, pricechart, problems, query, shelf, shoplist, sponsored, specsheet, storepages, storesearch, telegram, theme, trending, websearch  # noqa: E402  (after .env is loaded)
from .stores import ALL_STORES  # noqa: E402
from .stores.base import HEADERS  # noqa: E402
from .utils import count_ar, give_back_memory, rss_mb, trim_memory, biggest_kept  # noqa: E402
from .money import FRACTION_CSS, html_ar, html_en, text_ar, text_en  # noqa: E402

log = logging.getLogger("uvicorn.error")
# a crash inside C code (segfault: Render's "Exited with status 139") writes every thread's Python stack to the log
# before the process dies, so the next one names the library and the line that called it
faulthandler.enable(all_threads=True)

DEMO = os.getenv("DEMO") == "1"
if DEMO:  # offline demo: stores read saved sample pages instead of the internet
    for _s in ALL_STORES:
        _page = (ROOT / "tests" / "fixtures" / f"{_s.name.lower().replace('.', '')}.html").read_text(encoding="utf-8")

        async def _fake(client, text, _s=_s, _page=_page):
            return _s.parse(_page)
        _s.search = _fake

LOOP_LAG_WARN = 1.0  # seconds the event loop may be late before it's logged
# seconds since the loop's last beat (one a second) before what it is doing is written to the log: 2.2 = held for over
# a second. It was 4, so the 1-3.4 s holds during searches (live 2026-12-27) were counted in the log but never named
LOOP_DUMP_AFTER = 2.2
MEMORY_NOTE_MB = 420     # the free server has 512 MB: above this, what is running is written to the log ...
MEMORY_NOTE_EVERY = 30   # ... at most this often (seconds), so an out-of-memory restart leaves its cause behind
# above this, freed memory is given back to the system, at most once a minute: the live report of 2026-12-27 said the kept
# things took ~15 MB of 227 MB and a trim returned 51-69 MB, so the climb was mostly freed memory nobody gave back
MEMORY_TRIM_MB = 280
MEMORY_TRIM_EVERY = 60
_LOOP_BEAT = {"at": 0.0, "thread": None}


async def _watch_event_loop() -> None:
    """Logs when the event loop was held (CPU work that should run in a worker thread): while it's held the server
    answers nothing, not even Render's health check, which gives up after 5 s."""
    loop = asyncio.get_running_loop()
    _LOOP_BEAT.update(at=time.monotonic(), thread=threading.get_ident())
    # Python's lock changes hands every 5 ms by default. With a tenth of a CPU that is 50 ms by the clock, and the event
    # loop waits for it again after every read and write while worker threads parse pages. With three busy threads and
    # the same CPU share, /health took 0.4 s (1.5-2.8 at worst) at 5 ms and 0.1 s (0.7) at half a millisecond.
    sys.setswitchinterval(0.0005)
    if not any(t.name == "loop-watchdog" for t in threading.enumerate()):
        threading.Thread(target=_loop_watchdog, name="loop-watchdog", daemon=True).start()
    try:
        while True:
            t = loop.time()
            _LOOP_BEAT["at"] = time.monotonic()
            await asyncio.sleep(1)
            if (late := loop.time() - t - 1) > LOOP_LAG_WARN / 2:
                agent.llm.LOOP_LATE["at"] = time.monotonic()
            if late > LOOP_LAG_WARN:
                log.warning("event loop held for %.1fs (requests waited)", late)
    finally:
        _LOOP_BEAT["thread"] = None  # stopped (server shutting down): nothing to watch


def _loop_watchdog() -> None:
    """A Python thread that writes the event loop's stack to the log once per hold of LOOP_DUMP_AFTER s or more, so
    whatever froze the server is named. It reads the stack with the interpreter's lock held (sys._current_frames).
    It replaced faulthandler.dump_traceback_later, which walks every thread's frames from a C thread while they run:
    it ran on every hold, and the server died with a segfault ("Exited with status 139") right after such holds
    (live 2026-12-12/13/19; CPython issue 44449 is such a crash)."""
    dumped = noted = trimmed = 0.0
    while True:
        time.sleep(0.5)
        if _LOOP_BEAT["thread"] is None:
            continue
        try:
            beat, now = _LOOP_BEAT["at"], time.monotonic()
            if now - beat >= LOOP_DUMP_AFTER and beat != dumped:
                dumped = beat
                log.warning("event loop held %.1fs, now in: %s | other threads: %s", now - beat,
                            _where(sys._current_frames().get(_LOOP_BEAT["thread"]), 8), _busy_threads())
            mb = rss_mb()
            if mb >= MEMORY_TRIM_MB and (not trimmed or now - trimmed >= MEMORY_TRIM_EVERY):
                trimmed = now
                trim_memory()
                mb = rss_mb()
            if mb >= MEMORY_NOTE_MB and (not noted or now - noted >= MEMORY_NOTE_EVERY):
                noted = now
                jobs = dict(_JOB_STARTED)  # (a copy: the event loop may add to it meanwhile)
                job = max(jobs, key=jobs.get, default=None)
                log.warning("memory %.0f MB: searches running %d, last job %s (began %.0f s ago), threads: %s", mb,
                            agent.llm.live_searches(), job, time.time() - jobs[job] if job else 0,
                            _busy_threads())
        except Exception:  # (the watcher itself never stops, and never costs the server anything)
            pass


def _where(frame, most: int = 3) -> str:
    """Where a thread is, innermost last: "agent.py:120 _judge > utils.py:40 strip_tags". Python's own and the
    libraries' files are left out. Only file names, lines and function names: nothing a shopper wrote."""
    out = []
    while frame is not None and len(out) < most:
        name = frame.f_code.co_filename
        if "site-packages" not in name and "/lib/python" not in name and not name.startswith("<"):
            out.append(f"{os.path.basename(name)}:{frame.f_lineno} {frame.f_code.co_name}")
        frame = frame.f_back
    return " > ".join(reversed(out)) or "(no code of ours)"


def _busy_threads() -> str:
    """Our code each worker thread is in (they share the one CPU, and the interpreter, with the event loop)."""
    skip = {_LOOP_BEAT["thread"], threading.get_ident()}
    at = [_where(f) for t, f in sys._current_frames().items() if t not in skip]
    return "; ".join(x for x in at if x != "(no code of ours)")[:1500] or "none"


async def _load_saved_state() -> None:
    try:  # models / search services a provider said were used up before this restart stay skipped
        await asyncio.to_thread(agent.llm.load_reported)
        await asyncio.to_thread(websearch.load_out)
        today = agent.llm.quota_day()
        await asyncio.to_thread(agent.llm._load_day_now, today)
    except Exception:
        log.exception("loading the providers' used-up limits failed")
    try:  # a database that's down must not stop the site from starting
        if n := await asyncio.to_thread(accounts.drop_loose_price_alerts):
            log.info("removed %d old price-drop alerts", n)
    except Exception:
        log.exception("removing old price-drop alerts failed")
    await _quiet(_read_deals())  # the deals list is ready before the first visitor asks for /deals


@asynccontextmanager
async def _lifespan(app):
    # what the database remembers is loaded in the background: a slow or busy database must never hold the start
    # (Render restarts a server that doesn't answer its health check within a minute)
    # more worker threads than the default 5 (1 CPU): threads waiting on the database must not hold up page reading
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=24, thread_name_prefix="work"))
    _later(_load_saved_state())
    watch = asyncio.create_task(_watch_event_loop())
    clock = asyncio.create_task(_clock()) if clock_wanted() else None
    shelf_watch = asyncio.create_task(_shelf_watch()) if clock_wanted() else None
    traffic_watch = asyncio.create_task(_traffic_watch()) if clock_wanted() else None
    yield
    watch.cancel()
    if shelf_watch:
        shelf_watch.cancel()
    if traffic_watch:
        traffic_watch.cancel()
    if clock:
        clock.cancel()
    await asyncio.to_thread(agent.llm.flush_usage)  # today's LLM counts, so a restart doesn't forget them
    await asyncio.to_thread(websearch.flush_usage)  # and this month's web searches


app = FastAPI(title="Catchna", lifespan=_lifespan)
# Same request again within this time = answered from the price database (instant, saves the free quotas).
CACHE_TTL = float(os.getenv("CACHE_HOURS", "6")) * 3600
PLAN_TTL = 24 * 3600  # how long the plan of a first message is reused for the same words
PLAN_VERSION = "__plan8__:"  # a new planner prompt: plans the older one made aren't reused
# New searches per visitor per day (each costs ~7 web searches and many LLM calls from the shared free quotas).
# 0 = no limit (e.g. on your own PC). Searches answered from the cache don't count.
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "0"))
# Signed-in shoppers get their own (usually higher) limit, counted per account instead of per IP. 0 = DAILY_LIMIT.
USER_DAILY_LIMIT = int(os.getenv("USER_DAILY_LIMIT", "0"))
LIMIT_TEXT = ("وصلت لحد البحث النهارده ({n} بحث). الموقع مجاني وبيشتغل على حصص محدودة، "
              "فالحد بيرجع بكرة. تقدر لسه تسأل عن النتايج اللي ظهرتلك.")


def _public_ip(text: str) -> bool:
    try:
        return ipaddress.ip_address(text).is_global
    except ValueError:
        return False


def client_id(request: Request) -> str:
    """Who is asking, for the daily limit and reports: a hash of the IP (the IP itself is never stored).
    Behind hosting proxies the real IP is the last public one appended to X-Forwarded-For: entries further left
    can be faked by the visitor, and the hosts' own internal hops are private addresses."""
    forwarded = [x.strip() for x in request.headers.get("x-forwarded-for", "").split(",") if x.strip()]
    public = [x for x in forwarded if _public_ip(x)]
    ip = public[-1] if public else (request.client.host if request.client else "?")
    return hashlib.sha256((os.getenv("CLIENT_SALT", "dealhunter") + ip).encode()).hexdigest()[:16]


# the visitor number the site's own script keeps in a cookie (static/track.js): one person stays one visitor when
# their phone's IP changes (mobile networks change it often) and two people behind one IP stay two. Only a browser
# that ran the page has it, so a script calling the API is never a visitor (db.real_clients).
VISITOR_COOKIE = "dh_v"
NOT_COUNTED_COOKIE = "dh_nt"  # this browser isn't counted: the owner's devices (/admin sign-in) and our own checkers
_VISITOR_ID = re.compile(r"^[0-9a-f]{16,32}$")


def visitor_id(request: Request) -> str:
    """Who did it, for the /admin numbers: 'v' + the page's visitor number, else the IP hash (client_id). Daily
    limits keep using client_id: clearing a cookie must not give more searches."""
    v = request.cookies.get(VISITOR_COOKIE, "")
    return "v" + v[:24] if _VISITOR_ID.match(v) else client_id(request)


def _user_client(user: dict) -> str:
    return "u" + hashlib.sha256((os.getenv("CLIENT_SALT", "dealhunter") + user["id"]).encode()).hexdigest()[:15]


def current_user(request: Request) -> dict | None:
    """The signed-in shopper (from the signed cookie), or None. Blocking (the database): call it in a thread from
    async code."""
    if not accounts.enabled():
        return None
    try:
        return accounts.get_user(accounts.read_session(request.cookies.get(accounts.COOKIE)))
    except accounts.Unavailable:  # searching still works, as a visitor, while the accounts database is down
        return None


SHARE_SITE = "https://catchna.com"  # written in index.html's share tags; served as the real address


@app.get("/")
async def index(request: Request):
    # link previews (Facebook, WhatsApp, X) need full addresses: the page's share tags get this server's own, so a
    # new domain needs no edit. no-cache: the browser always picks up the latest page after an update
    return _own_address_page("index.html", request)


_PAGES: dict[str, str] = {}  # static pages, read once (they only change with a new deploy)


def _share_tags(page: str) -> str:
    """A page shared on WhatsApp / Facebook shows a picture, a title and a line: the tags a page doesn't write itself
    are made from its <title>, description and address, with the logo as its picture (launch audit 2026-12-15:
    /about, /contact, /privacy shared as bare links)."""
    if 'property="og:image"' in page or "</head>" not in page:
        return page
    def found(rx: str) -> str:
        m = re.search(rx, page, re.I | re.S)
        return htmllib.escape(htmllib.unescape(m.group(1).strip()), quote=True) if m else ""
    title = found(r"<title>(.*?)</title>")
    desc = found(r'<meta name="description" content="([^"]*)"')
    url = found(r'<link rel="canonical" href="([^"]*)"')
    tags = [f'<meta property="og:type" content="website">', f'<meta property="og:site_name" content="Catchna">',
            f'<meta property="og:image" content="{SHARE_SITE}/logo-512.png?v=2">',
            '<meta property="og:image:width" content="512">', '<meta property="og:image:height" content="512">',
            '<meta name="twitter:card" content="summary">']
    tags += [f'<meta property="og:title" content="{title}">'] if title and 'property="og:title"' not in page else []
    tags += [f'<meta property="og:description" content="{desc}">'] if desc and 'property="og:description"' not in page else []
    tags += [f'<meta property="og:url" content="{url}">'] if url and 'property="og:url"' not in page else []
    return page.replace("</head>", "\n".join(tags) + "\n</head>", 1)


def _home_page(text: str) -> str:
    """The chat page with the site's sections (theme.SECTIONS): header tabs, the phones' bottom bar (its "المزيد"
    opens the page's own menu, which lists the other sections), the discover cards' icons. Labels follow the page's
    language switch (data-t)."""
    more = "".join(f'<a href="/{k}">{theme.tab_icon(k)}<span data-t="{key}">{t}</span></a>' for k, t, key in theme.MORE["ar"])
    for k in ("deals", "brands", "p"):
        text = text.replace(f"<!--I:{k}-->", theme.icon(k, 22))
    return (text.replace("<!--TOPTABS-->", theme.top_tabs("", "ar", i18n=True))
            .replace("<!--MORELINKS-->", more)
            .replace("/*NAV_CSS*/", theme.NAV_CSS)
            .replace("<!--BNAV-->", theme.bottom_nav("", "ar", i18n=True, more_act="menu") + theme.NAV_JS))


def _own_address_page(name: str, request: Request) -> Response:
    """A static page whose full addresses (canonical, share tags, JSON-LD) name the address it is served on."""
    if name not in _PAGES:
        text = (ROOT / "static" / name).read_text(encoding="utf-8")
        _PAGES[name] = _home_page(text) if name == "index.html" else theme.plain_page(text)  # the chat page has its own switch
    page = _share_tags(_PAGES[name]).replace(SHARE_SITE, _site(request))
    return Response(page, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/logo.svg")
@app.get("/logo-512.png")
@app.get("/logo-120.png")
@app.get("/favicon.ico")
def logo(request: Request):
    name = {"/favicon.ico": "logo-120.png"}.get(request.url.path, request.url.path.lstrip("/"))
    return FileResponse(ROOT / "static" / name, headers={"Cache-Control": "public, max-age=86400"})


def _site(request: Request) -> str:
    proto = "https" if _secure(request) else request.url.scheme
    return f"{proto}://{request.url.netloc}"


# (saving_traffic) the filter pages: the same products in every order, brand and size
SAVING_ROBOTS = "Disallow: /brands?\nDisallow: /en/brands?\nDisallow: /deals?\nDisallow: /en/deals?\n"


@app.get("/robots.txt")
def robots(request: Request):
    """Search engines may list the pages, not the API (search results are made per visitor) nor /compare, which is
    noindex anyway and was the address crawlers asked for most (1 January 2027)."""
    return Response(f"User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /img\nDisallow: /go\nDisallow: /admin\nDisallow: /compare?\n{SAVING_ROBOTS if saving_traffic() else ''}Sitemap: {_site(request)}/sitemap.xml\n",
                    media_type="text/plain")


@app.get("/sitemap.xml")
async def sitemap(request: Request):
    """The site's pages, and every product page with an offer checked recently (app/pages.py)."""
    from time import gmtime, strftime
    site = _site(request)
    urls = "".join(f"<url><loc>{site}{p}</loc></url>" for p in ("/", "/deals", "/brands", "/coupons", "/p", "/about", "/contact", "/for-stores",
                                                                     "/privacy", "/terms"))
    listed = await _listed()  # a database that didn't answer: 503, not a sitemap without the product pages
    urls += f"<url><loc>{site}/en</loc></url><url><loc>{site}/en/p</loc></url><url><loc>{site}/en/deals</loc></url><url><loc>{site}/en/brands</loc></url>"
    for p in listed:
        day = strftime('%Y-%m-%d', gmtime(p['checked_at']))
        for lang in ("", "/en"):  # each product page in Arabic and English (they name each other: hreflang)
            urls += f"<url><loc>{site}{lang}/p/{p['slug']}</loc><lastmod>{day}</lastmod></url>"
    index = await _price_index(listed)
    if index:
        urls += f"<url><loc>{site}/prices</loc></url><url><loc>{site}/en/prices</loc></url>"
    if guides.available(index):
        urls += f"<url><loc>{site}/guides</loc></url>"
    stores = await _stores()
    if stores:
        for lang in ("", "/en"):
            urls += f"<url><loc>{site}{lang}/stores</loc></url>" + "".join(
                f"<url><loc>{site}{lang}/stores/{slug}</loc></url>"
                + "".join(f"<url><loc>{site}{lang}/stores/{slug}/{c}</loc></url>" for c in st["categories"])
                for slug, st in stores.items())
    for g, items in guides.available(index):
        when = max((i.get("checked_at") or 0) for i in items) or time.time()
        urls += f"<url><loc>{site}/guides/{g['slug']}</loc><lastmod>{strftime('%Y-%m-%d', gmtime(when))}</lastmod></url>"
    for g in index.values():
        when = max((i.get("checked_at") or 0) for i in g["items"]) or time.time()
        for lang in ("", "/en"):
            urls += (f"<url><loc>{site}{lang}/prices/{g['path']}</loc>"
                     f"<lastmod>{strftime('%Y-%m-%d', gmtime(when))}</lastmod></url>")
    return Response('<?xml version="1.0" encoding="UTF-8"?>'
                    f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>',
                    media_type="application/xml")


@app.get(f"/{indexnow.KEY}.txt")
def indexnow_key():
    """IndexNow's proof that the address list came from this site (app/indexnow.py)."""
    return Response(indexnow.KEY, media_type="text/plain")


@app.get("/{name}.html")
def site_verification(name: str):
    """Google Search Console's "HTML file" check: set GOOGLE_SITE_VERIFICATION to the file name it gives
    (e.g. google1a2b3c.html) on the server, no code change or upload needed."""
    want = os.getenv("GOOGLE_SITE_VERIFICATION", "").strip().removesuffix(".html")
    if not want or name != want or not name.startswith("google"):
        raise HTTPException(404)
    return Response(f"google-site-verification: {name}.html", media_type="text/html")


@app.get("/privacy")
def privacy(request: Request):
    """Privacy policy: Google requires its link before sign-in can be opened to everyone."""
    return _own_address_page("privacy.html", request)


@app.get("/about")
def about(request: Request):
    """Who runs the site and how it works: affiliate networks look for it before they accept a site."""
    return _own_address_page("about.html", request)


@app.get("/contact")
def contact(request: Request):
    """A contact form that goes to the feedback box (/api/feedback, shown on /admin): no personal email published."""
    return _own_address_page("contact.html", request)


@app.get("/terms")
def terms(request: Request):
    """Terms of use: what the site is (not a store), prices checked but final at the store, affiliate links."""
    return _own_address_page("terms.html", request)


@app.get("/api/search")
async def search(request: Request, q: str = Query(..., min_length=2, max_length=300)):
    """One-shot search (no chat). Same daily limit as the chat, or it would be a free way around it."""
    log.info("=" * 70)
    log.info("NEW SEARCH: %s", q)
    client = client_id(request)
    if DAILY_LIMIT and not await _db(db.cached_answer, db.cache_key(q, market.current().code), CACHE_TTL):
        if await _db(db.searches_today, client, default=0) >= DAILY_LIMIT:
            raise HTTPException(429, LIMIT_TEXT.format(n=DAILY_LIMIT))
        await _db(db.count_search, client)
    d = agent.match_cards(await _search(q))
    await _track_turn(request, q, {**d, "action": "search"})
    return d


async def _db(fn, *args, default=None, **kwargs):
    """A database call off the event loop (a slow or reconnecting database must not freeze every other visitor).
    Bookkeeping errors are logged, not shown: a search still works without the cache or price history."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except Exception:
        log.exception("database call %s failed", fn.__name__)
        return default


_DB_DOWN = object()


async def _listed() -> list[dict]:
    """The listed product pages (pages.listed) for a page a search engine reads. A database that didn't answer is a
    503 "try again in a bit", never an empty list: every /prices, /stores and /p page answered 404 for those minutes
    and Google dropped them as "Not found (404)" (Search Console email 2026-12-24)."""
    got = await _db(pages.listed, default=_DB_DOWN)
    if got is _DB_DOWN:
        raise HTTPException(503, "الموقع مشغول ثواني، جرب تاني", headers={"Retry-After": "120"})
    return got or []


def _moved_up(request: Request, *parts: str) -> RedirectResponse:
    """A page that comes and goes with the checked prices (a brand's price page, a store's section) and isn't there
    now: the visitor and the search engine go to the nearest page above it that is (302: it can come back once
    prices are checked again), not to a 404 that makes Google drop the address."""
    return RedirectResponse(_site(request) + "/".join(parts) + (f"?{request.url.query}" if request.url.query else ""),
                            status_code=302)


class _Flight:
    """A search running now that other visitors asking the very same request wait for (single flight): one search's
    LLM and web-search quota for everyone who asked it at the same moment (a popular product on launch day).
    The visitors waiting see its progress lines and first offers too."""

    def __init__(self):
        self.done: asyncio.Future = asyncio.get_running_loop().create_future()  # its answer, or None: search yourself
        self.listeners: list[tuple] = []  # (progress, partial) callbacks of the visitors waiting for it
        self.said: str | None = None      # its last progress line and first offers, for a visitor who joins late
        self.early: dict | None = None


_FLIGHTS: dict[tuple, _Flight] = {}


async def _join(flight: _Flight) -> dict | None:
    """Waits for the same search another visitor started: its answer, or None when this visitor must search
    themselves (that search stopped, became another request, or this shopper added to their own request)."""
    steer = agent.STEER.get()
    if steer is not None and steer.waiting():
        return None
    say, show = agent.PROGRESS.get(), agent.PARTIAL.get()
    if say and flight.said:
        say(flight.said)
    if show and flight.early:
        show(flight.early)
    me = (say, show)
    flight.listeners.append(me)
    try:
        while not flight.done.done():
            if steer is None:
                await asyncio.shield(flight.done)  # (shield: this visitor leaving doesn't stop the others' answer)
                break
            steer.changed.clear()
            added = asyncio.ensure_future(steer.changed.wait())
            try:
                await asyncio.wait([flight.done, added], return_when=asyncio.FIRST_COMPLETED)
            finally:
                added.cancel()
            if steer.waiting():  # this shopper added to their request: it's no longer the same search
                return None
    finally:
        flight.listeners.remove(me)
    if flight.done.result() is None:
        return None
    log.info("same request already being searched for another visitor: their answer")
    return copy.deepcopy(flight.done.result())


async def _search(q: str, plan: dict | None = None, budget_text: str | None = None) -> dict:
    mk = market.current().code
    key = db.cache_key(q, mk)
    if not DEMO and (hit := await _db(db.cached_answer, key, CACHE_TTL)):
        again = await agent.recheck(hit)
        if not agent.recheck_lost(hit, again) or not agent.llm.available():
            log.info("served from cache (prices checked again on the store pages)")
            log.info("=" * 70 + "\n")
            return {**again, "cached": True}
        log.info("saved answer lost %d of its %d offers on their pages: searching again",
                 len(hit.get("results") or []) - len(again.get("results") or []), len(hit.get("results") or []))
    same = (key, budget_text or "", bool(agent.NO_LLM.get()))
    if not DEMO and (running := _FLIGHTS.get(same)) is not None and (shared := await _join(running)) is not None:
        log.info("=" * 70 + "\n")
        return shared
    if DEMO or same in _FLIGHTS:  # (a visitor who stopped waiting to search their own way doesn't replace it)
        return await _search_now(q, mk, key, plan, budget_text)
    flight = _FLIGHTS[same] = _Flight()
    say, show = agent.PROGRESS.get(), agent.PARTIAL.get()

    def progress(text: str) -> None:
        flight.said = text
        for f in [say] + [p for p, _ in flight.listeners]:
            if f:
                f(text)

    def partial(data: dict) -> None:
        flight.early = data
        for f in [show] + [e for _, e in flight.listeners]:
            if f:
                f(data)
    tokens = agent.PROGRESS.set(progress), agent.PARTIAL.set(partial)
    answer = None
    try:
        payload = await _search_now(q, mk, key, plan, budget_text)
        if not payload.get("steered"):  # an answer to another request is no answer for the others
            answer = copy.deepcopy(payload)
        return payload
    finally:
        agent.PARTIAL.reset(tokens[1])
        agent.PROGRESS.reset(tokens[0])
        if _FLIGHTS.get(same) is flight:
            del _FLIGHTS[same]
        flight.done.set_result(answer)


async def _search_now(q: str, mk: str, key: str, plan: dict | None, budget_text: str | None) -> dict:
    t = time.monotonic()
    payload = await agent.run(q, plan=plan, budget_text=budget_text)
    if payload.get("steered"):  # the shopper added to it while it ran: saved as the request it became
        q = payload.get("request") or q
        key = db.cache_key(q, mk)
    more = payload.pop("_more", None)  # what "search more stores" needs: kept here, not sent to the page
    if more and not DEMO:
        # under the key of the words searched and of the request the answer names (the page sends that one back
        # with the button: payload "request" is the planner's standalone request, often other words than `q`; live
        # 2026-12-10: every tap said "this search is a bit old" a minute after the answer)
        more = {**more, "_key": key}
        for k in dict.fromkeys([key, db.cache_key(payload.get("request") or q, mk)]):
            await _db(db.save_search, MORE_PREFIX + k, mk, more)
    log.info("DONE in %.1fs: %d results (%s)", time.monotonic() - t, len(payload["results"]), payload.get("source"))
    log.info("=" * 70 + "\n")
    payload.update(query=q, count=len(payload["results"]), cached=False, demo=DEMO, market=mk)
    payload = await _older_answer(payload, key)
    if not DEMO and payload["results"] and not payload.get("older_from"):
        await _db(db.add_price_context, payload["results"])  # before saving today's prices
        await _db(db.record_prices, payload["results"], mk)
        await _db(catalog.remember_found, payload["results"])  # the next shopper gets them from the index first
        # no price-drop alerts from a search: only the scheduled check reads a followed page for its own product
        if payload["mode"] == "llm":
            await _db(db.save_search, key, mk, {**payload, "_build": db.BUILD})
    return payload


OLDER_DAYS = 14  # an answer to the same request this many days back stands in when no model could review now


async def _older_answer(payload: dict, key: str) -> dict:
    """No model could review the offers found now (agent.run's `review_failed`) and none is shown: never "0 fit", which
    reads as "we looked and there's nothing" (live 2026-12-07: a T-shirt, 47 offers, "0 مناسب"). The answer says we
    couldn't review now, and an earlier answer to the same request (reviewed then) is shown with its date, each price
    checked on its store page again just now (agent.recheck)."""
    if DEMO or payload.get("results") or not payload.get("review_failed"):
        return payload
    hit = await _db(db.cached_search_at, key, OLDER_DAYS * 86400)
    if not hit or not hit[1].get("results"):
        return payload
    older = await agent.recheck(hit[1])
    if not older.get("results"):
        return payload
    log.info("chat: no model could review now: an answer to the same request from %s, prices checked again",
             time.strftime("%Y-%m-%d", time.gmtime(hit[0])))
    return {**payload, "results": older["results"], "count": len(older["results"]), "older_from": hit[0],
            "summary": agent.REVIEW_FAILED + " " + agent.OLDER_NOTE, "suggestions": []}


MORE_PREFIX = "__more__:"  # `searches` rows: what another round in more stores needs, per saved answer


class MoreTurn(BaseModel):
    request: str = Field(min_length=2, max_length=600)  # the answer's request (its saved search's key)
    lang: str = Field("", pattern="^(|ar|en)$")  # the page's language ("" from the app): the answer's language
    run_id: str = Field("", pattern="^[0-9a-f]{0,40}$")  # the page's id for this round: picked up again (_Run)


@app.post("/api/more/stream")
async def more_stream(turn: MoreTurn, request: Request, after: int = Query(0, ge=0)):
    """The "search more stores" button under an answer with few offers: one more search round in other stores
    (web searches + LLM, so it counts as a search for the daily limit). NDJSON like /api/chat/stream: status lines,
    then {"type": "done", "data": {"results": [the new checked offers], "summary": ...}}. The saved answer gets the
    new offers too, so the next shopper asking the same thing sees them all with no new round.
    The same run_id again (the connection dropped and came back) follows the round already going from line `after`
    on (_Run), instead of starting another."""
    if run := _RUNS.get(turn.run_id):
        return _follow_response(run, after)
    queue: asyncio.Queue = asyncio.Queue()
    client = None if _from_cron(request) else client_id(request)
    user = await asyncio.to_thread(current_user, request)
    # our live check of the no-model answer (scripts/live_site.py --no-llm): only with the CRON_SECRET header
    no_llm = _from_cron(request) and request.headers.get("x-no-llm") == "1"

    async def work():
        agent.new_search()
        agent.NO_LLM.set(no_llm)
        token = market.use(user and user["market"])
        step = [""]  # the last progress line the shopper read: where it broke, for /admin

        en = answer_lang.wants_english(turn.request, turn.lang)
        answer_lang.LANG.set("en" if en else "ar")

        def status(text: str) -> None:
            step[0] = text
            queue.put_nowait({"type": "status", "text": answer_lang.status(text) if en else text})
        progress = agent.PROGRESS.set(status)
        try:
            with agent.llm.live():
                got = await _more_stores(turn.request, client, user)
                queue.put_nowait({"type": "done", "data": await answer_lang.to_english(got) if en else got})
        except HTTPException as e:
            await _chat_error(request, client, user, "more", turn.request, step[0], e)
            queue.put_nowait({"type": "error", "status": e.status_code})
        except Exception as e:
            log.exception("more stores failed")
            problems.note("server_error", f"more stores: {type(e).__name__}: {e}"[:300], request=turn.request)
            await _chat_error(request, client, user, "more", turn.request, step[0], e)
            queue.put_nowait({"type": "error", "status": 500})
        finally:
            agent.PROGRESS.reset(progress)
            market.reset(token)

    async def pump(run: _Run):
        task = asyncio.create_task(work())
        try:
            while True:
                event = await queue.get()
                run.push(event)
                if event["type"] in ("done", "error"):
                    break
        finally:
            if not task.done():
                task.cancel()

    return _follow_response(_start_run(turn.run_id, pump), new=True)


async def _more_stores(req: str, client: str | None, user: dict | None) -> dict:
    mk = market.current().code
    key = db.cache_key(req, mk)
    ctx = None if DEMO else await _db(db.cached_search, MORE_PREFIX + key, CACHE_TTL)
    if not ctx:  # an old answer (its search details are gone), or a demo
        return {"results": [], "count": 0, "summary": "البحث ده قديم شوية، ابعت طلبك تاني عشان أدور من الأول."}
    if ctx.get("done") is not None:  # tapped already (here or by another shopper): no second round
        return ctx["done"]
    if user:
        client = client and _user_client(user)
    limit = USER_DAILY_LIMIT if user and USER_DAILY_LIMIT else DAILY_LIMIT
    if client and limit:
        if await _db(db.searches_today, client, default=0) >= limit:
            raise HTTPException(429, LIMIT_TEXT.format(n=limit))
        await _db(db.count_search, client)
    log.info("=" * 70)
    log.info("MORE STORES: %s", req)
    agent.llm.reset_usage()
    websearch.reset_usage()
    t = time.monotonic()
    d = await agent.more_stores(ctx)
    log.info("more stores DONE in %.1fs: %d new results", time.monotonic() - t, len(d["results"]))
    if d["results"]:
        await _db(db.add_price_context, d["results"])
        await _db(db.record_prices, d["results"], mk)
        await _db(catalog.remember_found, d["results"])
    key = ctx.get("_key") or key  # the saved answer itself is kept under the words searched
    if (saved := await _db(db.cached_search, key, CACHE_TTL)) is not None:
        have = {r.get("url") for r in saved.get("results") or []}
        saved["results"] = (saved.get("results") or []) + [r for r in d["results"] if r.get("url") not in have]
        saved.update(count=len(saved["results"]), more_stores=False)
        await _db(db.save_search, key, mk, saved)
    public = {k: v for k, v in d.items() if k not in ("unchecked", "judged_out", "llm_usage", "timings", "web_searches")}
    for k in dict.fromkeys([key, db.cache_key(req, mk)]):
        await _db(db.save_search, MORE_PREFIX + k, mk, {**ctx, "done": public})
    used = d.get("llm_usage") or {}
    if used.get("calls") and not DEMO:
        await _db(db.add_event, "llm", client, action="turn", results=used["calls"], price=used.get("tokens") or 0,
                  detail="more", request=req)
        for step, s in (used.get("by_step") or {}).items():
            await _db(db.add_event, "llm", client, action=step[:20], results=s.get("calls") or 0,
                      price=s.get("tokens") or 0, detail=s.get("model") or "", request=req)
    if user:
        await asyncio.to_thread(_personalize, d, user)
    log.info("=" * 70 + "\n")
    return agent.match_cards({**d, "request": req})


class ChatMessage(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    text: str = Field(max_length=2000)


class ShownResult(BaseModel):
    """One result on the shopper's screen, sent back with the next message so questions about it get real answers."""
    title: str = Field("", max_length=300)
    price: float | None = None
    old_price: float | None = None
    discount_pct: int | None = None
    store: str = Field("", max_length=100)
    trusted: bool = False
    trust_score: int | None = None
    verified: bool | None = None
    condition: str | None = Field(None, max_length=30)
    unconfirmed: bool = False
    lowest_seen: float | None = None
    previous_price: float | None = None
    note: str | None = Field(None, max_length=300)
    real_discount: str | None = Field(None, pattern="^(real|fake|higher|usual)$")  # app/pricechart.verdict kind


class ChatTurn(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1, max_length=40)
    request: str = Field("", max_length=600)  # the standalone request of the previous search, "" at the start
    shown: list[ShownResult] = Field(default_factory=list, max_length=20)  # the last search's results, cheapest first
    price_min: float | None = Field(None, ge=0, le=10_000_000)  # the price range set in the search box, if any
    price_max: float | None = Field(None, gt=0, le=10_000_000)
    # the budget the agent applied on the last turn (from the shopper's words), so it carries on to the next one
    budget_min: float | None = Field(None, ge=0, le=10_000_000)
    budget_max: float | None = Field(None, ge=0, le=10_000_000)
    # the page's id for this search, so what the shopper adds while it runs reaches it (/api/chat/steer)
    run_id: str = Field("", pattern="^[0-9a-f]{0,40}$")
    lang: str = Field("", pattern="^(|ar|en)$")  # the page's language ("" from the app): see answer_lang.wants_english


@app.post("/api/chat")
async def chat(turn: ChatTurn, request: Request):
    """A chat turn: the newest message is read together with the earlier ones, so a follow-up like
    'سامسونج بس' narrows the previous request instead of starting a new search."""
    agent.new_search()
    user = await asyncio.to_thread(current_user, request)
    answer_lang.LANG.set("en" if answer_lang.wants_english(turn.messages[-1].text, turn.lang) else "ar")
    d = await _chat_turn(turn, None if _from_cron(request) else client_id(request), user)
    await _track_turn(request, _newest(turn), d)
    return d


def _from_cron(request: Request) -> bool:
    """Our own scheduled job (scripts/prewarm.py, with the CRON_SECRET header): no visitor's daily limit, and not
    counted as a visitor."""
    secret = os.getenv("CRON_SECRET", "")
    return bool(secret) and hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret)


KEEPALIVE_SECONDS = 8
SEARCH_CAP_SECONDS = 25  # the shopper gets checked results by then; the other stores' search goes on and updates them


def _interim(partial: dict) -> dict:
    """The answer sent when the search passes SEARCH_CAP_SECONDS: the offers already checked on their own pages,
    marked pending (the full answer follows as an "update" line when the rest of the search ends)."""
    return {**partial, "action": "search", "pending": True, "query": partial.get("request") or "", "cached": False,
            "demo": DEMO, "mode": "llm", "suggestions": [], "candidates_checked": partial.get("count") or 0}


@app.post("/api/chat/stream")
async def chat_stream(turn: ChatTurn, request: Request, after: int = Query(0, ge=0)):
    """Same as /api/chat, but sends progress lines while it works (NDJSON: one JSON object per line):
    {"type": "status", "text": ...} and {"type": "reply", "text": <the reply so far, while the LLM writes it>},
    {"type": "partial", "data": {"results": [...], ...}} (the first checked offers while the search goes on) ...
    then {"type": "done", "data": <the /api/chat answer>}.
    A search still going after SEARCH_CAP_SECONDS with checked offers already found answers with those right away:
    {"type": "done", "data": {..., "pending": true}}, then {"type": "update", "data": <the full answer>} at the end.
    Every line but "ping" carries "seq", its place in the run. The shopper's connection may drop mid-search (a phone
    losing signal, iPhone Safari's "Load failed" when the shopper switches apps): the search goes on here (_Run),
    and the same body with the same run_id and ?after=<last seq + 1> picks it up from there, not from the start."""
    if run := _RUNS.get(turn.run_id):
        return _follow_response(run, after)
    queue: asyncio.Queue = asyncio.Queue()
    client = None if _from_cron(request) else client_id(request)
    user = await asyncio.to_thread(current_user, request)
    # our live check of the no-model answer (scripts/live_site.py --no-llm): only with the CRON_SECRET header
    no_llm = _from_cron(request) and request.headers.get("x-no-llm") == "1"

    steer = None
    if turn.run_id:  # the shopper can add to this search while it runs (/api/chat/steer)
        steer = agent.Steer(client)
        steer.request = turn.request
        steer.planned = False  # (until _settle_steer: what is added meanwhile waits to be read against this turn)
        steer.notify = queue.put_nowait
        _STEERS[turn.run_id] = steer

    async def work():
        agent.new_search()
        agent.NO_LLM.set(no_llm)
        agent.STEER.set(steer)
        step = [""]  # the last progress line the shopper read: where it broke, for /admin
        # a shopper writing English reads English: progress lines and the previews' lines too (answer_lang)
        en = answer_lang.wants_english(turn.messages[-1].text, turn.lang)
        answer_lang.LANG.set("en" if en else "ar")

        def status(text: str) -> None:
            step[0] = text
            queue.put_nowait({"type": "status", "text": answer_lang.status(text) if en else text})
        token = agent.PROGRESS.set(status)
        said = agent.REPLY.set(lambda text: queue.put_nowait({"type": "reply", "text": text}))  # typed as it comes
        early = agent.PARTIAL.set(lambda data: queue.put_nowait(  # first results
            {"type": "partial", "data": answer_lang.without_arabic(data) if en else data}))
        try:
            d = await _chat_turn(turn, client, user)
            queue.put_nowait({"type": "done", "data": d})
            # on its own: the stream ends right after "done" and cancels this task, which would lose the count
            _later(_track_turn(request, _newest(turn), d))
            # a search parses many big store pages: what it freed goes back to the system, so the next search or
            # background job doesn't start from this one's peak on the 512 MB server
            _later(asyncio.to_thread(give_back_memory))
        except HTTPException as e:
            await _chat_error(request, client, user, "chat", turn.messages[-1].text, step[0], e)
            queue.put_nowait({"type": "error", "status": e.status_code})
        except Exception as e:  # the page shows a friendly error; the details are in the server log and /admin
            log.exception("chat stream failed")
            problems.note("server_error", f"chat: {type(e).__name__}: {e}"[:300], request=turn.messages[-1].text)
            await _chat_error(request, client, user, "chat", turn.messages[-1].text, step[0], e)
            queue.put_nowait({"type": "error", "status": 500})
        finally:
            agent.PARTIAL.reset(early)
            agent.REPLY.reset(said)
            agent.PROGRESS.reset(token)
            if steer:
                steer.closed = True
                steer.planned = True
                if steer.waiting() and steer.texts:  # added but never taken (a saved answer, or a question first):
                    _PLANNED[_planned_key(client, steer.texts[-1])] = (time.time(), steer.plan)  # the next turn
                if _STEERS.get(turn.run_id) is steer:
                    del _STEERS[turn.run_id]

    async def pump(run: _Run):
        """The lines of this search, kept on the run (_Run.push) for whoever follows it now or after reconnecting."""
        task = asyncio.create_task(work())
        t0, early, answered = time.monotonic(), None, False
        try:
            while True:
                left = SEARCH_CAP_SECONDS - (time.monotonic() - t0)
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=left if not answered and left > 0 else None)
                except asyncio.TimeoutError:
                    if not answered and early:
                        answered = True
                        run.push({"type": "done", "data": _interim(early)})
                    continue
                if event["type"] == "done" and answered:
                    event = {**event, "type": "update"}
                if event["type"] == "steer":  # the offers checked so far were for the old request: not shown alone
                    early = None
                if event["type"] == "partial" and answered:  # more offers checked since: they replace the answer
                    early = event["data"]
                    run.push({"type": "done", "data": _interim(early)})
                    continue
                run.push(event)
                if event["type"] in ("done", "update", "error"):
                    break
                if event["type"] == "partial":
                    early = event["data"]
                    if not answered and time.monotonic() - t0 >= SEARCH_CAP_SECONDS:
                        answered = True
                        run.push({"type": "done", "data": _interim(early)})
        finally:
            if not task.done():  # stopped (_Run.stop): stop working for nobody
                task.cancel()

    return _follow_response(_start_run(turn.run_id, pump), new=True)


RUN_ORPHAN_SECONDS = 180  # a search nobody follows any more (the connection dropped and never came back) stops then
RUN_KEEP_SECONDS = 900    # a finished search's lines stay this long, for a shopper whose connection came back late


class _Run:
    """One streamed search (a chat turn or a more-stores round) by the page's run_id, with every line it sent.
    The search no longer lives and dies with one connection: when the shopper's connection drops it goes on, and the
    page (or the app) asks again with the same run_id and the next line it needs; it gets the lines it missed and
    then follows live, so the answer continues from where it stopped instead of starting over or breaking. Nobody
    following for RUN_ORPHAN_SECONDS stops it (the shopper left), and so does /api/chat/stop (the page dropped it)."""

    def __init__(self, key: str):
        self.key = key
        self.events: list[dict] = []
        self.ended_at: float | None = None
        self.followers = 0
        self.task: asyncio.Task | None = None
        self._changed = asyncio.Event()
        self._orphan: asyncio.TimerHandle | None = None

    def push(self, event: dict) -> None:
        self.events.append({**event, "seq": len(self.events)})
        self._wake()

    def _wake(self) -> None:
        old, self._changed = self._changed, asyncio.Event()
        old.set()

    def end(self) -> None:
        if self.ended_at is None:
            self.ended_at = time.time()
            if self._orphan:
                self._orphan.cancel()
            self._wake()

    def stop(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()

    def _abandoned(self) -> None:
        self._orphan = None
        if not self.followers and self.ended_at is None:
            log.info("run %s: nobody came back for %d s, stopped", self.key[:8], RUN_ORPHAN_SECONDS)
            self.stop()

    async def follow(self, after: int = 0):
        """The lines from `after` on, then live until the search ends; a ping when nothing came for a while keeps
        proxies and phones from closing a connection that looks idle."""
        self.followers += 1
        if self._orphan:
            self._orphan.cancel()
            self._orphan = None
        try:
            i = after
            while True:
                while i < len(self.events):
                    yield json.dumps(self.events[i], ensure_ascii=False) + "\n"
                    i += 1
                if self.ended_at is not None:
                    return
                changed = self._changed
                try:
                    await asyncio.wait_for(changed.wait(), timeout=KEEPALIVE_SECONDS)
                except asyncio.TimeoutError:
                    yield '{"type": "ping"}\n'
        finally:
            self.followers -= 1
            if not self.followers and self.ended_at is None and self.task and not self.task.done():
                self._orphan = asyncio.get_running_loop().call_later(RUN_ORPHAN_SECONDS, self._abandoned)


# the streamed searches by run_id, running or finished in the last RUN_KEEP_SECONDS (one server: kept in memory)
_RUNS: dict[str, _Run] = {}


def _start_run(run_id: str, pump) -> _Run:
    """A new run for this search: `pump(run)` makes its lines. Kept by run_id (when the client sent one) so a
    dropped connection can pick it up again."""
    now = time.time()
    for k in [k for k, r in _RUNS.items() if r.ended_at is not None and now - r.ended_at > RUN_KEEP_SECONDS]:
        del _RUNS[k]
    run = _Run(run_id or os.urandom(12).hex())
    if run_id:
        _RUNS[run_id] = run

    async def go():
        try:
            await pump(run)
        finally:
            run.end()
    run.task = asyncio.create_task(go())
    return run


def _follow_response(run: _Run, after: int = 0, new: bool = False) -> StreamingResponse:
    """`new`: this request started the search ("X-Run: new"). A page asking to continue (?after=N) that gets a new one
    knows the server lost its search (it restarted meanwhile) and reads this one from its first line."""
    return StreamingResponse(run.follow(0 if new else after), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Run": "new" if new else "same"})


class StopRun(BaseModel):
    run_id: str = Field(pattern="^[0-9a-f]{1,40}$")


@app.post("/api/chat/stop", status_code=204)
async def chat_stop(r: StopRun):
    """The page dropped this search (another product asked meanwhile, the shopper started a new chat or left): stop
    it now instead of waiting RUN_ORPHAN_SECONDS for a connection that won't come back."""
    if run := _RUNS.get(r.run_id):
        run.stop()
    return Response(status_code=204)


async def _chat_error(request: Request, client: str | None, user: dict | None, where: str, text: str, step: str,
                      e: BaseException) -> None:
    """An error the shopper is about to see in the chat, for /admin "أخطاء شات العملاء" (app/chaterrors.py).
    Our own scheduled checks (CRON_SECRET) aren't shoppers: not saved."""
    if _from_cron(request):
        return
    source = chaterrors.source_of(request.headers.get("user-agent", ""))
    if isinstance(e, HTTPException):
        kind = "limit" if e.status_code == 429 else "refused"
        saving = chaterrors.note(client, bool(user), kind=kind, where=where, source=source, request=text,
                                 status=e.status_code, error=str(e.detail or ""), step=step)
    else:
        saving = chaterrors.note(client, bool(user), kind="server", where=where, source=source, request=text,
                                 status=500, error=chaterrors.short_error(e), step=step, code=chaterrors.code_line(e))
    if saving is not None:
        await saving  # (a quick insert off the event loop; _save never raises)


class ChatErrorReport(BaseModel):
    """Sent by the page or the app when the shopper saw an error the server couldn't see itself: the connection
    dropped, the host answered for a server that was restarting (502/503), or the answer never came."""
    where: str = Field("chat", pattern="^(chat|more|image)$")
    kind: str = Field(pattern="^(network|http|no_answer)$")
    status: int | None = Field(None, ge=0, le=999)
    step: str = Field("", max_length=300)       # the last progress line on screen
    request: str = Field("", max_length=600)    # the shopper's message
    error: str = Field("", max_length=300)      # the browser's / app's own short error text


@app.post("/api/chat/error", status_code=204)
async def chat_error_report(r: ChatErrorReport, request: Request):
    """For /admin only (nothing is shown back). A device sends at most a few per 10 minutes."""
    client = client_id(request)
    if not _from_cron(request) and chaterrors.allow_client(client):
        member = bool(request.cookies.get(accounts.COOKIE))  # signed in (no database call for a count)
        saving = chaterrors.note(client, member, kind=r.kind, where=r.where,
                                 source=chaterrors.source_of(request.headers.get("user-agent", "")), request=r.request,
                                 status=r.status, error=r.error, step=r.step)
        if saving is not None:
            await saving
    return Response(status_code=204)


# the searches running now that the shopper can still add to, by the page's run_id (one server: kept in memory)
_STEERS: dict[str, agent.Steer] = {}
STEER_PLAN_WAIT = 20  # seconds an addition waits for its turn to be understood before it is read anyway


def _settle_steer(plan: dict | None, newest: str, current: str) -> None:
    """The turn is understood: what the shopper adds while it runs is read against THIS request from now on (a new
    request's own words, not the request on screen from the turn before)."""
    steer = agent.STEER.get()
    if steer is None:
        return
    if plan:
        steer.request = plan.get("request") or newest
        steer.product = plan.get("product") if isinstance(plan.get("product"), dict) else None
    elif current and not query.another_product(newest, current):
        steer.request = f"{current} {newest}"
    else:
        steer.request = newest
    steer.planned = True
MAX_STEERS = 3  # additions to one search (each is a planner call)
# a plan made for an addition that turned out to be a new turn (another product, or the search had just ended): the
# page sends it as its next message right away, which then needs no second planner call
_PLANNED: dict[tuple[str, str], tuple[float, dict]] = {}
PLANNED_TTL = 180


def _planned_key(client: str | None, text: str) -> tuple[str, str]:
    return client or "", " ".join(text.split()).lower()


def _planned(client: str | None, text: str) -> dict | None:
    hit = _PLANNED.pop(_planned_key(client, text), None)
    return hit[1] if hit and time.time() - hit[0] < PLANNED_TTL else None


@app.post("/api/chat/steer")
async def chat_steer(turn: ChatTurn, request: Request):
    """The shopper wrote while their search runs ("11 و 13" after "غسالة توشيبا فوق اوتوماتيك", answering the
    question in its reply line): the planner reads it with the chat, like any message, and
    - it adds to the same product (size, brand, budget, a requirement): the running search takes it (agent.Steer):
      {"live": true, "applied": true, "reply": what we say}; the offers found so far are judged against it, nothing
      is searched twice;
    - it is a question or the planner asks one back: {"live": true, "applied": false, "answer": a chat answer} (the
      search goes on);
    - otherwise (another product, or the search just ended) {"live": false}: the page sends it as its next message,
      and that turn reuses this plan."""
    client = None if _from_cron(request) else client_id(request)
    steer = _STEERS.get(turn.run_id) if turn.run_id else None
    newest = next((m.text for m in reversed(turn.messages) if m.role == "user"), "").strip()
    if steer is None or steer.closed or steer.client != client or len(newest) < 2:
        return {"live": False}
    if not steer.planned:
        # the turn is still being understood: what it is about isn't known yet, and read against the request of the
        # turn before, "18 قدم" written right after "عايز تلاجه" was taken for another product than the perfumes on
        # screen (live 2026-12-14). Wait for that plan (a few seconds), then read the addition against it
        waited = 0.0
        while not steer.planned and not steer.closed and waited < STEER_PLAN_WAIT:
            await asyncio.sleep(0.25)
            waited += 0.25
        if steer.closed:
            return {"live": False, "reason": "ended"}
    if (not agent.llm.available() or len(steer.texts) + steer.planning >= MAX_STEERS
            or (client and _too_many("steer", client))):
        return _steer_unread(steer, turn, newest)
    user = await asyncio.to_thread(current_user, request)
    token = market.use(user and user["market"])
    agent.llm.reset_usage()
    steer.planning += 1
    try:
        with agent.llm.live():
            d = await _steer_plan(turn, steer, client, newest)
    except agent.llm.LLMError as e:
        log.info("steer: planner failed: %s", e.details or e)
        d = _steer_unread(steer, turn, newest)
    finally:
        steer.planning -= 1
        steer.changed.set()  # (the answer may be waiting for it: agent._steer_soon)
        market.reset(token)
    used = agent.llm.usage()
    _later(_track_llm(request, {"llm_usage": used, "action": "steer", "request": steer.request}))
    return d


def _steer_unread(steer: agent.Steer, turn: ChatTurn, newest: str) -> dict:
    """No model could read a message written while a search runs (busy, or too many additions). Another product by the
    word rules ("عايز حاجة أتمرن بيها في البيت" while dumbbells are searched) is the next turn now; anything else
    waits for the search to end and goes as the next message. Live 2026-12-09: every such message waited, while the
    old search went on for a minute."""
    if query.another_product(newest, steer.request or turn.request) and not query.only_amount(newest):
        log.info("steer: no model read %r: another product by the word rules, the next turn", newest)
        return {"live": False, "reason": "new"}
    return {"live": False}


async def _steer_plan(turn: ChatTurn, steer: agent.Steer, client: str | None, newest: str) -> dict:
    messages = [m.model_dump() for m in turn.messages]
    shown = [r.model_dump() for r in turn.shown]
    lo, hi = turn.price_min or None, turn.price_max or None
    if lo and hi and lo > hi:
        lo, hi = hi, lo
    rng = agent.price_range_text(lo, hi)
    log.info("STEER: %s (running: %s)", newest, steer.request or "-")
    plan = await agent.plan_turn(messages, steer.request or turn.request, shown, (lo, hi), market_check=False)
    said, shown_prices, earlier = _budget_context(plan, messages, newest, rng, shown, turn)
    agent.settle_budget(plan, said, shown_prices, earlier, newest)
    if rng:
        plan["max_price"], plan["min_price"], plan["budget_ok"] = hi, lo, True
    budget = {"max_price": plan["max_price"], "min_price": plan["min_price"]}
    if plan.get("new_request") and not steer.closed:
        # a new request, even one the planner first asks about ("حلة ضغط 6 لتر" while dumbbells were searched):
        # the next turn, with this plan. Answered here as a question, the old search kept running behind it with
        # its "comparing offers" line for good (live 2026-12-09)
        _remember_plan(client, newest, plan)
        return {"live": False, "reason": "new"}
    if plan["action"] == "ask":
        return {"live": True, "applied": False, "answer": {"action": "ask", "question": plan["question"],
                "options": plan.get("options") or [], "request": steer.request, "results": [], **budget}}
    if plan["action"] == "answer" and not agent.unchecked_prices(
            " ".join([plan["answer"]] + [" ".join(map(str, r)) for r in (plan.get("table") or {}).get("rows", [])]), shown):
        return {"live": True, "applied": False, "answer": {"action": "answer", "answer": plan["answer"],
                "table": plan.get("table"), "suggestions": plan["suggestions"], "request": steer.request,
                "results": [], **budget}}
    if plan["action"] == "recommend":
        plan["need_based"] = True
        plan["suggested_products"] = plan.get("suggested_products") or [r["name"] for r in plan.get("recommendations") or []]
    # the planner decides whether it belongs to the running search (new_request); a plan for another kind of
    # product can't be merged into it either way
    if (plan["action"] in ("search", "recommend") and not steer.closed and not plan.get("new_request")
            and agent.same_product(steer.product, plan.get("product"))):
        steer.add(newest, plan)
        reply = plan.get("reply") or plan.get("understood") or ""
        if steer.notify:
            steer.notify({"type": "steer", "text": reply, "request": plan.get("request") or ""})
        return {"live": True, "applied": True, "reply": reply, "request": plan.get("request") or ""}
    _remember_plan(client, newest, plan)
    return {"live": False, "reason": "ended" if steer.closed else "new"}


def _remember_plan(client: str | None, newest: str, plan: dict) -> None:
    """The plan of a message read while a search ran that is a turn of its own: the page sends it next, and that
    turn reuses it (no second planner call)."""
    if len(_PLANNED) > 1000:
        _PLANNED.clear()
    _PLANNED[_planned_key(client, newest)] = (time.time(), plan)


def _budget_context(plan: dict, messages: list[dict], newest: str, rng: str, shown: list[dict], turn: ChatTurn
                    ) -> tuple[str, list[float], tuple[float | None, float | None]]:
    """What the budget is read from: the shopper's messages, the prices on screen and the budget in force. For a new
    request unrelated to the earlier one (the planner's new_request), only the newest message (and the range set in
    the box): a dumbbell budget is no budget for a pressure cooker."""
    if plan.get("new_request"):
        return " | ".join([newest] + ([rng] if rng else [])), [], (None, None)
    said = " | ".join([m["text"] for m in messages if m["role"] == "user"] + ([rng] if rng else []))
    return said, [r["price"] for r in shown if r.get("price")], (turn.budget_min or None, turn.budget_max or None)


async def _chat_turn(turn: ChatTurn, client: str | None = None, user: dict | None = None) -> dict:
    """client = who is asking (None = no daily limit, e.g. scripts); user = the signed-in shopper, if any:
    searches in their region (when the agent covers it), uses their limit and preferences."""
    if user:
        client = client and _user_client(user)
    token = market.use(user and user["market"])
    try:
        with agent.llm.live():  # background LLM work (cron jobs) waits while a shopper waits
            d = await _chat_turn_in_market(turn, client, USER_DAILY_LIMIT if user and USER_DAILY_LIMIT else DAILY_LIMIT)
    finally:
        agent.end_instant()
        market.reset(token)
    used = agent.llm.usage()  # this turn's own calls (a saved answer served again carries its first run's count)
    d["llm_usage"] = {"calls": used["calls"], "tokens": used["tokens"], "cached": used.get("cached", 0),
                      "by_step": {k: dict(v) for k, v in used["by_step"].items()}}
    d["page_reads"] = agent.page_reads()
    d["verify_rounds"] = agent.verify_rounds()  # each results check: pages opened / checked / late (the live check)
    d["judge_shadow"] = agent.judge_shadow()  # the small learned judge beside the LLM judge: how often they agreed
    d["web_searches"] = websearch.usage()  # this turn's web searches per service (the live check prints them)
    d["llm_pages"] = agent.llm_pages()  # (the live check shows which store pages still needed an LLM read)
    d["server"] = server_state()  # the live check prints it: a restart (memory, health check) shows as a small uptime
    d["work_cpu"] = agent.work_cpu()  # worker-thread CPU by function (the live check prints it)
    d["timeline"] = agent.timeline()  # when each step ended and the CPU used by then (the live check prints it)
    if user:
        await asyncio.to_thread(_personalize, d, user)
    if d.get("action") == "search":
        d = agent.match_cards(d)  # (last: the shopper's own filter above may hide cards too)
    if answer_lang.english():  # the shopper wrote English: every line they read in English
        d = await answer_lang.to_english(d)
    return d


def _newest(turn: ChatTurn) -> str:
    """The shopper's newest message: the chat sent may end with the agent's answer (a message written while the last
    search ran goes on after that answer), and /admin showed the agent's own words as what the visitor wrote."""
    return next((m.text for m in reversed(turn.messages) if m.role == "user"), turn.messages[-1].text)


async def _track_turn(request: Request, message: str, d: dict) -> None:
    """Counts a chat message for the owner's /admin page: what was asked, what the agent did, how many results."""
    if _from_cron(request):  # our own warm-up searches aren't visitors
        return
    action = "limit" if d.get("limit") else d.get("action") or "search"
    results = d.get("results") or []
    await _track(request, "turn", detail=message, request=d.get("query") or d.get("request") or "", action=action,
                 results=len(results) if action == "search" else None, cached=d.get("cached"))
    await _track_llm(request, d)


async def _track_llm(http: Request, d: dict) -> None:
    """The turn's LLM calls per step, for the owner's /admin page (how the free daily quotas are spent). The owner's
    own searches count too: they use the same quotas."""
    used = d.get("llm_usage") or {}
    if DEMO or not used.get("calls"):
        return
    client, req = client_id(http), d.get("query") or d.get("request") or ""
    action = "limit" if d.get("limit") else d.get("action") or "search"
    await _db(db.add_event, "llm", client, action="turn", results=used["calls"], price=used.get("tokens") or 0,
              detail=action, request=req)
    for step, s in (used.get("by_step") or {}).items():
        await _db(db.add_event, "llm", client, action=step[:20], results=s.get("calls") or 0,
                  price=s.get("tokens") or 0, detail=s.get("model") or "", request=req)


_background: set[asyncio.Task] = set()


def _later(coro) -> None:
    """Runs bookkeeping after the answer is sent, kept referenced until it ends (a lone task can be dropped)."""
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


# Scripts, crawlers and headless browsers aren't people: their chat turns made "chatted" (127) read more than
# "visitors" (84) on /admin (live 2026-12-07). Their LLM use is still counted (it uses the same free quotas).
BOT_AGENT = re.compile(r"(?i)bot\b|bot/|spider|crawl|slurp|curl|wget|python|httpx|aiohttp|requests|go-http|java/|"
                       r"okhttp|node-fetch|axios|undici|postman|insomnia|headless|phantom|playwright|puppeteer|"
                       r"selenium|lighthouse|pagespeed|preview|scrapy|libwww|live-check|prewarm|^$")
# every real browser names itself "Mozilla/5.0 ..." and our app "Catchna-App/...": anything else is a tool (our own
# live check "dealhunter-live-check" was counted as a visitor on every run, live 2026-12-19)
PERSON_AGENT = re.compile(r"^(Mozilla/|Catchna-App/)")


def is_bot(request: Request) -> bool:
    ua = request.headers.get("user-agent", "").strip()
    return not PERSON_AGENT.match(ua) or bool(BOT_AGENT.search(ua))


def not_counted(request: Request) -> bool:
    """The owner (signed in to /admin, or a device they marked), our own checkers (?notrack=1) and bots."""
    return (DEMO or admin.is_admin(request.cookies.get(admin.COOKIE))
            or request.cookies.get(NOT_COUNTED_COOKIE) == "1" or is_bot(request))


def browser_of(ua: str) -> str:
    """'Chrome · Android', 'Safari · iPhone', 'الأبلكيشن': enough to tell visitors apart, nothing more."""
    if ua.startswith("Catchna-App/"):
        return "الأبلكيشن"
    system = next((name for key, name in (("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"),
                                          ("Windows", "Windows"), ("Macintosh", "Mac"), ("CrOS", "ChromeOS"),
                                          ("Linux", "Linux")) if key in ua), "")
    browser = next((name for key, name in (("FBAN", "Facebook"), ("FBAV", "Facebook"), ("Instagram", "Instagram"),
                                           ("SamsungBrowser", "Samsung"), ("Edg", "Edge"), ("OPR/", "Opera"),
                                           ("Firefox/", "Firefox"), ("FxiOS", "Firefox"), ("CriOS", "Chrome"),
                                           ("Chrome/", "Chrome"), ("Safari/", "Safari")) if key in ua), "")
    return " · ".join(x for x in (browser, system) if x)[:60]


async def _track(http: Request, kind: str, **fields) -> None:
    """One usage event (db.events). The owner's own visits (signed in to /admin) and bots aren't counted."""
    if not_counted(http):
        return
    user_id = accounts.read_session(http.cookies.get(accounts.COOKIE))
    client = visitor_id(http)
    await _db(db.add_event, kind, client, bool(user_id), **fields)
    if user_id and _LINKED.get(client) != user_id:  # /admin names a signed-in visitor (saved once per visitor)
        _LINKED[client] = user_id
        if len(_LINKED) > 20_000:
            _LINKED.clear()
        await _db(db.link_visitor, client, user_id)


_LINKED: dict[str, str] = {}  # visitor -> account already saved (db.visitor_accounts)


def _personalize(d: dict, user: dict) -> None:
    """Applies the shopper's saved preferences to an answer and marks the products they already follow."""
    if user["prefs"].get("hide_unsure_shops") and d.get("results"):
        d["results"] = [r for r in d["results"] if r.get("trusted") or (r.get("trust_score") or 0) >= 60]
        d["count"] = len(d["results"])
    followed = {w["url"] for w in accounts.list_watches(user["id"])}
    for r in d.get("results") or []:
        r["watched"] = r.get("url") in followed
    mk = user["market"]
    if mk and mk not in market.live() and d.get("action") == "search":  # searched in MARKET instead
        d["region_note"] = (f"البحث في {market.MARKETS[mk].country_ar} لسه بنجهزه، فالنتايج دي من متاجر "
                            f"{market.current().country_ar}. هنبعتلك إشعار أول ما يشتغل.")


async def _chat_turn_in_market(turn: ChatTurn, client: str | None, limit: int) -> dict:
    messages = [m.model_dump() for m in turn.messages]
    lo, hi = turn.price_min or None, turn.price_max or None
    if lo and hi and lo > hi:
        lo, hi = hi, lo
    rng = agent.price_range_text(lo, hi)
    said = " | ".join([m["text"] for m in messages if m["role"] == "user"] + ([rng] if rng else []))
    newest = next((m["text"] for m in reversed(messages) if m["role"] == "user"), "").strip()
    if len(newest) < 2:
        raise HTTPException(422, "empty message")
    log.info("=" * 70)
    log.info("CHAT: %s (current request: %s)", newest, turn.request or "-")
    if link := agent.shop_link(newest):  # a store page the shopper sent: opened and its price checked, never guessed
        return await _link_turn(link, turn)
    plan, failed = None, None
    agent.llm.reset_usage()
    websearch.reset_usage()
    # a first message with nothing else around it (no chat, no results, no price range) is planned once a day: the
    # next shopper writing the same words gets the same plan with no LLM call and no web search
    users = [m for m in messages if m["role"] == "user"]
    plan_key = (PLAN_VERSION + db.BUILD + ("en:" if answer_lang.english() else "")  # (each version plans anew)
                + db.cache_key(newest, market.current().code)
                if len(users) == len(messages) == 1 and not turn.shown and not turn.request and not rng else "")
    if len(users) == len(messages) == 1 and not turn.shown and not turn.request and not rng and not DEMO:
        agent.start_instant(newest)  # one model named: its cheapest offers in the small stores, while this is planned
    if agent.NO_LLM.get():
        log.info("chat: the live check asks for the answer with no model")
        failed = agent.llm.LLMError(details="no model (live check)")
    elif plan_key and not DEMO and (plan := await _db(db.cached_search, plan_key, PLAN_TTL)):
        log.info("chat: the same first message was planned today: reusing its plan")
        if plan.get("reply") and (live := agent.REPLY.get()):
            live(plan["reply"])
    elif (plan := _planned(client, newest)) is not None:
        log.info("chat: planned already while the last search ran: reusing its plan")
        if plan.get("reply") and (live := agent.REPLY.get()):
            live(plan["reply"])
    elif agent.llm.available() and ((wait := await agent.llm.free_in()) is None or wait > agent.OUTAGE_WAIT):
        # every model rests for a while: no web search for the planner and no planner call (both would only cost
        # time), the quick answer from our price list instead (agent.run_rules)
        log.info("chat: every model is resting (free in %s s): no planner", None if wait is None else round(wait))
        failed = agent.llm.LLMError(details="every model is resting")
    elif agent.llm.available():
        hits, words = [], ""
        if not turn.shown:  # a new request: the planner checks the product against the web in the same call
            words = agent.plain_request([next(m["text"] for m in messages if m["role"] == "user")])
            th = time.monotonic()
            hits = await agent.shopper_hits(words)
            agent.TIMES["hits"] = round(time.monotonic() - th, 1)
        try:
            tp = time.monotonic()
            plan = await agent.plan_turn(messages, turn.request, [r.model_dump() for r in turn.shown], (lo, hi),
                                         hits=hits, hits_for=words)
            agent.TIMES["plan"] = round(time.monotonic() - tp, 1)  # (with plan_market, its second call, if any)
            if plan_key and not DEMO:
                await _db(db.save_search, plan_key, market.current().code, plan)
        except agent.llm.LLMError as e:
            log.warning("chat planner failed: %s", e.details or e)
            failed = e
        except Exception as e:  # a provider's odd reply must not end the turn with an error: search without it
            log.exception("chat planner crashed")
            problems.note("server_error", f"planner: {type(e).__name__}: {e}"[:300], request=newest)
            failed = e
    shown = [r.model_dump() for r in turn.shown]
    earlier = (turn.budget_min or None, turn.budget_max or None)  # the budget in force from the last turn
    if plan:  # the planner's reading of the budget, applied the same way every time (a real filter on the offers)
        said, shown_prices, earlier = _budget_context(plan, messages, newest, rng, shown, turn)
        agent.settle_budget(plan, said, shown_prices, earlier, newest)
    budget = {"max_price": plan["max_price"], "min_price": plan["min_price"]} if plan else \
        {"max_price": earlier[1], "min_price": earlier[0]}
    if plan:
        agent.keep_followup_words(plan, newest, turn.request)
        agent.keep_model_code(plan, newest, turn.request)
        agent.keep_kind(plan, newest)
        agent.keep_restaurants(plan, newest)
    # what this turn is about, for what the shopper writes while it runs: until now the request of the turn before
    # (live 2026-12-14: "عايز تلاجه", then "18 قدم" while it ran was read against the Lattafa perfumes on screen and
    # brought the perfumes back)
    _settle_steer(plan, newest, turn.request)
    if plan and plan["action"] == "ask":  # like a salesperson: one question first, to recommend the right thing
        # tap answers that lead to another product / brand / budget only when our index has offers for them
        options = await _doable(plan.get("options") or [], plan.get("request") or turn.request or newest, budget,
                                fill=True)
        log.info("=" * 70 + "\n")
        # a question about a new request belongs to that request: the answer to it is read against it, not against
        # the product of the turn before
        asked_for = plan.get("request") if plan.get("new_request") or not turn.request else turn.request
        return {"action": "ask", "question": plan["question"], "options": options, "new_request": bool(plan.get("new_request")),
                "request": asked_for or turn.request, "results": [], "demo": DEMO, **budget}
    if plan and plan["action"] == "recommend":
        # products that fit the need: found in the stores right away, so the shopper sees real offers (checked price,
        # picture, store), not just names
        names = [r["name"] for r in plan.get("recommendations") or []]
        plan["need_based"] = True
        plan["suggested_products"] = plan.get("suggested_products") or names
        plan["understood"] = plan.get("reply") or plan.get("understood")
    if plan and plan["action"] == "answer" and agent.unchecked_prices(
            " ".join([plan["answer"]] + [" ".join(map(str, r)) for r in (plan.get("table") or {}).get("rows", [])]), shown):
        log.info("chat: the answer names prices no result shows: searching instead")
        plan["action"] = "search"
    if plan and plan["action"] == "answer" and not shown and plan.get("request") and agent.claims_found(plan["answer"]):
        # "I found you several Adidas models in size 42" with no offer under it (live 2026-12-14): a product request
        # answered from the model's memory, nothing checked in a store: search it
        log.info("chat: the answer says it found products but shows none: searching instead")
        plan["action"] = "search"
    if plan:  # (an answer that became a search just above: live 2027-01-01, "مطاعم" was still searched as pizza)
        agent.keep_kind(plan, newest)
        agent.keep_restaurants(plan, newest)
    if plan and plan["action"] == "answer":  # a question about the shown results: answer it, no new search
        log.info("=" * 70 + "\n")
        return {"action": "answer", "answer": plan["answer"], "table": plan.get("table"),
                "suggestions": await _doable(plan["suggestions"], turn.request or plan["request"], budget), "request": turn.request or plan["request"],
                "results": [], "demo": DEMO, **budget}
    if failed and turn.request and newest.rstrip().endswith(("?", "؟")):
        # a question about the results needs the LLM; gluing it onto the old request would search for nonsense
        log.info("=" * 70 + "\n")
        return {"action": "answer", "request": turn.request, "results": [], "demo": DEMO,
                "answer": "معلش، الموديلات المجانية مشغولة دلوقتي فمقدرتش أرد على سؤالك. ابعته تاني كمان دقيقة."}
    # no LLM: the earlier request plus the new message; at the start, all their messages (the product is often in
    # the first one and the newest is a tapped option like 'دورلي على طول')
    # (an earlier message that only asked what to get, "مش عارف أجيب إيه", isn't searched with the product named after)
    # (another product than the earlier request, "حلة ضغط 6 لتر" after "دمبل 10 كيلو": searched alone, glued to the
    # old request it searched the old product again, live 2026-12-07)
    joins = turn.request and not query.another_product(newest, turn.request)
    at = query.without_store_named(newest) if joins and not plan else (newest, "")
    if at[1]:
        # "ممكن تشوفلي سعره على alfy coffee": the product on screen again; the store's name and "show me its price"
        # are no product's words (live 2026-12-24: glued on, the search looked for "alfy coffee" and found nothing)
        log.info("no model: %r asks the same product at %r", newest[:80], at[1])
        joins = False
    request = plan["request"] if plan else " ".join(filter(None, [turn.request, newest])) if joins else \
        agent.plain_request([turn.request if at[1] else newest]) if turn.request else agent.plain_request([m["text"] for m in messages if m["role"] == "user"
                             and (m["text"] == newest or not agent.open_request(m["text"]))])
    if joins and not plan and (b := query.latest_budget(f"{turn.request} | {newest}"))[:2] != query.latest_budget(turn.request)[:2]:
        # no model: the budget they just gave replaces the request's own, not next to it ("طب لو ب ١٥٠٠" after 1000)
        more = "" if not query.budget_in(newest)[2] else query.without_budget(newest)
        request = f"{query.without_budget(turn.request)} {more}".strip() + f" ({agent.price_range_text(b[0], b[1])})"
        budget = {"max_price": b[1], "min_price": b[0]}
    if rng:  # the range set in the box is the budget: always applied, and part of the request (and its cache key)
        if plan:
            plan["max_price"], plan["min_price"], plan["budget_ok"] = hi, lo, True
        if not agent._states_budget(request):
            request = f"{request} ({rng})"
    elif plan and plan.get("budget_ok") and (words := agent.price_range_text(plan["min_price"], plan["max_price"])):
        # the budget in force is part of the request and its cache key: the same words with another budget
        # (or "cheaper than these") must not get the saved answer of a different range
        if not all(f"{x:g}" in request for x in (plan["min_price"], plan["max_price"]) if x):
            request = f"{request} ({words})"
    if (client and limit and await _db(db.searches_today, client, default=0) >= limit
            and not await _db(db.cached_answer, db.cache_key(request, market.current().code), CACHE_TTL)):
        log.info("daily limit reached for %s", client)
        log.info("=" * 70 + "\n")
        return {"action": "answer", "limit": True, "answer": LIMIT_TEXT.format(n=limit),
                "request": turn.request, "results": [], "demo": DEMO}
    if plan and plan.get("understood"):
        agent._progress(plan["understood"])
    hit = None
    if failed and not DEMO and not agent.NO_LLM.get():  # someone asked exactly this a few hours ago: their answer (prices checked again)
        hit = await _db(db.cached_answer, db.cache_key(request, market.current().code), CACHE_TTL)
    if hit:
        log.info("chat: planner busy, the same request was answered earlier: serving it")
        payload = {**await agent.recheck(hit), "cached": True}
    elif failed:  # don't wait for the LLM a second time: simple rules for this turn
        payload = await agent.run_rules(request, note=agent.BUSY_NOTE)
        if payload.get("ask"):  # what to get is the question, and no model can answer it: ask what they have in mind
            log.info("=" * 70 + "\n")
            return {"action": "ask", "question": payload["ask"], "options": [], "outage": True,
                    "request": turn.request, "results": [], "demo": DEMO, **budget}
        payload.update(query=request, count=len(payload["results"]), cached=False, demo=DEMO)
        payload = await _older_answer(payload, db.cache_key(request, market.current().code))
    else:
        cached = await _db(db.cached_answer, db.cache_key(request, market.current().code), CACHE_TTL)
        if client and not cached:  # counted before searching, so many searches sent at once can't pass the limit
            await _db(db.count_search, client)
        payload = await _search(request, plan=plan, budget_text=said)
    if plan and plan.get("asked_while_searching") and payload.get("results") and (asked := plan.get("reply") or ""):
        # the planner's question came with offers: the answer leads with what was found, and the question that
        # narrows it waits under the offers, next to its tap answers (live 2026-12-14: "تحبي ريحة للنساء ولا للرجال؟"
        # sat on top of 20 Lattafa perfumes, as if nothing had been found yet)
        payload = {**payload, "ask_after": asked,
                   "understood": f"دي العروض اللي لقيتها لـ{agent.without_budget(plan.get('request') or request)}."}
    if plan and not payload.get("suggestions"):  # next steps the shopper can tap (the judge's, from the results, first)
        payload["suggestions"] = plan.get("suggestions") or []
    if payload.get("suggestions"):
        payload["suggestions"] = await _doable(payload["suggestions"], request, budget,
                                               empty=not payload.get("results"))
    return {**payload, "action": "search"}


LINK_WHY = {  # why a store page the shopper sent shows no price we can stand behind
    "refused": "المتجر ده مش بيسمحلنا نفتح صفحاته",
    "open": "الصفحة مفتحتش معانا دلوقتي",
    "sold_out": "الصفحة بتقول إن المنتج خلصان",
    "option": "الاختيار اللي طلبته مش متاح في الصفحة دي",
    "no_price": "الصفحة مبتظهرش سعر نقدر نقراه ونتأكد منه (غالباً بتحمّل السعر بعد ما تفتح في المتصفح)",
}


async def _link_turn(link: str, turn: ChatTurn) -> dict:
    """The shopper sent a store page ("it's on this page but your search didn't list it"): we open it now and show
    its product only with the price its own page shows, next to the cheapest offer they already had. When the page
    can't be read, the answer says so and names no price, no stock and no warranty for it (live 2026-12-19: an
    Etisalat link was answered from the model's memory, "their price there is great", the page never opened)."""
    agent._progress("بفتح اللينك اللي بعته وبتأكد من السعر من صفحة المتجر...")
    budget = {"max_price": turn.budget_max or None, "min_price": turn.budget_min or None}
    priced = [r for r in turn.shown if r.price]
    best = min(priced, key=lambda r: r.price) if priced else None
    try:
        offer, why = await agent.check_link(link)
    except Exception:  # one odd page never ends the chat with an error
        log.exception("chat: checking the shopper's link failed")
        offer, why = None, "open"
    store = agent.trust.store_name(link)
    if not offer and why == "listing":
        text = (f"اللينك ده صفحة فيها منتجات كتير من {store}، مش منتج واحد، فمقدرش أطلعلك منها سعر متأكد منه. "
                "ابعتلي لينك منتج واحد أو اكتب اسمه، وأنا أدورلك عليه وأقارنه في كل المتاجر. ولو عايز خصومات "
                f"حقيقية، صفحة العروض ({(os.getenv('SITE_URL') or 'https://catchna.com').rstrip('/')}/deals) فيها عروض أمازون وجوميا وغيرهم اتأكدنا من خصمها، "
                "وتقدر تفلترها بالمتجر.")
        return {"action": "answer", "answer": text, "table": None, "suggestions": [], "request": turn.request,
                "results": [], "demo": DEMO, **budget}
    if not offer:
        log.info("chat: the shopper's link (%s) gave no checked price: %s", store, why)
        text = f"فتحت اللينك اللي بعته من {store}، بس {LINK_WHY.get(why, LINK_WHY['open'])}، فمش هقولك سعر أو ضمان أو توافر مش متأكد منهم."
        if why not in ("sold_out", "option"):
            text += " افتح اللينك وشوف السعر بنفسك"
            text += f"، وقارنه بأرخص عرض اتأكدنا منه: {_money(best.price)} في {best.store}." if best else "."
        log.info("=" * 70 + "\n")
        return {"action": "answer", "answer": text, "table": None, "suggestions": [], "request": turn.request,
                "results": [], "demo": DEMO, **budget}
    log.info("chat: the shopper's link: %s %g, checked on its page", offer.store, offer.price)
    line = f"فتحت اللينك اللي بعته واتأكدت من سعره من صفحة {offer.store} دلوقتي: {_money(offer.price)}."
    if best and best.price:
        if offer.price < best.price - 1:
            line += f" ده أرخص من أرخص عرض كان قدامك ({_money(best.price)} في {best.store})."
        elif offer.price > best.price + 1:
            line += f" أرخص عرض كان قدامك أقل منه: {_money(best.price)} في {best.store}."
        else:
            line += f" نفس سعر أرخص عرض كان قدامك ({best.store})."
    log.info("=" * 70 + "\n")
    return {"action": "search", "understood": line, "summary": "", "request": turn.request or offer.title,
            "query": turn.request or offer.title, "results": [offer.to_dict()], "count": 1, "candidates_checked": 1,
            "unchecked": [], "store_errors": {}, "suggestions": [], "cached": False, "demo": DEMO, "link_check": True,
            **budget}


async def _doable(options: list[str], request: str, budget: dict, fill: bool = False,
                  empty: bool = False) -> list[str]:
    """Chips the shopper can tap and get results for (app/choices.py): a database read, off the event loop.
    `empty`: the answer shows no offer, so chips about its results go."""
    if not options and not fill or DEMO:
        return options
    try:
        return await asyncio.to_thread(choices.doable, options, request, budget.get("min_price"),
                                       budget.get("max_price"), fill, empty)
    except Exception:  # a nice-to-have check: the chips as the planner wrote them
        log.exception("chat: checking the chips failed")
        return options


class Report(BaseModel):
    reason: str = Field(pattern="^(wrong_product|wrong_price|bad_store|sold_out|other)$")
    request: str = Field("", max_length=600)
    url: str = Field(max_length=1000)
    store: str = Field("", max_length=100)
    title: str = Field("", max_length=300)
    price: float | None = None


# Reports and feedback messages per visitor per day: enough for any real shopper, and stops one script from filling
# the database. Kept in memory (a restart forgets it, which is fine for this).
SPAM_LIMITS = {"steer": 100, "report": 60, "feedback": 20, "event": 600, "admin": 600, "brand": 10, "image": 30}
_sent: dict[tuple[str, str, str], int] = {}


def _too_many(kind: str, client: str) -> bool:
    key = (time.strftime("%Y-%m-%d", time.gmtime()), kind, client)
    if len(_sent) > 50_000:
        _sent.clear()
    _sent[key] = _sent.get(key, 0) + 1
    return _sent[key] > SPAM_LIMITS[kind]


@app.post("/api/report")
def report(r: Report, request: Request):
    """The "this result is wrong" button: saved for review (python -m scripts.reports)."""
    if _too_many("report", client_id(request)):
        raise HTTPException(429, "too many reports today")
    db.add_report(r.reason, r.request, r.url, r.store, r.title, r.price, client_id(request))
    log.info("REPORT %s: %s @ %s (%s)", r.reason, r.title[:60], r.store, r.request[:60])
    return {"ok": True}


class Feedback(BaseModel):
    kind: str = Field(pattern="^(complaint|suggestion|result|question|store)$")
    message: str = Field(min_length=3, max_length=2000)
    contact: str = Field("", max_length=200)
    lang: str = Field("ar", pattern="^(ar|en)$")


@app.post("/api/feedback")
def feedback(f: Feedback, request: Request):
    """The complaints & suggestions box: saved for review (python -m scripts.feedback)."""
    if _too_many("feedback", client_id(request)):
        raise HTTPException(429, "too many messages today")
    db.add_feedback(f.kind, f.message.strip(), f.contact.strip(), f.lang, client_id(request))
    log.info("FEEDBACK %s: %s", f.kind, f.message[:80])
    return {"ok": True}


class Photo(BaseModel):
    image: str = Field(max_length=2_100_000)  # data:image/jpeg;base64,... made small by the page (~768 px)
    text: str = Field("", max_length=300)     # what the shopper typed with it ("مقاس 42", "أرخص")
    lang: str = Field("ar", pattern="^(ar|en)$")
    look: bool = False  # the /brands page's button: look-alike products from the local brands, whatever the photo


LOOK_MAX = 60  # look-alike products kept for a photo (the /brands page filters them by size, price, brand)


def _look_vec(raw: bytes):
    vec = lookalike.fingerprints([raw])[0]
    return None if vec is None else (vec * 127).round()


_LOOKS_COMING: dict[str, asyncio.Task] = {}  # look-alike lists still being made (the chat doesn't wait for them)


def _look_later(raw: bytes, kind: str, gender: str) -> str:
    """The name of a look-alike list made in the background: the chat's search starts at once, and /brands?look=
    waits for the list if the shopper opens it before it's ready."""
    token = lookalike.new_token()

    async def make():
        try:
            urls = await _look_urls(raw, kind, gender)
            lookalike.keep(token, urls)
        finally:
            _LOOKS_COMING.pop(token, None)
    _LOOKS_COMING[token] = asyncio.ensure_future(make())
    return token


async def _look_urls(raw: bytes, kind: str = "", gender: str = "") -> list[str]:
    """The local brands' products most like this photo, most alike first; [] when off, not ready, or nothing."""
    vec = await _photo_vec(raw)
    return [] if vec is None else [u for u, _ in lookalike.similar(vec, kind, gender, LOOK_MAX)]


async def _photo_vec(raw: bytes):
    """The photo's fingerprint (x127), with the products' fingerprints loaded; None when off or not possible."""
    if not lookalike.ENABLED:
        return None
    try:
        if lookalike.index_stale():
            rows = await _db(db.brand_looks_current, brands.shown_since(), default=None)
            if rows is not None:
                n = await asyncio.to_thread(lookalike.load_index, rows)
                log.info("look-alike: %d product fingerprints loaded", n)
        vec = await asyncio.to_thread(_look_vec, raw)
    except Exception:  # (the model couldn't be loaded or downloaded): the photo search goes on without it
        log.exception("look-alike failed")
        return None
    finally:  # the model's memory goes back once photos stop coming
        loop = asyncio.get_running_loop()
        loop.call_later(lookalike.LOOK_IDLE + 5,
                        lambda: asyncio.ensure_future(asyncio.to_thread(lookalike.let_go_if_idle)))
    return vec


@app.post("/api/image")
async def image_search(p: Photo, request: Request):
    """Search with a photo: a model that sees pictures says what product it shows, as a search request; the page
    then runs the normal search on those words (prices checked as usual). The photo is not saved."""
    if _too_many("image", client_id(request)):
        raise HTTPException(429, "وصلت لحد البحث بالصور النهارده، اكتب اسم المنتج بدل الصورة.")
    try:
        mime, b64 = imagesearch.read_upload(p.image)
    except imagesearch.BadImage:
        raise HTTPException(400, "الصورة دي مش واضحة أو كبيرة أوي، جرّب صورة تانية.")
    raw = base64.b64decode(b64)
    # the /brands button: the look-alike list is made at the same time as the model looks (it needs no words)
    early = asyncio.ensure_future(_photo_vec(raw)) if p.look else None

    async def look_list(kind: str = "", gender: str = "") -> tuple[str, int]:
        vec = await early
        hits = [] if vec is None else [u for u, _ in lookalike.similar(vec, kind, gender, LOOK_MAX)]
        return (lookalike.remember(hits), len(hits)) if hits else ("", 0)
    try:
        with agent.llm.live():
            got = await imagesearch.understand(mime, b64, p.text, p.lang)
    except agent.llm.LLMError as e:
        log.warning("IMAGE: no model could look at it: %s", e.details)
        look, n = await look_list() if early else ("", 0)
        if look:  # no words, but the look-alike products are there
            return {"product": True, "query": "", "label": "", "kind": "", "brand": "", "model": "", "look": look,
                    "look_n": n}
        raise HTTPException(503, "مش قادر أشوف الصور دلوقتي، اكتب اسم المنتج وأنا أدورلك.")
    kind = brands.kind_of(got.get("kind") or "", got.get("label") or "") if got.get("product") else ""
    if early:  # (ranked once the model has said the kind and for whom: a jacket's look-alike jackets first)
        got["look"], got["look_n"] = await look_list(kind, brands.gender_of(got.get("label") or ""))
    elif kind and lookalike.ENABLED and lookalike.has_index():
        # clothes in the chat: a link to the local brands' look-alikes too ("شوف حاجات شبهها"), made meanwhile
        got["look"] = _look_later(raw, kind, brands.gender_of(got.get("label") or ""))
    log.info("IMAGE -> %s%s", got.get("query") or "no product", f" (+{got.get('look_n')} look-alike)" if got.get("look") else "")
    return got


class Event(BaseModel):
    """Sent by the page: a visit (once per page load) or a click on a store link. Generous sizes: long text is cut
    when saved (db.add_event), a count must never be lost because a store's address or title was long."""
    kind: str = Field(pattern="^(visit|click|save|share)$")  # save / share: a result kept or shared
    source: str = Field("", max_length=4000)     # visit: the site the visitor came from (its host name only)
    mobile: bool = False                         # visit: a phone or a tablet
    page: str = Field("", max_length=2000)       # visit: the page opened (its path), 'app' for the phone app
    inner: bool = False                          # visit: came from another page of ours
    tz: str = Field("", max_length=64)           # visit: the browser's time zone (Africa/Cairo): which country
    url: str = Field("", max_length=8000)        # click: the product page opened
    store: str = Field("", max_length=1000)
    title: str = Field("", max_length=4000)
    price: float | None = None
    request: str = Field("", max_length=4000)    # click: the search it came from
    rank: int | None = Field(None, ge=0)         # click: its place in the list as shown (0 = first)


@app.post("/api/event")
async def event(e: Event, request: Request):
    """Usage counting for the owner's /admin page. Only what's listed in Event is kept, with a hash of the IP."""
    if _too_many("event", client_id(request)):
        raise HTTPException(429, "too many events today")
    if e.kind == "visit":
        source = (urlparse(e.source if "//" in e.source else "//" + e.source).hostname or "").removeprefix("www.")
        page = "app" if e.page == "app" else urlparse(e.page).path[:300]
        await _track(request, "visit", detail="self" if e.inner else source, request=page,
                     action="mobile" if e.mobile else "desktop",
                     store=browser_of(request.headers.get("user-agent", "")), title=re.sub(r"[^\w/+-]", "", e.tz)[:64])
    else:
        if not e.url.startswith(("https://", "http://")):
            raise HTTPException(422, "not a web address")
        await _track(request, e.kind, detail=e.url, store=e.store, title=e.title, price=e.price, request=e.request,
                     results=min(e.rank, 100) if e.rank is not None else None)
    return {"ok": True}


def _home_host() -> str:
    """The site's own domain once it has one: SITE_URL (e.g. https://catchna.com). Empty while it's on onrender.com."""
    host = (urlparse(os.getenv("SITE_URL", "")).hostname or "").lower()
    return "" if not host or host.endswith(".onrender.com") else host


# kept on the old address: the phone app and the scheduled jobs call the API there, Render's health check and the
# keep-awake ping ask /health, and the app's sign-in page is opened by the app itself
_STAY_ON_OLD_HOST = ("/api/", "/health", "/app/")


@app.middleware("http")
async def _to_own_domain(request: Request, call_next):
    """Once the site has its own domain (SITE_URL), a visitor or a search engine on the old onrender.com address
    is sent there for good (301), so links shared before the move keep working, Google moves the pages and
    their ranking to the new address, and an affiliate network reviewing the site sees one address only."""
    home = _home_host()
    host = (request.url.hostname or "").lower()
    if (home and host.endswith(".onrender.com") and request.method in ("GET", "HEAD")
            and not request.url.path.startswith(_STAY_ON_OLD_HOST)):
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"https://{home}{request.url.path}{query}", status_code=301)
    return await call_next(request)


@app.middleware("http")
async def _job_heartbeat(request: Request, call_next):
    """Each scheduled job (a /api/cron/... call with the CRON_SECRET header) leaves a mark when it starts and when it
    answers: /admin shows when GitHub really ran it, not when the data it makes last changed (a visitor opening
    /deals refreshes that list too, which made a dead schedule look "on time")."""
    path = request.url.path
    if not path.startswith("/api/cron/") or DEMO or not _from_cron(request):
        return await call_next(request)
    job = path.removeprefix("/api/cron/")[:20]
    await _db(db.add_event, "job", "cron", action=job, detail="start")
    try:
        response = await call_next(request)
    except Exception:
        await _db(db.add_event, "job", "cron", action=job, detail="failed")
        raise
    await _db(db.add_event, "job", "cron", action=job, detail="ok" if response.status_code < 400 else "failed",
              results=response.status_code)
    return response


# counts each page a person opens (every page of the site, not only the chat page), for /admin: keeps the visitor
# number (VISITOR_COOKIE: one random number, nothing about the person), the site they came from, the page, phone or
# computer and the browser's time zone. ?notrack=1 marks a browser as ours (checkers): it's never counted again.
# The cookie lasts 180 days from the last visit (renewed on each page), the same as the visit log's own 180 days
# (outside review 2026-12-19: it was ~400 days); /privacy says both.
# a link's own utm_source (or ref) wins over the referrer, so posts on one site (a Facebook group vs our page vs a
# comment) are told apart in /admin: Facebook, TikTok and WhatsApp all send the same referrer or none.
# a browser driven by a program (Playwright, Selenium, Puppeteer: navigator.webdriver) is never a visitor, whatever
# phone it pretends to be: our own page checks showed up as Android visitors (mahdy 2026-12-20). It gets the owner's
# "not counted" cookie, so its chats and clicks aren't counted either.
TRACK_JS = """<script>(function(){try{var d=document,q=new URLSearchParams(location.search),
y=';path=/;max-age=15552000;samesite=lax'+(location.protocol==='https:'?';secure':'');
if(q.get('notrack')==='1')d.cookie='dh_nt=1'+y;if(q.get('notrack')==='0')d.cookie='dh_nt=;path=/;max-age=0';
if(navigator.webdriver){d.cookie='dh_nt=1'+y;return;}
var m=d.cookie.match(/(?:^|; )dh_v=([0-9a-f]{16,32})/),v=m&&m[1];
if(!v){var b=new Uint8Array(8);crypto.getRandomValues(b);v='';for(var i=0;i<8;i++)v+=(b[i]+256).toString(16).slice(1);}
d.cookie='dh_v='+v+y;var s='',inner=false;
try{var r=new URL(d.referrer);if(r.hostname===location.hostname)inner=true;else s=r.hostname;}catch(e){}
if(!inner)s=q.get('utm_source')||q.get('ref')||s||(q.get('fbclid')?'facebook.com':'')||(q.get('gclid')?'google.com':'');
var tz='';try{tz=Intl.DateTimeFormat().resolvedOptions().timeZone||'';}catch(e){}
var j=JSON.stringify({kind:'visit',source:s,inner:inner,mobile:matchMedia('(pointer: coarse)').matches,page:location.pathname,tz:tz});
if(!navigator.sendBeacon||!navigator.sendBeacon('/api/event',new Blob([j],{type:'application/json'})))
fetch('/api/event',{method:'POST',body:j,headers:{'Content-Type':'application/json'},keepalive:true}).catch(function(){});
}catch(e){}})();</script>"""
_NO_TRACK_PATHS = ("/api/", "/admin", "/go", "/img", "/app/", "/bot", "/health")


_PLAIN_SENT = [0]  # bytes of pages sent unpacked since the start (_PlainCount)


class _PlainCount:
    """Counts the text sent without compression: Render's edge packs it to about a fifth on its way out and bills that
    (a 333 KB /brands page leaves as 65 KB), while this container's own count has all of it (billed_mb)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] == "/health":
            return await self.app(scope, receive, send)
        plain = False

        async def counted(message):
            nonlocal plain
            if message["type"] == "http.response.start":
                h = {k.lower(): v for k, v in message.get("headers") or []}
                plain = b"content-encoding" not in h and bool(
                    re.match(rb"text/(?!event-stream)|application/(?:json|javascript|xml)", h.get(b"content-type", b"")))
            elif plain:
                _PLAIN_SENT[0] += len(message.get("body") or b"")
            await send(message)
        await self.app(scope, receive, counted)


app.add_middleware(_PlainCount)


class _LightAnswers:
    """Who needs only a part of a page gets only that part.
    - HEAD ("is this link alive?"): the page's status and headers. It was a 405, so a link checker asked for the whole
      page after each one (2027-01-01 16:27 UTC: 1,260 pages, 53 MB in 20 minutes).
    - A link's preview (Facebook, WhatsApp...): the page's <head>, where its title, text and picture are. They fetch
      without compression: each share of /deals sent 2.1 MB (2027-01-01 13:50 UTC: 50 MB in an hour)."""
    NEVER = ("/health", "/api/", "/go", "/img", "/admin", "/app/", "/bot")  # (/go counts a click)

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("GET", "HEAD"):
            return await self.app(scope, receive, send)
        if scope["path"] == "/health":  # Render restarts a server that takes over 5 s: answered before everything else
            body = b'{"ok":true}'
            await send({"type": "http.response.start", "status": 200, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            return await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})
        if scope["path"].startswith(self.NEVER):
            return await self.app(scope, receive, send)
        head_only = scope["method"] == "HEAD"
        agent_name = next((v for k, v in scope["headers"] if k == b"user-agent"), b"").decode("latin-1")
        if not head_only and not LINK_PREVIEW_AGENT.search(agent_name):
            return await self.app(scope, receive, send)
        start, body, cut = None, b"", False

        async def part(message):
            nonlocal start, body, cut
            if message["type"] == "http.response.start":
                start = message
                html = any(k.lower() == b"content-type" and v.startswith(b"text/html") for k, v in message["headers"])
                cut = html and message["status"] == 200 and not head_only
                if not cut:
                    await send(message)
            elif head_only:
                if not message.get("more_body"):
                    await send({"type": "http.response.body", "body": b""})
            elif not cut:
                await send(message)
            else:
                body += message.get("body") or b""
                if message.get("more_body"):
                    return
                at = body.find(b"</head>")
                if at != -1:
                    body = body[:at] + b"</head><body></body></html>"
                keep = [(k, v) for k, v in start["headers"] if k.lower() != b"content-length"]
                await send({**start, "headers": [*keep, (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
        await self.app({**scope, "method": "GET"} if head_only else scope, receive, part)


# One address walking the filter pages (every brand, kind and size: ~65 KB each, thousands of them) is asked to slow
# down whatever it calls itself; nobody opens this many by hand. Search engines are left to their own pace.
FILTER_PAGES_AN_HOUR = 150
_FILTER_PAGES: dict = {"hour": 0}


def _walks_filters(request: Request) -> bool:
    if not (request.url.query and request.url.path in SAVING_CRAWL_PATHS) or request.method != "GET" \
            or SEARCH_ENGINE_AGENT.search(request.headers.get("user-agent", "")):
        return False
    # (Cloudflare, in front of Render, names the visitor; the forwarded list may end with its own shared address)
    hour, who = time.time() // 3600, request.headers.get("cf-connecting-ip") or client_id(request)
    if _FILTER_PAGES["hour"] != hour:
        _FILTER_PAGES.clear()
        _FILTER_PAGES["hour"] = hour
    _FILTER_PAGES[who] = _FILTER_PAGES.get(who, 0) + 1
    if _FILTER_PAGES[who] == FILTER_PAGES_AN_HOUR + 1:
        log.info("traffic: one address opened %d filter pages this hour (%s): the rest wait", FILTER_PAGES_AN_HOUR,
                 request.headers.get("user-agent", "")[:80])
    return _FILTER_PAGES[who] > FILTER_PAGES_AN_HOUR


@app.middleware("http")
async def _crawlers_later(request: Request, call_next):
    """While traffic is saved: a crawler on the filter pages is told to come back later (503 + Retry-After, which search
    engines read as "try again", not as a removed page). When the month is nearly used up (level 2), on every page: search
    engines still get some (_search_engine_turn). People, the phone app, our own jobs and link previews are served."""
    level, path = saving_traffic(), request.url.path
    if _walks_filters(request):
        return Response("", status_code=429, headers={"Retry-After": "3600", "Cache-Control": "no-store"})
    if (level and is_bot(request) and not path.startswith(SAVING_ALWAYS)
            and not LINK_PREVIEW_AGENT.search(request.headers.get("user-agent", ""))
            and ((request.url.query and path in SAVING_CRAWL_PATHS) if level == 1 else not _search_engine_turn(request))):
        return Response("", status_code=503, headers={"Retry-After": "86400", "Cache-Control": "no-store"})
    return await call_next(request)


@app.middleware("http")
async def _count_page_views(request: Request, call_next):
    """Adds TRACK_JS to every HTML page the site serves (the shell pages, /deals, /p, /prices, /brands, /coupons,
    /about...), so /admin sees each page a person opens and where they came from, not only the chat page."""
    response = await call_next(request)
    if (request.method != "GET" or response.status_code != 200 or request.url.path.startswith(_NO_TRACK_PATHS)
            or not response.headers.get("content-type", "").startswith("text/html")):
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    at = body.rfind(b"</body>")
    script = TRACK_JS.encode()
    body = body[:at] + script + body[at:] if at >= 0 else body + script
    headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
    return Response(body, status_code=response.status_code, headers=headers, background=response.background)


app.add_middleware(_LightAnswers)  # (the outermost: what the others add to a page is cut too)


# ---------- the owner's /admin page (app/admin.py): off unless ADMIN_PASSWORD is set ----------
NO_INDEX = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer"}


@app.get("/admin")
def admin_page():
    if not admin.enabled():
        raise HTTPException(404)
    return FileResponse(ROOT / "static" / "admin.html", headers=NO_INDEX)


class AdminLogin(BaseModel):
    password: str = Field(min_length=1, max_length=200)


@app.post("/api/admin/login")
def admin_login(body: AdminLogin, request: Request, response: Response):
    if not admin.enabled():
        raise HTTPException(404)
    client = client_id(request)
    if admin.locked(client):
        raise HTTPException(429, "too many wrong passwords, try again in an hour")
    if not admin.check(body.password, client):
        log.warning("admin: wrong password")
        raise HTTPException(401, "wrong password")
    response.set_cookie(admin.COOKIE, admin.make_cookie(), max_age=admin.ADMIN_DAYS * 86400, httponly=True,
                        samesite="strict", secure=_secure(request))
    _mark_owner_device(request, response, True)
    return {"ok": True}


OWNER_DEVICE_DAYS = 400  # a device the owner signed in to /admin on stays out of the numbers this long (after logout too)


def _mark_owner_device(request: Request, response: Response, mine: bool) -> None:
    """The owner's device isn't counted: from now on (a cookie that outlives the admin sign-in) and back to its first
    visit (its visitor number goes on the hidden list, so its old visits leave the numbers too)."""
    vid = visitor_id(request)
    if mine:
        response.set_cookie(NOT_COUNTED_COOKIE, "1", max_age=OWNER_DEVICE_DAYS * 86400, samesite="lax",
                            secure=_secure(request))
    else:
        response.delete_cookie(NOT_COUNTED_COOKIE)
    if not vid.startswith("v"):
        return
    try:
        if mine:
            db.hide_visitor(vid, "جهازي (" + (browser_of(request.headers.get("user-agent", "")) or "دخلت منه الأدمن") + ")")
        else:
            db.unhide_visitor(vid)
    except Exception:
        log.exception("admin: owner device not saved")


@app.post("/api/admin/logout")
def admin_logout(response: Response):
    response.delete_cookie(admin.COOKIE)  # (the device stays out of the numbers: NOT_COUNTED_COOKIE is kept)
    return {"ok": True}


def _need_admin(request: Request) -> None:
    if not admin.is_admin(request.cookies.get(admin.COOKIE)):
        raise HTTPException(401, "sign in")


def _period(days: int, since: float | None, until: float | None) -> tuple[float, float]:
    now = time.time()
    until = min(until, now) if until else now
    since = since if since is not None else now - days * 86400
    oldest = now - db.EVENTS_DAYS * 86400
    since = max(oldest, min(since, until - 60))
    return since, until


@app.get("/api/admin/stats")
async def admin_stats(request: Request, days: int = Query(7, ge=1, le=db.EVENTS_DAYS),
                      tz: int = Query(0, ge=-840, le=840), since: float | None = Query(None, ge=0),
                      until: float | None = Query(None, ge=0), auto: bool = False, egypt: bool = False):
    """Visitors, chat messages, searches and store clicks of a period (since..until in Unix seconds, or the last
    `days` days). tz = the viewer's offset from UTC in minutes (the page sends it), so the days start at the owner's
    midnight. Real visitors only (db.real_clients) unless auto. The free quotas and jobs are /api/admin/health."""
    _need_admin(request)
    since, until = _period(days, since, until)
    try:
        stats = await asyncio.to_thread(db.usage_stats, days, tz, since=since, until=until, auto=auto, egypt=egypt)
    except Exception:
        log.exception("admin stats failed")
        raise HTTPException(503, "database unavailable")
    for row in stats.get("stores", []):  # which stores can pay us for these clicks (AFFILIATE_TAGS)
        row["affiliate"] = affiliate.store_has_code(row.get("store") or "")
    stats["affiliate_on"] = bool(affiliate.rules())  # no code at all: every click earns nothing
    stats["this_device_hidden"] = request.cookies.get(NOT_COUNTED_COOKIE) == "1"
    return JSONResponse(stats, headers=NO_INDEX)


@app.get("/api/admin/health")
async def admin_health(request: Request):
    """The server side of /admin, apart from the visitor numbers (it asks the search services over the network, so
    it isn't fetched again on every change of period): today's free quotas per model and per web search service,
    the scheduled jobs, and how many more shopper searches today's quotas can carry."""
    _need_admin(request)
    out: dict = {}
    try:  # today's free-quota use per model (llm.DAILY_LIMITS), with each one's free daily limit
        out["llm_today"] = await asyncio.to_thread(agent.llm.today_report)
        out["llm_background_share"] = agent.llm.BACKGROUND_SHARE
        out["llm_limits"] = await asyncio.to_thread(agent.llm.quota_report)
    except Exception:
        log.exception("admin: LLM use today failed")
    try:  # this month's searches per web search service, as the service says where it can, else our count
        live = await websearch.provider_usage()
        out["search_limits"] = await asyncio.to_thread(websearch.quota_report, live)
    except Exception:
        log.exception("admin: search use failed")
    try:  # when each scheduled job last ran, and which are late
        out["jobs"] = await asyncio.to_thread(job_freshness)
        out["clock"] = dict(_CLOCK)
        out["server"] = server_state()  # memory, uptime and MB sent/received since the start (net_mb)
    except Exception:
        log.exception("admin: scheduled jobs failed")
    try:  # how many more shopper searches today's free quotas can carry (the lowest of the models and web search)
        month0 = calendar.timegm(time.strptime(time.strftime("%Y-%m-01", time.gmtime()), "%Y-%m-%d"))
        web_per = await asyncio.to_thread(_web_per_search, month0)
        by_action = await asyncio.to_thread(db.llm_by_action, time.time() - 7 * 86400)
        out["capacity"] = admin.capacity(out.get("llm_limits") or [], out.get("search_limits") or [],
                                         by_action, web_per)
    except Exception:
        log.exception("admin: searches left failed")
    return JSONResponse(out, headers=NO_INDEX)


@app.get("/api/admin/visitors")
async def admin_visitors(request: Request, days: int = Query(7, ge=1, le=db.EVENTS_DAYS),
                         since: float | None = Query(None, ge=0), until: float | None = Query(None, ge=0),
                         auto: bool = False, egypt: bool = False):
    """Each visitor of the period: where they came from, on what, what they did (newest first)."""
    _need_admin(request)
    since, until = _period(days, since, until)
    try:
        got = await asyncio.to_thread(db.visitors, since, until, auto, egypt)
    except Exception:
        log.exception("admin visitors failed")
        raise HTTPException(503, "database unavailable")
    return JSONResponse(got, headers=NO_INDEX)


@app.get("/api/admin/visitor")
async def admin_visitor(request: Request, client: str = Query(..., min_length=1, max_length=40)):
    """One visitor's whole path over the kept days: every page, message and store link, oldest first."""
    _need_admin(request)
    try:
        got = await asyncio.to_thread(db.visitor_events, client, time.time() - db.EVENTS_DAYS * 86400)
    except Exception:
        log.exception("admin visitor failed")
        raise HTTPException(503, "database unavailable")
    account = await _db(db.visitor_names, default={})
    return JSONResponse({"client": client, "events": got, "account": (account or {}).get(client)}, headers=NO_INDEX)


class HideVisitor(BaseModel):
    client: str = Field(min_length=1, max_length=40)
    label: str = Field("", max_length=80)
    hide: bool = True


@app.post("/api/admin/hide")
def admin_hide(body: HideVisitor, request: Request):
    """Takes a visitor out of the numbers (the owner's phone, a friend, an outside checker), or puts them back."""
    _need_admin(request)
    if body.hide:
        db.hide_visitor(body.client, body.label.strip() or "مستبعد")
    else:
        db.unhide_visitor(body.client)
    return {"ok": True}


class OwnerDevice(BaseModel):
    mine: bool = True


@app.post("/api/admin/device")
def admin_device(body: OwnerDevice, request: Request, response: Response):
    """"الجهاز ده بتاعي": this browser stops being counted (or starts again)."""
    _need_admin(request)
    _mark_owner_device(request, response, body.mine)
    return {"ok": True, "mine": body.mine}


@app.get("/api/admin/traffic")
async def admin_traffic(request: Request, months: int = Query(6, ge=1, le=7), tz: int = Query(0, ge=-840, le=840)):
    """Traffic proof for affiliate applications: per month visitors, searches and store links opened (db.traffic_report),
    and which stores have our code (AFFILIATE_TAGS) and which open straight (Amazon)."""
    if not admin.is_admin(request.cookies.get(admin.COOKIE)):
        raise HTTPException(401, "sign in")
    try:
        report = await asyncio.to_thread(db.traffic_report, months, tz)
    except Exception:
        log.exception("admin traffic report failed")
        raise HTTPException(503, "database unavailable")
    report["affiliate"] = sorted(affiliate.rules())
    report["affiliate_direct"] = affiliate.direct_domains()
    report["site"] = f"https://{_home_host()}" if _home_host() else _site(request)
    return JSONResponse(report, headers=NO_INDEX)


def _web_per_search(month_start: float) -> float | None:
    """Web searches per shopper search this month (our own counts of both), None before there's enough to tell."""
    n = db.count_searches(month_start)
    return websearch.month_searches() / n if n >= 5 else None


# A scheduled job is late once its last run is this many hours old: its schedule plus the delay GitHub often adds
# (runs started up to ~8 h late, live 2026-12-01). Late jobs show in red on /admin.
JOB_ENDPOINTS = {"prices": ("scrape",), "deals": ("deals", "deals-refresh"), "pages": ("pages",),
                 "watches": ("check-watches",)}
JOBS_LATE_HOURS = {"prices": 20, "deals": 2 * deals.REFRESH_HOURS, "pages": pages.SHOW_HOURS, "watches": 14}


def job_freshness(now: float | None = None) -> list[dict]:
    """The owner's /admin page: when the price list, the deals list, the product pages and the followed prices were
    last updated, and whether that's later than it should be."""
    now = now or time.time()
    mk = market.current().code
    runs = db.last_job_runs(mk)
    beats = db.job_beats()
    saved = db.cached_search(db.cache_key(deals.KEY, mk), 365 * 86400) or {}
    runs["deals"] = saved.get("checked_at")
    out = []
    for job in ("prices", "deals", "pages", "watches"):
        at = runs.get(job)
        if job == "watches" and not at and "check-watches" not in beats:
            continue  # nobody follows a price yet
        late = JOBS_LATE_HOURS[job]
        mine = [beats[e] for e in JOB_ENDPOINTS[job] if e in beats]
        ran = max((b["start"] or 0 for b in mine), default=0) or None   # GitHub's workflow really started it
        ok = max((b["ok"] or 0 for b in mine), default=0) or None
        failed = max((b["failed"] or 0 for b in mine), default=0) or None
        # late = the data itself is old: the server's own clock runs overdue jobs too, so GitHub's heartbeat only
        # tells whether that second way in still works
        out.append({"job": job, "last": at, "ran": ran, "ok": ok, "failed": bool(failed and failed >= (ok or 0)),
                    "late_after_hours": late, "late": not at or now - at > late * 3600})
    return out


# The server's own clock. GitHub's scheduled jobs run hours late or not at all (live 2026-11-30..12-08: "every 2 hours"
# ran 2-3 times a day, the 05:23 price list run started as late as 23:20), so the deals list, the product pages and the
# followed prices went stale for half a day. While the server is up it looks every CLOCK_EVERY minutes at when each job
# last left its mark (db.last_job_runs: whoever ran it, GitHub or this clock) and runs the one that is overdue, one at a
# time. GitHub's jobs stay as a second way in. On Render's free plan the server sleeps after 15 quiet minutes, so the
# clock also asks the site's own address for /health each round (one free web service up all month is ~744 of its
# 750 free hours); KEEP_AWAKE=0 turns that off, CLOCK=0 the whole clock.
CLOCK_EVERY = 10 * 60
CLOCK_FIRST = 3 * 60            # after a start: the saved state loads and the first visitors are served first
CLOCK_DUE_HOURS = {"prices": 13, "deals": deals.REFRESH_HOURS, "pages": 2.5, "watches": 6, "storesearch": 24}
CLOCK_RUNNING_HOURS = 2         # a job started this recently (by GitHub or the clock) is left to finish
# the price list's stores, read the way scrape-prices.yml reads them: the two big ones alone, the small ones together
CLOCK_STORE_GROUPS = (["amazon.eg"], ["jumia.com.eg"], None)
_JOB_STARTED: dict[str, float] = {}
_CLOCK = {"on": False, "rounds": 0, "last_job": None, "last_at": None, "last_error": None, "awake_ping": None}


# The free plan's 5 GB of outgoing traffic a month: at 100% Render stops the site until the 1st (it did, 2026-12-31
# 12:41 UTC). The server counts what it sent this month (_traffic_watch) and saves by itself: level 1 when the month runs
# ahead of an even pace (jobs less often, crawlers later on the filter pages: ~60 KB each, hundreds a day), level 2 when
# what is left no longer covers the days left (no price list, crawlers later everywhere). Both end by themselves.
TRAFFIC_MONTH_MB = 5000      # (5,120; the count itself runs ~100 low: what a restart loses, and 1 January's first hours)
TRAFFIC_SPARE_MB = 220       # never planned for: a busy last day
TRAFFIC_HEAD_START_MB = 300  # a busy first day is no reason to save
TRAFFIC_HARD_DAY_MB = 75     # what a day still takes at level 1-2 (measured 28-30 December: 68-90)
TRAFFIC_EVERY = 5 * 60
TRAFFIC_KEY = "traffic_sent:"  # + the month (UTC): a row in settings
_TRAFFIC: dict = {"level": 0, "mb": 0.0, "month": "", "seen": 0.0, "hard_until": 0.0}
SAVING_DUE_HOURS = {1: {"prices": 27, "deals": 14, "pages": 5, "watches": 10, "storesearch": 24 * 7},
                    2: {"prices": 24 * 7, "deals": 14, "pages": 5, "watches": 10, "storesearch": 24 * 7}}
SAVING_CRAWL_PATHS = ("/brands", "/en/brands", "/compare", "/deals", "/en/deals")
# never put off: the health check, our own jobs and the phone app (their agents look like tools), robots.txt, pictures
SAVING_ALWAYS = ("/health", "/api/", "/robots.txt", "/img", "/go", "/app/", "/bot", "/google", "/logo", "/favicon",
                 "/.well-known")
LINK_PREVIEW_AGENT = re.compile(r"(?i)facebookexternalhit|whatsapp|twitterbot|telegrambot|linkedinbot|slackbot|discordbot")


# Google drops an address that answers 503 "for multiple days" and asks for 1-2 days at most, and the saving lasts longer:
# the search engines people find us on get the light pages (~20-55 KB), up to a number an hour, the heavy ones once a day
SEARCH_ENGINE_AGENT = re.compile(r"(?i)googlebot|google-inspectiontool|bingbot")
SAVING_ENGINE_PAGES = 20     # an hour, all of them together (~0.4 MB)
SAVING_HEAVY_PAGES = ("/deals", "/en/deals", "/brands", "/en/brands")
_ENGINE_SERVED: dict = {"hour": 0, "pages": 0, "heavy": {}}


def _search_engine_turn(request: Request) -> bool:
    """While traffic is saved: whether this search engine's visit gets the page now (else 503, later)."""
    if not SEARCH_ENGINE_AGENT.search(request.headers.get("user-agent", "")):
        return False
    path = request.url.path
    if path == "/sitemap.xml":
        return True
    if request.url.query:
        return False  # (the filter pages, and links with a search in them)
    now, got = time.time(), _ENGINE_SERVED
    if path in SAVING_HEAVY_PAGES and now - got["heavy"].get(path, 0) < 24 * 3600:
        return False
    if got["hour"] != now // 3600:
        got.update(hour=now // 3600, pages=0)
    if got["pages"] >= SAVING_ENGINE_PAGES:
        return False
    got["pages"] += 1
    if path in SAVING_HEAVY_PAGES:
        got["heavy"][path] = now
    return True


def saving_traffic() -> int:
    """0 = a normal day, 1 = saving, 2 = the month's traffic is nearly used up."""
    return _TRAFFIC["level"]


def traffic_level(mb: float, now: float, level: int = 0) -> int:
    """How much to save after `mb` sent this month; `level` is the one in use (it ends a little below where it began,
    so it doesn't go on and off)."""
    t = time.gmtime(now)
    days = calendar.monthrange(t.tm_year, t.tm_mon)[1]
    gone = t.tm_mday - 1 + (t.tm_hour + t.tm_min / 60) / 24
    if TRAFFIC_MONTH_MB - mb < TRAFFIC_HARD_DAY_MB * (days - gone) + (40 if level == 2 else 0):
        return 2
    pace = TRAFFIC_HEAD_START_MB + (TRAFFIC_MONTH_MB - TRAFFIC_SPARE_MB - TRAFFIC_HEAD_START_MB) * gone / days
    return int(mb > pace - (60 if level else 0))


def billed_mb() -> float:
    """About what Render counts of this server's sent MB since it started. The container's own number is higher: the
    pages before the edge packs them (_PlainCount: to a fifth, but some visitors take them unpacked, so 0.3 on average),
    the health checks and the acknowledgements of what it downloads aren't billed. Fitted to Render's graph of
    1 January 07:10 - 2 January 07:00 UTC: 196 MB billed of 527 sent."""
    net = net_mb()
    up = (time.monotonic() - _STARTED) / 3600
    return max(0.0, net.get("net_out_mb", 0) - 0.02 * net.get("net_in_mb", 0) - 0.3 * up - 0.7 * _PLAIN_SENT[0] / 1e6)


def _count_traffic(now: float | None = None) -> None:
    """Adds what was sent since the last look to this month's total, saves it, and sets the level."""
    now = now or time.time()
    month, sent, got = time.strftime("%Y-%m", time.gmtime(now)), billed_mb(), _TRAFFIC
    if got["month"] != month:  # a start of the server, or of a month
        saved = (db.get_setting(TRAFFIC_KEY + month) or {}).get("mb", 0.0)  # (raises when the database is away: next time)
        got.update(month=month, mb=saved)
    got["mb"] += max(0.0, sent - got["seen"])
    got["seen"] = max(sent, got["seen"])
    level = traffic_level(got["mb"], now, got["level"])
    if level != got["level"]:
        log.warning("traffic: %.0f MB sent this month, saving level %d (was %d)", got["mb"], level, got["level"])
    if level == 2:
        got["hard_until"] = now
    got["level"] = level
    db.set_setting(TRAFFIC_KEY + month, {"mb": round(got["mb"], 1), "level": level})


async def _traffic_watch() -> None:
    while True:
        try:
            await asyncio.to_thread(_count_traffic)
        except Exception as e:
            log.warning("traffic: not counted this time: %s", type(e).__name__)
        await asyncio.sleep(TRAFFIC_EVERY)


def _saving_windows() -> None:
    """The price list isn't read at level 2, so its last reading is used for longer. Every offer is still opened on
    its store page before it's shown: these rows only say where to look."""
    # (and until the first normal run has read the list again)
    saving = saving_traffic() == 2 or time.time() - _TRAFFIC["hard_until"] < 6 * 3600
    catalog.FRESH_HOURS, pages.LIST_HOURS = (120, 120) if saving else (36, 40)


def _due_hours(job: str) -> float:
    return SAVING_DUE_HOURS.get(saving_traffic(), CLOCK_DUE_HOURS)[job]


async def _skip_to_save(job: str) -> dict | None:
    """While traffic is saved, GitHub's run of a job is skipped when the job last ran a short while ago (its schedule
    there is for normal days). The price list (~18 MB a run) is read by the morning run only, at level 2 not at all."""
    level = saving_traffic()
    if not level:
        return None
    if job == "prices":
        if level == 1 and time.gmtime().tm_hour < 15:
            return None
    else:
        runs = await _db(db.last_job_runs, market.current().code, default={}) or {}
        if time.time() - (runs.get(job) or 0) > (_due_hours(job) - 1) * 3600:
            return None
    log.info("%s: skipped, saving this month's traffic", job)
    return {"skipped": "saving this month's outgoing traffic"}


def _started(job: str) -> None:
    _JOB_STARTED[job] = time.time()


def clock_due(runs: dict, now: float | None = None) -> list[str]:
    """The jobs that are overdue, most important first (the price list feeds the deals and the pages)."""
    now = now or time.time()
    out = []
    for job in ("prices", "stores", "deals", "pages", "watches", "storesearch"):
        if now - _JOB_STARTED.get(job, 0) < CLOCK_RUNNING_HOURS * 3600:
            continue
        if job == "stores":  # a store that refused its last price-list run ("come back later"), due to be asked again
            if catalog.retry_due(now) and "prices" not in out:
                out.append(job)
            continue
        if job == "storesearch" and job not in runs:
            continue  # (asked only where its last run was looked up: _clock_round)
        at = runs.get(job)
        if job == "watches" and not at:
            continue  # nobody follows a price yet
        if not at or now - at > _due_hours(job) * 3600:
            out.append(job)
    return out


async def _clock_prices() -> None:
    """What scrape-prices.yml does: every store's category pages, the new titles read, the deals list, the product
    pages, the coupons and the followed prices."""
    _started("prices")
    small = [d for d in catalog.STORES if not any(d in g for g in CLOCK_STORE_GROUPS if g)]
    for group in CLOCK_STORE_GROUPS:
        report = await catalog.scrape(group or small)
        log.info("clock: price list %s: %d products", ",".join(group or small)[:60],
                 sum(r["products"] for r in report.values()))
        await asyncio.to_thread(give_back_memory)
    token = agent.llm.background()
    try:
        await catalog.understand(catalog.UNDERSTAND_MAX)
    finally:
        agent.llm.background_end(token)
    await _build_deals()
    await _clock_pages()
    token = agent.llm.background()
    try:
        await coupons.refresh()
    finally:
        agent.llm.background_end(token)


async def _clock_stores() -> None:
    """The stores that refused the last price-list run read again (Amazon refuses the server in waves, live
    2026-12-10), so their offers don't age out of the price list until the next twice-a-day run."""
    _started("stores")
    try:
        for d in catalog.retry_due():
            report = await catalog.scrape([d])
            log.info("clock: price list %s again: %d products", d, sum(r["products"] for r in report.values()))
            await asyncio.to_thread(give_back_memory)
    finally:
        _JOB_STARTED.pop("stores", None)  # (its own wait is catalog.RETRY_HOURS, not CLOCK_RUNNING_HOURS)


async def _clock_pages() -> None:
    _started("pages")
    token = agent.llm.background()
    try:
        await pages.build(pages.MAX_PAGES)
    finally:
        agent.llm.background_end(token)
        await asyncio.to_thread(give_back_memory)
    await _tell_search_engines()


async def _clock_watches() -> None:
    if _WATCH_BUSY.locked():
        return
    _started("watches")
    async with _WATCH_BUSY:
        await _check_watches(30, False)


async def _clock_deals() -> None:
    if not deals._BUSY.locked():
        await _refresh_deals()


async def _clock_storesearch() -> None:
    """The smaller stores' own search pages found (app/storesearch.py): once a day, a few stores, waiting for
    shoppers' searches."""
    _started("storesearch")
    token = agent.llm.background()
    try:
        await storesearch.discover_due()
    finally:
        agent.llm.background_end(token)
        await asyncio.to_thread(give_back_memory)


_CLOCK_JOBS = {"prices": _clock_prices, "stores": _clock_stores, "deals": _clock_deals, "pages": _clock_pages,
               "watches": _clock_watches, "storesearch": _clock_storesearch}


async def _clock_round() -> str | None:
    """One look at the jobs: runs the first overdue one (the next round runs the next). Returns its name."""
    runs = await asyncio.to_thread(db.last_job_runs, market.current().code)
    saved = await asyncio.to_thread(db.cached_search, db.cache_key(deals.KEY, market.current().code), 365 * 86400)
    runs["deals"] = (saved or {}).get("checked_at")
    runs["storesearch"] = await asyncio.to_thread(storesearch.last_run)
    due = clock_due(runs)
    if not due:
        return None
    job, t = due[0], time.monotonic()
    net0 = net_mb()
    _CLOCK.update(last_job=job, last_at=time.time())
    # its start and end are saved: a job that dies with the server (killed while it ran) is known after the restart
    await _db(db.add_event, "job", "clock", action=CLOCK_MARK + job, detail="start")
    try:
        await _CLOCK_JOBS[job]()
        net1 = net_mb()
        log.info("clock: %s done in %.0f s, sent %.1f MB, received %.1f MB %s", job, time.monotonic() - t,
                 net1.get("net_out_mb", 0) - net0.get("net_out_mb", 0),
                 net1.get("net_in_mb", 0) - net0.get("net_in_mb", 0), server_state())
        _CLOCK["last_error"] = None
        await _db(db.add_event, "job", "clock", action=CLOCK_MARK + job, detail="ok")
    except Exception as e:
        log.exception("clock: %s failed", job)
        _CLOCK["last_error"] = f"{job}: {type(e).__name__}: {e}"[:300]
        await _db(db.add_event, "job", "clock", action=CLOCK_MARK + job, detail="failed")
    return job


CLOCK_MARK = "clock-"  # the clock's own marks in the events table (GitHub's are the endpoints' names)


def died_with_server(beats: dict, now: float | None = None) -> dict[str, float]:
    """The clock's jobs that started and never ended, recently: the server stopped while they ran (live 2026-12-12/13:
    the price pages job froze the server, Render killed it, and the restarted clock ran the same overdue job again 3
    minutes later, about once an hour all night). {job: when it started}: such a job waits CLOCK_RUNNING_HOURS from
    that start, like a job still running, so one bad job can't keep the site down."""
    now = now or time.time()
    out = {}
    for job in _CLOCK_JOBS:
        b = beats.get(CLOCK_MARK + job) or {}
        start = b.get("start")
        if start and now - start < CLOCK_RUNNING_HOURS * 3600 and start > max(b.get("ok") or 0, b.get("failed") or 0):
            out[job] = start
    return out


async def _keep_awake(client: httpx.AsyncClient) -> None:
    site = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    if not site or os.getenv("KEEP_AWAKE", "1") == "0":
        return
    try:
        r = await client.get(site + "/health", timeout=20)
        _CLOCK["awake_ping"] = r.status_code
    except Exception as e:
        _CLOCK["awake_ping"] = type(e).__name__


MEMORY_REPORT_ROUNDS = 3  # every ~30 minutes: what is kept, and what freed memory went back to the system


def _memory_report() -> None:
    """The memory climbed for hours after each start until a search ended it (2026-12-27): this line says whether it
    was kept by something here (the caches named) or freed and not given back (what the trim returned)."""
    before = rss_mb()
    trim_memory()
    log.info("memory report: %.0f MB, %.0f after a trim, up %d min, kept: %s; traffic this month %.0f MB, level %d", before,
             rss_mb(), (time.monotonic() - _STARTED) / 60, biggest_kept(), _TRAFFIC["mb"], _TRAFFIC["level"])


async def _clock() -> None:
    _CLOCK["on"] = True
    await asyncio.sleep(CLOCK_FIRST)
    for job, start in (died_with_server(await _db(db.job_beats, default={}) or {})).items():
        _JOB_STARTED[job] = max(_JOB_STARTED.get(job, 0), start)
        log.warning("clock: %s was running when the server stopped: tried again %d h after that start", job,
                    CLOCK_RUNNING_HOURS)
    async with httpx.AsyncClient() as client:
        while True:
            _saving_windows()
            await _keep_awake(client)
            try:
                await _clock_round()
            except Exception:
                log.exception("clock round failed")
            _CLOCK["rounds"] += 1
            if _CLOCK["rounds"] % MEMORY_REPORT_ROUNDS == 0:
                await asyncio.to_thread(_memory_report)
            await _keep_awake(client)  # a long job ran: the site's own address is asked again right away
            await asyncio.sleep(CLOCK_EVERY)


async def _shelf_watch() -> None:
    """The small stores' price lists (app/shelf.py): the newest file taken at the start, then looked for every two hours."""
    while True:
        await asyncio.to_thread(shelf.refresh, True)
        await asyncio.sleep(shelf.CHECK_EVERY if shelf.ready() else 180)  # (none yet, or caught while it was replaced)


def clock_wanted() -> bool:
    """On the live server (Render sets RENDER), unless CLOCK=0; anywhere else only with CLOCK=1."""
    flag = os.getenv("CLOCK", "")
    return flag == "1" or (flag != "0" and bool(os.getenv("RENDER")))


class CouponIn(BaseModel):
    store: str = Field(min_length=3, max_length=120)          # the store's domain or any page of it
    code: str = Field("", max_length=60)                      # '' = the link gives the discount by itself
    title: str = Field(min_length=3, max_length=200)
    link: str = Field(min_length=10, max_length=1000)
    where: str = Field(min_length=2, max_length=80)           # where the code came from: "ArabClicks", "صفحة نون"
    expires: str = Field("", max_length=10)                   # YYYY-MM-DD, last day it works (Cairo)


@app.get("/api/admin/coupons")
def admin_coupons(request: Request):
    _need_admin(request)
    return JSONResponse({"coupons": db.all_coupons(market.current().code), "now": time.time()}, headers=NO_INDEX)


@app.post("/api/admin/coupons")
def admin_add_coupon(body: CouponIn, request: Request):
    """The owner adds a code from a legitimate source (a network's offer, the store's own page)."""
    _need_admin(request)
    store = coupons.domain_of(body.store)
    if "." not in store:
        raise HTTPException(400, "store: write its address, like noon.com")
    if not body.link.startswith("https://") or not urlparse(body.link).hostname:
        raise HTTPException(400, "link must start with https://")
    ends = None
    if body.expires:
        try:
            day = time.strptime(body.expires, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "expires: YYYY-MM-DD")
        ends = calendar.timegm(day) + 86400 - 2 * 3600  # end of that day in Cairo (UTC+2)
        if ends <= time.time():
            raise HTTPException(400, "that date has passed")
    db.add_coupon(market.current().code, store, body.code.strip(), " ".join(body.title.split()), body.link.strip(),
                  "owner:" + " ".join(body.where.split()), ends)
    return {"ok": True}


@app.delete("/api/admin/coupons/{coupon_id}")
def admin_delete_coupon(coupon_id: int, request: Request):
    _need_admin(request)
    if not db.delete_coupon(coupon_id):
        raise HTTPException(404)
    return {"ok": True}


class IdeaIn(BaseModel):
    """/admin's search-box ideas: hide / unhide / edit (reword) / add / remove (an added one) / reset (undo an edit)
    / refresh (make new ones now)."""
    action: str = Field(pattern="^(hide|unhide|edit|reset|add|remove|refresh)$")
    ar: str = Field("", max_length=120)        # the idea it's about (its original wording)
    new_ar: str = Field("", max_length=120)
    new_en: str = Field("", max_length=120)


def _ideas_view(mk: str) -> dict:
    return {"ideas": trending.all_ideas(mk), "made_at": (trending._stored(mk) or {}).get("at"),
            "making": mk in trending._running, "shown": trending.SHOWN}


@app.get("/api/admin/ideas")
def admin_ideas(request: Request):
    _need_admin(request)
    return JSONResponse(_ideas_view(market.current().code), headers=NO_INDEX)


@app.post("/api/admin/ideas")
async def admin_idea(body: IdeaIn, request: Request):
    """mahdy 2026-12-22: the owner removes an idea under the search box or rewords it (site and app both show them)."""
    _need_admin(request)
    mk = market.current().code
    if body.action == "refresh":
        trending.refresh_now(mk)
        return await asyncio.to_thread(_ideas_view, mk)
    ar, new_ar, new_en = (" ".join(x.split()) for x in (body.ar, body.new_ar, body.new_en))
    if body.action in ("edit", "add") and not 2 <= len(new_ar) <= trending.MAX_LEN:
        raise HTTPException(400, f"اكتب الاقتراح (من حرفين لـ {trending.MAX_LEN} حرف)")
    if body.action in ("edit", "add") and not new_en:  # left empty: translated, so the English page shows it too
        new_en = await trending.to_english(new_ar)
    rules = await asyncio.to_thread(trending.overrides, mk)
    rules = {"hidden": list(rules["hidden"]), "edits": dict(rules["edits"]), "added": list(rules["added"])}
    if body.action == "hide" and ar not in rules["hidden"]:
        rules["hidden"] = (rules["hidden"] + [ar])[-200:]
    elif body.action == "unhide":
        rules["hidden"] = [h for h in rules["hidden"] if h != ar]
    elif body.action == "edit":
        if any(a["ar"] == ar for a in rules["added"]):  # one of the owner's own: reworded in place
            rules["added"] = [{"ar": new_ar, "en": new_en} if a["ar"] == ar else a for a in rules["added"]]
        else:
            rules["edits"][ar] = {"ar": new_ar, "en": new_en}
    elif body.action == "reset":
        rules["edits"].pop(ar, None)
    elif body.action == "add" and not any(a["ar"] == new_ar for a in rules["added"]):
        rules["added"] = rules["added"] + [{"ar": new_ar, "en": new_en}]
    elif body.action == "remove":
        rules["added"] = [a for a in rules["added"] if a["ar"] != ar]
    await asyncio.to_thread(trending.save_overrides, mk, rules)
    return await asyncio.to_thread(_ideas_view, mk)


# Store images are loaded through us, shrunk to a thumbnail: some stores block their images on other sites, and the
# originals can be 3000 px photos that make phones slow or even reload the page (each one takes ~30 MB to show).
# Only public addresses are fetched (never this server's own network), and thumbnails are kept in memory for a while.
THUMB_PX = 320
MAX_IMAGE_BYTES = 8_000_000
_img_client = httpx.AsyncClient(timeout=10, follow_redirects=False)
_thumbs: "OrderedDict[str, tuple[bytes, str]]" = OrderedDict()


async def _resolve(host: str) -> list:
    return await asyncio.get_running_loop().getaddrinfo(host, 443)


async def _public_host(host: str) -> bool:
    try:
        infos = await _resolve(host)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(i[4][0]).is_global for i in infos)


# Pictures are decoded within a budget of decoded pixels, not a count: two 5000x5000 PNGs at once (no draft size for
# PNG/WebP, 100 MB each plus a converted copy) went past Render's 512 MB while /brands asked for brand photos
# (2026-12-23 08:30 Cairo, out of memory). A picture bigger than the whole budget is shrunk by the resizer
# (brands.RESIZER) and only its small copy is opened here.
THUMB_MAX_PIXELS = 12_000_000   # ~48 MB decoded (RGBA): bigger ones go to the resizer
DECODE_BUDGET_PIXELS = 12_000_000  # decoded pixels of every picture being shrunk at the same moment
_decode_room = threading.Condition()
_decode_used = [0]


class PictureTooBig(ValueError):
    """Too many pixels to open on our small server: the resizer makes the thumbnail's source instead."""


@contextlib.contextmanager
def _decode_budget(pixels: int):
    with _decode_room:
        while _decode_used[0] and _decode_used[0] + pixels > DECODE_BUDGET_PIXELS:
            _decode_room.wait(5)
        _decode_used[0] += pixels
    try:
        yield
    finally:
        with _decode_room:
            _decode_used[0] -= pixels
            _decode_room.notify_all()


class BlankPicture(ValueError):
    """A lazy-load placeholder (a 1x1 pixel and the like), not a product photo: shown, it leaves the card blank."""


BLANK_PX = 16  # a picture this small on both sides is a placeholder


def _thumbnail(data: bytes) -> tuple[bytes, str]:
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 50_000_000  # bigger than this is a decompression bomb, not a product photo
    with Image.open(io.BytesIO(data)) as im:
        if im.width < BLANK_PX and im.height < BLANK_PX:
            raise BlankPicture(f"{im.width}x{im.height}")
        im.draft("RGB", (THUMB_PX * 2, THUMB_PX * 2))  # JPEGs decode straight at a smaller size: much faster
        pixels = im.width * im.height  # (after draft: the size that is really decoded)
        if pixels > THUMB_MAX_PIXELS:
            raise PictureTooBig(f"{im.width}x{im.height}")
        with _decode_budget(pixels):
            im.load()
            if im.mode not in ("RGB", "RGBA"):  # (convert to the same mode would only copy the whole picture)
                im = im.convert("RGBA" if im.mode in ("LA", "P", "PA") else "RGB")
            im.thumbnail((THUMB_PX, THUMB_PX))
            out = io.BytesIO()
            im.save(out, "WEBP", quality=78, method=4)
    return out.getvalue(), "image/webp"


def _as_jpeg(webp: bytes) -> bytes:
    from PIL import Image
    with Image.open(io.BytesIO(webp)) as im:
        im = im.convert("RGBA")
        page = Image.new("RGB", im.size, "white")  # (JPEG has no transparency: it would come out black)
        page.paste(im, mask=im.getchannel("A"))
    out = io.BytesIO()
    page.save(out, "JPEG", quality=82)
    return out.getvalue()


IMG_TRIES = 2          # a store's image server that refuses or times out once is asked again a moment later
IMG_RETRY_WAIT = 1.0
IMG_AT_ONCE = 6        # store pictures fetched at the same time: a page of cards mustn't fire 40 at one store
THUMBS_KEPT = 1000     # ~15 KB each: the deals list (~300) and /p pictures stay in memory between runs
THUMB_KEPT_BYTES = 300_000  # ...but a picture sent as it is (not shrunk) isn't kept
WARM_AT_ONCE = 4       # pictures warmed at the same time after a deals run (each holds the store's file until shrunk)
_img_sems: dict = {}


def _img_sem() -> asyncio.Semaphore:  # one per event loop (the tests start several)
    loop = asyncio.get_running_loop()
    return _img_sems.get(loop) or _img_sems.setdefault(loop, asyncio.Semaphore(IMG_AT_ONCE))


async def _get_image(url: str) -> httpx.Response:
    for _ in range(3):  # follow at most 2 redirects, each checked like the first address
        host = urlparse(url).hostname or ""
        if urlparse(url).scheme != "https" or not await _public_host(host):
            raise HTTPException(400, "image address not allowed")
        headers = {**HEADERS, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
                   "Referer": f"https://{host.split('.', 1)[-1]}/"}
        for attempt in range(IMG_TRIES):
            try:
                async with _img_sem():
                    r = await _img_client.get(url, headers=headers)
            except httpx.HTTPError as e:
                log.warning("img %s failed: %s", url, type(e).__name__)
                if attempt + 1 == IMG_TRIES:
                    raise HTTPException(502, "image fetch failed")
            else:
                if r.status_code not in (408, 425, 429) and r.status_code < 500 or attempt + 1 == IMG_TRIES:
                    break
            await asyncio.sleep(IMG_RETRY_WAIT)
        if r.is_redirect and r.headers.get("location"):
            url = str(r.url.join(r.headers["location"]))
            continue
        return r
    return r


def _remember(u: str, got: tuple[bytes, str]) -> None:
    _thumbs[u] = got
    while len(_thumbs) > THUMBS_KEPT:
        _thumbs.popitem(last=False)


async def _thumb(u: str) -> tuple[bytes, str]:
    """The picture at `u` as a small thumbnail: from memory, else our saved copy (db.pictures, kept across restarts:
    Render's free server sleeps and forgets its memory), else from the store now. HTTPException when it can't be had."""
    u = brands.original_image(u)  # (a resized copy that failed: ours is made from the shop's own picture)
    if u in _thumbs:
        _thumbs.move_to_end(u)
        return _thumbs[u]
    if (saved := await asyncio.to_thread(db.picture, u)) is not None:
        _remember(u, saved)
        return saved
    r = await _get_image(u)
    ctype = r.headers.get("content-type", "")
    if r.status_code != 200 or not ctype.startswith("image/") or len(r.content) > MAX_IMAGE_BYTES:
        log.warning("img %s -> %s %s", r.url, r.status_code, ctype)
        raise HTTPException(404, "image not found")
    try:
        try:
            body, ctype = await asyncio.to_thread(_thumbnail, r.content)
        except PictureTooBig as e:
            log.info("img %s is %s: shrunk by the resizer", u, e)
            small = await _get_image(f"{brands.RESIZER}{quote(u, safe='')}&w={THUMB_PX * 2}&we")
            if small.status_code != 200 or not small.headers.get("content-type", "").startswith("image/"):
                raise ValueError(f"resizer {small.status_code}")
            body, ctype = await asyncio.to_thread(_thumbnail, small.content)
    except BlankPicture as e:  # the page goes on to the store's own copy or the placeholder instead of a blank box
        log.info("img %s is a placeholder (%s)", u, e)
        raise HTTPException(404, "no picture")
    except Exception as e:  # SVG, a broken file, a format Pillow can't read: send it as it is
        log.info("img %s not shrunk: %s", u, type(e).__name__)
        body = r.content
    if len(body) > THUMB_KEPT_BYTES:  # a picture we couldn't shrink is sent, not kept (1,000 of those don't fit)
        return body, ctype
    _remember(u, (body, ctype))
    if len(body) <= PIC_SAVE_BYTES:  # saved once: from now on it no longer depends on the store's image server
        try:
            await asyncio.to_thread(db.save_picture, u, body, ctype)
        except Exception as e:
            log.info("pictures: %s not saved (%s)", u, type(e).__name__)
    return body, ctype


PIC_SAVE_BYTES = 60_000  # a shrunk picture is ~10-20 KB; a bigger one (SVG, unshrunk) stays in memory only


async def keep_deal_pictures(before: dict | None = None) -> dict:
    """After each deals run or re-check: every card's picture saved by us (db.pictures), and the card shows our copy
    first (`pic`), so it no longer depends on the store's image server at that moment (pictures went blank on random
    cards for ~1 h and came back, every day 2026-12-01..05). A picture that can't be had now (the store refused, a
    broken or placeholder address from the page check) is replaced with the one the card showed before (`before`,
    the list as it was), so a re-check never swaps a good picture for a broken one."""
    saved = await asyncio.to_thread(deals._saved)
    rows = saved.get("deals") or []
    old = {d["url"]: d["image"] for d in (before or {}).get("deals") or [] if d.get("pic") and d.get("image")}
    every = [u for u in [d.get("image") for d in rows] + list(old.values()) if str(u or "").startswith("https://")]
    have = await asyncio.to_thread(db.pictures_saved, every)
    # a few at a time: all ~600 at once held every store file in memory while they waited to be shrunk, next to the
    # product pages check (Render: out of memory, 2026-11-29)
    sem = asyncio.Semaphore(WARM_AT_ONCE)

    async def ok(u: str | None) -> bool:
        if u in have:
            return True
        if not str(u or "").startswith("https://"):
            return False
        async with sem:
            try:
                await _thumb(u)
            except Exception:
                return False
        if u in _thumbs and len(_thumbs[u][0]) <= PIC_SAVE_BYTES:
            have.add(u)
            return True
        return False

    async def pick(d: dict) -> tuple[str, str | None]:
        if await ok(d.get("image")):
            return d["url"], d["image"]
        prev = old.get(d["url"])
        return d["url"], prev if prev and prev != d.get("image") and await ok(prev) else None
    fix = dict(await asyncio.gather(*(pick(d) for d in rows)))
    kept = {u: img for u, img in fix.items() if img}
    await asyncio.to_thread(db.pictures_used, list(kept.values()))
    changed = await deals.set_pictures(kept)
    await asyncio.to_thread(give_back_memory)
    out = {"cards": len(rows), "saved": len(kept), "changed": changed,
           "older_kept": sum(1 for d in rows if kept.get(d["url"]) and kept[d["url"]] != d.get("image"))}
    log.info("pictures: %s", out)
    return out


@app.get("/img")
async def image(u: str = Query(..., max_length=1000), f: str = Query("", max_length=4)):
    """f=jpg: for our emails (app/mail.py), some mail apps don't show WebP."""
    try:
        body, ctype = await _thumb(u)
        if f == "jpg" and ctype == "image/webp":
            body, ctype = await asyncio.to_thread(_as_jpeg, body), "image/jpeg"
    except HTTPException as e:  # never kept by the browser or a cache on the way: the same address may work later
        raise HTTPException(e.status_code, e.detail, headers={"Cache-Control": "no-store"})
    return Response(body, media_type=ctype, headers={"Cache-Control": "public, max-age=604800"})


@app.get("/api/history")
async def price_history(url: str = Query(..., max_length=1000), price: float | None = Query(None, gt=0),
                        old: float | None = Query(None, gt=0)):
    """A product's saved prices, oldest first, with the chart ready to put in the page (app/pricechart.py) and the
    'is this discount real?' label for the price shown now (`price`, `old` = the store's own before price)."""
    points = await _db(db.history, url, default=[])
    now_price = price or (points[-1]["price"] if points else None)
    # the chart ends at the price shown now (just checked on the store page), even before it's saved in the history
    drawn = points + ([{"price": price, "seen_at": time.time(), "in_stock": True}]
                      if price and (not points or abs(points[-1]["price"] - price) >= 1) else [])
    return {"url": url, "points": points, "lowest": min((p["price"] for p in points), default=None),
            "svg": pricechart.svg(drawn), "verdict": pricechart.verdict(points, now_price, old)}


@app.get("/go")
async def go(request: Request, u: str = Query("", max_length=2000), rank: int | None = Query(None, ge=0, le=1000),
             q: str = Query("", max_length=600), src: str = Query("", max_length=20)):
    """Every store link on the site goes through here: the click is counted for the owner's /admin page (on our
    server, so an ad blocker that drops the page's counting can't lose it) and our affiliate code is added
    (app/affiliate.py). Only product pages we showed or listed are opened straight away; any other address gets a
    page that names where it leads, so nobody can use our address to send people to a site of their choosing."""
    # the first Telegram digest (2026-12-22) wrote its links with "&amp;u=", which arrives as the parameter "amp;u"
    u = u or (request.query_params.get("amp;u") or "")[:2000]
    if not u.startswith(("https://", "http://")):
        raise HTTPException(422, "not a web address")
    known = _SHOWN_LINKS.get(u)
    if not known:
        async def look_up():
            return (await _db(db.known_product, u) or await _db(noon_index.known, u)
                    or await _db(db.brand_product_known, u))
        try:  # the one database connection busy with a job: a tap on a store link never hangs on it
            known = await asyncio.wait_for(look_up(), GO_DB_WAIT)
        except asyncio.TimeoutError:
            log.warning("go: database busy, %s not looked up", urlparse(u).hostname)
            known = None
    if not known:
        from html import escape as e
        host = e(urlparse(u).hostname or "")
        return Response(GO_PAGE.replace("{HOST}", host).replace("{URL}", e(u)), media_type="text/html; charset=utf-8",
                        headers=NO_INDEX)
    if not _too_many("event", client_id(request)):  # counted after the shopper is on their way
        _later(_track(request, "click", detail=u, store=known["store"] or urlparse(u).hostname or "",
                      title=known["title"], price=known["price"], request=q or src, results=rank))
    return RedirectResponse(affiliate.link(u), status_code=302,
                            headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})


GO_DB_WAIT = 6  # seconds a store link waits for the database before it says it can't vouch for the address
_SHOWN_LINKS: "OrderedDict[str, dict]" = OrderedDict()  # product links our pages listed lately: /go opens them at once
SHOWN_LINKS_KEPT = 20000


def _remember_links(rows, store_of=lambda r: r.get("store") or "") -> None:
    """Product pages a page of ours just listed: a tap on one opens it without asking the database (a job holding
    the one connection made brand links hang, mahdy 2026-12-20: "الموقع مفتحش")."""
    for r in rows or ():
        if r.get("url"):
            _SHOWN_LINKS[r["url"]] = {"store": store_of(r), "title": r.get("title") or "", "price": r.get("price")}
            _SHOWN_LINKS.move_to_end(r["url"])
    while len(_SHOWN_LINKS) > SHOWN_LINKS_KEPT:
        _SHOWN_LINKS.popitem(last=False)


def _remember_deals(got: dict) -> None:
    """Today's deals as links /go opens at once (once per list)."""
    key = (got.get("checked_at"), len(got.get("deals") or []))
    if _SHOWN_LINKS_DEALS.get("key") != key:
        _SHOWN_LINKS_DEALS["key"] = key
        _remember_links(got.get("deals"))


_SHOWN_LINKS_DEALS: dict = {}


GO_PAGE = """<!doctype html><html lang="ar" dir="rtl" translate="no"><meta charset="utf-8"><meta name="google" content="notranslate">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>هتخرج من Catchna</title><body style="font-family:system-ui,sans-serif;max-width:560px;margin:40px auto;
padding:0 16px;line-height:1.7"><h1 style="font-size:20px">اللينك ده بيودّي على {HOST}</h1>
<p>ده مش منتج احنا عرضناه، فمش متأكدين منه. لو انت عارف الموقع ده افتحه:</p>
<p><a href="{URL}" rel="noopener nofollow" style="word-break:break-all">{URL}</a></p>
<p><a href="/">ارجع لـ Catchna</a></p></body></html>"""


# the link in our emails that stops them (app/mail.py). It asks with a button: mail scanners open every link in an
# email, and an opened link alone must not turn anything off.
STOP_PAGE = """<!doctype html><html lang="ar" dir="rtl"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>إيميلات التنبيه - Catchna</title><body style="font-family:system-ui,sans-serif;max-width:480px;margin:60px auto;
padding:0 16px;line-height:1.8;text-align:center"><h1 style="font-size:20px">{TITLE}</h1><p>{TEXT}</p>{BUTTON}
<p><a href="/">افتح Catchna</a></p></body></html>"""


def _stop_page(title: str, text: str, button: str = "", status: int = 200) -> Response:
    return Response(STOP_PAGE.replace("{TITLE}", title).replace("{TEXT}", text).replace("{BUTTON}", button),
                    status_code=status, media_type="text/html; charset=utf-8", headers=NO_INDEX)


@app.api_route("/email/stop", methods=["GET", "POST"])
async def stop_emails(request: Request, t: str = Query("", max_length=300)):
    user_id = mail.read_stop_token(t)
    if not user_id:
        return _stop_page("اللينك ده مش شغال", "تقدر تقفل إيميلات التنبيه من الإعدادات في الموقع.", status=400)
    if request.method == "POST":
        await asyncio.to_thread(accounts.update_user, user_id, None, False)
        return _stop_page("تمام، وقفنا إيميلات التنبيه",
                          "الإشعارات في الموقع والأبلكيشن شغالة زي ما هي، وتقدر ترجّع الإيميلات من الإعدادات في أي وقت.")
    return _stop_page("توقّف إيميلات التنبيه؟", "مش هنبعتلك إيميلات عروض ولا نزول أسعار تاني.",
                      '<form method="post"><button style="font:inherit;font-weight:bold;color:#fff;background:#0F766E;'
                      'border:0;border-radius:8px;padding:10px 22px;cursor:pointer">وقّف الإيميلات</button></form>')


# ---------- accounts: Google sign-in, preferences, followed products, notifications ----------

@app.exception_handler(accounts.Unavailable)
def _accounts_down(request: Request, exc: accounts.Unavailable):
    log.error("accounts request while the database is unreachable: %s", request.url.path)
    return JSONResponse({"detail": "الحسابات مش متاحة دلوقتي، جرب كمان شوية."}, status_code=503)


def _need_user(request: Request) -> dict:
    user = accounts.enabled() and accounts.get_user(accounts.read_session(request.cookies.get(accounts.COOKIE)))
    if not user:
        raise HTTPException(401, "sign in first")
    return user


# A wrong or an old link opened by a person: a page that says so and leads on, not {"detail": "Not Found"}. Programs
# (the app, our scripts) still get the JSON; search engines get the same status with "noindex".
_NO_404_PAGE = ("/api/", "/img", "/sp-img", "/go", "/admin", "/app/", "/email/")


def _wants_page(request: Request) -> bool:
    return (request.method == "GET" and "text/html" in request.headers.get("accept", "")
            and not request.url.path.startswith(_NO_404_PAGE))


def _missing_html(path: str, site: str) -> str:
    """"This page isn't here", in the address's language, with a search for the product its address names."""
    from html import escape as e
    en = path == "/en" or path.startswith("/en/")
    m = re.fullmatch(r"(?:/en)?/p/([a-z0-9-]{3,100})", path)
    name = m.group(1).removesuffix(pages.USED_END).replace("-", " ").strip() if m else ""
    def L(ar, eng):
        return eng if en else ar
    again = (f'<p><a class="btn404" href="/?q={quote(name)}{"&lang=en" if en else ""}">'
             f'{L("دوّر على", "Search every store for")} <b dir="ltr">{e(name)}</b>{L(" في كل المتاجر", "")}</a></p>' if name else "")
    links = [("/deals", "عروض النهارده", "Today's deals"), ("/p", "أسعار الموبايلات والأجهزة", "Phone and appliance prices"),
             ("/brands", "براندات لبس مصرية", "Egyptian clothing brands")]
    body = again + '<div class="plist g404">' + "".join(
        f'<a href="{"/en" if en else ""}{to}"><span>{L(ar, eng)}</span></a>' for to, ar, eng in links) + "</div>"
    head = INDEX_STYLE + ('<meta name="robots" content="noindex"><style>.btn404{display:inline-block;background:var(--accent);color:var(--on);'
                          'border-radius:12px;padding:12px 18px;text-decoration:none;font-weight:600}.g404{margin:16px 0 24px}</style>')
    page = _shell_en("", site, head) if en else _shell("", site, head)
    title = L("الصفحة دي مش موجودة", "This page isn't here")
    return (page.replace("{TITLE}", f"{title} | Catchna").replace("{DESC}", title).replace("{H1}", title)
            .replace("{LEAD}", L("ممكن اللينك يكون اتكتب غلط أو المنتج مابقاش متاح في المتاجر. كمّل من هنا:",
                                 "The link may be mistyped, or the product isn't sold any more. Carry on from here:"))
            .replace("{BODY}", body))


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    if exc.status_code in (404, 410) and _wants_page(request):
        return Response(_missing_html(request.url.path, _site(request)), status_code=exc.status_code,
                        media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def _bad_address(request: Request, exc: RequestValidationError):
    """"/p/Galaxy A56": an address no page can have (the same page as a missing one)."""
    if _wants_page(request):
        return Response(_missing_html(request.url.path, _site(request)), status_code=404,
                        media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})
    return await request_validation_exception_handler(request, exc)


@app.get("/api/suggestions")
async def suggestions():
    """Request ideas for the empty page, made from what's trending now ({} = the page keeps its own examples)."""
    if DEMO:
        return {}
    return await trending.suggestions()


@app.get("/api/config")
def config():
    """What the page needs: the region menu (the market searched now, and which ones work today), whether Google
    sign-in and email alerts are on, and the regions a shopper can pick at sign-up."""
    cur, live = market.current(), market.live()
    return {"market": cur.code, "demo": DEMO,
            "markets": [{"code": m.code, "name_ar": m.country_ar, "name_en": m.country_en, "currency_ar": m.currency_ar,
                         "currency": m.currency, "enabled": m.code in live} for m in market.MARKETS.values()],
            "google_client_id": accounts.google_client_id(), "email_alerts": accounts.email_enabled(),
            "affiliate": affiliate.rules(), "affiliate_direct": affiliate.direct_domains(),
            "regions": [{"code": c, "name": market.MARKETS[c].country_ar, "currency": market.MARKETS[c].currency_ar,
                         "live": c in live} for c in accounts.REGIONS]}


class GoogleLogin(BaseModel):
    credential: str = Field(min_length=20, max_length=4096)


def _secure(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"


@app.post("/api/auth/google")
async def google_login(body: GoogleLogin, request: Request, response: Response):
    if not accounts.enabled():
        raise HTTPException(404, "sign-in is off (no GOOGLE_CLIENT_ID)")
    try:
        info = await accounts.verify_google(body.credential)
    except accounts.AuthError as e:
        log.warning("google sign-in refused: %s", e)
        raise HTTPException(401, "sign-in failed")
    user = await asyncio.to_thread(accounts.upsert_user, info)
    response.set_cookie(accounts.COOKIE, accounts.make_session(user["id"]), max_age=accounts.SESSION_DAYS * 86400,
                        httponly=True, samesite="lax", secure=_secure(request))
    log.info("sign-in: %s (new: %s)", user["id"][:8], user["market"] is None)
    return {"user": user, "unseen": await asyncio.to_thread(accounts.unseen_count, user["id"])}


# ---------- phone app sign-in: Google's page in the phone's browser, like the site ----------
# Android's built-in Google sign-in refused the app ("[16] Account reauth failed") with a correct setup, so the app
# opens /app/login in the browser with the SHA-256 of a secret only it knows (PKCE style). The page signs in with the
# site's own Google button and ties the account to that hash; the app then asks /api/auth/app-token with the secret
# and gets the same session cookie as the site. Nothing secret travels in a link another app could catch.
APP_LOGIN_SECONDS = 600
_APP_LOGINS: dict[str, dict] = {}  # challenge -> {"at": time, "user": user id or None}
CHALLENGE = r"^[A-Za-z0-9_-]{43}$"


def _app_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


def _app_logins_tidy(now: float) -> None:
    for k in [k for k, v in _APP_LOGINS.items() if now - v["at"] > APP_LOGIN_SECONDS]:
        _APP_LOGINS.pop(k, None)


class AppLogin(BaseModel):
    credential: str = Field(min_length=20, max_length=4096)
    challenge: str = Field(pattern=CHALLENGE)


class AppToken(BaseModel):
    verifier: str = Field(min_length=43, max_length=128, pattern=r"^[A-Za-z0-9_.~-]+$")


@app.get("/app/login")
def app_login_page(challenge: str = Query(..., pattern=CHALLENGE), app_name: str = Query("scoutmm", alias="app")):
    if not accounts.enabled():
        raise HTTPException(404, "sign-in is off (no GOOGLE_CLIENT_ID)")
    page = (APP_LOGIN_PAGE.replace("{CLIENT}", json.dumps(accounts.google_client_id()))
            .replace("{CHALLENGE}", json.dumps(challenge))
            .replace("{BACK}", APP_SCHEMES.get(app_name, APP_SCHEMES["scoutmm"])))
    return Response(page, media_type="text/html; charset=utf-8", headers=NO_INDEX)


@app.post("/api/auth/app-login")
async def app_login(body: AppLogin):
    """The /app/login page's Google answer: the account waits for the app that holds the challenge's secret."""
    if not accounts.enabled():
        raise HTTPException(404, "sign-in is off (no GOOGLE_CLIENT_ID)")
    try:
        info = await accounts.verify_google(body.credential)
    except accounts.AuthError as e:
        log.warning("app sign-in refused: %s", e)
        raise HTTPException(401, "sign-in failed")
    user = await asyncio.to_thread(accounts.upsert_user, info)
    now = time.time()
    _app_logins_tidy(now)
    if len(_APP_LOGINS) >= 2000:
        raise HTTPException(429, "too many sign-ins now")
    _APP_LOGINS[body.challenge] = {"at": now, "user": user["id"]}
    return {"ok": True}


@app.post("/api/auth/app-token")
def app_token(body: AppToken, request: Request, response: Response):
    """The app asks with its secret: 202 while the shopper is still on Google's page, then the session (once)."""
    now = time.time()
    _app_logins_tidy(now)
    got = _APP_LOGINS.get(_app_challenge(body.verifier))
    if not got:
        response.status_code = 202
        return {"pending": True}
    _APP_LOGINS.pop(_app_challenge(body.verifier), None)
    user = accounts.get_user(got["user"])
    if not user:
        raise HTTPException(401, "sign-in failed")
    response.set_cookie(accounts.COOKIE, accounts.make_session(user["id"]), max_age=accounts.SESSION_DAYS * 86400,
                        httponly=True, samesite="lax", secure=_secure(request))
    log.info("app sign-in: %s", user["id"][:8])
    return {"user": user, "unseen": accounts.unseen_count(user["id"])}


# the app opens /app/login?app=catchna and comes back on its own link; test installs from before the rename
# (store id com.scoutmm.app) send no app= and still listen on scoutmm://
APP_SCHEMES = {"catchna": "catchna://login", "scoutmm": "scoutmm://login"}

APP_LOGIN_PAGE = """<!doctype html><html lang="ar" dir="rtl" translate="no"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="google" content="notranslate">
<title>سجّل دخولك في Catchna</title>
<style>body{font-family:system-ui,sans-serif;background:#F4F7F6;color:#13221F;margin:0;display:flex;min-height:100vh;
align-items:center;justify-content:center;text-align:center}main{max-width:360px;padding:24px}h1{font-size:22px}
p{color:#56665F;line-height:1.6}#g{display:flex;justify-content:center;margin:24px 0}.ok{color:#0F766E;font-weight:700}
a.back{display:inline-block;margin-top:12px;background:#0F766E;color:#fff;padding:12px 22px;border-radius:24px;
text-decoration:none;font-weight:700}@media(prefers-color-scheme:dark){body{background:#0C1312;color:#E6EEEC}p{color:#9DAEA9}
.ok{color:#2DD4BF}}</style>
<main><img src="/logo-120.png" width="64" height="64" alt=""><h1>سجّل دخولك في Catchna</h1>
<p id="msg">بنفس حساب جوجل بتاعك. بعد ما تسجّل، ارجع للأبلكيشن وهتلاقي نفسك مسجّل.</p><div id="g"></div></main>
<script src="https://accounts.google.com/gsi/client" async onload="start()"></script>
<script>
const CLIENT = {CLIENT}, CHALLENGE = {CHALLENGE};
function start() {
  google.accounts.id.initialize({client_id: CLIENT, callback: done, ux_mode: 'popup', auto_select: false});
  google.accounts.id.renderButton(document.getElementById('g'), {type: 'standard', shape: 'pill', size: 'large',
    text: 'signin_with', locale: 'ar'});
}
async function done(r) {
  const msg = document.getElementById('msg');
  msg.textContent = 'لحظة...';
  try {
    const res = await fetch('/api/auth/app-login', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({credential: r.credential, challenge: CHALLENGE})});
    if (!res.ok) throw new Error(res.status);
    document.getElementById('g').innerHTML = '<a class="back" href="{BACK}">ارجع للأبلكيشن</a>';
    msg.innerHTML = '<span class="ok">✓ اتسجّل دخولك.</span> ارجع للأبلكيشن.';
    location.href = '{BACK}';
  } catch (e) { msg.textContent = 'مقدرناش نسجّل دخولك، جرّب تاني.'; }
}
</script></html>"""
APP_LOGIN_PAGE = theme.themed(APP_LOGIN_PAGE)  # light, like the rest of the site



@app.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(accounts.COOKIE)
    return {"ok": True}


@app.get("/api/me")
def me(request: Request):
    user = current_user(request)
    return {"user": user, "unseen": accounts.unseen_count(user["id"]) if user else 0}


class Settings(BaseModel):
    market: str | None = Field(None, pattern="^(EG|SA|AE)$")
    email_alerts: bool | None = None
    prefs: dict[str, bool | str | list[str]] | None = None


_INTEREST_COUNTS: dict = {}


@app.get("/api/interests")
async def interests_list():
    """The sections a shopper can pick at sign-up and in settings (app/interests.py), each with how many deals we
    measured in it today (the tiles say "12 عرض النهارده"), and the alert frequencies."""
    got = await _deals_now() or {}
    key = (got.get("checked_at"), len(got.get("deals") or []))
    if _INTEREST_COUNTS.get("key") != key:  # the list changes twice a day: counted once per list
        _INTEREST_COUNTS.update(key=key, n=await asyncio.to_thread(interests.counts, got.get("deals") or []))
    n = _INTEREST_COUNTS["n"]
    return {"groups": [{"key": g["key"], "ar": g["ar"], "en": g["en"], "deals": n.get(g["key"], 0)}
                       for g in interests.INTEREST_GROUPS],
            "frequencies": list(interests.FREQUENCIES), "default": interests.DEFAULT_FREQUENCY}


@app.patch("/api/me")
def update_me(body: Settings, request: Request):
    """Sign-up's region choice and the settings panel."""
    user = _need_user(request)
    new = accounts.update_user(user["id"], body.market, body.email_alerts, body.prefs)
    if body.market and body.market != user["market"]:
        name = market.MARKETS[body.market].country_ar
        if body.market in market.live():
            accounts.notify(user["id"], "info", f"أهلاً بيك! هندورلك في متاجر {name}",
                            "تقدر تتابع سعر أي منتج من زرار «تابع السعر» وهنبلغك هنا أول ما ينزل.")
        else:
            accounts.notify(user["id"], "info", f"البحث في {name} لسه بنجهزه",
                            f"لحد ما يشتغل النتايج هتبقى من متاجر {market.current().country_ar}، "
                            "وهنبعتلك إشعار هنا أول ما يبقى جاهز.")
    return {"user": new, "unseen": accounts.unseen_count(user["id"])}


@app.delete("/api/me")
def delete_me(request: Request, response: Response):
    accounts.delete_user(_need_user(request)["id"])
    response.delete_cookie(accounts.COOKIE)
    return {"ok": True}


MAX_CHAT_BYTES = 400_000  # one saved conversation (6 turns with their results are ~60-150 KB)
CHAT_ID = r"^[A-Za-z0-9_-]{8,40}$"


class SavedChat(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    data: dict


@app.get("/api/chats")
def chats(request: Request):
    """The signed-in shopper's saved conversations, newest first (any device they sign in on)."""
    return {"chats": accounts.list_chats(_need_user(request)["id"])}


@app.get("/api/chats/{chat_id}")
def get_chat(request: Request, chat_id: str = UrlPart(pattern=CHAT_ID)):
    c = accounts.get_chat(_need_user(request)["id"], chat_id)
    if not c:
        raise HTTPException(404, "not found")
    return c


@app.put("/api/chats/{chat_id}")
def save_chat(body: SavedChat, request: Request, chat_id: str = UrlPart(pattern=CHAT_ID)):
    if len(json.dumps(body.data, ensure_ascii=False).encode()) > MAX_CHAT_BYTES:
        raise HTTPException(413, "conversation too big")
    accounts.save_chat(_need_user(request)["id"], chat_id, body.title.strip(), body.data)
    return {"ok": True}


@app.delete("/api/chats/{chat_id}")
def delete_chat(request: Request, chat_id: str = UrlPart(pattern=CHAT_ID)):
    if not accounts.delete_chat(_need_user(request)["id"], chat_id):
        raise HTTPException(404, "not found")
    return {"ok": True}


class Watch(BaseModel):
    url: str = Field(pattern="^https://", max_length=1000)
    title: str = Field(max_length=300)
    store: str = Field("", max_length=100)
    image: str = Field("", max_length=1000)
    price: float = Field(gt=0)
    target_price: float | None = Field(None, gt=0)
    option: str = Field("", max_length=80)  # the size/color... the shopper searched for (the result's `option`)


@app.get("/api/watches")
def watches(request: Request):
    return {"watches": accounts.list_watches(_need_user(request)["id"])}


_watch_client = httpx.AsyncClient(timeout=10)


async def _may_open(url: str) -> bool:
    """The store's robots.txt lets us open this page (unknown = yes: the scheduled check tries it anyway)."""
    try:
        return await asyncio.wait_for(fetchers.robots_allows(_watch_client, url), timeout=10)
    except Exception:
        return True


@app.post("/api/watches")
async def add_watch(w: Watch, request: Request):
    """"تابع السعر" on a result: we tell the shopper when this product's price drops."""
    if not await _public_host(urlparse(w.url).hostname or ""):  # we open this page later: never our own network
        raise HTTPException(400, "not a store page")
    if not await _may_open(w.url):  # we must open the page again later: a copy kept elsewhere can be old
        raise HTTPException(422, "المتجر ده مش بيسمح لنا نفتح صفحات منتجاته، فمنقدرش نتابع سعره ونبلغك لما ينزل.")
    d = await asyncio.to_thread(_add_watch, w, request)
    await _track(request, "follow", detail=w.url, store=w.store, title=w.title, price=w.price)
    return d


def _add_watch(w: Watch, request: Request) -> dict:
    user = _need_user(request)
    try:
        mk = user["market"] if user["market"] in market.live() else market.current().code  # where it was found
        watch = accounts.add_watch(user["id"], w.url, w.title, w.store, w.price, mk, w.image, w.target_price,
                                   wanted=w.option)
    except ValueError:
        raise HTTPException(409, f"وصلت لأقصى عدد منتجات تتابعها ({accounts.MAX_WATCHES})")
    return {"watch": watch}


@app.delete("/api/watches/{watch_id}")
def remove_watch(watch_id: int, request: Request):
    if not accounts.remove_watch(_need_user(request)["id"], watch_id):
        raise HTTPException(404, "not found")
    return {"ok": True}


@app.get("/api/notifications")
def notifications(request: Request):
    user = _need_user(request)
    return {"notifications": accounts.list_notifications(user["id"]), "unseen": accounts.unseen_count(user["id"])}


class PushToken(BaseModel):
    token: str = Field(min_length=20, max_length=4096)
    platform: str = Field("android", pattern="^(android|ios)$")


@app.post("/api/push/token")
def push_token(body: PushToken, request: Request):
    """The phone app's Firebase token: price-drop alerts reach that phone at once (app/push.py). "enabled" false =
    the server can't send yet (no FIREBASE_SERVICE_ACCOUNT): the app keeps checking by itself."""
    user = _need_user(request)
    push.save_token(user["id"], body.token, body.platform)
    return {"ok": True, "enabled": push.enabled()}


@app.delete("/api/push/token")
def push_token_gone(body: PushToken):
    """Signed out on the phone: its notifications stop (the token alone says which phone; no account needed)."""
    push.drop_token(body.token)
    return {"ok": True}


@app.post("/api/notifications/seen")
def notifications_seen(request: Request):
    accounts.mark_seen(_need_user(request)["id"])
    return {"ok": True}


_mail_client = httpx.AsyncClient(timeout=15)


async def _alert_followers(results: list[dict]) -> list[dict]:
    """New prices just seen: notify followers of products that got cheaper (and email the ones who allowed it)."""
    try:
        made = await asyncio.to_thread(accounts.prices_seen, results)
    except Exception:  # alerts must never break a search
        log.exception("price alerts failed")
        return []
    for n in made:
        log.info("price drop alert: %s", n["title"][:70])
        if n["email_alerts"] and accounts.email_enabled():
            await accounts.send_email(_mail_client, n["email"], n["name"], *mail.price_drop(n, _public_site()))
        if push.enabled():  # the phone app: a notification with sound at once, even with the app closed
            try:
                await push.send(_mail_client, n)
            except Exception:
                log.exception("push failed")
    return made


CHECK_HOURS = float(os.getenv("WATCH_CHECK_HOURS", "6"))  # how often each followed product page is re-checked


def _same_page(a: str, b: str) -> bool:
    def norm(u):
        u = urlparse(u)
        return (u.hostname or "").removeprefix("www.") + u.path.rstrip("/")
    return norm(a) == norm(b)


READ_AGAIN_KEY = "__followed_read__:"  # a followed page's last LLM-read price, kept in `searches`
READ_AGAIN_DAYS = 2  # an older read doesn't confirm a new one


async def _read_twice(url: str, price: float) -> bool:
    """True when the previous check of this page read the same price; otherwise this read is kept for the next one."""
    before = await _db(db.cached_search, READ_AGAIN_KEY + url, READ_AGAIN_DAYS * 86400)
    if before and abs(before.get("price", 0) - price) < 1:
        return True
    await _db(db.save_search, READ_AGAIN_KEY + url, market.current().code, {"price": price})
    return False


@app.post("/api/cron/check-watches")
async def check_watches(request: Request, limit: int = Query(30, ge=1, le=100), every: bool = False):
    """Opens followed product pages again to catch price drops nobody searched for. Called on a schedule by
    .github/workflows/check-watches.yml and after the other scheduled jobs (price-pages.yml, scrape-prices.yml), with
    the CRON_SECRET header: the free server sleeps, so it can't run its own timer. Only pages not checked for
    CHECK_HOURS (x0.8) are opened, so the extra calls cost nothing when the pages were just checked."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    # several scheduled jobs call this (GitHub skips many scheduled runs, so one job alone can't be trusted to run
    # twice a day): a call made while a check is running leaves it to that one instead of opening the pages again
    if _WATCH_BUSY.locked():
        return {"checked": 0, "prices": 0, "alerts": 0, "failed": {}, "busy": True}
    _started("watches")
    async with _WATCH_BUSY:
        return await _check_watches(limit, every)


_WATCH_BUSY = asyncio.Lock()
WATCHES_AT_ONCE = 2       # followed pages opened and read at the same time
WATCH_PAGE_SECONDS = 40   # ... each one at most this long


async def _check_watches(limit: int, every: bool) -> dict:
    agent.llm.background()  # waits for shoppers' searches (this request's own context: nothing to undo)
    # every=1 (a run started by hand): all followed pages now, not only those not checked for a while
    urls = await asyncio.to_thread(accounts.urls_to_check, 0 if every else CHECK_HOURS * 3600 * 0.8, limit)
    sem = asyncio.Semaphore(WATCHES_AT_ONCE)
    # each page's time starts when its turn comes: with all of them started together, the ones waiting for a turn (and
    # for the one small CPU) ran out of time unopened, 9 of a run's pages on 2026-12-27, and the site waited too
    turn = asyncio.Semaphore(WATCHES_AT_ONCE)
    async with netguard.guarded_client() as client:
        async def in_turn(url: str) -> list[tuple]:
            async with turn:
                return await one(url)

        async def read(url: str, html: str, title: str, wanted: str, last: set[float]):
            """The LLM reads the page's own product (and the option its followers want): (product, problem)."""
            try:
                p = await agent._read_main_price(url, html, title, wanted=wanted)
            except Exception as e:
                return None, f"LLM read failed: {type(e).__name__}"
            if not p:
                return None, "no single price of this product on its page"
            if p.in_stock is False:
                return None, "sold out (every option)"
            if wanted and p.option_ok is not True:  # an alert only when the page says their size/color is in stock
                return None, (f"{wanted}: not offered or sold out" if p.option_ok is False
                              else f"{wanted}: the page doesn't say it's in stock")
            # a read can still be wrong: a new price counts only once a later check reads the same number
            if p.price not in last and not await _read_twice(url + ("#" + wanted if wanted else ""), p.price):
                return None, f"read {p.price:g}: waiting for the next check to read it again"
            return p, None

        async def one(url: str) -> list[tuple]:
            """[(url, option wanted, product or None, problem)] for each option this page's followers want."""
            if not url.startswith("https://") or not await _public_host(urlparse(url).hostname or ""):
                return [(url, "", None, "address not allowed")]
            try:
                products, html = await asyncio.wait_for(agent._fetch_page(client, sem, url), timeout=WATCH_PAGE_SECONDS)
            except Exception as e:  # a slow / blocked page: tried again next time
                return [(url, "", None, f"{type(e).__name__}: {e}"[:200])]
            title, wants = await asyncio.to_thread(accounts.followed, url)
            out = []
            for wanted, last in (wants or {"": set()}).items():
                # no product data in the page (e.g. Amazon), or a size/color to check: the LLM reads it
                if wanted or not products:
                    if not agent.llm.available():
                        out.append((url, wanted, None, f"no product read on the page ({len(html)} chars, "
                                                       f"title: {_page_title(html)})"))
                        continue
                    p, err = await read(url, html, title, wanted, last)
                    out.append((url, wanted, p, err))
                    continue
                # only a price the page itself gives for this product: its own product data, or the one product on
                # it when the page shows that price (never a copy kept elsewhere, which can be old)
                shown = agent._shown_numbers(html)
                same = [p for p in products if _same_page(p.url, url)]
                single = products[0] if len(products) == 1 and agent.shows(shown, products[0].price) else None
                p = same[0] if same else single
                found = ", ".join(f"{q.price:g}" for q in products[:5])
                out.append((url, wanted, p, None if p else f"page doesn't show the price read ({found})"))
            return out
        done = [row for rows in await asyncio.gather(*(in_turn(u) for u in urls)) for row in rows]
    seen = [{"url": url, "price": p.price, "title": p.title, "store": p.store, "in_stock": p.in_stock,
             "old_price": p.old_price, "wanted": wanted} for url, wanted, p, _ in done if p]
    for url in {url for url, _, p, _ in done if not p} - {r["url"] for r in seen}:
        await asyncio.to_thread(accounts.checked, url)
    for url, wanted, p, err in done:
        if not p:
            log.info("watch check %s%s: %s", url[:80], f" ({wanted})" if wanted else "", err)
    if general := [r for r in seen if not r["wanted"]]:  # one size's price isn't the page's price history
        await asyncio.to_thread(db.record_prices, general, market.current().code)
    made = await _alert_followers(seen)
    return {"checked": len(urls), "prices": len(seen), "alerts": len(made),
            "failed": {url + (f" ({wanted})" if wanted else ""): err for url, wanted, p, err in done if not p}}


@app.post("/api/cron/scrape")
async def scrape_catalog(request: Request, store: str = Query("", max_length=300), category: str = Query("", max_length=40),
                         pages: int = Query(0, ge=0, le=20)):
    """Reads the big stores' category pages into our own price list (app/catalog.py). Called once or twice a day by
    .github/workflows/scrape-prices.yml with the CRON_SECRET header, one store per call (short requests suit the
    free server)."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    stores = [d for d in store.split(",") if d] or None
    if stores and not set(stores) <= set(catalog.STORES):
        raise HTTPException(400, f"unknown store, one of: {', '.join(catalog.STORES)}")
    if skipped := await _skip_to_save("prices"):
        return skipped
    _started("prices")
    report = await catalog.scrape(stores, [c for c in category.split(",") if c] or None, pages or None)
    out = {"report": report, "total": sum(r["products"] for r in report.values())}
    last = (await _db(db.get_setting, "prices_thinned", default=None) or {}).get("at", 0)
    if time.time() - last > 20 * 3600:  # once a day: the price history's old repeats out (db.thin_prices)
        await _db(db.set_setting, "prices_thinned", {"at": time.time()})
        out["thinned"] = await _db(db.thin_prices, default=None)
    return out


@app.post("/api/cron/understand")
async def understand_catalog(request: Request, limit: int = Query(catalog.UNDERSTAND_MAX, ge=1, le=3000)):
    """The LLM reads the titles of new products in our price index (brand, model, kind in English and Arabic, size),
    so searches find them by any of those words. Run by scrape-prices.yml after the stores are read."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    token = agent.llm.background()  # waits for shoppers' searches
    try:
        return await catalog.understand(limit)
    finally:
        agent.llm.background_end(token)


@app.post("/api/cron/deals")
async def build_deals(request: Request):
    """Makes today's deals list from the price list, every deal opened on its store page first (app/deals.py).
    Run by .github/workflows/scrape-prices.yml after the stores are read."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    return await _skip_to_save("prices") or await _build_deals()  # (made after the price list, once a day then)


async def _build_deals() -> dict:
    _started("deals")
    token = agent.llm.background()  # waits for shoppers' searches
    before = await asyncio.to_thread(deals._saved)
    try:
        got = await deals.build()
    finally:
        agent.llm.background_end(token)
        await asyncio.to_thread(give_back_memory)
    _later(keep_deal_pictures(before))  # every card's picture saved by us, shown from our copy (_pic)
    _later(_quiet(_post_telegram()))  # today's digest on the Telegram channel, when it's set up (app/telegram.py)
    _later(_quiet(_alert_interests()))  # each shopper: the new deals in the sections they picked (app/interests.py)
    return {k: v for k, v in got.items() if k != "deals"} | {"deals": len(got["deals"])}


def _public_site() -> str:
    return (os.getenv("SITE_URL") or "https://catchna.com").rstrip("/")


async def _alert_interests() -> int:
    """The new deals list to the shoppers who picked its sections: a notification in the bell, on the phone, and an
    email when they allowed alert emails. One message per shopper at most, as often as they chose."""
    got = await asyncio.to_thread(deals.current)
    made = await _db(interests.make_all, got.get("deals") or [], market.current().code, default=[]) or []
    for n in made:
        if n["email_alerts"] and accounts.email_enabled():
            await accounts.send_email(_mail_client, n["email"], n["name"], *mail.interest_deals(n, _public_site()))
        if push.enabled():
            try:
                await push.send(_mail_client, n)
            except Exception:
                log.exception("push failed")
    return len(made)


async def _post_telegram() -> None:
    if not telegram.enabled():
        return
    got = await asyncio.to_thread(deals.current)
    site = _public_site()
    if await telegram.maybe_post(got.get("deals") or [], site):
        log.info("telegram: deals digest posted")


async def _refresh_deals(force: bool = False) -> dict:
    _started("deals")
    token = agent.llm.background()  # waits for shoppers' searches
    before = await asyncio.to_thread(deals._saved)
    try:
        got = await deals.refresh(force)
    finally:
        agent.llm.background_end(token)
    if got.get("saved"):
        _later(keep_deal_pictures(before))
    return got


@app.post("/api/cron/deals-refresh")
async def refresh_deals(request: Request, force: bool = False):
    """Opens the shown deals' pages again once the list is over deals.REFRESH_HOURS old, so the page keeps fresh,
    checked deals even when a price list run is late or fails. Run by .github/workflows/price-pages.yml."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    return await _refresh_deals(force)


def _deals_later(got: dict) -> None:
    """A visit to an old list starts its re-check in the background (the visitor sees the list as it is meanwhile)."""
    when = got.get("checked_at")
    if when and time.time() - when > deals.REFRESH_HOURS * 3600 and not deals._BUSY.locked():
        _later(_refresh_deals())
    elif (any(d.get("image") and not d.get("pic") for d in got.get("deals") or [])
          and time.time() - _PICS_TRIED["at"] > deals.RETRY_AFTER and not deals._BUSY.locked()):
        _PICS_TRIED["at"] = time.time()  # a list saved before our copies (or whose copies failed): once an hour
        _later(keep_deal_pictures())


_PICS_TRIED = {"at": 0.0}


@app.post("/api/cron/pages")
async def build_pages(request: Request, limit: int = Query(pages.MAX_PAGES, ge=1, le=300)):
    """Makes the product pages (/p/<product>) from the price list, every offer opened on its store page first
    (app/pages.py). Run by .github/workflows/scrape-prices.yml after the deals."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    if skipped := await _skip_to_save("pages"):
        return skipped
    _started("pages")
    token = agent.llm.background()  # waits for shoppers' searches
    try:
        got = await pages.build(limit)
    finally:
        agent.llm.background_end(token)
        await asyncio.to_thread(give_back_memory)
    return {**got, "indexnow": await _tell_search_engines()} if isinstance(got, dict) else got


async def _tell_search_engines() -> dict:
    """After the product pages are checked again: Bing and the other IndexNow engines get the pages' addresses
    (app/indexnow.py), so new and changed prices show up in their results within hours."""
    try:
        listed = await _db(pages.listed, default=[]) or []
        index = await _price_index(listed)
        return await indexnow.submit(indexnow.page_urls(listed, list(index)))
    except Exception as e:  # a search-engine ping never fails the price job
        log.warning("indexnow: %s", type(e).__name__)
        return {"sent": 0}


@app.post("/api/cron/coupons")
async def refresh_coupons(request: Request):
    """Reads the affiliate networks' coupon feeds again (app/coupons.py). Run by scrape-prices.yml."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    token = agent.llm.background()  # waits for shoppers' searches
    try:
        return await coupons.refresh()
    finally:
        agent.llm.background_end(token)


@app.post("/api/cron/noon-index")
async def noon_index_build(request: Request, first: int = Query(0, ge=0, le=500), last: int = Query(19, ge=0, le=500)):
    """Reads noon's public product sitemap files first..last into the index of names and addresses (no prices) that
    searches show as "see it on noon" links (app/noon_index.py). Run weekly by noon-index.yml, 20 files per call."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    return await noon_index.build(first, last, market.current().code)


@app.post("/api/cron/noon-probe")
async def noon_probe(request: Request, pages: int = Query(20, ge=1, le=30)):
    """Checks from this server that noon's public product sitemaps and a sample of its product pages open for our
    crawler name (app/noon_index.py). Nothing is saved."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    return await noon_index.probe(pages)


@app.post("/api/cron/search-probe")
async def search_probe(request: Request, paid: bool = False, q: str = Query("", max_length=200)):
    """Checks from this server that each web search service answers, and that a repeated search comes from the
    cache (app/websearch.py probe). One search per service: the free ones, the monthly-quota ones with paid=true."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    return await websearch.probe(paid, q)


@app.post("/api/cron/store-search")
async def store_search_learn(request: Request, most: int = Query(storesearch.DISCOVER_PER_RUN, ge=1, le=40),
                             only: str = Query("", max_length=1000)):
    """Finds the smaller stores' own search pages (app/storesearch.py), the clock's daily job run by hand."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    token = agent.llm.background()
    try:
        return await storesearch.discover_due(most, only.split() or None)
    finally:
        agent.llm.background_end(token)


@app.post("/api/cron/llm-probe")
async def llm_probe(request: Request):
    """Asks every AI model this server could use one small page read (app/llm.py probe): answers, seconds, right or
    not, tokens. For the owner's "AI models check" workflow; one request of each model's free quota."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    return {"models": await agent.llm.probe()}


class PlanCompare(BaseModel):
    """One shopper chat (its turns, oldest first) planned by each model, for the owner's model comparison."""
    turns: list[str] = Field(default_factory=list, max_length=4)
    models: list[str] = Field(default_factory=list, max_length=6)  # "provider:model", e.g. "gemini:gemini-flash-latest"


@app.post("/api/cron/plan-compare")
async def plan_compare(body: PlanCompare, request: Request):
    """How each model understands one shopper chat: the plan the site would search with (agent.plan_turn, one model
    each, no market check, nothing saved or shown). With no turns: the models each provider offers now.
    For the "compare understanding" workflow."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    llm = agent.llm
    if not body.turns:
        async with httpx.AsyncClient(timeout=20) as client:
            providers = (["gemini"] if os.getenv("GEMINI_API_KEY") else []) + [p for p in llm.COMPAT if llm._configured(p)]
            return {"listed": {p: await llm._list_models(client, p) for p in providers}}
    messages = []
    for i, t in enumerate(body.turns):
        if i:
            messages.append({"role": "assistant", "text": "..."})
        messages.append({"role": "user", "text": t[:400]})

    async def one(name: str) -> dict:
        provider, _, model = name.partition(":")
        if provider != "gemini" and provider not in llm.COMPAT or not model:
            return {"model": name, "error": "unknown provider"}
        token, start = llm.only(provider, model), time.monotonic()
        try:
            plan = await agent.plan_turn(messages, market_check=False)
            keep = ("action", "request", "need_based", "kinds", "product", "queries", "web_queries", "requirements",
                    "preferences", "budget_min", "budget_max", "suggested_products", "reply", "question", "places")
            return {"model": name, "seconds": round(time.monotonic() - start, 1),
                    "plan": {k: plan.get(k) for k in keep if plan.get(k) not in (None, "", [], {})}}
        except Exception as e:  # (a model that can't answer is a result too)
            return {"model": name, "seconds": round(time.monotonic() - start, 1), "error": str(e)[:300]}
        finally:
            llm.only_end(token)
    return {"turns": body.turns, "results": await asyncio.gather(*(one(m) for m in body.models))}


@app.post("/api/cron/page-probe")
async def page_probe(request: Request, urls: str = Query(..., max_length=4000), wanted: str = Query("", max_length=40)):
    """Checks from this server how store pages answer us (app/agent.py probe_pages): robots.txt, our two ways of
    asking, the reader service. `urls`: up to 8 public https addresses, separated by spaces or commas."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    picked = []
    for u in re.split(r"[\s,]+", urls.strip())[:8]:
        if u and urlparse(u).scheme == "https" and await _public_host(urlparse(u).hostname or ""):
            picked.append(u)
    if not picked:
        raise HTTPException(400, "no public https address")
    return await agent.probe_pages(picked, wanted)


@app.post("/api/cron/page-load")
async def page_load(request: Request, n: int = Query(12, ge=1, le=20), together: bool = True):
    """How fast this server opens and reads n Amazon/Jumia product pages from the price list (app/agent.py
    probe_load), all at once like a search or one by one."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-cron-secret", ""), secret):
        raise HTTPException(403, "forbidden")
    return await agent.probe_load(n, together)


@app.get("/api/coupons")
async def coupons_api():
    return {"coupons": await _db(coupons.current, default=[])}


@app.get("/coupons")
async def coupons_page(request: Request):
    """Store promo codes, only from a network or the store itself (app/coupons.py)."""
    got = await _db(coupons.current, default=[])
    html = await asyncio.to_thread(_coupons_html, got or [], _site(request))
    return Response(_with_sponsored(html, await _spots("coupons")), media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=600"})


class BrandIn(BaseModel):
    link: str = Field(min_length=3, max_length=300)   # the brand's own shop, or its Instagram account
    name: str = Field("", max_length=80)


@app.post("/api/brands/submit")
def brand_submit(b: BrandIn, request: Request):
    """"ضيف البراند بتاعك": a shop is read and checked by the next run (Egyptian, clothes, readable); an Instagram
    account goes on the page once the owner okays it in /admin."""
    if _too_many("brand", client_id(request)):
        raise HTTPException(429, "too many today")
    got = brands.submit(b.link, b.name)
    if not got["ok"]:
        raise HTTPException(400, got["why"])
    log.info("BRAND %s: %s (%s)", got["kind"], b.link[:80], "new" if got["new"] else "known")
    return got


class BrandAdmin(BaseModel):
    link: str = Field(min_length=3, max_length=300)
    name: str = Field("", max_length=80)


@app.get("/api/admin/brands")
def admin_brands(request: Request):
    _need_admin(request)
    return JSONResponse({"brands": db.brand_list()}, headers=NO_INDEX)


@app.post("/api/admin/brands")
def admin_add_brand(b: BrandAdmin, request: Request):
    """The owner adds a brand: its shop (read by the next run) or its Instagram (on the page at once)."""
    _need_admin(request)
    got = brands.submit(b.link, b.name, source="owner")
    if not got["ok"]:
        raise HTTPException(400, got["why"])
    _BRANDS_PAGE.clear()
    return got


@app.post("/api/admin/brands/{domain}/{action}")
def admin_brand_action(domain: str, action: str, request: Request):
    """ok: an Instagram brand goes on the page; hide: off the page (a shop isn't read again); delete."""
    _need_admin(request)
    if action == "delete":
        found = db.brand_delete(domain)
    elif action in ("ok", "hide"):
        found = any(b["domain"] == domain for b in db.brand_list())
        db.brand_set(domain, status="active" if action == "ok" else "rejected",
                     **({} if action == "ok" else {"note": "شاله صاحب الموقع"}))
        if action == "ok" and not domain.startswith("ig:"):  # a shop turned down earlier: read again next run
            db.brand_set(domain, status="new", note="")
        if action == "hide":
            db.brand_delete_products(domain)
    else:
        raise HTTPException(404)
    if not found:
        raise HTTPException(404)
    _BRANDS_PAGE.clear()
    return {"ok": True}


_BRANDS_PAGE: dict = {}
BRANDS_PAGE_SECONDS = 600  # the products change twice a day: one page per filter is kept this long
BRANDS_PER_PAGE = 60
BRANDS_PAGES_KEPT = 60


def _keep_brands_page(key: tuple, html: str) -> None:
    """A made page, kept packed (~60 KB). Kept as text it took 1.2 MB (one emoji makes Python hold every letter in 4
    bytes), and up to 400 of them stayed, old ones too: crawlers walking the brands filled the server's 512 MB over
    some hours until any search stopped it (out of memory, 2026-12-27 and before)."""
    now = time.time()
    packed = zlib.compress(html.encode(), 1)
    pages = [k for k in list(_BRANDS_PAGE) if k != "facets"]
    old = [k for k in pages if now - (_BRANDS_PAGE.get(k) or (0,))[0] > BRANDS_PAGE_SECONDS]
    for k in old or pages[:len(pages) - BRANDS_PAGES_KEPT + 1 if len(pages) >= BRANDS_PAGES_KEPT else 0]:
        _BRANDS_PAGE.pop(k, None)
    _BRANDS_PAGE[key] = (now, packed)


def _kept_brands_page(key: tuple) -> str | None:
    hit = _BRANDS_PAGE.get(key)
    return zlib.decompress(hit[1]).decode() if hit and time.time() - hit[0] < BRANDS_PAGE_SECONDS else None
BRANDS_ORDERS = 24  # orders a first visit picks from at random (each one's pages stay cached; a next page keeps its seed)


def _brands_seed(seed: str, sort: str, look: str) -> str:
    """The shuffle of this visit's "every brand in turn" order: the one its earlier page used, else a new one at random
    (mahdy 2026-12-27: a returning shopper must see other brands and products first). Not for prices or a photo."""
    if sort not in ("", "new") or look:
        return ""
    if re.fullmatch(r"\d{1,4}", seed or ""):
        return seed
    return str(secrets.randbelow(BRANDS_ORDERS) + 1)


async def _brands_find(q: str, kind: str, g: str, size: str, max: str, brand: str, sort: str, page: int,
                       look: str, season: str = "", seed: str = "") -> tuple[list[dict], dict, list[dict], dict]:
    """The products the /brands page (and the app's brands tab, /api/brands) shows for these filters: (rows, facets,
    brands listed, the filters as applied). What's typed in the search box counts as filters too."""
    q = " ".join(q.split())[:60]
    kind = kind if kind in brands.KIND_NAMES else ""
    g = g if g in brands.GENDER_NAMES else ""
    season = season if season in brands.SEASON_NAMES else ""
    size = brands.size_name(size)[:12] if size else ""
    top = float(max) if re.fullmatch(r"\d{2,6}", max or "") else None
    brand = brand if re.fullmatch(r"(ig:)?[a-z0-9._-]{1,80}", brand or "") else ""
    sort = sort if sort in ("new", "cheap", "dear") else "new"
    page = min(max_(1, page), 50)
    look = look if re.fullmatch(r"[\w-]{6,20}", look or "") else ""
    seed = _brands_seed(seed, sort, look)
    shuffle = dict(seed=int(seed), featured=brands.FEATURED) if seed else {}
    if look in _LOOKS_COMING:  # opened before its list was ready (the chat's link): wait for it
        try:
            await asyncio.wait_for(asyncio.shield(_LOOKS_COMING[look]), 30)
        except (asyncio.TimeoutError, Exception):
            pass
    since = brands.shown_since()
    said: dict = {}

    def load():
        facets = _BRANDS_PAGE.get("facets")
        if not facets or time.time() - facets[0] > BRANDS_PAGE_SECONDS:
            facets = (time.time(), db.brand_facets(since), db.brand_list(("active",)))
            _BRANDS_PAGE["facets"] = facets
        # what was typed in the search box counts as filters too ("هودي حريمي XL mavin"), over a filter picked before
        said.update(brands.read_search(q, {b["domain"]: b["name"] for b in facets[2] if b["platform"] != "instagram"}))
        pick = dict(kind=said["kind"] or kind, gender=said["g"] or g, size=said["size"] or size, domain=said["brand"] or brand,
                    season=said["season"] or season)
        words = tuple(said["words"])
        if look:  # a shopper's photo: its look-alike products, most alike first, with the filters picked on them
            said.update(pick)
            urls = lookalike.recall(look)
            if urls is None:
                said["look_gone"] = True
                return [], facets[1], facets[2]
            rows = [r for r in db.brand_products_by_urls(urls) if r["seen_at"] > since
                    and (not pick["kind"] or r["kind"] == pick["kind"])
                    and (not pick["gender"] or r["gender"] in (pick["gender"], ""))
                    and (not pick["season"] or r.get("season", "") in (pick["season"], ""))
                    and (not pick["size"] or f'|{pick["size"]}|' in r["sizes"])
                    and (top is None or r["price"] <= top) and (not pick["domain"] or r["domain"] == pick["domain"])]
            if sort in ("cheap", "dear"):
                rows.sort(key=lambda r: r["price"], reverse=sort == "dear")
            said["hist"] = db.histories([r["url"] for r in rows[:BRANDS_PER_PAGE]],
                                        time.time() - (brands.DROP_DAYS + 2) * 86400) if rows else {}
            return rows[:BRANDS_PER_PAGE], facets[1], facets[2]
        # only this page's products (+1 to know a next page exists) come from the database: crawlers walk page 50,
        # and reading every earlier page's products too sent thousands of rows for 60 shown
        skip = BRANDS_PER_PAGE * (page - 1)
        rows = db.brand_products_find(since, words, max_price=top, limit=BRANDS_PER_PAGE + 1, order=sort, skip=skip,
                                      **shuffle, **pick)
        if not rows and words:  # a word no title has (often Arabic, "اسود"): the rest of the search still answers
            said["loose"] = True
            rows = db.brand_products_find(since, (), max_price=top, limit=BRANDS_PER_PAGE + 1, order=sort, skip=skip,
                                          **shuffle, **pick)
        # the pages slice rows[skip:skip + BRANDS_PER_PAGE] and count len(rows) for "more": the earlier pages' places
        # are held by this page's first product (only its brand picture is ever read from them)
        rows = rows[:1] * skip + rows if rows else rows
        said.update(pick)
        shown = rows[BRANDS_PER_PAGE * (page - 1):BRANDS_PER_PAGE * page]
        said["hist"] = db.histories([r["url"] for r in shown], time.time() - (brands.DROP_DAYS + 2) * 86400) if shown else {}
        return rows, facets[1], facets[2]
    rows, facets, listed = await _db(load, default=([], {"shops": {}, "kinds": {}, "sizes": {}}, [])) or \
        ([], {"shops": {}, "kinds": {}, "sizes": {}}, [])
    names = {b["domain"]: b["name"] for b in listed}
    _remember_links(rows, lambda r: names.get(r.get("domain")) or r.get("domain") or "")
    f = dict(q=q, kind=said.get("kind", kind), g=said.get("gender", g), season=said.get("season", season),
             size=said.get("size", size),
             max=max if top else "", brand=said.get("domain", brand), sort=sort,
             loose=" ".join(said.get("words") or []) if said.get("loose") else "",
             hist=said.get("hist") or {}, look=look, look_gone=bool(said.get("look_gone")), page=page, seed=seed)
    return rows, facets, listed, f


@app.get("/brands")
async def brands_page(request: Request, q: str = "", kind: str = "", g: str = "", size: str = "", max: str = "",
                      brand: str = "", sort: str = "new", page: int = 1, look: str = "", season: str = "", seed: str = ""):
    """Egyptian local clothing brands in one place: every product with its price and sizes for sale, read from the
    brand's own shop (app/brands.py). Filters are a plain form (works with no script, and search engines read it)."""
    site = _site(request)
    # a visit with no order of its own gets a new one each time: never kept by the browser or Render's edge
    cache = "public, max-age=600" if seed or sort not in ("", "new") else "private, no-cache"
    seed = _brands_seed(seed, sort, look)
    key = (" ".join(q.split())[:60], kind, g, size, max, brand, sort, page, site, look, season, seed)
    if not look and (hit := _kept_brands_page(key)):
        return Response(_with_sponsored(hit, await _spots("brands")), media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": cache})
    rows, facets, listed, f = await _brands_find(q, kind, g, size, max, brand, sort, page, look, season, seed)
    page = f.pop("page")
    html = await asyncio.to_thread(_brands_html, rows, facets, listed, site, f, page)
    if not look and not is_bot(request):  # (a crawler asks for each address once)
        await asyncio.to_thread(_keep_brands_page, key, html)
    html = _with_sponsored(html, await _spots("brands"))
    if look:  # one shopper's photo: not a page for search engines, nor for shared caches
        return Response(html, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "private, max-age=600", "X-Robots-Tag": "noindex"})
    return Response(html, media_type="text/html; charset=utf-8", headers={"Cache-Control": cache})


@app.get("/en/brands")
async def english_brands(request: Request, q: str = "", kind: str = "", g: str = "", size: str = "", max: str = "",
                         brand: str = "", sort: str = "new", page: int = 1, look: str = "", season: str = "",
                         seed: str = ""):
    """The local brands page in English: same products and filters as /brands."""
    site = _site(request)
    cache = "public, max-age=600" if seed or sort not in ("", "new") else "private, no-cache"
    seed = _brands_seed(seed, sort, look)
    key = ("en", " ".join(q.split())[:60], kind, g, size, max, brand, sort, page, site, look, season, seed)
    if not look and (hit := _kept_brands_page(key)):
        return _html(hit, cache)
    rows, facets, listed, f = await _brands_find(q, kind, g, size, max, brand, sort, page, look, season, seed)
    page = f.pop("page")
    html = await asyncio.to_thread(_brands_html, rows, facets, listed, site, f, page, "en")
    if not look and not is_bot(request):  # (a crawler asks for each address once)
        await asyncio.to_thread(_keep_brands_page, key, html)
    if look:
        return Response(html, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "private, max-age=600", "X-Robots-Tag": "noindex"})
    return _html(html, cache)


@app.get("/api/brands")
async def brands_api(q: str = "", kind: str = "", g: str = "", size: str = "", max: str = "", brand: str = "",
                     sort: str = "new", page: int = 1, look: str = "", season: str = "", seed: str = ""):
    """The /brands page as data, for the phone app's brands tab: the same products, filters and choices. The answer's
    "seed" goes back with the next page (the same shuffled order)."""
    cache = ("private, max-age=300" if look else "public, max-age=300" if seed or sort not in ("", "new")
             else "private, no-cache")
    rows, facets, listed, f = await _brands_find(q, kind, g, size, max, brand, sort, page, look, season, seed)
    page = f.pop("page")
    got = await asyncio.to_thread(_brands_data, rows, facets, listed, f, page)
    return JSONResponse(got, headers={"Cache-Control": cache})


max_ = max  # (the /brands page's "max" price filter shadows max() inside it)

BRAND_SIZES_MIN = 15  # a size goes in the size filter once this many products have it for sale


def _brands_choices(facets: dict, listed: list[dict], lang: str = "ar") -> tuple[dict, list[dict], list, list[str], list]:
    """What the brands filters offer: (shops by domain, Instagram brands, kinds with counts, sizes, shop choices)."""
    shops = {b["domain"]: {**b, "name": brands.clean_name(b["name"], b["domain"])} for b in listed
             if b["platform"] != "instagram"}
    insta = [b for b in listed if b["platform"] == "instagram"]
    names = brands.KIND_NAMES if lang != "en" else english.BRAND_KINDS
    kinds = [(k, f"{names[k]} ({n})") for k, n in sorted(facets.get("kinds", {}).items(),
                                                                      key=lambda x: -x[1]) if k in brands.KIND_NAMES]
    counted: dict[str, int] = {}
    for raw, n in facets.get("sizes", {}).items():  # (sizes read before the dictionary counted under their name)
        if (z := brands.size_name(raw)) and "/" not in z:
            counted[z] = counted.get(z, 0) + n
    sizes = sorted([z for z, n in counted.items() if n >= BRAND_SIZES_MIN
                    and re.fullmatch(r"\d?X{0,3}[SML]|\d{2}(\.5)?|ONE SIZE", z)], key=brands.size_key)
    shop_opts = sorted(((d, f"{shops[d]['name']} ({n})") for d, n in facets.get("shops", {}).items() if d in shops),
                       key=lambda x: x[1].lower())
    return shops, insta, kinds, sizes, shop_opts


FACE_WIDTH = 160  # pixels: a brand's round picture is ~64 wide


BRAND_FEATURED_FRONT = 3  # a featured brand's avatar lands among this many first ones


def _brand_faces(rows: list[dict], shops: dict, facets: dict, seed: str = "") -> list[dict]:
    """Every brand as a round avatar (like stories): in the visit's shuffled order (each brand gets its turn in front,
    mahdy 2026-12-27; a featured one among the first few), else most products first. Each one's picture is its first
    product in this list, else any of its products; a brand with none shows its initial."""
    pic: dict[str, str] = {d: brands.small_image(u, FACE_WIDTH) for d, u in (facets.get("faces") or {}).items() if u}
    seen: set[str] = set()
    for r in rows:
        if r["domain"] not in seen and r.get("image"):
            seen.add(r["domain"])
            pic[r["domain"]] = brands.small_image(r["image"], FACE_WIDTH)
    counts = facets.get("shops", {})
    order = sorted((d for d, n in counts.items() if d in shops and n), key=lambda d: (-counts[d], d))
    if seed:
        rng = random.Random(f"faces{seed}")
        rng.shuffle(order)
        for d in [d for d in order if d in brands.FEATURED]:
            order.remove(d)
            order.insert(rng.randrange(min(BRAND_FEATURED_FRONT, len(order) + 1)), d)
    return [{"v": d, "name": shops[d]["name"], "n": counts[d], "image": pic.get(d, "")} for d in order]


def _brand_card(r: dict, shops: dict, hist: dict, now: float) -> dict:
    """One product as both the page and the app show it: sizes from our one dictionary (XS-6XL, numbers, children's
    ages), a drop only when we measured it ourselves."""
    kids = r.get("gender") == "kids"
    return {"name": (shops.get(r["domain"]) or {}).get("name") or r["domain"], "image": brands.small_image(r.get("image") or ""),
            "sizes": [brands.size_label(x) for x in brands.clean_sizes(r["sizes"], kids)],
            "every": [brands.size_label(x) for x in brands.clean_sizes(r["all_sizes"], kids)],
            "drop": brands.real_drop(r["price"], hist.get(r["url"], []), now),
            "hours": max_(1, round((now - r["seen_at"]) / 3600))}


def _brands_data(rows: list[dict], facets: dict, listed: list[dict], f: dict, page: int) -> dict:
    """/api/brands: the page's products and choices as data (the app draws them itself)."""
    shops, insta, kinds, sizes, shop_opts = _brands_choices(facets, listed)
    more = len(rows) > BRANDS_PER_PAGE * page
    faces = _brand_faces(rows, shops, facets, f.get("seed") or "")
    rows = rows if f.get("look") else rows[BRANDS_PER_PAGE * (page - 1):BRANDS_PER_PAGE * page]
    now = time.time()
    out = []
    for r in rows:
        c = _brand_card(r, shops, f.get("hist") or {}, now)
        out.append({"url": r["url"], "title": r["title"], "price": r["price"], "old_price": r.get("old_price"),
                    "image": c["image"], "brand": c["name"], "domain": r["domain"], "kind": r.get("kind") or "",
                    "sizes": c["sizes"], "every": c["every"] if not r["sizes"] else [], "drop": c["drop"],
                    "hours": c["hours"]})
    return {"products": out, "more": more, "page": page,
            "filters": {k: f.get(k) or "" for k in ("q", "kind", "g", "season", "size", "max", "brand", "sort", "look")},
            "seed": f.get("seed") or "",
            "loose": f.get("loose") or "", "look_gone": bool(f.get("look_gone")),
            "kinds": [{"v": k, "name": t} for k, t in kinds],
            "genders": [{"v": k, "name": v} for k, v in brands.GENDER_NAMES.items()],
            "seasons": [{"v": k, "name": v} for k, v in brands.SEASON_NAMES.items()],
            "sizes": [{"v": z, "name": brands.size_label(z)} for z in sizes],
            "brands": [{"v": d, "name": shops[d]["name"], "n": facets.get("shops", {}).get(d, 0)}
                       for d, _ in shop_opts],
            "instagram": [{"name": b["name"], "handle": b["instagram"]} for b in insta],
            "faces": faces, "total": len(rows) if f.get("look") else None}


def _brands_html(rows: list[dict], facets: dict, listed: list[dict], site: str, f: dict, page: int,
                 lang: str = "ar") -> str:
    """The local brands page; lang "en": the same products and filters in English (/en/brands)."""
    from html import escape as e
    from urllib.parse import urlencode
    ar = lang != "en"
    money = _money if ar else _money_en
    money_h = _money_h if ar else _money_en_h
    base = "/brands" if ar else "/en/brands"
    size_label = brands.size_label if ar else english.size_label
    genders = brands.GENDER_NAMES if ar else english.GENDERS
    seasons = brands.SEASON_NAMES if ar else english.SEASONS
    kind_names = brands.KIND_NAMES if ar else english.BRAND_KINDS

    def L(arabic: str, eng: str) -> str:
        return arabic if ar else eng
    shops, insta, kinds, sizes, shop_opts = _brands_choices(facets, listed, lang)
    more = len(rows) > BRANDS_PER_PAGE * page
    faces = _brand_faces(rows, shops, facets, f.get("seed") or "")
    rows = rows[BRANDS_PER_PAGE * (page - 1):BRANDS_PER_PAGE * page]
    now = time.time()
    cards = []
    for r in rows:
        c = _brand_card(r, shops, f.get("hist") or {}, now)
        name, has, every, drop, hours = c["name"], c["sizes"], c["every"], c["drop"], c["hours"]
        if not ar:  # (the card's sizes were written in Arabic words for children's ages)
            kids = r.get("gender") == "kids"
            has = [size_label(x) for x in brands.clean_sizes(r["sizes"], kids)]
            every = [size_label(x) for x in brands.clean_sizes(r["all_sizes"], kids)]
        sz = (f'<span class="szs" aria-label="{L("المقاسات المتاحة", "Sizes in stock")}">'
              + "".join(f'<i dir="auto">{e(z)}</i>' for z in has[:6])
              + (f'<i class="more">+{len(has) - 6}</i>' if len(has) > 6 else "") + '</span>'
              if has else
              L(f'<span class="sz">بييجي مقاسات <b dir="auto">{e(" · ".join(every[:10]))}</b>، اتأكد من مقاسك في صفحته</span>',
                f'<span class="sz">Comes in <b dir="auto">{e(" · ".join(every[:10]))}</b>; check your size on its page</span>')
              if every and not r["sizes"] else "")
        # a drop we measured ourselves is said plainly; the brand's own crossed-out price stays faded as its word
        strike = (L(f'<span class="save">📉 أقل {drop["pct"]}% من أقل سعر شفناه في 30 يوم ({_money(drop["was"])})</span>',
                    f'<span class="save">📉 {drop["pct"]}% below the lowest price we saw in 30 days '
                    f'({money(drop["was"])})</span>')
                  if drop else
                  f'<span class="claim"><s>{money(r["old_price"])}</s> {L("حسب البراند", "says the brand")}</span>'
                  if r.get("old_price") else "")
        off = (round(100 * (1 - r["price"] / r["old_price"])) if r.get("old_price") and r["old_price"] > r["price"] else 0)
        # orange: a drop we measured; grey: the brand's own crossed-out price (its word, not ours)
        flag = (f'<b class="flag drop">-{drop["pct"]}%</b>' if drop else
                f'<b class="flag said">-{off}%</b>' if off >= 5 else "")
        cards.append(
            f'<div class="deal bc"><a class="dl" {_store_href(r["url"], "brands")} target="_blank" rel="noopener nofollow">'
            f'<span class="pic">{_pic(c["image"], "", "👕")}<span class="bn" dir="auto">{e(name)}</span>{flag}</span>'
            f'<span class="t" dir="auto">{e(r["title"])}</span><span class="p">{money_h(r["price"])}</span>{strike}'
            f'{sz}<span class="chk">'
            + L(f"السعر والمقاسات من موقع البراند من {hours} ساعة",
                f"Price and sizes from the brand's site, {hours} hour{'s' if hours != 1 else ''} ago")
            + '</span></a></div>')

    def opts(pairs, chosen):
        return "".join(f'<option value="{e(v)}"{" selected" if v == chosen else ""}>{e(t)}</option>' for v, t in pairs)
    form = (f'<form class="bf" id="bf" method="get" action="{base}">'
            + (f'<input type="hidden" name="look" value="{e(f["look"])}">' if f.get("look") else "") +
            f'<div class="search sg"><input name="q" value="{e(f["q"])}" '
            f'placeholder="{L("اسم البراند، أو هودي حريمي XL...", "A brand, or women hoodie XL...")}" '
            f'aria-label="{L("دوّر في منتجات البراندات", "Search the brands\' products")}" autocomplete="off" '
            f'role="combobox" aria-autocomplete="list" '
            f'aria-controls="sgl" aria-expanded="false"><ul id="sgl" role="listbox" hidden></ul></div><div class="sel">'
            f'<select name="kind" aria-label="{L("النوع", "Kind")}"><option value="">{L("كل الأنواع", "All kinds")}</option>'
            f'{opts(kinds, f["kind"])}</select>'
            f'<select name="g" aria-label="{L("لمين", "For")}"><option value="">{L("الكل", "Everyone")}</option>'
            f'{opts(list(genders.items()), f["g"])}</select>'
            f'<select name="season" aria-label="{L("الموسم", "Season")}"><option value="">{L("صيفي وشتوي", "Summer and winter")}</option>'
            f'{opts(list(seasons.items()), f["season"])}</select>'
            f'<select name="size" aria-label="{L("المقاس", "Size")}"><option value="">{L("أي مقاس", "Any size")}</option>'
            f'{opts([(z, size_label(z)) for z in sizes], f["size"])}</select>'
            f'<input name="max" value="{e(f["max"])}" inputmode="numeric" placeholder="{L("أقصى سعر", "Max price")}" '
            f'aria-label="{L("أقصى سعر", "Max price")}">'
            f'<select name="brand" aria-label="{L("البراند", "Brand")}"><option value="">{L("كل البراندات", "All brands")}</option>'
            f'{opts(shop_opts, f["brand"])}</select>'
            f'<select name="sort" aria-label="{L("الترتيب", "Sort")}">'
            f'{opts([("new", L("كل البراندات بالدور", "Every brand in turn")), ("cheap", L("الأرخص", "Cheapest")), ("dear", L("الأغلى", "Most expensive"))], f["sort"])}</select>'
            f'<button class="go" type="submit">{L("دوّر", "Search")}</button>'
            f'<button class="go cam" id="bcam" type="button" title="{L("دوّر بصورة", "Search with a photo")}" '
            f'aria-label="{L("دوّر بصورة", "Search with a photo")}">📷 {L("بصورة", "Photo")}</button>'
            f'<input id="bphoto" type="file" accept="image/*" hidden></div><p class="sz" id="bpmsg" hidden></p></form>')
    # search by photo (like the chat's camera button): the page makes the picture small, and the products that look
    # most like it are shown (app/lookalike.py); before their fingerprints are ready, a model says what it shows and
    # those words fill the search box (kind, for men/women, color...). Nothing is saved
    form += ('<script>(function(){var b=document.getElementById("bcam"),i=document.getElementById("bphoto"),'
             'm=document.getElementById("bpmsg");function say(t){m.textContent=t;m.hidden=!t}'
             'b.addEventListener("click",function(){i.click()});'
             'i.addEventListener("change",function(){var f=i.files[0];i.value="";if(!f)return;'
             'var u=URL.createObjectURL(f),im=new Image();im.onerror=function(){say("مقدرتش أفتح الصورة دي. جرّب JPG أو سكرين شوت.")};'
             'im.onload=function(){var k=Math.min(1,768/Math.max(im.width,im.height)),c=document.createElement("canvas");'
             'c.width=Math.round(im.width*k);c.height=Math.round(im.height*k);var g=c.getContext("2d");g.fillStyle="#fff";'
             'g.fillRect(0,0,c.width,c.height);g.drawImage(im,0,0,c.width,c.height);URL.revokeObjectURL(u);'
             'say("بشوف الصورة...");b.disabled=true;'
             'fetch("/api/image",{method:"POST",headers:{"Content-Type":"application/json"},'
             'body:JSON.stringify({image:c.toDataURL("image/jpeg",0.82),text:"",lang:"ar",look:true})})'
             '.then(function(r){return r.json().then(function(d){return[r,d]})})'
             '.then(function(x){var r=x[0],d=x[1];b.disabled=false;'
             'if(!r.ok){say(typeof d.detail=="string"?d.detail:"مش قادر أشوف الصور دلوقتي.");return}'
             'if(!d.product){say("مش لاقي منتج واضح في الصورة. صوّره لوحده وقريب، أو اكتب نوعه.");return}'
             'if(d.look){say("بجيبلك الحاجات اللي شبهها...");location.href="/brands?look="+encodeURIComponent(d.look);return}'
             'say("شايف في الصورة: "+d.label);location.href="/brands?q="+encodeURIComponent(d.label)})'
             '.catch(function(){b.disabled=false;say("مش قادر أشوف الصور دلوقتي.")})};im.src=u})})()</script>')
    if not ar:
        form = english.translate(form, english.BRANDS_PHOTO)
    # a choice applies at once (shoppers pick a size and expect the list to change, live 2026-12-13); the address
    # keeps only the filters chosen
    form += ('<script>(function(){var f=document.getElementById("bf");function go(){var q=new URLSearchParams();'
             'new FormData(f).forEach(function(v,k){if(v&&!(k=="sort"&&v=="new"))q.append(k,v)});'
             'location.href="' + base + '"+(q.toString()?"?"+q:"")}'
             'f.addEventListener("submit",function(e){e.preventDefault();go()});'
             'f.querySelectorAll("select").forEach(function(s){s.addEventListener("change",go)})})()</script>')
    # suggestions while typing (no request to the server): the brands, kinds, sizes and genders the page has, by the
    # first letters of any of their words. Picking one sets that filter (mahdy 2026-12-13)
    tips = ([["brand", d, b["name"], f'{b["name"]} {d.split(".")[0]}'] for d, b in shops.items()
             if facets.get("shops", {}).get(d)] +
            [["kind", k, kind_names[k], f'{kind_names[k]} {brands.KIND_WORDS.get(k, "")}']
             for k, _ in kinds] +
            [["g", k, v, f"{v} {brands.GENDER_WORDS.get(k, '')}"] for k, v in genders.items()] +
            [["season", k, v, f"{v} {brands.SEASON_WORDS.get(k, '')}"] for k, v in seasons.items()] +
            [["size", z, f"{L('مقاس', 'Size')} {size_label(z)}", z] for z in sizes])
    form += ('<script>(function(){var T=' + json.dumps(tips, ensure_ascii=False).replace("</", "<\\/") + ','
             + L('L={brand:"براند",kind:"نوع",g:"لمين",season:"موسم",size:"مقاس"},',
                 'L={brand:"Brand",kind:"Kind",g:"For",season:"Season",size:"Size"},') + 'f=document.getElementById("bf"),i=f.q,u=document.getElementById("sgl"),cur=-1;'
             'function fd(x){return String(x).toLowerCase().replace(/[أإآ]/g,"ا").replace(/ة/g,"ه").replace(/ى/g,"ي")}'
             'function show(){var w=fd(i.value).trim().split(/\\s+/).pop()||"",h=[];cur=-1;'
             'if(w.length>=2)T.forEach(function(t){var ws=fd(t[3]).split(/[\\s._-]+/);var s=ws.some(function(x){return x.indexOf(w)==0})?0:fd(t[3]).indexOf(w)>=0?1:2;if(s<2)h.push([s,t])});'
             'h.sort(function(a,b){return a[0]-b[0]});h=h.slice(0,8);'
             'u.innerHTML=h.map(function(x,n){var t=x[1];return "<li role=option data-n="+n+"><b>"+t[2].replace(/[<&]/g,"")+"</b><span>"+L[t[0]]+"</span></li>"}).join("");'
             'u.hidden=!h.length;i.setAttribute("aria-expanded",String(!!h.length));u._h=h}'
             'function pick(n){var t=u._h[n][1],ws=i.value.trim().split(/\\s+/);ws.pop();i.value=ws.join(" ");f[t[0]].value=t[1];'
             'if(f[t[0]].value!=t[1]){var o=document.createElement("option");o.value=t[1];o.textContent=t[2];f[t[0]].appendChild(o);f[t[0]].value=t[1]}'
             'f.requestSubmit()}'
             'i.addEventListener("input",show);'
             'i.addEventListener("keydown",function(e){var n=u.children.length;if(u.hidden||!n)return;'
             'if(e.key=="ArrowDown"||e.key=="ArrowUp"){e.preventDefault();cur=(cur+(e.key=="ArrowDown"?1:n-1))%n;'
             '[].forEach.call(u.children,function(c,k){c.setAttribute("aria-selected",String(k==cur))})}'
             'else if(e.key=="Enter"&&cur>=0){e.preventDefault();pick(cur)}else if(e.key=="Escape")u.hidden=true});'
             'u.addEventListener("mousedown",function(e){var li=e.target.closest("li");if(li){e.preventDefault();pick(+li.dataset.n)}});'
             'i.addEventListener("blur",function(){setTimeout(function(){u.hidden=true},150)})})()</script>')
    args = {k: v for k, v in f.items() if v and not (k == "sort" and v == "new")
            and k not in ("loose", "hist", "look_gone")}
    pager = (f'<a class="cta" href="{base}?{e(urlencode({**args, "page": page + 1}))}">'
             f'{L("المنتجات اللي بعدها ←", "Next products →")}</a>' if more else "")
    loose = (L(f'<p class="when">مالقيناش "{e(f["loose"])}" في أسماء المنتجات، فدي كل اللي يطابق باقي اختياراتك.</p>',
               f'<p class="when">No product name has "{e(f["loose"])}", so here is everything that matches your other '
               'choices.</p>')
             if f.get("loose") and cards else "")
    if f.get("look"):
        loose = (L('<p class="when">📷 دي أقرب المنتجات لصورتك من البراندات المصرية، من الأشبه للأقل. '
                   'تقدر تختار المقاس أو السعر من فوق. <a href="/brands">ارجع لكل المنتجات</a></p>',
                   '<p class="when">📷 The Egyptian brands\' products closest to your photo, most alike first. You can '
                   'pick a size or price above. <a href="/en/brands">Back to all products</a></p>') if cards else "")
    if f.get("look_gone"):
        cards, loose = [], ""
    # the brands as round avatars to flip through, and the kinds as quick chips (mahdy 2026-12-19: catch the eye,
    # make shoppers browse more)
    def face(b: dict) -> str:
        on = f.get("brand") == b["v"]
        img = f'<b>{e(b["name"][:1].upper())}</b>' + (  # the initial stays if the picture fails
            f'<img src="{e(b["image"])}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">'
            if b["image"] else "")
        return (f'<a class="face{" on" if on else ""}" href="{base}?{e(urlencode({"brand": b["v"]}))}"'
                f'{" aria-current=true" if on else ""}><span class="ring">{img}</span>'
                f'<span class="fn" dir="auto">{e(b["name"])}</span></a>')
    total = sum(facets.get("shops", {}).values())
    site_word = L("السعر والمقاسات من موقع البراند", "Price and sizes from the brand's site")
    strip = ('<section class="bhero"><div class="bstats">'
             f'<span><b>{len(faces)}</b> {L("براند", "brands")}</span><span><b>{total:,}</b> {L("منتج", "products")}</span>'
             f'<span>{site_word}</span></div>'
             f'<nav class="faces" aria-label="{L("البراندات", "The brands")}">'
             + (f'<a class="face all{"" if f.get("brand") else " on"}" href="{base}"><span class="ring"><b>✦</b></span>'
                f'<span class="fn">{L("الكل", "All")}</span></a>')
             + "".join(face(b) for b in faces) + '</nav>'
             + '<nav class="kchips" aria-label="' + L("الأنواع", "Kinds") + '">'
             + f'<a href="{base}"{"" if f.get("kind") else " aria-current=true"}>{L("كله", "Everything")}</a>'
             + "".join(f'<a href="{base}?{e(urlencode({"kind": k}))}"{" aria-current=true" if f.get("kind") == k else ""}>'
                       f'{e(kind_names[k])}</a>' for k, _ in kinds[:14])
             + '</nav></section>') if faces and not f.get("look") else ""
    body = (f'{loose}<div class="grid bgrid">{"".join(cards)}</div>{pager}' if cards else
            (L('<p class="empty">الصورة دي قديمة شوية ومبقتش محفوظة عندنا. دوس "📷 بصورة" وابعتها تاني.</p>',
               '<p class="empty">This photo is a bit old and no longer kept. Tap "📷 Photo" and send it again.</p>')
             if f.get("look_gone") else
             L('<p class="empty">مفيش حاجة شبه الصورة بالفلاتر دي. <a href="/brands?look=' + e(f["look"]) + '">شيل الفلاتر</a> '
               'أو <a href="/brands">ارجع لكل المنتجات</a>.</p>',
               '<p class="empty">Nothing like the photo with these filters. <a href="/en/brands?look=' + e(f["look"]) + '">'
               'Remove the filters</a> or <a href="/en/brands">go back to all products</a>.</p>') if f.get("look") else
             L('<p class="empty">مفيش منتجات بالفلاتر دي دلوقتي. <a href="/brands">امسح الفلاتر</a>.</p>',
               '<p class="empty">No products with these filters right now. <a href="/en/brands">Clear the filters</a>.</p>')))
    blist = "".join(f'<li><a href="{base}?brand={e(d)}"><span dir="auto">{e(b["name"])}</span>'
                    f'<b>{facets.get("shops", {}).get(d, 0)} {L("منتج", "products")}</b></a></li>'
                    for d, b in sorted(shops.items(), key=lambda x: -facets.get("shops", {}).get(x[0], 0))
                    if facets.get("shops", {}).get(d))
    ilist = "".join(f'<li><a href="https://www.instagram.com/{e(b["instagram"])}/" target="_blank" rel="noopener nofollow">'
                    f'<span dir="auto">{e(b["name"])}</span><b dir="ltr">@{e(b["instagram"])}</b></a></li>' for b in insta)
    lists = ((f'<h2>{L("البراندات", "The brands")} ({len([1 for d in shops if facets.get("shops", {}).get(d)])})</h2>'
              f'<ul class="plist">{blist}</ul>' if blist else "") +
             (L('<h2>براندات بتبيع على انستجرام</h2><p class="lead">الأسعار عندهم في الرسايل غالباً، فبنحط لينك الأكونت بس '
                'من غير سعر.</p>',
                '<h2>Brands that sell on Instagram</h2><p class="lead">Their prices are usually given in messages, so we '
                'list the account\'s link without a price.</p>') + f'<ul class="plist">{ilist}</ul>' if ilist else ""))
    add = (L('<h2>عندك براند أو تعرف براند مصري؟</h2>', '<h2>Have a brand, or know an Egyptian brand?</h2>')
           + '<form class="bf" id="addBrand"><div class="sel">'
           + L('<input name="link" required maxlength="300" dir="ltr" placeholder="لينك الموقع أو الانستجرام" aria-label="لينك البراند">'
               '<input name="name" maxlength="80" placeholder="اسم البراند" aria-label="اسم البراند">'
               '<button class="go" type="submit">ضيفه</button>',
               '<input name="link" required maxlength="300" dir="ltr" placeholder="Site or Instagram link" aria-label="Brand link">'
               '<input name="name" maxlength="80" placeholder="Brand name" aria-label="Brand name">'
               '<button class="go" type="submit">Add it</button>')
           + '</div><p class="when" id="addMsg"></p></form>'
           '<script>document.getElementById("addBrand").addEventListener("submit",async function(ev){ev.preventDefault();'
           'var m=document.getElementById("addMsg"),b=Object.fromEntries(new FormData(this));m.textContent="...";'
           'var r=await fetch("/api/brands/submit",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(b)}).catch(function(){return null});'
           + L('if(r&&r.ok){var d=await r.json();this.reset();m.textContent=d.kind=="instagram"?"شكراً! هنراجع الأكونت ونضيفه قريب.":'
               '"شكراً! هنقرا الموقع في المراجعة الجاية (مرتين في اليوم)، ولو بيبيع لبس في مصر هيظهر هنا.";}'
               'else{var w=r?(await r.json().catch(function(){return {}})).detail:"";m.textContent=typeof w=="string"&&w?w:"متبعتش، جرّب تاني";}});</script>',
               'if(r&&r.ok){var d=await r.json();this.reset();m.textContent=d.kind=="instagram"?"Thanks! We\'ll review the account and add it soon.":'
               '"Thanks! We\'ll read the site in the next review (twice a day); if it sells clothes in Egypt it will show up here.";}'
               'else{var w=r?(await r.json().catch(function(){return {}})).detail:"";m.textContent=typeof w=="string"&&w?w:"Not sent, try again";}});</script>'))
    style = ('<style>.bf{display:flex;flex-direction:column;gap:6px;margin:6px 0 12px}.bf .sel{display:flex;flex-wrap:wrap;gap:6px}'
             '.bf select,.bf .sel input{height:40px;border:1px solid var(--border);border-radius:10px;background:var(--card);'
             'color:var(--text);font:inherit;font-size:14px;padding:0 10px;min-width:0;flex:1 1 130px}.bf .go{border:0;cursor:pointer;'
             'font:inherit;font-weight:600;flex:0 0 90px}.bf .cam{background:var(--soft);color:var(--text);border:1px solid var(--border)}.sz{font-size:12.5px;color:var(--muted)}.sz b{color:var(--text)}'
             '.sg{position:relative}#sgl{position:absolute;top:100%;inset-inline:0;z-index:5;list-style:none;margin:4px 0 0;padding:4px;'
             'background:var(--card);border:1px solid var(--border);border-radius:12px;box-shadow:0 8px 24px rgba(0,0,0,.12)}'
             '#sgl li{display:flex;justify-content:space-between;gap:8px;padding:9px 10px;border-radius:8px;cursor:pointer}'
             '#sgl li span{font-size:12px;color:var(--muted)}#sgl li:hover,#sgl li[aria-selected=true]{background:var(--soft)}'
             # the brand's name right under the picture, where the eye looks first (mahdy 2026-12-14)
             '.deal .bn{align-self:flex-start;max-width:100%;margin:6px 0 2px;padding:2px 9px;border-radius:20px;'
             'background:var(--soft);color:var(--ink);font-size:12.5px;font-weight:700;white-space:nowrap;overflow:hidden;'
             'text-overflow:ellipsis}'
             '#totop{position:fixed;bottom:18px;inset-inline-end:18px;z-index:20;width:46px;height:46px;border-radius:50%;'
             'border:0;background:var(--accent);color:var(--on);font-size:22px;cursor:pointer;box-shadow:0 4px 14px rgba(0,0,0,.25)}'
             '@media (max-width:760px){#totop{bottom:calc(80px + env(safe-area-inset-bottom,0px))}}'  # above the bottom bar
             + BRANDS_LOOK + '</style>')
    if not ar:
        return _fill(_shell_en("en/brands", site, style, "brands"),
                     "Egyptian clothing brands in one place: prices and sizes in stock | Catchna",
                     "Every product of Egypt's local clothing brands (hoodies, dresses, jeans, t-shirts...) with its price "
                     "and the sizes in stock, from each brand's own site, filtered by kind, size and price.",
                     "Egyptian clothing brands in one place",
                     "Every local brand product with its price and sizes in stock, from each brand's own site.",
                     strip + form + body + lists + add + TO_TOP_EN)
    title = "براندات لبس مصرية في مكان واحد: الأسعار والمقاسات المتاحة | Catchna"
    return (_shell("brands", site, style).replace("{TITLE}", title)
            .replace("{DESC}", "كل منتجات البراندات المصرية المحلية (هوديز، فساتين، جينز، تيشيرتات...) بأسعارها والمقاسات "
                               "المتاحة من موقع كل براند، وفلتر بالنوع والمقاس والسعر.")
            .replace("{H1}", "براندات لبس مصرية في مكان واحد")
            .replace("{LEAD}", "كل منتجات اللوكال براندز بالسعر والمقاسات المتاحة، من موقع كل براند نفسه.")
            .replace("{BODY}", strip + form + body + lists + add + TO_TOP))


# the brands page's look (mahdy 2026-12-19: "something that catches the eye and makes shoppers browse more"): a banner
# with the brands as round avatars to flip through, kinds as quick chips, filters in one scrolling row on phones, and
# fashion cards: tall photo filling the card, brand and discount on the photo, sizes as small chips
BRANDS_LOOK = (
    '.bhero{position:relative;overflow:hidden;margin:4px 0 14px;padding:16px 14px 10px;border-radius:22px;color:#fff;'
    'background:radial-gradient(120% 140% at 100% 0%,#14B8A6 0%,#0F766E 45%,#0B3B37 100%)}'
    '.bhero:after{content:"";position:absolute;inset:auto -40px -60px auto;width:220px;height:220px;border-radius:50%;'
    'background:radial-gradient(circle,rgba(253,186,116,.45),transparent 65%);pointer-events:none}'
    '.bstats{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:13px;opacity:.95;margin-bottom:10px}.bstats b{font:700 18px Rubik,sans-serif}'
    '.faces{display:flex;gap:12px;overflow-x:auto;scrollbar-width:none;padding:4px 2px 8px;scroll-snap-type:x proximity}'
    '.faces::-webkit-scrollbar{display:none}'
    '.face{flex:none;width:74px;display:flex;flex-direction:column;align-items:center;gap:5px;color:#fff;text-decoration:none;'
    'scroll-snap-align:start}'
    '.ring{position:relative;display:grid;place-items:center;width:66px;height:66px;border-radius:50%;padding:3px;'
    'background:conic-gradient(from 200deg,#FDBA74,#FB923C,#F472B6,#5EEAD4,#FDBA74);transition:transform .2s}'
    '.ring img,.ring b{width:100%;height:100%;border-radius:50%;border:3px solid #0F766E;background:#fff;object-fit:cover;'
    'display:grid;place-items:center;font:700 22px Rubik,sans-serif;color:#0F766E}'
    '.ring img{position:absolute;inset:3px;width:calc(100% - 6px);height:calc(100% - 6px)}'
    '.face:hover .ring{transform:scale(1.06)}.face.on .ring{background:#fff}'
    '.fn{max-width:100%;font-size:12px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}'
    '.kchips{display:flex;gap:6px;overflow-x:auto;scrollbar-width:none;padding-top:4px}.kchips::-webkit-scrollbar{display:none}'
    '.kchips a{flex:none;padding:6px 14px;border-radius:999px;background:rgba(255,255,255,.14);color:#fff;text-decoration:none;'
    'font-size:13.5px;font-weight:600;border:1px solid rgba(255,255,255,.22);transition:background .2s}'
    '.kchips a:hover{background:rgba(255,255,255,.26)}.kchips a[aria-current]{background:#fff;color:#0B5F58}'
    '.bgrid{grid-template-columns:repeat(auto-fill,minmax(176px,1fr));gap:14px}'
    '.deal.bc{padding:0;overflow:hidden;border-radius:18px}'
    '.bc .pic{aspect-ratio:3/4;border-radius:0;margin:0;background:var(--card2)}'
    '.bc .pic img{object-fit:cover;transition:transform .4s}.bc:hover .pic img{transform:scale(1.05)}'
    '.bc .dl{gap:3px}.bc .dl>:not(.pic){margin-inline:10px}.bc .chk{margin-bottom:10px;font-size:11px;color:var(--muted)}'
    '.bc .pic .bn{position:absolute;bottom:8px;inset-inline-start:8px;max-width:calc(100% - 16px);margin:0;'
    'background:rgba(255,255,255,.92);color:#0B5F58;box-shadow:0 2px 8px rgba(0,0,0,.15);backdrop-filter:blur(4px)}'
    '.flag{position:absolute;top:8px;inset-inline-end:8px;padding:2px 9px;border-radius:999px;background:var(--deal-bg);color:#fff;'
    'font:700 12.5px Rubik,sans-serif}.flag.said{background:rgba(15,31,28,.78)}'
    '.bc .t{margin-top:8px;font-weight:500}.bc .p{font-size:19px}'
    '.szs{display:flex;flex-wrap:wrap;gap:4px;margin-top:4px}.szs i{font-style:normal;font-size:11.5px;font-weight:600;'
    'padding:1px 7px;border-radius:7px;border:1px solid var(--border2);color:var(--text)}.szs .more{color:var(--muted)}'
    '@media (max-width:640px){.bgrid{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}'
    '.bf .sel{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;padding-bottom:2px}.bf .sel::-webkit-scrollbar{display:none}'
    '.bf select,.bf .sel input{flex:0 0 auto;width:auto;max-width:170px;border-radius:999px}.bf .go{flex:0 0 auto;padding:0 16px;border-radius:999px}'
    # the "add a brand" form is not a filter row: its boxes take the whole width (they ran off the screen's edge)
    '#addBrand .sel{flex-wrap:wrap;overflow:visible}#addBrand .sel input{flex:1 1 100%;max-width:none;border-radius:10px}'
    '#addBrand .go{flex:1 1 100%;height:42px;border-radius:10px}}'
    '@media (prefers-reduced-motion:reduce){.bc .pic img,.ring{transition:none}}'
)


# a long list of products: once scrolled down, one tap goes back to the search and filters (mahdy 2026-12-14)
TO_TOP = ('<button id="totop" type="button" aria-label="ارجع لفوق" title="ارجع لفوق" hidden>↑</button>'
          '<script>(function(){var b=document.getElementById("totop");function s(){b.hidden=scrollY<900}'
          'addEventListener("scroll",s,{passive:true});s();'
          'b.addEventListener("click",function(){scrollTo({top:0,behavior:"smooth"})})})()</script>')
TO_TOP_EN = TO_TOP.replace('aria-label="ارجع لفوق" title="ارجع لفوق"', 'aria-label="Back to top" title="Back to top"')


DEALS_WAIT = 8               # seconds a visitor waits for the database's list when there's no copy to show
DEALS_KEEP_SECONDS = 120     # a kept copy older than this is shown while the list is read again in the background
_DEALS_READ: dict = {}       # {"task": the database read running now}: visitors share one read


async def _read_deals() -> dict:
    """deals.current() from the database, kept for the next visitors (one read at a time, shared)."""
    task = _DEALS_READ.get("task")
    if task is None or task.done():
        task = asyncio.ensure_future(asyncio.to_thread(lambda: deals.remember(deals.current())))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())  # a failed read is logged by the caller
        _DEALS_READ["task"] = task
    return await asyncio.shield(task)


async def _deals_now() -> dict | None:
    """The shown deals list without making a visitor hang on a busy database: the kept copy (read again in the
    background once it's DEALS_KEEP_SECONDS old), and the database only when no copy is there or a newer list was
    saved, for at most DEALS_WAIT seconds; then the copy anyway. None only when there's no copy and the database
    didn't answer (just after a restart): the page says to come back in a moment, never "no deals"."""
    kept = deals.kept()
    if kept and not kept["stale"]:
        if time.time() - kept["at"] > DEALS_KEEP_SECONDS:
            _later(_quiet(_read_deals()))
        return deals.still_shown(kept["got"])
    try:
        return await asyncio.wait_for(_read_deals(), DEALS_WAIT)
    except Exception as e:  # busy (the read goes on and is kept when it ends) or failed
        log.warning("deals list: database %s, showing %s", type(e).__name__ or "busy",
                    "the kept copy" if kept else "the come-back page")
        return deals.still_shown(kept["got"]) if kept else None


async def _quiet(coro) -> None:
    try:
        await coro
    except Exception as e:
        log.warning("deals list: background read failed: %s", type(e).__name__)


DEALS_NOT_READY = "لحظة، بنجهز العروض. الصفحة هتفتح لوحدها كمان ثواني."


@app.get("/api/deals")
async def deals_api():
    got = await _deals_now()
    if got is None:
        raise HTTPException(503, DEALS_NOT_READY, headers={"Retry-After": "15"})
    _deals_later(got)
    _remember_deals(got)
    # the phone app shows the same tabs and section names as /deals: whether we measured the discount ourselves
    # (deals.proven) and the section's Arabic name come with each deal. Same order and numbers as the page: the real
    # deals (💯) first, with the price we saw ourselves as "before" (never the store's crossed-out number)
    return JSONResponse({**got, "deals": await asyncio.to_thread(_deals_for_app, got.get("deals") or [], random.Random())},
                        headers={"Cache-Control": "private, no-cache"})


_TOP_DEALS: dict = {}


@app.get("/api/deals/top")
async def top_deals_api():
    """The home page's strip (site and app): the strongest discounts we confirmed ourselves, a few stores and sections
    mixed (deals.top). Asked by the page after it has shown, so it never holds up the first view; an empty list (too
    few confirmed, or the list not ready yet) shows no strip."""
    got = await _deals_now()
    if not got:
        return JSONResponse({"deals": []}, headers={"Cache-Control": "no-store"})
    _deals_later(got)
    _remember_deals(got)
    key = (got.get("checked_at"), len(got.get("deals") or []))
    if _TOP_DEALS.get("key") != key or time.time() - _TOP_DEALS.get("at", 0) > 3600:  # (a "sure" deal ages out)
        _TOP_DEALS.update(key=key, at=time.time(), deals=await asyncio.to_thread(_top_for_app, got.get("deals") or []))
    rows = _TOP_DEALS["deals"]
    return JSONResponse({"deals": rows, "checked_at": got.get("checked_at")},
                        headers={"Cache-Control": "public, max-age=600" if rows else "no-store"})


def _top_for_app(rows: list[dict]) -> list[dict]:
    now = time.time()
    return [{k: v for k, v in {**_deal_for_app(d, now), "store_en": english.store(d.get("url") or "", d.get("store") or "")}.items()
             if k in TOP_FIELDS} for d in deals.top(rows, now)]


# only what a strip card shows (the price history alone was most of the bytes): our server's monthly bandwidth is small
TOP_FIELDS = {"title", "url", "image", "price", "was", "was_from", "pct", "kind", "real", "category", "category_name",
              "checked_at", "proven", "sure", "store", "store_name", "store_en"}


def _deals_for_app(rows: list[dict], rng=None) -> list[dict]:
    """The app's deals tab: the page's cards, in a new order each visit like the page (rng None: the list's own)."""
    now = time.time()
    out = [_deal_for_app(d, now) for d in deals.sure_first(rows)]
    return [out[i] for i in _visit_order([_deal_weight(d) for d in out], rng)] if rng else out


def _deal_for_app(d: dict, now: float) -> dict:
    held = deals.sure(d, now)
    if held:
        d = {**d, "was": held["was"], "pct": held["pct"], "was_from": "seen"}
    return {**d, "proven": bool(held) or deals.proven(d), "sure": held,
            "category_name": deals.category_name(d.get("category") or ""), "store_name": _store_name(d)}


def _store_name(d: dict) -> str:
    """The store's name as the /deals page's store filter writes it (one name per site, whatever the page said)."""
    dom = coupons.domain_of(d.get("url") or "")
    return coupons.store_name(dom) if dom in coupons.STORE_NAMES else (d.get("store") or dom)


_DEALS_PAGE: dict = {}


@app.get("/deals")
async def deals_page(request: Request):
    """Today's best deals, as a plain page search engines can read (people find it from Google)."""
    got = await _deals_now()
    site = _site(request)
    if got is None:  # just restarted and the database is busy: come back in a moment (search engines: 503 = later)
        page = (_shell("deals", site, '<meta http-equiv="refresh" content="6">').replace("{TITLE}", "عروض النهارده").replace("{DESC}", DEALS_NOT_READY)
                .replace("{H1}", "عروض النهارده").replace("{LEAD}", DEALS_NOT_READY).replace("{BODY}", ""))
        return Response(page, status_code=503, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store", "Retry-After": "15"})
    _deals_later(got)
    key = (got.get("checked_at"), len(got.get("deals") or []), site)
    if _DEALS_PAGE.get("key") != key:  # the list changes twice a day: the page is made once per list, off the loop
        _DEALS_PAGE.update(key=key, parts=await asyncio.to_thread(_deals_parts, got, site))
    _remember_deals(got)
    # each visit puts the cards in a new order (_deals_join), so no browser or edge keeps the page; an empty list is
    # never kept either: the next visit gets the list once it's there
    cache = "private, no-cache" if got.get("deals") else "no-store"
    return Response(_with_sponsored(_deals_join(_DEALS_PAGE["parts"], random.Random()), await _spots("deals")), media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": cache})


@app.get("/p")
async def products_page(request: Request):
    """Every product page with checked offers, by section (people and search engines find the product pages here)."""
    got = await _db(pages.listed, default=[]) or []
    site = _site(request)
    index = await _price_index(got)
    key = (tuple((p["slug"], p.get("checked_at")) for p in got), site, id(index))
    if _PRODUCTS_PAGE.get("key") != key:  # the pages change every couple of hours: made once per change, off the loop
        _PRODUCTS_PAGE.update(key=key, html=await asyncio.to_thread(_products_html, got, site, index))
    return Response(_with_sponsored(_PRODUCTS_PAGE["html"], await _spots("prices")), media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=600"})


_PRODUCTS_PAGE: dict = {}
_PRICE_INDEX: dict = {}
INDEX_STALE_SECONDS = 3 * 3600  # product pages only link from the index: they have it made again this rarely
INDEX_REBUILD_SECONDS = 600  # a product page checked again changes the list: the index is made again at most this often


async def _price_index(listed: list[dict]) -> dict:
    """The price index pages (app/priceindex.py) for the listed product pages, made again when the list changed (at
    most every INDEX_REBUILD_SECONDS: a shopper opening a product page checks it again and changes the list)."""
    key = tuple((p["slug"], p.get("checked_at")) for p in listed)
    if _PRICE_INDEX.get("key") == key or (
            "index" in _PRICE_INDEX and time.time() - _PRICE_INDEX.get("at", 0) < INDEX_REBUILD_SECONDS):
        return _PRICE_INDEX.get("index") or {}
    urls = [o["url"] for p in listed for o in pages.fresh_offers(p)]
    hist = await _db(db.histories, urls, time.time() - (priceindex.DAYS + 5) * 86400, default={}) if urls else {}
    index = await asyncio.to_thread(priceindex.build, listed, hist or {})
    _PRICE_INDEX.update(key=key, index=index, at=time.time(), html={})
    return index


def _kept_index() -> dict:
    """The last price index made, for a product page (its sizes, cheaper alternatives and market links): never
    waited for. A server just started has none until someone opens /prices, so the boxes were missing after every
    deploy (live 2026-12-23): none yet, or a stale one, is made in the background for the next visitor."""
    if (not _PRICE_INDEX.get("making")
            and ("index" not in _PRICE_INDEX or time.time() - _PRICE_INDEX.get("at", 0) > INDEX_STALE_SECONDS)):
        _PRICE_INDEX["making"] = True

        async def make():
            try:
                await _price_index(await _db(pages.listed, default=[]) or [])
            finally:
                _PRICE_INDEX.pop("making", None)
        _later(_quiet(make()))
    return _PRICE_INDEX.get("index") or {}


@app.get("/prices")
async def price_index_home(request: Request):
    """Every price index page: each section's average price and where it's going, by size and brand."""
    index = await _price_index(await _db(pages.listed, default=[]) or [])
    return await _index_response(request, index, None)


@app.get("/prices/{section}")
@app.get("/prices/{section}/{facet}")
async def price_index_page(request: Request, section: str = UrlPart(..., max_length=40, pattern="^[a-z0-9_-]+$"),
                           facet: str | None = None):
    """"أسعار شاشات 55 بوصة في مصر": one section, or one brand or size in it (app/priceindex.py)."""
    if facet is not None and not re.fullmatch(r"[a-z0-9-]{1,40}", facet):
        raise HTTPException(404)
    index = await _price_index(await _listed())
    path = section + (f"/{facet}" if facet else "")
    if path not in index:
        return _moved_up(request, "/prices", *([section] if facet and section in index else []))
    return await _index_response(request, index, path)


@app.get("/guides")
async def guides_home(request: Request):
    """Every buying guide that has enough checked products now (app/guides.py)."""
    index = await _price_index(await _db(pages.listed, default=[]) or [])
    html = await asyncio.to_thread(_guides_html, index, None, _site(request))
    return Response(_with_sponsored(html, await _spots("guides")), media_type="text/html; charset=utf-8", headers={"Cache-Control": "public, max-age=600"})


@app.get("/guides/{slug}")
async def guide_page(request: Request, slug: str = UrlPart(..., max_length=80, pattern="^[a-z0-9-]+$")):
    """"أحسن موبايل تحت 10 آلاف جنيه": written advice + the checked products in that band (app/guides.py)."""
    guide = guides.get(slug)
    if not guide:
        raise HTTPException(404, "مفيش دليل بالاسم ده")
    index = await _price_index(await _db(pages.listed, default=[]) or [])
    html = await asyncio.to_thread(_guides_html, index, guide, _site(request))
    return Response(_with_sponsored(html, await _spots("guides")), media_type="text/html; charset=utf-8", headers={"Cache-Control": "public, max-age=600"})


# ---------- store pages (app/storepages.py): what our own checks say about each store ----------

async def _stores() -> dict:
    """{slug: store} from the listed product pages and today's deals (made again with the price index)."""
    listed = await _listed()
    got = await _deals_now() or {"deals": []}
    key = (tuple((p["slug"], p.get("checked_at")) for p in listed), got.get("checked_at"), len(got.get("deals") or []))
    if _STORES.get("key") != key:
        _STORES.update(key=key, stores=await asyncio.to_thread(
            storepages.build, listed, got.get("deals") or [], pages.fresh_offers), html={})
    return _STORES["stores"]


_STORES: dict = {}


@app.get("/stores")
async def stores_home(request: Request):
    """Every store we follow, with what our checks say about it."""
    return await _stores_response(request, None)


# ---------- the shopper's list (app/shoplist.py): several products, each at its cheapest checked store ----------

LIST_JS = """<script>(function(){var K='dh-list';function get(){try{return JSON.parse(localStorage.getItem(K))||[]}catch(e){return []}}
function show(b){var on=get().indexOf(b.dataset.list)>=0;b.setAttribute('aria-pressed',on);
b.querySelector('span').textContent=on?'✓ في قايمة مشترياتك':'+ ضيف لقايمة مشترياتك'}
document.querySelectorAll('[data-list]').forEach(function(b){show(b);b.addEventListener('click',function(){var l=get(),
i=l.indexOf(b.dataset.list);if(i>=0)l.splice(i,1);else{l.push(b.dataset.list);l=l.slice(-40)}
try{localStorage.setItem(K,JSON.stringify(l))}catch(e){}show(b)})})})();</script>"""


def _list_button(slug: str, name: str) -> str:
    from html import escape as e
    return (f'<p class="lrow"><button class="lbtn" type="button" data-list="{e(slug)}" aria-pressed="false" '
            f'aria-label="{e("قايمة المشتريات: " + name)}"><span>+ ضيف لقايمة مشترياتك</span></button> '
            '<a href="/list">شوف القايمة وإجماليها ←</a></p>'
            '<style>.lrow{display:flex;gap:12px;align-items:center;flex-wrap:wrap}.lbtn{height:40px;padding:0 16px;'
            'border-radius:999px;border:1px solid var(--accent);background:var(--card);color:var(--ink);font:inherit;'
            'font-weight:600;cursor:pointer}.lbtn[aria-pressed=true]{background:var(--soft)}</style>' + LIST_JS)


@app.get("/api/list")
async def list_api(s: str = Query("", max_length=4200)):
    """The prices of a shopper's list (slugs joined by commas, kept on their device)."""
    slugs = list(dict.fromkeys(x for x in s.split(",") if re.fullmatch(r"[a-z0-9-]{1,100}", x)))[:shoplist.MAX_ITEMS]

    def read():
        return [(slug, pages.get(slug)) for slug in slugs]
    got = await _db(read, default=None)
    if got is None:
        raise HTTPException(503, "حاول تاني كمان شوية")
    out = await asyncio.to_thread(shoplist.build, got, pages.fresh_offers)
    _remember_links([{**st, "title": i["name"], "store": st["store_name"]} for i in out["items"] for st in i["stores"]])
    return out


async def _compare_rows(s: str) -> list[dict]:
    slugs = list(dict.fromkeys(x for x in s.split(",") if re.fullmatch(r"[a-z0-9-]{1,100}", x)))[:compare.MAX]

    def read():
        got = [(slug, pages.get(slug)) for slug in slugs]
        urls = [o["url"] for _, p in got if p for o in pages.fresh_offers(p)]
        return got, (db.histories(urls, time.time() - (pricechart.DAYS + 1) * 86400) if urls else {})
    out = await _db(read, default=None)
    if out is None:
        raise HTTPException(503, "حاول تاني كمان شوية")
    rows = await asyncio.to_thread(compare.build, out[0], out[1] or {})
    _remember_links([{"url": r["url"], "title": r["name"], "store": r["store"]} for r in rows])
    return rows


@app.get("/api/compare")
async def compare_api(s: str = Query("", max_length=420)):
    """Up to 4 products side by side (slugs joined by commas): the app's compare screen, the site's /compare."""
    rows = await _compare_rows(s)
    return {"items": [r | {"store_name": _store_name(r)} for r in rows], "labels": compare.LABELS}


COMPARE_JS = """<script>(function(){var K='dh-cmp';function get(){try{return JSON.parse(localStorage.getItem(K))||[]}catch(e){return []}}
function put(l){try{localStorage.setItem(K,JSON.stringify(l))}catch(e){}}
function show(b){var l=get(),on=l.indexOf(b.dataset.cmp)>=0;b.setAttribute('aria-pressed',on);
b.querySelector('span').textContent=on?'✓ في المقارنة ('+l.length+')':'⚖️ قارن';var a=document.getElementById('cmpgo');
if(a){a.hidden=l.length<2;a.href='/compare?s='+encodeURIComponent(l.join(','))}}
document.querySelectorAll('[data-cmp]').forEach(function(b){show(b);b.addEventListener('click',function(){var l=get(),
i=l.indexOf(b.dataset.cmp);if(i>=0)l.splice(i,1);else{l.push(b.dataset.cmp);l=l.slice(-4)}put(l);show(b)})});
var box=document.getElementById('cmpnone');if(box){var l=get();if(l.length>1)location.replace('/compare?s='+encodeURIComponent(l.join(',')))}
document.querySelectorAll('[data-uncmp]').forEach(function(a){a.addEventListener('click',function(){var l=get(),
i=l.indexOf(a.dataset.uncmp);if(i>=0){l.splice(i,1);put(l)}})})})();</script>"""


def _compare_button(slug: str) -> str:
    from html import escape as e
    return (f'<p class="lrow"><button class="lbtn" type="button" data-cmp="{e(slug)}" aria-pressed="false">'
            '<span>⚖️ قارن</span></button> <a id="cmpgo" href="/compare" hidden>شوف المقارنة ←</a></p>' + COMPARE_JS)


COMPARE_STYLE = """<style>
.cmpw{overflow-x:auto;margin:0 -4px}.cmp{border-collapse:separate;border-spacing:0;width:100%;min-width:520px;font-size:14px}
.cmp th,.cmp td{border-bottom:1px solid var(--border);padding:8px;text-align:start;vertical-align:top}
.cmp th{color:var(--muted);font-weight:500;width:110px;position:sticky;inset-inline-start:0;background:var(--bg,var(--card))}
.cmp{table-layout:fixed}.cmp td{min-width:130px;overflow-wrap:anywhere}.cmp .pic{display:block;width:96px;height:96px;margin:0 0 6px}.cmp .nm{font-weight:700;color:inherit}
.cmp .best{color:var(--ok,#16a34a);font-weight:800}.cmp .x{font-size:12.5px;color:var(--muted)}
</style>"""


@app.get("/compare")
async def compare_page(request: Request, s: str = Query("", max_length=420)):
    """Products side by side. The address holds the products (so it can be shared); with none, the shopper's
    compare list on their device opens it."""
    from html import escape as e
    from urllib.parse import quote
    rows = await _compare_rows(s) if s else []
    keys = [k for k in compare.LABELS if any(k in r["specs"] for r in rows)]
    if len(rows) >= 2:
        def line(label, cells):
            return f"<tr><th>{label}</th>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"
        mk = {"lowest": "🟢", "low": "🟢", "usual": "⚪", "high": "🟠"}
        others = lambda r: ",".join(x["slug"] for x in rows if x is not r)
        trs = [line("", [f'<span class="pic">{_pic(r["image"], "", _CATEGORY_ICON.get(r["category"], "🛒"))}</span>'
                         f'<a class="nm" href="/p/{e(r["slug"])}" dir="auto">{e(r["name"])}</a>' for r in rows]),
               line("أرخص سعر", [f'<a class="{"best" if r["cheapest"] else ""}" {_store_href(r["url"], "compare")} '
                                 f'target="_blank" rel="noopener nofollow sponsored">{_money(r["price"])}</a>'
                                 + (' <span class="x">الأرخص هنا</span>' if r["cheapest"] else "") for r in rows]),
               line("في", [e(_store_name(r)) for r in rows]),
               line("أغلى سعر", [_money(r["high"]) for r in rows]),
               line("المتاجر", [count_ar(r["stores"], "متجر") for r in rows]),
               line("السعر النهارده", [f'{mk[r["market"]["kind"]]} {e(r["market"]["text"])}' if r["market"] else
                                       '<span class="x">لسه بنجمع تاريخ السعر</span>' for r in rows]),
               line("البراند", [e(r["brand"]) or "—" for r in rows])]
        trs += [line(compare.LABELS[k], [e(r["specs"].get(k, "—")) for r in rows]) for k in keys]
        trs.append(line("", [f'<a class="x" data-uncmp="{e(r["slug"])}" href="/compare?s={quote(others(r))}">شيله من '
                             'المقارنة</a>' for r in rows]))
        body = (f'<div class="cmpw"><table class="cmp">{"".join(trs)}</table></div>'
                '<p class="when">كل سعر هنا اتأكدنا منه في صفحة المتجر في آخر ساعات، والمواصفات زي ما المتاجر '
                'كاتباها. الأسعار بتتغير، فبص على السعر في صفحة المتجر قبل ما تطلب.</p>')
        lead = f"{count_ar(len(rows), 'منتج')} جنب بعض: السعر والمتاجر والمواصفات."
    else:
        body = ('<p class="empty" id="cmpnone">اختار منتجين أو أكتر: افتح أي منتج من <a href="/p">الأسعار</a> ودوس '
                '"⚖️ قارن"، أو دوس "قارن" جنب أي بديل أرخص.</p>')
        lead = "قارن لحد 4 منتجات جنب بعض."
    page = (_shell("compare", _site(request), INDEX_STYLE + COMPARE_STYLE + '<meta name="robots" content="noindex">')
            .replace("{TITLE}", "قارن المنتجات | Catchna").replace("{DESC}", "قارن أسعار ومواصفات المنتجات جنب بعض.")
            .replace("{H1}", "قارن المنتجات").replace("{LEAD}", lead).replace("{BODY}", body + COMPARE_JS))
    return Response(page, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})


@app.get("/list")
async def list_page(request: Request):
    """The shopper's list: drawn in the browser from /api/list (the list is on their device, so no indexing)."""
    head = (INDEX_STYLE + '<meta name="robots" content="noindex">'
            '<style>.li{display:flex;gap:10px;align-items:center;background:var(--card);border:1px solid var(--border);'
            'border-radius:14px;padding:8px;margin:0 0 8px}.li .pic{flex:none;width:64px;height:64px;margin:0}'
            '.li .d{flex:1;min-width:0}.li .d a{font-weight:600;color:inherit}.li small{display:block;color:var(--muted)}'
            '.li button{border:0;background:none;color:var(--muted);font-size:20px;cursor:pointer;padding:6px}'
            '.tot{background:var(--soft);color:var(--ink);border-radius:14px;padding:12px 14px;margin:10px 0}'
            '.tot b{font-size:20px}</style>')
    body = ('<div id="lst"><p class="empty">بنحسب...</p></div>'
            '<p class="when">كل سعر هنا اتأكدنا منه في صفحة المتجر في آخر ساعات، والأسعار بتتغير. القايمة محفوظة على '
            'جهازك بس. ضيف منتجات من صفحات <a href="/p">الأسعار</a> بزرار "ضيف لقايمة مشترياتك".</p>'
            + LIST_PAGE_JS)
    page = (_shell("list", _site(request), head).replace("{TITLE}", "قايمة مشترياتك | Catchna")
            .replace("{DESC}", "كل منتج في قايمتك بأرخص سعر اتأكدنا منه، والإجمالي.")
            .replace("{H1}", "قايمة مشترياتك").replace("{LEAD}", "كل منتج بأرخص سعر اتأكدنا منه، والإجمالي، والمتاجر "
                                                          "اللي عندها كله.").replace("{BODY}", body))
    return Response(page, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})


LIST_PAGE_JS = """<script>(function(){var K='dh-list',box=document.getElementById('lst');
function get(){try{return JSON.parse(localStorage.getItem(K))||[]}catch(e){return []}}
function esc(t){var d=document.createElement('div');d.textContent=t==null?'':String(t);return d.innerHTML}
function money(n){var c=Math.round(Math.abs(n)*100),w=Math.floor(c/100),f=c%100;return w.toLocaleString('en-US')+(f?'<span class=dp>.</span><sup class=fr>'+(f<10?'0':'')+f+'</sup>':'')+' ج.م'}
function go(u){return '/go?src=list&u='+encodeURIComponent(u)}
function draw(){var l=get();if(!l.length){box.innerHTML='<p class="empty">قايمتك فاضية. افتح أي منتج من <a href="/p">الأسعار</a> ودوس "ضيف لقايمة مشترياتك".</p>';return}
fetch('/api/list?s='+encodeURIComponent(l.join(','))).then(function(r){if(!r.ok)throw r;return r.json()}).then(function(d){
var h='';d.items.forEach(function(i){var others=i.stores.length>1?' · وفي '+esc(i.stores[1].store_name)+' بـ '+money(i.stores[1].price):'';
h+='<div class="li"><span class="pic">'+(i.image&&/^https:/.test(i.image)?'<img src="'+esc(i.image)+'" alt="" loading="lazy" referrerpolicy="no-referrer">':'<span class="ph">🛒</span>')+'</span>'+
'<div class="d"><a href="/p/'+esc(i.slug)+'" dir="auto">'+esc(i.name)+'</a><small><a href="'+go(i.best.url)+'" rel="nofollow sponsored noopener" target="_blank">'+money(i.best.price)+' في '+esc(i.best.store_name)+'</a>'+others+'</small></div>'+
'<button type="button" data-rm="'+esc(i.slug)+'" aria-label="شيله من القايمة">×</button></div>'});
d.missing.forEach(function(m){h+='<div class="li"><div class="d">'+esc(m.name||m.slug)+'<small>مفيش سعر متأكد منه دلوقتي</small></div><button type="button" data-rm="'+esc(m.slug)+'" aria-label="شيله من القايمة">×</button></div>'});
if(d.items.length){h+='<div class="tot">الإجمالي بأرخص سعر لكل منتج: <b>'+money(d.total)+'</b><br><small>'+(d.stores_needed==1?'من متجر واحد':d.stores_needed==2?'من متجرين':'من '+d.stores_needed+' متاجر')+'</small>';
d.one_store.forEach(function(s){h+='<br>كله من '+esc(s.store_name)+': '+money(s.total)});h+='</div>'}
box.innerHTML=h}).catch(function(){box.innerHTML='<p class="empty">مقدرناش نحسب دلوقتي، جرّب تاني بعد شوية.</p>'})}
box.addEventListener('click',function(e){var b=e.target.closest('[data-rm]');if(!b)return;var l=get().filter(function(x){return x!==b.dataset.rm});
try{localStorage.setItem(K,JSON.stringify(l))}catch(x){}draw()});draw()})();</script>"""


@app.get("/for-stores")
async def for_stores(request: Request):
    """"عندك متجر؟": a store asks to be listed, free (we check its prices on its own pages like any store's), or asks
    about a paid spot. The form goes to the feedback box on /admin (kind "store")."""
    return Response(_for_stores_html(_site(request)), media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=3600"})


def _for_stores_html(site: str) -> str:
    body = (
        '<nav class="crumbs" aria-label="مكانك"><a href="/">Catchna</a> › <a href="/stores">المتاجر</a> › '
        '<span>عندك متجر؟</span></nav>'
        '<h2>الظهور عندنا ببلاش</h2><ul class="tips">'
        '<li><b>من غير رسوم:</b> منتجاتك تظهر في البحث وفي العروض وصفحات الأسعار زي أي متجر، والعميل بيروح لصفحتك يشتري منها.</li>'
        '<li><b>السعر من صفحتك:</b> بنقرا السعر والمخزون والمقاس من صفحة المنتج عندك وقت ما العميل بيدور، فمحتاجين صفحات '
        'منتجات بتفتح من غير تسجيل دخول وفيها السعر.</li>'
        '<li><b>العروض الحقيقية بتكسب:</b> الخصم اللي شفنا سعره القديم بنفسنا بيطلع عليه "عرض حقيقي"، والترتيب على السعر '
        'والمناسب للعميل، مش على مين بيدفع.</li></ul>'
        '<h2>أماكن الإعلان</h2><p>في أماكن عليها كلمة "إعلان" فوق صفحة العروض وصفحات المتاجر، لبراندك أو عرض معين. '
        'منفصلة تمامًا عن الترتيب والأسعار المتأكدة. لو مهتم اكتبلنا في الرسالة.</p>'
        '<h2>ابعتلنا</h2><form id="sf" class="sform">'
        '<label>اسم المتجر<input name="name" required maxlength="80"></label>'
        '<label>لينك الموقع<input name="site" required maxlength="200" dir="ltr" placeholder="https://"></label>'
        '<label>بتبيع إيه؟<input name="what" maxlength="200" placeholder="موبايلات، أجهزة منزلية، ميكب..."></label>'
        '<label>رقم أو إيميل نتواصل عليه<input name="contact" required maxlength="120" dir="ltr"></label>'
        '<label>عايز إيه؟<select name="want"><option value="list">أظهر في Catchna ببلاش</option>'
        '<option value="ads">أسأل عن مكان إعلان</option><option value="both">الاتنين</option></select></label>'
        '<label>حاجة تانية (اختياري)<textarea name="more" maxlength="800" rows="3"></textarea></label>'
        '<button class="btn" type="submit">ابعت</button><p id="sfm" role="status"></p></form>'
        '<script>document.getElementById("sf").addEventListener("submit",function(e){e.preventDefault();var f=e.target,'
        'm=document.getElementById("sfm"),d=new FormData(f),W={list:"ظهور ببلاش",ads:"مكان إعلان",both:"ظهور ببلاش + إعلان"};'
        'var s=(d.get("site")||"").trim();if(!/^https?:\\/\\/[^\\s.]+\\.[^\\s]+$/.test(s)){m.textContent="اكتب لينك الموقع كامل، زي https://example.com";return}'
        'var msg="متجر: "+d.get("name")+"\\nالموقع: "+s+"\\nبيبيع: "+(d.get("what")||"-")+"\\nعايز: "+W[d.get("want")]+'
        '(d.get("more")?"\\n"+d.get("more"):"");f.querySelector("button").disabled=true;'
        'fetch("/api/feedback",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({kind:"store",'
        'message:msg,contact:d.get("contact")||"",lang:"ar"})}).then(function(r){if(!r.ok)throw r;f.reset();'
        'm.textContent="وصلتنا، هنكلمك قريب. شكرًا!"}).catch(function(){m.textContent="ماتبعتتش، جرّب تاني بعد شوية."})'
        '.finally(function(){f.querySelector("button").disabled=false})});</script>')
    head = (INDEX_STYLE + "<style>.tips{padding-inline-start:20px}.tips li{margin:6px 0}.sform{display:grid;gap:10px;"
            "max-width:520px}.sform label{display:grid;gap:4px;font-weight:600;font-size:14px}.sform input,.sform select,"
            ".sform textarea{font:inherit;padding:9px 12px;border-radius:10px;border:1px solid var(--border);"
            "background:var(--card);color:var(--text)}.sform .btn{justify-self:start;height:42px;padding:0 22px;"
            "border-radius:999px;border:0;background:var(--accent);color:#fff;font:inherit;font-weight:700;cursor:pointer}"
            "</style>")
    return (_shell("for-stores", site, head)
            .replace("{TITLE}", "عندك متجر أونلاين؟ اظهر في Catchna ببلاش | Catchna")
            .replace("{DESC}", "ضيف متجرك في Catchna من غير رسوم: منتجاتك تظهر في البحث والعروض وصفحات الأسعار، "
                               "والسعر بيتقري من صفحتك نفسها.")
            .replace("{H1}", "عندك متجر أونلاين؟")
            .replace("{LEAD}", "اظهر للناس اللي بتدور على أرخص سعر في مصر، ببلاش.")
            .replace("{BODY}", body))


@app.get("/stores/{slug}")
async def store_page(request: Request, slug: str = UrlPart(..., max_length=60, pattern="^[a-z0-9-]+$")):
    """"عروض بي تك النهارده": one store's checked deals and the products where it's the cheapest."""
    return await _stores_response(request, slug)


@app.get("/stores/{slug}/{cat}")
async def store_category_page(request: Request, slug: str = UrlPart(..., max_length=60, pattern="^[a-z0-9-]+$"),
                              cat: str = UrlPart(..., max_length=30, pattern="^[a-z_]+$")):
    """"عروض بي تك على التلاجات": one store's deals and cheapest products of one kind."""
    return await _stores_response(request, slug, cat)


@app.get("/en/stores")
async def stores_home_en(request: Request):
    return await _stores_response(request, None, lang="en")


@app.get("/en/stores/{slug}")
async def store_page_en(request: Request, slug: str = UrlPart(..., max_length=60, pattern="^[a-z0-9-]+$")):
    return await _stores_response(request, slug, lang="en")


@app.get("/en/stores/{slug}/{cat}")
async def store_category_page_en(request: Request, slug: str = UrlPart(..., max_length=60, pattern="^[a-z0-9-]+$"),
                                 cat: str = UrlPart(..., max_length=30, pattern="^[a-z_]+$")):
    return await _stores_response(request, slug, cat, lang="en")


async def _stores_response(request: Request, slug: str | None, cat: str | None = None, lang: str = "ar") -> Response:
    stores = await _stores()
    if slug is not None and (slug not in stores or (cat is not None and cat not in stores[slug]["categories"])):
        return _moved_up(request, "/en/stores" if lang == "en" else "/stores", *([slug] if slug in stores else []))
    site = _site(request)
    cache = _STORES.setdefault("html", {})
    key = (slug, cat, lang, site)
    if key not in cache:
        cache[key] = await asyncio.to_thread(_stores_html, stores, slug, site, cat, lang)
    html = cache[key] if lang == "en" else _with_sponsored(cache[key], await _spots("stores"))
    return Response(html, media_type="text/html; charset=utf-8", headers={"Cache-Control": "public, max-age=600"})


def _spot_pic(i: dict) -> str:
    """A spot's picture: the one the owner gave or uploaded, or the brand's own; our copy when the store's server
    refuses; else (or a tiny icon) the shop's initial, big, as its mark."""
    from html import escape as e
    from urllib.parse import quote
    mark = e((i.get("store") or "?").strip()[:1].upper())
    url = str(i.get("image") or "")
    if not url.startswith(("https://", "/sp-img/")):
        return f'<span class="ph" aria-hidden="true">{mark}</span>'
    alts = "" if url.startswith("/") else f' data-alt="{e("/img?u=" + quote(url, safe=""))}" referrerpolicy="no-referrer"'
    return (f'<img src="{e(url)}" alt="" loading="lazy" decoding="async"{alts} data-ph="{mark}" '
            f'onerror="picFail(this)" onload="spOk(this)">')


# a brand picture smaller than 64 px (a favicon) looks broken on the ad's stage: its initial instead
SP_JS = ("<script>function spOk(i){if(i.naturalWidth&&i.naturalWidth<64){i.dataset.alt='';i.dataset.n=9;picFail(i)}}"
         "</script>")


_SP_SVG = ('<svg width="{s}" height="{s}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
           'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{p}</svg>')
_SP_SHOP = _SP_SVG.format(s=34, p='<path d="m2 7 4.41-4.41A2 2 0 0 1 7.83 2h8.34a2 2 0 0 1 1.42.59L22 7"/><path d="M4 12v8a2 '
                          '2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"/><path d="M2 7h20"/><path d="M22 7v3a2 2 0 0 1-2 2a2.7 2.7 0 '
                          '0 1-1.59-.63.7.7 0 0 0-.82 0A2.7 2.7 0 0 1 16 12a2.7 2.7 0 0 1-1.59-.63.7.7 0 0 0-.82 0A2.7 '
                          '2.7 0 0 1 12 12a2.7 2.7 0 0 1-1.59-.63.7.7 0 0 0-.82 0A2.7 2.7 0 0 1 8 12a2.7 2.7 0 0 1-1.59'
                          '-.63.7.7 0 0 0-.82 0A2.7 2.7 0 0 1 4 12a2 2 0 0 1-2-2V7"/>')
_SP_ARROW = _SP_SVG.format(s=16, p='<path d="M19 12H5"/><path d="m12 19-7-7 7-7"/>')  # points left: "go" in Arabic
_SP_MAIL = _SP_SVG.format(s=16, p='<rect width="20" height="16" x="2" y="4" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/>')
_SP_CHAT = _SP_SVG.format(s=16, p='<path d="M7.9 20A9 9 0 1 0 4 16.1L2 22Z"/>')
_SP_MEGA = _SP_SVG.format(s=20, p='<path d="m3 11 18-5v12L3 14v-3z"/><path d="M11.6 16.8a3 3 0 1 1-5.8-1.6"/>')

# Brand spotlight (ideas from Amazon Sponsored Brands, Slickdeals featured deals, idealo Ads): a picture stage, the
# shop's name, its words and one clear "visit" button; one ad is a wide banner, more are a row that slides on phones.
# One motion only: a light sheen crosses each picture once when the page opens (none with reduced motion).
SPONSORED_STYLE = (
    '<style>.spbox{margin:6px 0 10px}.spbox.b{margin:18px 0 6px}'
    '.splist{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:12px}'
    '@media (max-width:640px){.splist.many{display:flex;overflow-x:auto;scroll-snap-type:x mandatory;gap:10px;'
    'margin-inline:-16px;padding:2px 16px 6px;scrollbar-width:none}.splist.many::-webkit-scrollbar{display:none}'
    '.splist.many .spc{flex:0 0 78%;scroll-snap-align:start}}'
    '.spc{position:relative;display:flex;flex-direction:column;background:var(--card);border:1px solid var(--border);'
    'border-radius:18px;overflow:hidden;color:inherit;text-decoration:none;box-shadow:var(--shadow-sm);'
    'transition:transform .2s ease,box-shadow .2s ease,border-color .2s ease}'
    '.spc:hover{transform:translateY(-2px);box-shadow:var(--shadow);border-color:var(--border2)}'
    '.spc:focus-visible{outline:3px solid var(--accent);outline-offset:2px}'
    '.spm{position:relative;aspect-ratio:16/9;overflow:hidden;display:grid;place-items:center;color:var(--ink);'
    'background:radial-gradient(120% 90% at 85% 10%,var(--soft),transparent 60%),'
    'linear-gradient(160deg,var(--card2),var(--soft))}'
    '.spm img{width:100%;height:100%;object-fit:contain;padding:12%;transition:transform .35s ease}'
    '.spm .ph{font:800 64px/1 Rubik,sans-serif;color:var(--ink);opacity:.85}'
    '.spm.cover img{object-fit:cover;padding:0}.spc:hover .spm img{transform:scale(1.04)}'
    '.spm::after{content:"";position:absolute;inset:0;background:linear-gradient(105deg,transparent 35%,'
    'rgba(255,255,255,.55) 50%,transparent 65%);transform:translateX(120%);animation:spshine 1.4s .6s ease-out 1 both}'
    '@keyframes spshine{to{transform:translateX(-120%)}}'
    '.sptag{position:absolute;top:10px;inset-inline-start:10px;z-index:1;background:rgba(15,31,28,.72);color:#fff;'
    'font-size:11.5px;font-weight:600;padding:2px 9px;border-radius:999px;backdrop-filter:blur(4px)}'
    '.spt{display:flex;flex-direction:column;gap:3px;padding:12px 14px 14px;flex:1}'
    '.sps{font-size:12.5px;color:var(--muted);font-weight:600}'
    '.spt b{font:700 17px/1.35 Rubik,"IBM Plex Sans Arabic",sans-serif;color:var(--text)}'
    '.spn{font-size:13.5px;color:var(--muted);line-height:1.5}'
    '.spgo{margin-top:auto;padding-top:10px}.spgo span{display:inline-flex;align-items:center;gap:6px;'
    'background:var(--accent);color:var(--on);font-weight:700;font-size:14px;padding:8px 16px;border-radius:999px;'
    'transition:background .2s ease,gap .2s ease}.spc:hover .spgo span{background:var(--accent-hover);gap:10px}'
    '@media (min-width:641px){.splist.one .spc{flex-direction:row;min-height:170px}.splist.one .spm{aspect-ratio:auto;'
    'flex:0 0 38%}.splist.one .spt{justify-content:center;padding:18px 22px}.splist.one .spt b{font-size:21px}}'
    '@media (prefers-reduced-motion:reduce){.spm::after{display:none}.spc,.spm img,.spgo span{transition:none}'
    '.spc:hover{transform:none}.spc:hover .spm img{transform:none}}'
    '.adc{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;margin:8px 0 14px;padding:10px 14px;'
    'border:1.5px dashed var(--border2);border-radius:14px;font-size:13.5px;color:var(--muted)}'
    '.adc .adi{display:inline-flex;align-items:center;gap:8px;color:var(--text);font-weight:600}'
    '.adc .adi svg{color:var(--deal)}.adc .ways{display:flex;flex-wrap:wrap;gap:8px;margin-inline-start:auto}'
    '.adc .ways a{display:inline-flex;align-items:center;gap:6px;background:var(--card);border:1px solid var(--border2);'
    'border-radius:999px;padding:5px 12px;color:var(--ink);text-decoration:none;font-size:13.5px;white-space:nowrap}'
    '.adc .ways a:hover{border-color:var(--accent)}.adc.slim{border:0;padding:2px 2px;margin:4px 0 14px;font-size:13px}'
    '.adc.slim .ways a{padding:3px 10px;font-size:13px}</style>' + SP_JS)


def _sponsored_cards(items: list[dict]) -> str:
    from html import escape as e
    out = ""
    for i in items:
        title, note, store = i.get("title") or "", i.get("note") or "", i.get("store") or ""
        cover = " cover" if i.get("image_from") == "upload" else ""  # a photo made for the ad fills its stage
        out += (f'<a class="spc" {_store_href(i["url"], sponsored.click_src(i))} rel="sponsored noopener" target="_blank">'
                f'<span class="spm{cover}"><span class="sptag">إعلان</span>{_spot_pic(i)}</span><span class="spt">'
                + (f'<span class="sps" dir="auto">{e(store)}</span>' if title else "")
                + f'<b dir="auto">{e(title or store)}</b>'  # no title: the shop's name is the heading
                + (f'<span class="spn" dir="auto">{e(note)}</span>' if note else "")
                + f'<span class="spgo"><span>زور {e(store)} {_SP_ARROW}</span></span></span></a>')
    return out


# where the ads are (site and app): how a store or brand reaches the owner to put an ad here (mahdy 2026-12-22)
ADS_EMAIL = "mmdmahdii99@gmail.com"
ADS_PHONE = "+201099936985"


def _ads_contact(slim: bool) -> str:
    """In the ads' place when none is running (a "your ad here" slot), or one slim line under them."""
    words = "عايز إعلانك هنا؟ كلّمنا" if slim else "مكان إعلانك هنا: عندك متجر أو براند؟ كلّمنا ونتفق"
    return (f'<div class="adc{" slim" if slim else ""}"><span class="adi">{_SP_MEGA}{words}</span><span class="ways">'
            f'<a href="mailto:{ADS_EMAIL}" dir="ltr">{_SP_MAIL}{ADS_EMAIL}</a>'
            f'<a href="https://wa.me/{ADS_PHONE.lstrip("+")}" target="_blank" rel="noopener" dir="ltr">{_SP_CHAT}'
            f'{ADS_PHONE}</a></span></div>')


ADS_CONTACT = SPONSORED_STYLE + _ads_contact(slim=False)  # in the ads' place when none is running


def _with_sponsored(html: str, items: list[dict]) -> str:
    """A page with its paid spots (app/sponsored.py), each part in its own box: under the lead (spot "top", marker
    <!--sp-->) or under the page's list (spot "bottom", marker <!--spb-->, else the top). Each says "إعلان", links
    rel="sponsored", and shows no price (only prices we checked are shown as prices). Under the top ads (or in their
    place when none is running) stores see how to reach us for an ad."""
    if not items:
        return html.replace("<!--sp-->", ADS_CONTACT, 1)
    _remember_links(items)  # the owner added these links: /go opens them at once (and counts the click)
    tops = [i for i in items if (i.get("spot") or "top") != "bottom"]
    bottoms = [i for i in items if i.get("spot") == "bottom"]
    if "<!--spb-->" not in html:
        tops, bottoms = tops + bottoms, []
    style = SPONSORED_STYLE
    for marker, part, cls in (("<!--sp-->", tops, "spbox"), ("<!--spb-->", bottoms, "spbox b")):
        if part and marker in html:
            size = "one" if len(part) == 1 else "many"
            box = (f'{style}<section class="{cls}" aria-label="إعلانات"><div class="splist {size}">'
                   f'{_sponsored_cards(part)}</div></section>')
            html = html.replace(marker, box + (_ads_contact(slim=True) if marker == "<!--sp-->" else ""), 1)
            style = ""
    if "<!--sp-->" in html:  # only ads at the bottom: the "your ad here" slot still at the top
        html = html.replace("<!--sp-->", (style + _ads_contact(slim=False)), 1)
    return html


async def _spots(place: str) -> list[dict]:
    try:
        got = await asyncio.to_thread(sponsored.shown, place)
        if got:
            _later(asyncio.to_thread(sponsored.seen, got))
        return got
    except Exception as e:  # never a page without its list because of an ad
        log.warning("sponsored spots: %s", type(e).__name__)
        return []


SPONSORED_PLACES = "^(" + "|".join(sponsored.PLACES) + ")$"


@app.get("/api/sponsored")
async def sponsored_api(place: str = Query("deals", pattern=SPONSORED_PLACES)):
    """The paid spots running now on a page (the app shows them the same way: marked "إعلان", no price)."""
    items = await _spots(place)
    _remember_links(items)
    return {"items": [{k: i.get(k) or "" for k in ("id", "title", "url", "store", "note", "image", "image_from")}
                      | {"spot": i.get("spot") or "top", "src": sponsored.click_src(i)} for i in items]}


@app.get("/sp-img/{item_id}")
async def sponsored_image(item_id: str = UrlPart(..., pattern="^[0-9a-f]{8}$")):
    """A spot's photo the owner uploaded from their phone or computer (its address changes with the photo)."""
    got = await _db(sponsored.image, item_id)
    if not got:
        raise HTTPException(404, headers={"Cache-Control": "no-store"})
    return Response(got[1], media_type=got[0], headers={"Cache-Control": "public, max-age=31536000, immutable"})


class SponsoredIn(BaseModel):
    store: str = Field(min_length=2, max_length=60)
    title: str = Field("", max_length=120)   # optional: with none, the shop's name is the heading
    note: str = Field("", max_length=160)    # optional small line
    url: str = Field(max_length=1000)
    image: str = Field("", max_length=1000)  # a picture's https link (or the spot's own uploaded one, kept)
    upload: str = Field("", max_length=900_000)  # a photo from the owner's phone/computer, as a data: URL
    places: list[str] = Field(default_factory=lambda: ["deals", "stores"], max_length=len(sponsored.PLACES))
    spot: str = Field("top", pattern="^(top|bottom)$")
    start: str = Field("", pattern=r"^(\d{4}-\d{2}-\d{2})?$")
    until: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


def _cairo_day(day: str, end: bool) -> float:
    """A date the owner picked, as the start (or end) of that day in Cairo."""
    try:
        start = calendar.timegm(time.strptime(day, "%Y-%m-%d")) - 2 * 3600
    except ValueError:
        raise HTTPException(400, "التاريخ لازم يكون YYYY-MM-DD")
    return start + 86400 if end else start


async def _spot_fields(body: SponsoredIn, item_id: str, old: dict | None = None) -> dict:
    """The checked fields of an added or edited spot, its picture settled: the uploaded photo, else the link given,
    else the brand's own picture read from its link."""
    for link in (body.url, body.image):
        if link and not (old and link == old.get("image")) and (
                not link.startswith("https://") or not urlparse(link).hostname):
            raise HTTPException(400, "اللينكات لازم تبدأ بـ https://")
    ends = _cairo_day(body.until, end=True)
    if ends <= time.time():
        raise HTTPException(400, "آخر يوم عدّى خلاص")
    start = _cairo_day(body.start, end=False) if body.start else 0
    if start and start >= ends:
        raise HTTPException(400, "أول يوم لازم يكون قبل آخر يوم")
    places = [p for p in body.places if p in sponsored.PLACES]
    if not places:
        raise HTTPException(400, "اختار مكان واحد على الأقل يظهر فيه الإعلان")
    url = body.url.strip()
    image, image_from = body.image.strip(), "link"
    if body.upload:
        try:
            mime, raw = sponsored.read_upload(body.upload)
        except sponsored.BadImage as e:
            raise HTTPException(400, str(e))
        image, image_from = await asyncio.to_thread(sponsored.save_image, item_id, mime, raw), "upload"
    elif old and image and image == old.get("image"):
        image_from = old.get("image_from") or "link"
        if image_from == "auto" and urlparse(old.get("url") or "").hostname != urlparse(url).hostname:
            image = ""  # the brand's picture of another site: read again from the new link
    if not image:
        image, image_from = await sponsored.find_picture(url), "auto"
    if old and old.get("image_from") == "upload" and image_from != "upload":
        await asyncio.to_thread(sponsored.drop_image, item_id)
    return {"title": " ".join(body.title.split()), "url": url, "store": " ".join(body.store.split()),
            "note": " ".join(body.note.split()), "image": image, "image_from": image_from if image else "",
            "places": places, "spot": body.spot, "start": start, "until": ends}


@app.get("/api/admin/sponsored")
def admin_sponsored(request: Request):
    _need_admin(request)
    every = sponsored.items()
    seen = sponsored.views()
    clicks = db.sponsored_clicks([sponsored.click_src(i) for i in every]) if every else {}
    for i in every:
        i["views"] = seen.get(i["id"], 0)
        i["clicks"], i["clickers"] = clicks.get(sponsored.click_src(i), (0, 0))
    return JSONResponse({"items": every, "now": time.time(), "places": sponsored.PLACE_NAMES}, headers=NO_INDEX)


@app.post("/api/admin/sponsored")
async def admin_add_sponsored(body: SponsoredIn, request: Request):
    """The owner adds a paid spot after the store or brand paid (shown marked "إعلان" from its first day to its last)."""
    _need_admin(request)
    item_id = secrets.token_hex(4)
    fields = await _spot_fields(body, item_id)
    item = await asyncio.to_thread(lambda: sponsored.add(item_id=item_id, **fields))
    return item


@app.put("/api/admin/sponsored/{item_id}")
async def admin_edit_sponsored(item_id: str, body: SponsoredIn, request: Request):
    """The owner edits a spot after it went up: words, link, picture, places, place in the page, dates."""
    _need_admin(request)
    old = next((i for i in await asyncio.to_thread(sponsored.items) if i.get("id") == item_id), None)
    if not re.fullmatch(r"[0-9a-f]{8}", item_id) or old is None:
        raise HTTPException(404)
    return await asyncio.to_thread(sponsored.update, item_id, **await _spot_fields(body, item_id, old))


class SponsoredPause(BaseModel):
    paused: bool


@app.post("/api/admin/sponsored/{item_id}/pause")
def admin_pause_sponsored(item_id: str, body: SponsoredPause, request: Request):
    """Stops a spot for a while (or starts it again) without losing it."""
    _need_admin(request)
    got = sponsored.update(item_id, paused=body.paused) if re.fullmatch(r"[0-9a-f]{8}", item_id) else None
    if got is None:
        raise HTTPException(404)
    return got


@app.delete("/api/admin/sponsored/{item_id}")
def admin_delete_sponsored(item_id: str, request: Request):
    _need_admin(request)
    if not re.fullmatch(r"[0-9a-f]{8}", item_id) or not sponsored.remove(item_id):
        raise HTTPException(404)
    return {"ok": True}


def _store_api(s: dict, full: bool = False) -> dict:
    out = {k: s[k] for k in ("slug", "domain", "name", "products", "compared", "cheapest", "drops", "claims", "backed",
                             "checked_at")} | {"facts": storepages.facts(s), "deals_count": len(s["deals"]),
                                               "categories": [{"key": k, "name": deals.category_name(k),
                                                               "count": c["products"] + len(c["deals"])}
                                                              for k, c in s.get("categories", {}).items()]}
    if full:
        now = time.time()
        out["cheapest_items"] = s["cheapest_items"]
        out["deals"] = [_deal_for_app(d, now) for d in s["deals"]]
    return out


@app.get("/api/stores")
async def stores_api():
    """Every store page (the app's stores list)."""
    return {"stores": [_store_api(s) for s in (await _stores()).values()]}


@app.get("/api/stores/{slug}")
async def store_api(slug: str = UrlPart(..., max_length=60, pattern="^[a-z0-9-]+$")):
    stores = await _stores()
    if slug not in stores:
        raise HTTPException(404, "مفيش صفحة للمتجر ده دلوقتي")
    return _store_api(stores[slug], full=True)


def _stores_html(stores: dict, slug: str | None, site: str, cat: str | None = None, lang: str = "ar") -> str:
    """The stores list, one store's page, or one store's page for one kind of product ("عروض بي تك على التلاجات"),
    in Arabic or English (each names its twin)."""
    from html import escape as e
    from time import gmtime, strftime
    en = lang == "en"

    def L(ar: str, english_text: str) -> str:
        return english_text if en else ar

    def nm(s: dict) -> str:
        return english.STORE_EN.get(s["domain"]) or s["domain"] if en else s["name"]

    def cname(key: str) -> str:
        return english.category(key) if en else deals.category_name(key)

    def facts(s: dict) -> list[str]:
        return storepages.facts_en(s) if en else storepages.facts(s)
    money = _money_en if en else _money
    money_h = _money_en_h if en else _money_h
    pre = "/en" if en else ""
    path = "stores" + (f"/{slug}" if slug else "") + (f"/{cat}" if cat else "")

    def shell(head: str) -> str:
        return _shell_en(f"en/{path}", site, head, path) if en else _shell(path, site, head)
    ld_tag = lambda ld: ('<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
                         + "</script>")
    style = INDEX_STYLE + "<style>a.deal{text-decoration:none}</style>"
    if slug is None:
        rows = "".join(
            f'<li><a href="{pre}/stores/{e(s["slug"])}"><span>{e(nm(s))}<small>{e(L("، ", ", ").join(facts(s)))}</small>'
            f'</span><b>{(str(len(s["deals"])) + L(" عرض", " deals")) if s["deals"] else (str(s["products"]) + L(" منتج", " products"))}'
            '</b></a></li>' for s in stores.values())
        body = (f'<nav class="crumbs" aria-label="{L("مكانك", "You are here")}"><a href="{pre or "/"}">Catchna</a> › '
                f'<span>{L("المتاجر", "Stores")}</span></nav>'
                + (f'<ul class="plist">{rows}</ul>' if rows else
                   f'<p class="empty">{L("لسه بنجمع الأسعار.", "Still collecting prices.")} <a href="{pre}/deals">'
                   f'{L("شوف عروض النهارده", "See today’s deals")}</a>.</p>')
                + f'<p><a href="/for-stores">{L("عندك متجر ومش لاقيه هنا؟ ضيفه ببلاش ←", "Own a store that isn’t here? List it free (Arabic) →")}</a></p>'
                + '<p class="when">' + L('الأرقام دي من فحصنا إحنا لصفحات المتاجر نفسها في آخر ساعات، مش تقييمات ولا رأي. '
                                         '"تاريخنا بيأكد السعر القديم" يعني شفنا الصفحة دي بتطلب السعر القديم ده فعلًا في آخر 30 يوم.',
                                         'These numbers come from our own checks of the stores’ pages in the last hours, not '
                                         'ratings or opinions. "Our history backs the old price" means we saw that page ask that '
                                         'old price in the last 30 days.') + '</p>')
        ld = {"@context": "https://schema.org", "@type": "ItemList", "name": L("المتاجر وأسعارها", "Stores and their prices"),
              "itemListElement": [{"@type": "ListItem", "position": n + 1, "url": f"{site}{pre}/stores/{s['slug']}",
                                   "name": nm(s)} for n, s in enumerate(stores.values())]}
        return _fill(shell(style + ld_tag(ld)),
                     L("المتاجر في مصر: مين أرخص وعروضه حقيقية؟ | Catchna", "Online stores in Egypt: who is cheapest, whose deals are real? | Catchna"),
                     L("أمازون وجوميا وبي تك وراية وغيرهم: عروض كل متجر النهارده، وفين كان الأرخص، من فحصنا لصفحات المتاجر نفسها.",
                       "Amazon, Jumia, B.TECH, Raya and more: each store’s deals today and where it was cheapest, from our own checks of their pages."),
                     L("المتاجر وأسعارها", "Stores and their prices"),
                     e(L("كل متجر بنتابعه: عروضه النهارده، وكان الأرخص في كام منتج، من غير تقييمات ولا رأي.",
                         "Every store we follow: its deals today and how often it was the cheapest, no ratings or opinions.")),
                     body)
    s = stores[slug]
    part = s["categories"][cat] if cat else s
    day = strftime("%Y-%m-%d", gmtime(s["checked_at"] or time.time()))
    name, kind = nm(s), (cname(cat) if cat else "")
    tiles = ""
    if not cat:
        tiles = "".join(f'<div class="tile"><small>{e(k)}</small><b>{v}</b></div>' for k, v, show in (
            (L("منتجات بنتابعها", "Products we follow"), s["products"], s["products"]),
            (L("كان الأرخص فيها", "Cheapest for"), f'{s["cheapest"]} / {s["compared"]}', s["compared"]),
            (L("تخفيضات شفناها", "Drops we saw"), s["drops"], s["deals"]),
            (L("خصومات المتجر", "Store discounts"), f'{s["claims"]} ({L("اتأكد", "backed")} {s["backed"]})', s["claims"]))
            if show)
        tiles = f'<div class="tiles">{tiles}</div>'
    cards = ""
    for d in part["deals"]:
        held = deals.sure(d)
        mine = bool(held) or deals.proven(d)
        was = held["was"] if held else d.get("was")
        pct = held["pct"] if held else d.get("pct")
        cards += (f'<a class="deal" {_store_href(d["url"], "store-page")} rel="nofollow sponsored noopener" target="_blank">'
                  f'<span class="pic">{_pic(d.get("image"), d.get("title") or "")}'
                  + (f'<span class="pct">-{pct}%</span>' if mine and pct else "") + '</span>'
                  f'<span class="t" dir="auto">{e(d.get("title") or "")}</span><span class="p">{money_h(d["price"])}</span>'
                  + (f'<s>{money(was)}</s>' if mine and was else
                     f'<span class="claim">{L("المتجر بيقول بدل", "store says, instead of")} <s>{money(was)}</s></span>' if was else "")
                  + '</a>')
    cheap = "".join(
        f'<tr><td><a href="{pre}/p/{e(i["slug"])}" dir="auto">{e(i["name"])}</a></td><td class="n">{money_h(i["price"])}</td>'
        f'<td class="n">{money_h(i["next"])}</td></tr>' for i in part["cheapest_items"])
    cat_links = "".join(f'<li><a href="{pre}/stores/{e(slug)}/{e(k)}"><span>{e(cname(k))}</span>'
                        f'<b>{c["products"] + len(c["deals"])}</b></a></li>'
                        for k, c in s["categories"].items() if k != cat)
    others = "".join(f'<li><a href="{pre}/stores/{e(o["slug"])}{("/" + e(cat)) if cat and cat in o["categories"] else ""}">'
                     f'<span>{e(nm(o))}</span></a></li>' for o in stores.values() if o["slug"] != slug)
    title_bit = L(f"عروض {name}" + (f" على {kind}" if cat else ""), f"{name} deals" + (f" on {kind}" if cat else ""))
    crumbs = (f'<nav class="crumbs" aria-label="{L("مكانك", "You are here")}"><a href="{pre or "/"}">Catchna</a> › '
              f'<a href="{pre}/stores">{L("المتاجر", "Stores")}</a> › '
              + (f'<a href="{pre}/stores/{e(slug)}">{e(name)}</a> › <span>{e(kind)}</span>' if cat else f'<span>{e(name)}</span>')
              + '</nav>')
    body = (crumbs + tiles
            + (f'<h2>{e(title_bit)} {L("النهارده", "today")}</h2><div class="grid">{cards}</div>' if cards else "")
            + (f'<h2>{e(L("منتجات فيه أرخص من باقي المتاجر", "Products cheaper here than anywhere else"))}</h2>'
               f'<table class="itable"><thead><tr><th>{L("المنتج", "Product")}</th><th>{L("سعره هنا", "Price here")}</th>'
               f'<th>{L("أرخص مكان تاني", "Next cheapest")}</th></tr></thead><tbody>{cheap}</tbody></table>' if cheap else "")
            + ('' if cards or cheap else f'<p class="empty">{L("مفيش عروض ولا منتجات أرخص هنا دلوقتي.", "No deals or cheapest products here right now.")}</p>')
            + '<p class="when">' + L('كل سعر هنا ظهر في صفحة المتجر في آخر ساعات، والأسعار بتتغير، فبص على السعر في صفحة '
                                     'المتجر قبل ما تطلب. الخصم الكبير بالأحمر بس لما شفنا السعر القديم بنفسنا؛ غير كده بنكتب إنه رقم المتجر.',
                                     'Every price here showed on the store’s page in the last hours; prices change, so check the '
                                     'store page before you order. The red discount shows only when we saw the old price ourselves; '
                                     'otherwise we say it’s the store’s number.') + '</p>'
            + (f'<h2>{e(L(f"أقسام {name}", f"{name} by category"))}</h2><ul class="plist">{cat_links}</ul>' if cat_links else "")
            + f'<a class="cta" href="{pre}/deals">{L("كل عروض النهارده من كل المتاجر ←", "All of today’s deals from every store →")}</a>'
            + (f'<h2>{L("متاجر تانية", "Other stores")}</h2><ul class="plist">{others}</ul>' if others else ""))
    trail = [{"@type": "ListItem", "position": 1, "name": "Catchna", "item": site + (pre or "")},
             {"@type": "ListItem", "position": 2, "name": L("المتاجر", "Stores"), "item": f"{site}{pre}/stores"},
             {"@type": "ListItem", "position": 3, "name": name, "item": f"{site}{pre}/stores/{slug}"}]
    if cat:
        trail.append({"@type": "ListItem", "position": 4, "name": kind, "item": f"{site}{pre}/stores/{slug}/{cat}"})
    ld = {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": trail}
    lead = L("، ", ", ").join(facts(s)) if not cat else L(
        f"{len(part['deals'])} عرض و{part['products']} منتج بنتابعهم في {kind} عند {name}",
        f"{len(part['deals'])} deals and {part['products']} products we follow in {kind} at {name}")
    lead_full = f"{lead}. {L('اتحدّث', 'Updated')} {day}."
    return _fill(shell(style + ld_tag(ld)),
                 L(f"{title_bit} النهارده وأرخص أسعاره ({s['domain']}) | Catchna",
                   f"{title_bit} today and its cheapest prices ({s['domain']}) | Catchna"),
                 L(f"{title_bit} اللي اتأكدنا منها في صفحته: {lead}.", f"{title_bit} we checked on its own pages: {lead}."),
                 L(f"{title_bit} وأسعاره", f"{title_bit} and prices"), e(lead_full), body)


# ---------- the same price pages for the phone app (mahdy 2026-12-21: every service of the site in the app) ----------
# /p, /prices and /guides as JSON: the app draws them natively from the same price index and product pages.

def _index_item(i: dict) -> dict:
    """One product of the price index as the app shows it (its cheapest checked offer, where its price is going)."""
    return {k: i.get(k) for k in ("slug", "name", "brand", "category", "price", "high", "store", "checked_at",
                                  "offers", "stores", "change", "at_low", "days", "image")} | {
        "store_name": _store_name(i), "line": specsheet.line(i.get("specs") or {}, i["category"]),
        "tags": specsheet.tokens(i.get("specs") or {}, i["category"])}


def _index_group(g: dict, items: bool = False) -> dict:
    out = {k: g.get(k) for k in ("path", "section", "facet", "label", "count", "low", "high", "avg", "median",
                                 "stores", "advice")} | {"section_label": pages.category_name(g["section"])}
    if items:
        out["items"] = [_index_item(i) for i in g["items"]]
        out["filters"] = specsheet.facets([i.get("specs") or {} for i in g["items"]], g["section"])
    return out


def _index_children(index: dict, section: str) -> dict:
    return {f: [_index_group(c) for c in priceindex.children(index, section, f)] for f in ("brand", "size")}


@app.get("/api/prices")
async def prices_api():
    """Every section of the price index with its brand and size pages (the app's "الأسعار" tab)."""
    index = await _price_index(await _db(pages.listed, default=[]) or [])
    return {"sections": [_index_group(g) | {"children": _index_children(index, g["section"])}
                         for g in priceindex.sections(index)],
            "guides": [{"slug": g["slug"], "title": g["title"], "count": len(items),
                        "from": min(i["price"] for i in items)} for g, items in guides.available(index)]}


@app.get("/api/prices/{section}")
@app.get("/api/prices/{section}/{facet}")
async def price_group_api(section: str = UrlPart(..., max_length=40, pattern="^[a-z0-9_-]+$"),
                          facet: str | None = None):
    """One section of the price index, or one brand or size in it, with its products cheapest first."""
    if facet is not None and not re.fullmatch(r"[a-z0-9-]{1,40}", facet):
        raise HTTPException(404)
    index = await _price_index(await _db(pages.listed, default=[]) or [])
    path = section + (f"/{facet}" if facet else "")
    if path not in index:
        raise HTTPException(404, "مفيش صفحة أسعار بالاسم ده دلوقتي")
    return _index_group(index[path], items=True) | {"children": _index_children(index, index[path]["section"])}


@app.get("/api/products/{slug}")
async def product_api(slug: str = UrlPart(..., max_length=100, pattern="^[a-z0-9-]+$")):
    """One product's checked prices in every store, each with its price history (the site's /p/<slug>)."""
    page = await _db(pages.get, slug)
    if not page or not pages.named_page(page):
        raise HTTPException(404, "مفيش صفحة للمنتج ده")
    page = await pages.refresh(page)  # checked over an hour ago: its store pages are opened again, like the site
    offers = pages.fresh_offers(page)
    hist = await _db(db.histories, [o["url"] for o in offers], time.time() - 90 * 86400, default={}) if offers else {}
    index = _kept_index()
    out = []
    for o in offers:
        points = (hist or {}).get(o["url"]) or []
        out.append({"title": o["title"], "store": o["store"], "store_name": _store_name(o), "url": o["url"],
                    "price": o["price"], "old_price": o.get("old_price"), "image": o.get("image") or "",
                    "checked_at": o.get("checked_at"), "delivery": delivery.text(o.get("delivery")),
                    "colour": specsheet.colour(o["title"]) or "",
                    "verdict": pricechart.verdict(points, o["price"], o.get("old_price")),
                    "history": [{"price": p["price"], "seen_at": p["seen_at"]} for p in points]})
    return {"slug": page["slug"], "name": page["name"], "brand": page.get("brand") or "",
            "category": page["category"], "category_name": pages.category_name(page["category"]),
            "offers": out, "index": [_index_group(g) for g in priceindex.for_product(index, page)],
            "market": ({k: v for k, v in m.items() if k != "points"} | {"text": pricechart.market_text(m)}
                       if (m := _market(offers, hist)) else None),
            "used": pages.is_used(page), "twin": priceindex.twin(index, page), "colours": specsheet.colours(offers),
            "specs": [{"label": specsheet.label(k, page["category"]), "value": v} for k, v in
                      specsheet.values(specsheet.sheet(page, offers), page["category"]).items()] if offers else [],
            "sizes": [{"slug": i["slug"], "name": i["name"], "label": i["size_label"], "price": i["price"]}
                      for i in priceindex.sizes(index, page)],
            "cheaper": [_index_item(i) for i in _cheaper(page, offers[0]["price"] if offers else None, index)],
            "deals": _deals_in(await _deals_now(), page.get("category"))}


@app.get("/api/guides/{slug}")
async def guide_api(slug: str = UrlPart(..., max_length=80, pattern="^[a-z0-9-]+$")):
    """A buying guide: its written advice and the checked products in its band (the site's /guides/<slug>)."""
    guide = guides.get(slug)
    if not guide:
        raise HTTPException(404, "مفيش دليل بالاسم ده")
    index = await _price_index(await _db(pages.listed, default=[]) or [])
    return {"slug": guide["slug"], "title": guide["title"], "intro": guide["intro"],
            "points": [{"title": h, "text": t} for h, t in guide["points"]],
            "items": [_index_item(i) for i in guides.items_for(guide, index)]}


def _guides_html(index: dict, guide: dict | None, site: str) -> str:
    from html import escape as e
    from time import gmtime, strftime
    shown = guides.available(index)
    if guide is None:
        body = ('<nav class="crumbs" aria-label="مكانك"><a href="/">Catchna</a> › <span>أدلة الشراء</span></nav>'
                + ('<ul class="plist">' + "".join(
                    f'<li><a href="/guides/{e(g["slug"])}"><span>{e(g["title"])}<small>{count_ar(len(items), "منتج")} '
                    f'بأسعار اتأكدنا منها</small></span><b>من {_money_h(min(i["price"] for i in items))}</b></a></li>'
                    for g, items in shown) + "</ul>" if shown else
                   '<p class="empty">لسه بنجمع الأسعار. <a href="/prices">شوف مؤشر الأسعار</a>.</p>'))
        ld = {"@context": "https://schema.org", "@type": "ItemList", "name": "أدلة الشراء",
              "itemListElement": [{"@type": "ListItem", "position": n + 1, "url": f"{site}/guides/{g['slug']}",
                                   "name": g["title"]} for n, (g, _) in enumerate(shown)]}
        head = INDEX_STYLE + '<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/") + "</script>"
        return (_shell("guides", site, head)
                .replace("{TITLE}", "أدلة الشراء: تختار إيه وبكام في مصر | Catchna")
                .replace("{DESC}", "نصايح قبل ما تشتري موبايل أو لابتوب أو شاشة أو تكييف، مع أسعار اتأكدنا منها في "
                                   "صفحات المتاجر المصرية.")
                .replace("{H1}", "أدلة الشراء")
                .replace("{LEAD}", "إيه اللي يفرق فعلًا قبل ما تدفع، والأسعار اللي اتأكدنا منها النهارده.")
                .replace("{BODY}", body))
    items = guides.items_for(guide, index)
    when = max((i.get("checked_at") or 0 for i in items), default=0) or time.time()
    day = strftime("%Y-%m-%d", gmtime(when))
    points = "".join(f"<li><b>{e(h)}:</b> {e(t)}</li>" for h, t in guide["points"])
    if len(items) >= guides.MIN_ITEMS:
        rows = "".join(
            f'<tr><td><a href="/p/{e(i["slug"])}" dir="auto">{e(i["name"])}</a></td><td class="n">{_money_h(i["price"])}</td>'
            f'<td>{e(i["store"])}{_stores_note(i)}</td></tr>' for i in items)
        table = ('<h2>أسعار اتأكدنا منها النهارده</h2><table class="itable"><thead><tr><th>المنتج</th><th>أرخص سعر</th>'
                 f'<th>فين</th></tr></thead><tbody>{rows}</tbody></table>'
                 '<p class="when">الترتيب: اللي بيتباع في متاجر أكتر الأول (أسهل تقارن سعره)، وبعدين الأرخص. كل سعر ظهر '
                 'في صفحة المتجر في آخر ساعات، والأسعار بتتغير، فبص على السعر في صفحة المتجر قبل ما تطلب.</p>')
    else:
        table = ('<p class="empty">مفيش منتجات كفاية بأسعار متأكدين منها في الفئة دي دلوقتي. '
                 f'<a href="/prices/{e(guide["section"])}">شوف كل الأسعار</a>.</p>')
    others = "".join(f'<li><a href="/guides/{e(g["slug"])}"><span>{e(g["title"])}</span></a></li>'
                     for g, _ in shown if g["slug"] != guide["slug"])
    body = ('<nav class="crumbs" aria-label="مكانك"><a href="/">Catchna</a> › <a href="/guides">أدلة الشراء</a> › '
            f'<span>{e(guide["title"])}</span></nav>'
            f'<p>{e(guide["intro"])}</p><h2>تبص على إيه قبل ما تشتري</h2><ul class="tips">{points}</ul>'
            + table
            + f'<a class="cta" href="/?q={e(quote_plus(guide["title"]))}">قول لنا محتاج إيه بالظبط ونجيبلك الأنسب ←</a>'
            + (f'<h2>أدلة تانية</h2><ul class="plist">{others}</ul>' if others else ""))
    ld = [{"@context": "https://schema.org", "@type": "Article", "headline": guide["title"], "dateModified": day,
           "inLanguage": "ar-EG", "author": {"@type": "Organization", "name": "Catchna", "url": site},
           "publisher": {"@type": "Organization", "name": "Catchna", "url": site},
           "mainEntityOfPage": f"{site}/guides/{guide['slug']}"}]
    if len(items) >= guides.MIN_ITEMS:
        ld.append({"@context": "https://schema.org", "@type": "ItemList", "name": guide["title"],
                   "itemListElement": [{"@type": "ListItem", "position": n + 1, "url": f"{site}/p/{i['slug']}",
                                        "name": i["name"]} for n, i in enumerate(items)]})
    head = (INDEX_STYLE + "<style>.tips{padding-inline-start:20px}.tips li{margin:6px 0}</style>"
            + ("" if len(items) >= guides.MIN_ITEMS else '<meta name="robots" content="noindex">')  # thin: not for search
            + '<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/") + "</script>")
    low = f" من {_money(min(i['price'] for i in items))}" if items else ""
    return (_shell(f"guides/{guide['slug']}", site, head)
            .replace("{TITLE}", e(f"{guide['title']} | Catchna"))
            .replace("{DESC}", e(f"{guide['title']}: تبص على إيه قبل ما تشتري، وأسعار اتأكدنا منها في المتاجر{low}."))
            .replace("{H1}", e(guide["title"])).replace("{LEAD}", f"اتحدّث {day}")
            .replace("{BODY}", body))


async def _index_response(request: Request, index: dict, path: str | None) -> Response:
    site = _site(request)
    cache = _PRICE_INDEX.setdefault("html", {})
    if (path, site) not in cache:
        cache[(path, site)] = await asyncio.to_thread(_index_html, index, path, site)
    return Response(_with_sponsored(cache[(path, site)], await _spots("prices")), media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=600"})


INDEX_STYLE = """<style>
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px;margin:4px 0 10px}
.tile{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:10px 12px}
.tile small{display:block;font-size:12.5px;color:var(--muted)}.tile b{font-size:18px}.tile i{display:block;font-style:normal;font-size:12.5px;color:var(--muted)}
.up{color:var(--deal)}.down{color:var(--ok)}@media (prefers-color-scheme:dark){.down{color:#34D399}}
.advice{background:var(--soft);color:var(--ink);border-radius:12px;padding:10px 14px;margin:6px 0 4px}.advice b{display:block}
.itable{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--border);border-radius:12px;overflow:hidden;font-size:14px}
.itable th,.itable td{padding:8px 10px;border-bottom:1px solid var(--border);text-align:start;vertical-align:top}
.itable th{font-size:12.5px;color:var(--muted);font-weight:600}.itable td.n{white-space:nowrap}
.plist a span{min-width:0}.plist small{display:block;font-size:12px;color:var(--muted)}
</style>"""


def _pct(change: float | None) -> str:
    if change is None:
        return '<span class="muted">—</span>'
    if abs(change) < 0.005:
        return "ثابت"
    cls, arrow = ("up", "▲") if change > 0 else ("down", "▼")
    return f'<span class="{cls}">{arrow} {abs(change) * 100:.0f}%</span>'


def _stores_note(item: dict) -> str:
    return f" · في {item['stores']} متاجر" if item["stores"] > 1 else ""


def _index_links(groups: list[dict]) -> str:
    from html import escape as e
    return '<ul class="plist">' + "".join(
        f'<li><a href="/prices/{e(g["path"])}"><span>أسعار {e(g["label"])}<small>{count_ar(g["count"], "منتج")}'
        + (f' · {_pct(g["advice"]["change"])}' if g.get("advice") else "") + '</small></span>'
        f'<b>متوسط {_money(round(g["avg"]))}</b></a></li>' for g in groups) + "</ul>"


def _index_html(index: dict, path: str | None, site: str) -> str:
    """One price index page (or, with no path, the list of them): average, cheapest, range, 30-day change and "buy
    or wait" from checked prices and their history, the products cheapest first, links to the sizes and brands."""
    from html import escape as e
    if path is None:
        secs = priceindex.sections(index)
        body = "".join(
            f'<h2><a href="/prices/{e(g["path"])}">أسعار {e(g["label"])}</a></h2>'
            + _index_links([g] + priceindex.children(index, g["section"], "size")
                           + priceindex.children(index, g["section"], "brand")) for g in secs)
        if not secs:
            body = '<p class="empty">لسه بنجمع الأسعار. <a href="/p">شوف أسعار النهارده</a>.</p>'
        ld = {"@context": "https://schema.org", "@type": "ItemList", "name": "مؤشر الأسعار في مصر",
              "itemListElement": [{"@type": "ListItem", "position": n + 1, "url": f"{site}/prices/{g['path']}",
                                   "name": f"أسعار {g['label']}"} for n, g in enumerate(secs)]}
        head = (INDEX_STYLE + '<script type="application/ld+json">'
                + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/") + "</script>")
        crumbs = '<nav class="crumbs" aria-label="مكانك"><a href="/">Catchna</a> › <a href="/p">الأسعار</a> › <span>مؤشر الأسعار</span></nav>'
        return (_shell("prices", site, head)
                .replace("{TITLE}", "مؤشر الأسعار في مصر: متوسط أسعار الموبايلات والأجهزة | Catchna")
                .replace("{DESC}", "متوسط أسعار الموبايلات والشاشات والأجهزة في مصر حسب المقاس والماركة، وهل الأسعار "
                                   "طالعة ولا نازلة، من أسعار اتأكدنا منها في صفحات المتاجر.")
                .replace("{H1}", "مؤشر الأسعار").replace("{LEAD}", "متوسط السوق لكل نوع ومقاس وماركة، والأسعار رايحة على "
                                                                   "فين في آخر 30 يوم.")
                .replace("{BODY}", crumbs + body))
    g = index[path]
    sec = index.get(g["section"])
    label, cheap = g["label"], g["cheapest"]
    adv = g["advice"]
    basis = f"من تاريخ سعر {count_ar(adv['known'], 'منتج')}" if adv else "محتاجين تاريخ أطول"
    tiles = (f'<div class="tiles"><div class="tile"><small>متوسط السعر</small><b>{_money(round(g["avg"]))}</b>'
             f'<i>{count_ar(g["count"], "منتج")}</i></div>'
             f'<div class="tile"><small>أرخص سعر</small><b>{_money_h(g["low"])}</b><i dir="auto">{e(cheap["name"])}</i></div>'
             f'<div class="tile"><small>من لحد</small><b>{_money_h(g["low"])} – {_money_h(g["high"])}</b></div>'
             f'<div class="tile"><small>التغيير في آخر {adv["days"] if adv else priceindex.DAYS} يوم</small>'
             f'<b>{_pct(adv["change"]) if adv else "لسه بنجمع"}</b>'
             f'<i>{basis}</i></div></div>')
    advice = (f'<div class="advice"><b>اشتري ولا استنى؟</b>{e(adv["text"])}</div>' if adv else
              '<div class="advice"><b>اشتري ولا استنى؟</b>لسه بنسجل تاريخ الأسعار هنا، ومش هنقولك رأي من غير ما '
              'يكون عندنا أرقام كفاية. تقدر تتابع سعر أي منتج ونقولك لما ينزل.</div>')
    rows = "".join(
        f'<tr><td><a href="/p/{e(i["slug"])}" dir="auto">{e(i["name"])}</a></td><td class="n">{_money_h(i["price"])}</td>'
        f'<td>{e(i["store"])}{_stores_note(i)}</td>'
        f'<td class="n">{_pct(i["change"])}</td></tr>' for i in g["items"])
    table = ('<h2>المنتجات من الأرخص</h2><table class="itable"><thead><tr><th>المنتج</th><th>أرخص سعر</th><th>فين</th>'
             f'<th>آخر {priceindex.DAYS} يوم</th></tr></thead><tbody>{rows}</tbody></table>')
    more = ""
    if g["facet"] is None:
        sizes = priceindex.children(index, g["section"], "size")
        brands = priceindex.children(index, g["section"], "brand")
        more = ((f'<h2>حسب المقاس</h2>{_index_links(sizes)}' if sizes else "")
                + (f'<h2>حسب الماركة</h2>{_index_links(brands)}' if brands else ""))
    else:
        sibs = [s for s in priceindex.children(index, g["section"], g["facet"]) if s["path"] != path]
        title = "مقاسات تانية" if g["facet"] == "size" else "ماركات تانية"
        more = ((f'<h2>{title}</h2>{_index_links(sibs)}' if sibs else "")
                + (f'<h2>كل ال{e(sec["label"])}</h2>{_index_links([sec])}' if sec else ""))
    note = ('<p class="when">كل سعر هنا ظهر في صفحة المتجر في آخر ساعات (بنراجعها كل ساعتين). المتوسط محسوب من أرخص سعر '
            f'لكل منتج، والتغيير من تاريخ السعر اللي بنسجله لكل منتج من {priceindex.DAYS} يوم. الأسعار بتتغير، فبص على '
            'السعر في صفحة المتجر قبل ما تطلب.</p>')
    crumbs = ('<nav class="crumbs" aria-label="مكانك"><a href="/">Catchna</a> › <a href="/prices">مؤشر الأسعار</a> › '
              + (f'<a href="/prices/{e(sec["path"])}">{e(sec["label"])}</a> › ' if g["facet"] and sec else "")
              + f'<span>{e(label)}</span></nav>')
    search = f'/?q={e(quote_plus(label))}'
    filters = f'<a class="dlink" href="/p#{e(g["section"])}">🎛️ فلتر {e(pages.category_name(g["section"]))} بالمواصفات والسعر ←</a>'
    body = (crumbs + tiles + advice + filters + table + _deals_link(g["section"], _kept_deals_in(g["section"])) + more + note
            + f'<a class="cta" href="{search}">دوّر على {e(label)} في كل المتاجر دلوقتي ←</a>')
    crumb_ld = [("مؤشر الأسعار", "/prices")] + ([(sec["label"], f"/prices/{sec['path']}")] if g["facet"] and sec else []) \
        + [(label, f"/prices/{path}")]
    ld = [{"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
              {"@type": "ListItem", "position": n + 1, "name": nm, "item": site + u} for n, (nm, u) in enumerate(crumb_ld)]},
          {"@context": "https://schema.org", "@type": "ItemList", "name": f"أسعار {label} في مصر",
           "numberOfItems": g["count"], "itemListOrder": "https://schema.org/ItemListOrderAscending",
           "itemListElement": [
               {"@type": "ListItem", "position": n + 1, "url": f"{site}/p/{i['slug']}",
                "item": {"@type": "Product", "name": i["name"], "url": f"{site}/p/{i['slug']}",
                         **({"brand": {"@type": "Brand", "name": i["brand"]}} if i["brand"] else {}),
                         **({"image": i["image"]} if i["image"] else {}),
                         "offers": {"@type": "AggregateOffer", "priceCurrency": "EGP", "lowPrice": i["price"],
                                    "highPrice": i["high"], "offerCount": i["offers"]}}}
               for n, i in enumerate(g["items"])]}]
    head = (INDEX_STYLE + '<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
            + "</script>")
    trend = (f"، والأسعار {'طالعة' if adv['change'] >= priceindex.FLAT else 'نازلة' if adv['change'] <= -priceindex.FLAT else 'ثابتة'}"
             f" في آخر {adv['days']} يوم" if adv else "")
    desc = (f"✓ الأسعار متأكدة من صفحة المتجر. أسعار {label} في مصر النهارده: {count_ar(g['count'], 'منتج')} من {_money(g['low'])} لحد {_money(g['high'])}، متوسط "
            f"{_money(round(g['avg']))}{trend}.")
    lead = (f"{count_ar(g['count'], 'منتج')} اتأكدنا من سعرهم في صفحة المتجر. أرخصهم {e(cheap['name'])} بـ {_money(cheap['price'])} "
            f"في {e(cheap['store'])}.")
    return (_shell(f"prices/{path}", site, head)
            .replace("{TITLE}", e(_price_title(label, True, base=f"أسعار {label} في مصر النهارده")))
            .replace("{DESC}", e(desc))
            .replace("{H1}", e(f"أسعار {label} في مصر")).replace("{LEAD}", lead).replace("{BODY}", body))


async def _product(slug: str) -> dict | None:
    """One product page; a database that didn't answer is a 503 (Google tries again), not "no such page" (404)."""
    page = await _db(pages.get, slug, default=_DB_DOWN)
    if page is _DB_DOWN:
        raise HTTPException(503, "الموقع مشغول ثواني، جرب تاني", headers={"Retry-After": "120"})
    return page


@app.get("/p/{slug}")
async def product_page(slug: str = UrlPart(..., max_length=100, pattern="^[a-z0-9-]+$"), request: Request = None):
    """One product's checked prices in every store we read ("سعر X في مصر"), app/pages.py."""
    page = await _product(slug)
    if not page:
        raise HTTPException(404, "مفيش صفحة للمنتج ده")
    if not pages.named_page(page):  # an old page that gathered different products under one address
        raise HTTPException(410, "الصفحة دي اتشالت")
    if to := pages.twin(slug, await _db(pages.listed, default=[]) or []):
        return RedirectResponse(f"/p/{to}", status_code=301)  # the same product under its kept address
    page = await pages.refresh(page, wait=not is_bot(request))  # checked over an hour ago: its store pages are opened again
    urls = [o["url"] for o in pages.fresh_offers(page)]
    hist = await _db(db.histories, urls, time.time() - 90 * 86400, default={}) if urls else {}
    index = _kept_index()
    links = priceindex.for_product(index, page)
    deals_n = _deals_in(await _deals_now(), page.get("category"))
    html = await asyncio.to_thread(_product_html, page, _site(request), hist or {}, links, deals_n)
    return Response(_with_sponsored(html, await _spots("product")), media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=600"})


def _deals_in(got: dict | None, category: str | None) -> int:
    """How many deals of this kind today's deals list shows (0: no list yet, or none of this kind)."""
    return sum(d.get("category") == category for d in (got or {}).get("deals") or []) if category else 0


# "السعر متأكد من صفحة المتجر" in the page's title and description, not only in its text: it's what sets our pages
# apart in the search result itself (other price sites show prices days old that change at the store, reviewer
# 2026-12-21). The title keeps it only while Google shows the whole title (Arabic letters are narrow: ~75 of them;
# live: "سعر Samsung Galaxy A07s 64GB في مصر النهارده" plus the claim is 67), dropping "النهارده" first when it's long.
VERIFIED_AR, VERIFIED_EN = "متأكد من صفحة المتجر", "checked on the store page"
TITLE_MAX = 75


def _kept_deals_in(category: str | None) -> int:
    """_deals_in from the deals list kept in memory (never waits on the database: for pages made off the loop)."""
    kept = deals.kept()
    return _deals_in(deals.still_shown(kept["got"]) if kept else None, category)


def _price_title(name: str, verified: bool, en: bool = False, base: str | None = None) -> str:
    base = base or (f"{name} price in Egypt today" if en else f"سعر {name} في مصر النهارده")
    if verified:
        claim = f" ({VERIFIED_EN if en else VERIFIED_AR})"
        short = base.removesuffix(" today" if en else " النهارده")
        title = next((t + claim for t in (base, short) if len(t + claim) <= (65 if en else TITLE_MAX)), None)
        if title:
            return title
    return f"{base} | Catchna"


def _deals_link(category: str | None, n: int, en: bool = False) -> str:
    """A link from every price page to today's deals (the deals of this product's kind when the list has some): the
    shopper comparing one product's prices is the one most likely to want a real discount on its kind."""
    from html import escape as e
    if en:
        href = f"/en/deals?cat={e(category)}" if n else "/en/deals"
        what = f"{n} deals on {english.category(category).lower()} today" if n else "Today's deals"
        return f'<a class="dlink" href="{href}">🔥 <b>{e(what)}</b>: every price checked on the store page →</a>'
    href = f"/deals?cat={e(category)}" if n else "/deals"
    what = f"{count_ar(n, 'عرض')} على {pages.category_name(category)} النهارده" if n else "عروض النهارده"
    return (f'<a class="dlink" href="{href}">🔥 <b>{e(what)}</b>: كل سعر فيها شفناه بعينا في صفحة المتجر ←</a>')


MARKET_STYLE = """<style>
.mkt{border:1px solid var(--border);border-radius:14px;padding:10px 12px;margin:0 0 12px;background:var(--card)}
.mkt b{display:block;font-size:15px;line-height:1.5}.mkt small{display:block;color:var(--muted);font-size:12.5px;margin-top:2px}
.vzs{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 12px}.vz{display:grid;gap:1px;padding:7px 14px;border:1px solid var(--border);border-radius:12px;background:var(--card);color:inherit;text-decoration:none;font-size:13px}
.vz span{color:var(--muted)}a.vz:hover{border-color:var(--accent)}.vz.on{border-color:var(--accent);background:var(--soft)}
.plist li small{display:block}.plist .cmpl{display:inline-block;margin-top:4px;font-size:12.5px;padding:2px 12px 8px;color:var(--accent)}
button.vz{font:inherit;font-size:13px;cursor:pointer;text-align:start}.offer[hidden]{display:none}.cond{margin:0 0 12px;font-size:14px;color:var(--muted)}
.dlv{display:block;font-size:12.5px;line-height:1.5;color:var(--muted);margin-top:2px}
.spt{width:100%;padding:0;border-collapse:collapse;font-size:14.5px;background:var(--card);border:1px solid var(--border);border-radius:14px;overflow:hidden}
.spt th,.spt td{padding:9px 12px;text-align:start;border-bottom:1px solid var(--border)}.spt tr:last-child>*{border-bottom:0}.spt th{width:38%;color:var(--muted);font-weight:500}
.mkt.lowest,.mkt.low{border-color:var(--ok,#16a34a)}.mkt.high{border-color:#f59e0b}
</style>"""
_MARKET_ICON = {"lowest": "🟢", "low": "🟢", "usual": "⚪", "high": "🟠"}


def _market(offers: list[dict], hist: dict) -> dict | None:
    """Today's cheapest price against this product's usual cheapest price (pricechart.market)."""
    if len(offers) < 1:
        return None
    return pricechart.market([(hist or {}).get(o["url"]) or [] for o in offers], offers[0]["price"])


def _market_html(m: dict | None, en: bool = False) -> str:
    from html import escape as e
    if not m:
        return ""
    chart = pricechart.svg(m["points"], days=pricechart.DAYS, height=80, style=False,
                           title="Cheapest price in the market each day" if en else "أقل سعر في السوق كل يوم")
    chart = english.chart(chart) if en else chart
    note = ("The cheapest price among the stores we check, day by day" if en
            else "أرخص سعر بين المتاجر اللي بنشيّكها، يوم بيوم")
    return (f'<div class="mkt {m["kind"]}"><b>{_MARKET_ICON[m["kind"]]} {e(pricechart.market_text(m, en))}</b>'
            f'<small>{note}</small>{chart}</div>')


def _sizes_html(items: list[dict], slug: str, en: bool = False) -> str:
    """The same model's other storage sizes with each one's cheapest checked price."""
    from html import escape as e
    if not items:
        return ""
    cells = []
    for i in items:
        label = i["size"].upper() if en else i["size_label"]
        inner = f'<b dir="auto">{e(label)}</b><span>{_money_en_h(i["price"]) if en else _money_h(i["price"])}</span>'
        cells.append(f'<span class="vz on" aria-current="page">{inner}</span>' if i["slug"] == slug else
                     f'<a class="vz" href="{"/en" if en else ""}/p/{e(i["slug"])}">{inner}</a>')
    return f'<nav class="vzs" aria-label="{"Storage" if en else "المساحة"}">{"".join(cells)}</nav>'


def _cheaper(page: dict, price: float | None, index: dict, n: int = 4) -> list[dict]:
    """Cheaper products of the same kind (same size first, then brand, then the section), closest in price first:
    the "similar products" box comparison sites put beside an offer list."""
    if not price:
        return []
    order = {"size": 0, "brand": 1, None: 2}
    out, seen = [], {page.get("slug")}
    for g in sorted(priceindex.for_product(index, page), key=lambda g: order.get(g["facet"], 3)):
        got = sorted((i for i in g["items"] if i["slug"] not in seen and price * 0.6 <= i["price"] < price * 0.97),
                     key=lambda i: -i["price"])
        for i in got[: n - len(out)]:
            out.append(i)
            seen.add(i["slug"])
        if len(out) >= n:
            break
    return out


def _cheaper_html(items: list[dict], en: bool = False, slug: str = "") -> str:
    from html import escape as e
    if not items:
        return ""
    if en:
        return ('<h2>Cheaper alternatives</h2><ul class="plist">' + "".join(
            f'<li><a href="/en/p/{e(i["slug"])}"><span>{e(i["name"])}<small>at {e(english.store(i["url"], i["store"]))}'
            f'</small></span><b>{_money_en_h(i["price"])}</b></a></li>' for i in items) + "</ul>")
    return ('<h2>بدايل أرخص</h2><ul class="plist">' + "".join(
        f'<li><a href="/p/{e(i["slug"])}"><span>{e(i["name"])}<small>في {e(_store_name(i))}</small></span>'
        f'<b>{_money_h(i["price"])}</b></a>'
        + (f'<a class="cmpl" href="/compare?s={e(slug)},{e(i["slug"])}">⚖️ قارنه بالمنتج ده</a>' if slug else "")
        + '</li>' for i in items) + "</ul>")


def _product_html(page: dict, site: str, hist: dict | None = None, index_links: list[dict] | None = None,
                  deals_n: int = 0) -> str:
    from html import escape as e
    from urllib.parse import quote
    name, offers = page["name"], pages.fresh_offers(page)
    stores = {coupons.domain_of(o["url"]) for o in offers}

    def shop(o: dict) -> str:
        dom = coupons.domain_of(o["url"])
        return coupons.store_name(dom) if dom in coupons.STORE_NAMES else o["store"]
    rows = []
    for i, o in enumerate(offers):
        sname = shop(o)
        img = _pic(o.get("image"), "", _CATEGORY_ICON.get(page.get("category"), "🛒"))
        was = (f'<s title="السعر قبل الخصم زي ما المتجر كاتبه">{_money(o["old_price"])}</s>'
               if o.get("old_price") and o["old_price"] > o["price"] else "")
        points = (hist or {}).get(o["url"]) or []
        v = pricechart.verdict(points, o["price"], o.get("old_price"))
        label = (f'<span class="why{" real" if v["kind"] == "real" else ""}">{e(v["text"])}</span>' if v else "")
        chart = pricechart.svg(points, height=90, title=f"تاريخ سعر {sname}", style=False)
        chart = f'<div class="hist">{chart}</div>' if chart else ""
        rows.append(
            f'<li class="offer{" best" if i == 0 else ""}" data-c="{specsheet.colour(o["title"]) or ""}"><span class="pic">{img}</span><div class="od">'
            f'<span class="st">{e(sname)}{" · أرخص سعر" if i == 0 and len(offers) > 1 else ""}</span>'
            f'<span class="t" dir="auto">{e(o["title"])}</span><span class="p">{_money_h(o["price"])} {was}</span>{label}'
            f'<span class="ok2">✓ السعر ده ظهر في صفحة المتجر <span data-ts="{o["checked_at"]:.0f}"></span></span>{_delivery_html(o)}</div>'
            f'<div class="oa"><a class="go" {_store_href(o["url"], "p")} target="_blank" '
            f'rel="noopener nofollow sponsored">افتح في {e(sname)}</a>'
            f'<button type="button" class="follow" data-url="{e(o["url"])}" data-title="{e(o["title"])}" '
            f'data-store="{e(o["store"])}" data-image="{e(o.get("image") or "")}" data-price="{o["price"]}">'
            f'🔔 <span>تابع السعر</span></button></div>{chart}</li>')
    search = f'/?q={quote(name)}'
    cat = pages.category_name(page["category"])
    sec_link = next((g for g in index_links or [] if g["facet"] is None), None)
    crumbs = (f'<nav class="crumbs" aria-label="مكانك"><a href="/">Catchna</a> › <a href="/p">الأسعار</a> › '
              + (f'<a href="/prices/{e(sec_link["path"])}">{e(cat)}</a>' if sec_link else f'<span>{e(cat)}</span>')
              + '</nav>')
    more = "".join(f'<li><a href="/prices/{e(g["path"])}"><span>أسعار {e(g["label"])}</span>'
                   f'<b>{count_ar(g["count"], "منتج")}</b></a></li>' for g in index_links or [])
    if offers:
        lo, hi = offers[0]["price"], offers[-1]["price"]
        lead = (f"أرخص سعر اتأكدنا منه: {_money(lo)} في {e(shop(offers[0]))}"
                + (f"، من {len(offers)} عروض في {len(stores)} متاجر." if len(offers) > 1 else "."))
        body = (_condition_html(page) + _sizes_html(priceindex.sizes(_PRICE_INDEX.get("index") or {}, page), page["slug"])
                + _market_html(_market(offers, hist)) + _colours_html(offers) + f'<ul class="offers">{"".join(rows)}</ul>'
                + _specs_html(page, offers) + _list_button(page["slug"], name) + _compare_button(page["slug"])
                + '<p class="when">فتحنا صفحة كل عرض في المتجر وقرينا السعر منها. الأسعار بتتغير، فبص على السعر في صفحة '
                'المتجر قبل ما تطلب. دوس "تابع السعر" ونقولك لما السعر ينزل.</p>')
        ld = {"@context": "https://schema.org", "@type": "Product", "name": name,
              **({"brand": {"@type": "Brand", "name": page["brand"]}} if page.get("brand") else {}),
              **({"image": [o["image"] for o in offers if str(o.get("image") or "").startswith("https://")][:3]}
                 if any(str(o.get("image") or "").startswith("https://") for o in offers) else {}),
              **_specs_ld(page, offers),
              "offers": {"@type": "AggregateOffer", "priceCurrency": "EGP", "lowPrice": lo, "highPrice": hi,
                         "offerCount": len(offers),
                         "offers": [{"@type": "Offer", "url": o["url"], "price": o["price"], "priceCurrency": "EGP",
                                     "availability": "https://schema.org/InStock", "itemCondition":
                                     _condition_ld(page), "seller": {"@type": "Organization",
                                                                                    "name": o["store"]}}
                                    for o in offers]}}
        head = (MARKET_STYLE + '<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
                + "</script>")
        desc = (f"✓ السعر {VERIFIED_AR}. سعر {name} في مصر النهارده: أرخص سعر {_money(lo)} في {shop(offers[0])}"
                + (f"، من {len(offers)} عروض في {len(stores)} متاجر" if len(offers) > 1 else "")
                + ". فتحنا صفحة كل عرض وقرينا السعر منها.")
    else:
        lead = "مفيش سعر اتأكدنا منه دلوقتي للمنتج ده."
        body = (f'<p class="empty">بنراجع الأسعار من صفحات المتاجر كل ساعتين، ومش بنكتب سعر غير لما نشوفه في صفحة '
                f'المتجر. ارجع كمان شوية أو <a href="{e(search)}">دوّر عليه دلوقتي في كل المتاجر</a>.</p>')
        head = '<meta name="robots" content="noindex">'  # listed again once a check confirms an offer
        desc = f"سعر {name} في مصر في أمازون وجوميا ونون وغيرهم."
    cheaper = _cheaper(page, offers[0]["price"] if offers else None, _PRICE_INDEX.get("index") or {})
    body = (crumbs + body + _cheaper_html(cheaper, slug=page["slug"]) + _deals_link(page.get("category"), deals_n)
            + (f'<h2>قارن بأسعار السوق</h2><ul class="plist">{more}</ul>' if more else "")
            + f'<a class="cta" href="{e(search)}">دوّر على {e(name)} في كل المتاجر دلوقتي ←</a>' + FOLLOW_JS)
    return (_shell(f"p/{page['slug']}", site, head)
            .replace("{TITLE}", e(_price_title(name, bool(offers))))
            .replace("{DESC}", e(desc)).replace("{H1}", e(f"سعر {name} في مصر")).replace("{LEAD}", lead)
            .replace("{BODY}", body))


PRODUCTS_STYLE = """<style>
.pgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(165px,1fr));gap:10px}
.prod{display:flex;flex-direction:column;gap:2px;background:var(--card);border:1px solid var(--border);border-radius:14px;padding:8px;color:inherit;text-decoration:none;min-width:0}
.prod:hover{border-color:var(--accent)}.prod .pic{display:grid;place-items:center;font-size:44px}
.prod .pic .usd{position:absolute;inset-block-start:6px;inset-inline-start:6px;background:#92400e;color:#fff;font-size:12px;padding:2px 8px;border-radius:999px}
.prod .sp{font-size:12.5px;color:var(--muted);line-height:1.4}.more.pspec{display:grid;grid-template-columns:repeat(auto-fill,minmax(108px,1fr));margin-top:8px}.more.pspec[hidden]{display:none}.pspec select{width:100%;min-width:0}.pspec select.on{border-color:var(--accent);background:var(--soft)}.pspec small{color:var(--muted);font-size:12px;grid-column:1/-1}
.prod .from{font-size:12px;color:var(--muted);margin-top:4px}.prod .p{line-height:1.3}.prod .was{display:block;font-size:12.5px;font-weight:400;color:var(--muted)}
.prod .st{font-size:12.5px;color:var(--muted)}.prod .st b{color:var(--ink);font-weight:600}
.prod .cmp{margin-top:auto;padding-top:6px;font-size:13px;font-weight:600;color:var(--accent)}
.psec h2 small{font-size:13px;color:var(--muted);font-weight:400;margin-inline-start:6px}
.ptools{display:flex;flex-direction:column;gap:2px;margin-bottom:4px}.ptools .more{margin-top:2px}
.prange{font-size:14px;color:var(--muted);white-space:nowrap}.prange input{width:84px;margin:0 4px;height:36px;border:1px solid var(--border);border-radius:999px;background:var(--card);color:var(--text);font:inherit;font-size:16px;padding:0 10px;text-align:center}
</style>"""

_CATEGORY_ICON = {"phones": "📱", "tvs": "📺", "washers": "🧺", "fridges": "🧊", "laptops": "💻", "acs": "❄️",
                  "tablets": "📱", "headphones": "🎧", "smartwatches": "⌚", "airfryers": "🍟", "cookers": "🔥",
                  "microwaves": "🍲", "shoes": "👟"}


def _pic(url: str | None, alt: str = "", icon: str = "🛍️", ours: bool = False) -> str:
    """A product picture that never leaves its box empty. The store's own picture first (its image servers are fast,
    and a page of 200 cards through our one small server got many 429/503s, live 2026-11-25); when it fails, our
    copy (/img, kept in memory after each deals run), tried twice a moment apart (a store's image server or ours can
    refuse a burst for a while: pictures went blank on random cards and came back later, live 2026-12-01); then the
    product kind's icon. A picture that loads but is a blank pixel (a lazy-load placeholder) counts as failed.
    `ours`: we saved a copy (keep_deal_pictures): ours first (never refused, no store server in the way), then the
    store's, then ours again a moment later, then the icon."""
    from html import escape as e
    from urllib.parse import quote
    if not str(url or "").startswith("https://") or extract.site_wide_image(url):  # (a store's logo: the icon)
        return f'<span class="ph" aria-hidden="true">{icon}</span>'
    shop = brands.original_image(url)  # a brand picture resized by wsrv.nl: the shop's own picture behind it
    copy = f"/img?u={quote(shop, safe='')}"
    store = url.replace(" ", "%20")  # the fallbacks are listed with spaces between them
    first, alts = (copy, [store, copy + "&r=1"]) if ours else (store, [copy, copy + "&r=1"])
    slow = ""
    if shop != url and not ours:
        # The free resizer sometimes takes 20 s or more for a picture (live 2026-12-23: brand cards stayed blank, no
        # error to fall back on). Next comes the shop's own picture straight from the shop, then our copy (our server's
        # monthly bandwidth is small); data-slow: PIC_JS moves on when the resizer hasn't answered in a few seconds.
        alts = [shop.replace(" ", "%20"), copy, copy + "&r=1"]
        slow = ' data-slow="1"'
    return (f'<img src="{e(first)}" alt="{e(alt)}" loading="lazy" decoding="async" referrerpolicy="no-referrer" '
            f'data-alt="{e(" ".join(alts))}" data-ph="{icon}"{slow} onerror="picFail(this)" onload="picOk(this)">')


# picFail/picOk for _pic: in the head of every page, so they're there before any picture loads or fails; data-slow
# pictures (the free resizer) that show no picture after PIC_WAIT ms in view move on to the next address
def _aff_note() -> str:
    """The commission disclosure under every page with store links, once any store link carries our code. Amazon
    Associates asks for its own sentence wherever its links are, and that its price at checkout is the one that counts."""
    rules = affiliate.rules()
    if not rules:
        return ""
    note = ("بعض لينكات المتاجر فيها كود شراكة بتاعنا: لو اشتريت ممكن ناخد عمولة صغيرة من المتجر، والسعر عليك هو هو. "
            "الأسعار والتوافر صحيحة وقت ما اتشيّكت (مكتوب جنب كل سعر)، والسعر اللي في صفحة المتجر وقت الشراء هو اللي بيتطبق.")
    if any("amazon." in d for d in rules):
        note += " بصفتنا مشتركين في برنامج أمازون للشركاء (Amazon Associates)، بنكسب من عمليات الشراء المؤهلة."
    return f'<p class="aff">{note}</p>'


def _store_href(url: str, src: str) -> str:
    """A store link's attributes on our own pages: through /go (counted on our server, our code added there), or
    straight to the store with our code for programs that forbid redirects (affiliate.direct_link: Amazon), counted
    by CLICK_JS with a beacon instead."""
    from html import escape
    from urllib.parse import quote
    direct = affiliate.direct_link(url)
    if direct:
        return f'href="{escape(direct)}" data-c="{src}" data-u="{escape(url)}"'
    return f'href="/go?src={src}&amp;u={quote(url, safe="")}"'


# counts a click on a direct store link (see _store_href): the same "click" the chat page sends, src as its request
CLICK_JS = """<script>document.addEventListener('click',function(ev){var a=ev.target.closest&&ev.target.closest('a[data-c]');
if(!a)return;try{var u=a.dataset.u,b=JSON.stringify({kind:'click',url:u,store:new URL(u).hostname.replace(/^www\\./,''),
request:a.dataset.c});if(!navigator.sendBeacon||!navigator.sendBeacon('/api/event',new Blob([b],{type:'application/json'})))
fetch('/api/event',{method:'POST',body:b,headers:{'Content-Type':'application/json'},keepalive:true})}catch(e){}},true)</script>"""


PIC_JS = """<script>function picFail(i){var n=+(i.dataset.n||0),a=(i.dataset.alt||'').split(' ').filter(Boolean);
i.dataset.n=n+1;if(n<a.length){if(n)setTimeout(function(){i.src=a[n]},2500);else i.src=a[0];return}
var b=i.parentNode;if(b)i.insertAdjacentHTML('afterend','<span class="ph" aria-hidden="true">'+(i.dataset.ph||'🛍️')+'</span>');i.remove()}
function picOk(i){i.removeAttribute('data-slow');if(i.naturalWidth&&i.naturalWidth<16&&i.naturalHeight<16)picFail(i)}
setInterval(function(){var t=Date.now(),h=innerHeight;document.querySelectorAll('img[data-slow]').forEach(function(i){
if(i.complete&&i.naturalWidth){i.removeAttribute('data-slow');return}var r=(i.parentNode||i).getBoundingClientRect();
if(!r.width||r.bottom<0||r.top>h)return;var s=+(i.dataset.s||0);if(!s){i.dataset.s=t;return}
if(t-s>PIC_WAIT){i.removeAttribute('data-slow');picFail(i)}})},1000);var PIC_WAIT=6000</script>"""


def _spec_line(sheet: dict, category: str, en: bool = False) -> str:
    from html import escape as e
    text = specsheet.line(sheet, category, en)
    return f'<span class="sp" dir="auto">{e(text)}</span>' if text else ""


def _spec_filters(sheets: dict[str, list[dict]], cats: list[str], en: bool = False) -> str:
    """Each section's spec filters (specsheet.facets), shown once the shopper picks the section."""
    from html import escape as e
    out = []
    for c in cats:
        boxes = "".join(
            f'<select data-f="{f["key"]}" aria-label="{e(f["label_en" if en else "label"])}"><option value="">{e(f["label_en" if en else "label"])}</option>'
            + "".join(f'<option value="{e(o["v"])}">{e(o["label_en" if en else "label"])} ({o["n"]})</option>' for o in f["options"])
            + '</select>' for f in specsheet.facets(sheets.get(c) or [], c))
        if boxes:
            note = ("Only products whose store states the spec are kept." if en
                    else "الفلتر بيسيب المنتجات اللي المتجر كاتب مواصفتها بس.")
            out.append(f'<div class="more pspec" data-cat="{e(c)}"{" hidden" if len(cats) > 1 else ""}>{boxes}<small>{note}</small></div>')
    return "".join(out)


def _colours_html(offers: list[dict], en: bool = False) -> str:
    """The colours to choose from, each with its cheapest price: one press keeps that colour's offers."""
    from html import escape as e
    got = specsheet.colours(offers)
    if not got:
        return ""
    chips = "".join(f'<button type="button" class="vz" data-c="{e(c["key"])}" aria-pressed="false"><b>{e(specsheet.colour_name(c["key"], en))}</b>'
                    f'<span>{_money_en_h(c["price"]) if en else _money_h(c["price"])}</span></button>' for c in got)
    return (f'<div class="vzs" id="cols" role="group" aria-label="{"Colour" if en else "اللون"}"><button type="button" class="vz on" '
            f'data-c="" aria-pressed="true"><b>{"Every colour" if en else "كل الألوان"}</b></button>{chips}</div>' + COLOURS_JS)


COLOURS_JS = """<script>document.addEventListener('click',function(ev){var b=ev.target.closest('#cols button');if(!b)return;
document.querySelectorAll('#cols button').forEach(function(x){var on=x===b;x.classList.toggle('on',on);x.setAttribute('aria-pressed',on)});
document.querySelectorAll('.offers .offer').forEach(function(o){o.hidden=!!b.dataset.c&&o.dataset.c!==b.dataset.c})})</script>"""


def _condition_html(page: dict, en: bool = False) -> str:
    """On a second-hand page what that means, and on both a link to the same product in the other condition."""
    used, other = pages.is_used(page), priceindex.twin(_PRICE_INDEX.get("index") or {}, page)
    note = ("Used or renewed: check its condition and warranty on the store's page before you buy." if en
            else "مستعمل أو متجدد: اتأكد من حالته وضمانه في صفحة المتجر قبل ما تشتري.") if used else ""
    link = ""
    if other:
        price = _money_en(other["price"]) if en else _money(other["price"])
        text = (f"{'New' if used else 'Used'} from {price} →" if en else f"{'الجديد' if used else 'المستعمل منه'} من {price} ←")
        link = f'<a href="{"/en" if en else ""}/p/{other["slug"]}">{text}</a>'
    return f'<p class="cond">{note}{" " if note and link else ""}{link}</p>' if note or link else ""


def _delivery_html(offer: dict, en: bool = False) -> str:
    from html import escape as e
    said = delivery.text(offer.get("delivery"), en)
    return f'<span class="dlv">🚚 {e(said)}</span>' if said else ""


def _condition_ld(page: dict) -> str:
    return f'https://schema.org/{"Used" if pages.is_used(page) else "New"}Condition'


def _specs_ld(page: dict, offers: list[dict], en: bool = False) -> dict:
    """The same specs for search engines (schema.org additionalProperty)."""
    cat = page.get("category") or ""
    rows = specsheet.values(specsheet.sheet(page, offers), cat, en)
    return {"additionalProperty": [{"@type": "PropertyValue", "name": specsheet.label(k, cat, en), "value": v}
                                   for k, v in rows.items()]} if rows else {}


def _specs_html(page: dict, offers: list[dict], en: bool = False) -> str:
    """The product's spec table, from what the stores write (app/specsheet.py)."""
    from html import escape as e
    cat = page.get("category") or ""
    rows = specsheet.values(specsheet.sheet(page, offers), cat, en)
    if len(rows) < 2:
        return ""
    note = ("As the stores write them. Check the store's page before you order." if en
            else "زي ما المتاجر كاتباها. بص عليها في صفحة المتجر قبل ما تطلب.")
    return (f'<h2>{"Specifications" if en else "المواصفات"}</h2><table class="spt">'
            + "".join(f'<tr><th>{e(specsheet.label(k, cat, en))}</th><td>{e(v)}</td></tr>' for k, v in rows.items())
            + f'</table><p class="when">{note}</p>')


def _products_html(rows: list[dict], site: str, index: dict | None = None) -> str:
    """The product pages as a shop shelf: picture, cheapest checked price, in how many stores, by section, with a
    search box and section chips; each card opens the product's page (every store's price and its history)."""
    from html import escape as e
    by: dict[str, list[tuple]] = {}
    sheets: dict[str, list[dict]] = {}
    for p in pages.distinct(rows):
        offers = sorted(pages.fresh_offers(p), key=lambda o: o["price"])
        best = offers[0]
        doms = {coupons.domain_of(o["url"]) for o in offers}
        bdom = coupons.domain_of(best["url"])
        bname = coupons.store_name(bdom) if bdom in coupons.STORE_NAMES else best["store"]
        pic = next((o["image"] for o in offers if str(o.get("image") or "").startswith("https://")), "")
        img = _pic(pic, p["name"], _CATEGORY_ICON.get(p["category"], "🛒"))
        was = best.get("old_price") or 0
        pct = round((was - best["price"]) / was * 100) if was > best["price"] else 0
        badge = ('<b class="usd">مستعمل</b>' if pages.is_used(p) else
                 f'<b class="pct">-{pct}%</b>' if 5 <= pct <= 90 else "")
        where = (f'في <b>{e(bname)}</b>' + (f' · قارن {len(doms)} متاجر' if len(doms) > 1 else ""))
        checked = max(o.get("checked_at") or 0 for o in offers)
        q = " ".join([p["name"], p.get("brand") or "", pages.category_name(p["category"]), bname]).lower()
        sheet = specsheet.sheet(p, offers)
        sheets.setdefault(p["category"], []).append(sheet)
        used = pages.is_used(p)  # (after the new ones, whatever its price)
        by.setdefault(p["category"], []).append((1 if used else -len(doms), best["price"], (
            f'<a class="prod" href="/p/{e(p["slug"])}" data-q="{e(q)}" data-price="{best["price"]:.0f}" '
            f'data-n="{len(doms)}" data-s="{" ".join(specsheet.tokens(sheet, p["category"]))}"><span class="pic">{img}{badge}</span>'
            f'<span class="t" dir="auto">{e(p["name"])}</span>{_spec_line(sheet, p["category"])}'
            f'<span class="from">أرخص سعر</span>'
            f'<span class="p">{_money_h(best["price"])}{f"<span class=was>بدل <s>{_money(was)}</s></span>" if pct >= 5 else ""}</span>'
            f'<span class="st">{where}</span>'
            f'{f"<span class=chk data-ago={checked:.0f}></span>" if checked else ""}'
            f'<span class="cmp">قارن الأسعار وتاريخ السعر ←</span></a>')))
    order = {c: i for i, c in enumerate(pages.CATEGORY_ORDER)}
    cats = sorted(by, key=lambda c: (order.get(c, 99), c))
    sections = "".join(
        f'<section class="psec" data-cat="{e(c)}"><h2>{e(pages.category_name(c))}<small>{count_ar(len(by[c]), "منتج")}</small></h2>'
        f'<div class="pgrid">{"".join(x[2] for x in sorted(by[c], key=lambda x: (x[0], x[1])))}</div></section>'
        for c in cats)
    index_strip = ""
    if index:
        index_strip = ('<div id="pidx"><h2>مؤشر الأسعار: متوسط السوق ورايح على فين</h2><ul class="plist">' + "".join(
            f'<li><a href="/prices/{e(g["path"])}"><span>أسعار {e(g["label"])}</span>'
            f'<b>متوسط {_money(round(g["avg"]))}</b></a></li>' for g in priceindex.sections(index)) + '</ul></div>')
    if not sections:
        body = '<p class="empty">لسه بنجهز صفحات المنتجات. <a href="/">دوّر على اللي انت عايزه</a>.</p>'
    else:
        chips = "".join(f'<button type="button" data-v="{e(c)}" aria-pressed="false">{e(pages.category_name(c))}</button>'
                        for c in cats)
        tools = ('<div class="ptools" id="prodUI"><label class="search"><span aria-hidden="true">🔍</span>'
                 '<input type="search" id="pq" placeholder="دوّر على موبايل أو جهاز: سامسونج، A56، شاشة…" '
                 'aria-label="دوّر في الأسعار" autocomplete="off" enterkeyhint="search"></label>'
                 + (f'<div class="pchips chips" role="group" aria-label="القسم"><button type="button" data-v="" '
                    f'aria-pressed="true">الكل</button>{chips}</div>' if len(cats) > 1 else "")
                 + '<div class="more"><label>رتّب<select id="psort"><option value="">الأكتر في المتاجر</option>'
                 '<option value="low">الأرخص الأول</option><option value="high">الأغلى الأول</option></select></label>'
                 '<span class="prange">السعر من <input id="pmin" inputmode="numeric" size="7" maxlength="9" aria-label="أقل سعر"> '
                 'لـ <input id="pmax" inputmode="numeric" size="7" maxlength="9" aria-label="أعلى سعر"></span></div>'
                 + _spec_filters(sheets, cats) + '</div>')
        body = (tools + index_strip + sections +
                '<div class="empty" id="pnone" hidden>مفيش منتج بالاختيارات دي هنا. '
                '<a id="pask" href="/">دوّر عليه في كل المتاجر</a>.</div>'
                '<p class="when">فتحنا صفحة كل متجر وقرينا السعر منها. دوس على أي منتج تشوف سعره في كل متجر، '
                'وتاريخ سعره، وتقدر تتابعه ونقولك لما ينزل.</p>' + PRODUCTS_JS)
    return (_shell("p", site, PRODUCTS_STYLE)
            .replace("{TITLE}", "أسعار الموبايلات والأجهزة في مصر النهارده | Catchna")
            .replace("{DESC}", "أسعار موبايلات وشاشات وغسالات ولابتوبات في أمازون وجوميا وغيرهم، اتأكدنا من كل سعر في "
                               "صفحة المتجر.")
            .replace("{H1}", "أسعار النهارده")
            .replace("{LEAD}", "أرخص سعر لكل منتج في المتاجر الكبيرة، اتأكدنا منه في صفحة المتجر. "
                               "دوس على المنتج تقارن الأسعار وتشوف سعره اتغير إزاي.")
            .replace("{BODY}", body))


# the /p list's search box, section chips and sort: all on the visitor's phone, the page itself is made twice a day
PRODUCTS_JS = """<script>(function(){var ui=document.getElementById('prodUI');if(!ui)return;
var qi=document.getElementById('pq'),so=document.getElementById('psort'),none=document.getElementById('pnone'),
ask=document.getElementById('pask'),mn=document.getElementById('pmin'),mx=document.getElementById('pmax'),secs=[].slice.call(document.querySelectorAll('.psec')),
specs=[].slice.call(ui.querySelectorAll('.pspec')),idx=document.getElementById('pidx'),cat='';
secs.forEach(function(s){[].slice.call(s.querySelectorAll('.prod')).forEach(function(c,i){c.dataset.i=i;});});
function fold(t){return (t||'').toLowerCase().replace(/[\\u064B-\\u065F\\u0670\\u0640]/g,'').replace(/[أإآ]/g,'ا').replace(/ة/g,'ه').replace(/ى/g,'ي')
.replace(/[٠-٩]/g,function(d){return '٠١٢٣٤٥٦٧٨٩'.indexOf(d);});}
var AR={'سامسونج':'samsung','جالاكسي':'galaxy','شاومي':'xiaomi','ريدمي':'redmi','اوبو':'oppo','ريلمي':'realme',
'انفينكس':'infinix','هونر':'honor','ايفون':'iphone','ابل':'apple','فيفو':'vivo','تكنو':'tecno','نوكيا':'nokia','ال جي':'lg',
'موبايل':'موبايلات','تليفون':'موبايلات','شاشه':'شاشات','تليفزيون':'شاشات','غساله':'غسالات','تلاجه':'تلاجات','لابتوب':'لابتوب'};
function num(x){return +fold(x.value).replace(/[^0-9]/g,'')||0;}
function render(){var lo=num(mn),hi=num(mx);if(lo&&hi&&hi<lo){var w=lo;lo=hi;hi=w;}var q=fold(qi.value.trim());Object.keys(AR).forEach(function(k){q=q.split(k).join(AR[k]);});
var ws=q.split(/[\\s،,]+/).filter(Boolean),shown=0,sort=so.value,want=[];
specs.forEach(function(p){if(!p.hidden)p.querySelectorAll('select').forEach(function(x){x.classList.toggle('on',!!x.value);if(x.value)want.push(x.value);});});
secs.forEach(function(s){var g=s.querySelector('.pgrid'),cs=[].slice.call(g.children),n=0;
var on=!cat||s.dataset.cat===cat;cs.forEach(function(c){var d=fold(c.dataset.q);
var y=on&&+c.dataset.price>=lo&&(!hi||+c.dataset.price<=hi)&&ws.every(function(w){return d.indexOf(w)>=0;})&&want.every(function(w){return (' '+c.dataset.s+' ').indexOf(' '+w+' ')>=0;});c.hidden=!y;if(y)n++;});
cs.sort(sort==='low'?function(a,b){return a.dataset.price-b.dataset.price;}:sort==='high'?function(a,b){return b.dataset.price-a.dataset.price;}
:function(a,b){return a.dataset.i-b.dataset.i;}).forEach(function(c){g.appendChild(c);});s.hidden=!n;shown+=n;});
none.hidden=shown>0;ask.href='/'+(qi.value.trim()?'?q='+encodeURIComponent(qi.value.trim()):'');}
ui.addEventListener('click',function(e){var b=e.target.closest('.pchips button');if(b)pick(b.dataset.v);});
function pick(v){cat=v;ui.querySelectorAll('.pchips button').forEach(function(x){x.setAttribute('aria-pressed',x.dataset.v===v?'true':'false');});
if(specs.length&&ui.querySelector('.pchips'))specs.forEach(function(p){p.hidden=p.dataset.cat!==v;});if(idx)idx.hidden=!!v;render();}
var h=location.hash.slice(1);if(h&&secs.some(function(s){return s.dataset.cat===h;}))pick(h);
specs.forEach(function(p){p.addEventListener('change',render);});
var t;[qi,mn,mx].forEach(function(x){x.addEventListener('input',function(){clearTimeout(t);t=setTimeout(render,120);});});so.addEventListener('change',render);})();
</script>"""


DEALS_FIRST_PAGE = 40  # cards shown before the page's script runs: the same as its PAGE
WA_ICON = ('<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M12 2a10 10 0 0 0-8.6 15.1L2 22l5-1.3A10 '
           '10 0 1 0 12 2Zm0 18.2a8.2 8.2 0 0 1-4.2-1.2l-.3-.2-3 .8.8-2.9-.2-.3A8.2 8.2 0 1 1 12 20.2Zm4.5-6.1c-.2-.1-1.5-.7-1.7-.8'
           '-.2-.1-.4-.1-.6.1l-.8 1c-.1.2-.3.2-.5.1a6.7 6.7 0 0 1-3.3-2.9c-.3-.4.3-.4.7-1.3.1-.2 0-.3 0-.4l-.8-1.8c-.2-.5-.4-.4'
           '-.6-.4h-.5a1 1 0 0 0-.7.3 3 3 0 0 0-.9 2.2c0 1.3.9 2.5 1.1 2.7.1.2 1.8 2.8 4.4 3.9 1.6.7 2.3.8 3.1.6.5-.1 1.5-.6 '
           '1.7-1.2.2-.6.2-1.1.2-1.2-.1-.1-.3-.2-.5-.3Z"/></svg>')
# the deals page draws the icon once and every card points at it
WA_SYMBOL = ('<svg width="0" height="0" style="position:absolute" aria-hidden="true"><symbol id="wai" viewBox="0 0 24 24">'
             + WA_ICON.split('aria-hidden="true">', 1)[1].replace("</svg>", "</symbol></svg>"))
WA_USE = '<svg viewBox="0 0 24 24" aria-hidden="true"><use href="#wai"/></svg>'


# "تابع السعر" on a product page: the same follow as on a search result (POST /api/watches); a visitor signs in with
# Google first, right here
FOLLOW_JS = """<p class="fmsg" id="fmsg" role="status" hidden></p><div id="gbtn"></div><script>
(function(){var pend=null,msg=document.getElementById('fmsg');
function say(t){msg.textContent=t;msg.hidden=!t;}
function follow(b){var d=b.dataset;return fetch('/api/watches',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({url:d.url,title:d.title,store:d.store,image:d.image,price:+d.price})}).then(function(r){
if(r.status===401){pend=b;return signIn();}
return r.json().then(function(j){if(r.ok){b.classList.add('on');b.querySelector('span').textContent='بتتابعه ✓';
say('هنقولك لما سعره ينزل. تقدر تشوف اللي بتتابعه من حسابك في الصفحة الرئيسية.');}
else say(typeof j.detail==='string'?j.detail:'حصلت مشكلة، جرب تاني.');});}).catch(function(){say('حصلت مشكلة، جرب تاني.');});}
function signIn(){return fetch('/api/config').then(function(r){return r.json();}).then(function(c){
if(!c.google_client_id){say('المتابعة محتاجة تسجيل دخول، ومش متاح دلوقتي.');return;}
say('سجّل دخولك بحساب جوجل عشان نقدر نبلغك لما السعر ينزل.');
var s=document.createElement('script');s.src='https://accounts.google.com/gsi/client';s.async=true;s.onload=function(){
google.accounts.id.initialize({client_id:c.google_client_id,ux_mode:'popup',callback:function(res){
fetch('/api/auth/google',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({credential:res.credential})})
.then(function(r){if(r.ok&&pend){document.getElementById('gbtn').innerHTML='';follow(pend);}else say('مقدرناش ندخلك، جرب تاني.');});}});
google.accounts.id.renderButton(document.getElementById('gbtn'),{theme:'outline',size:'large',text:'signin_with',
locale:document.documentElement.lang||'ar'});};
document.head.appendChild(s);});}
document.addEventListener('click',function(e){var b=e.target.closest('.follow');if(b&&!b.classList.contains('on'))follow(b);});})();
</script>"""


def _money(n: float) -> str:
    """Plain text ("1,299 ج.م", "44 جنيه و95 قرش"): safe in a description or a title too. On the page's own price
    spots _money_h draws the piasters small and raised (app/money.py)."""
    return text_ar(n)


def _money_h(n: float) -> str:
    return html_ar(n)


def _chips(name: str, label: str, options: list[tuple[str, str]], everything: str = "الكل") -> str:
    """A row of filter buttons (the page works without them: every card is shown until one is pressed)."""
    from html import escape as e
    if len(options) < 2:
        return ""
    buttons = "".join(f'<button type="button" data-v="{e(v)}" aria-pressed="false">{e(t)}</button>' for v, t in options)
    return (f'<div class="chips" data-f="{name}" role="group" aria-label="{e(label)}">'
            f'<button type="button" data-v="" aria-pressed="true">{e(everything)}</button>{buttons}</div>')


def _dropped_today(d: dict, now: float | None = None) -> bool:
    """Its price went down in the last day: lower than the page's price before that (our own readings)."""
    now = now or time.time()
    pts = sorted((t, p) for t, p in d.get("hist") or [] if p)
    if not pts:
        return False
    if pts[-1][1] > d["price"] + 1:  # dearer at our last reading, cheaper at today's check
        return True
    changed = [(t, before) for (_, before), (t, p) in zip(pts, pts[1:]) if abs(p - before) >= 1]
    return bool(changed) and now - changed[-1][0] <= 26 * 3600 and changed[-1][1] > d["price"] + 1


MIN_SURE_SHOWN = 4  # this many real deals (💯) open the page on the confirmed tab, even with few other measured ones
SURE_TAB = "💯 خصم مؤكد"  # every discount we measured ourselves, the real ones first (same name in the phone app)
STORE_TAB = "🏷️ خصومات المتاجر"  # the stores' own claims (same name in the phone app)
MIN_PROVEN_SHOWN = 12  # fewer deals we measured ourselves than this: the page opens on all of them (one or two cards
                       # alone look like a broken page to a shopper)


def _deals_html(got: dict, site: str, lang: str = "ar") -> str:
    """Today's deals page; lang "en": the same cards in English (/en/deals). In the list's own order (the routes
    shuffle each visit: _deals_join)."""
    return _deals_join(_deals_parts(got, site, lang), None)


GRID_SPOT = "\x00GRID\x00"


def _deal_weight(d: dict) -> float:
    """How strongly a deal pulls to the front of a visit's shuffled order: the real deals we watched drop (💯) most,
    then our own measured ones, then the stores' claims."""
    return 4.0 if d.get("sure") else 2.0 if d.get("real") or d.get("kind") == "drop" else 1.5 if d.get("proven") else 1.0


def _visit_order(weights: list[float], rng) -> list[int]:
    """A new order for each visit (mahdy 2026-12-27: a returning shopper saw the same deals first every time): a
    weighted shuffle, so the strongest deals still come up front more often, but every one gets its turn."""
    return sorted(range(len(weights)), key=lambda i: -(rng.random() ** (1 / max(weights[i], 0.1))))


def _deals_join(parts: tuple, rng) -> str:
    """The deals page from its made parts, with the cards in this visit's order (rng None: the list's own order).
    The first page of the default tab is shown before the script runs; the rest wait hidden (a phone laid out all
    700 cards, then the script hid most of them)."""
    page, cards, weights, kd = parts
    if not cards:
        return page
    order = _visit_order(weights, rng) if rng else range(len(cards))
    out, shown_first = [], 0
    for n, i in enumerate(order):
        c = cards[i]
        fits = kd == "all" or 'data-k="ok"' in c
        shown_first += fits
        out.append(c.replace("{HIDE}", "" if fits and shown_first <= DEALS_FIRST_PAGE else " hidden", 1)
                   .replace("{I}", str(n), 1))
    return page.replace(GRID_SPOT, "".join(out), 1)


def _deals_parts(got: dict, site: str, lang: str = "ar") -> tuple:
    """The deals page with a spot for its cards, the cards, their weights and the tab the page opens on."""
    from html import escape as e
    from urllib.parse import quote
    ar = lang != "en"
    money = _money if ar else _money_en
    money_h = _money_h if ar else _money_en_h

    def L(arabic: str, eng: str) -> str:
        return arabic if ar else eng
    cards, stores, cats = [], {}, {}
    now = time.time()
    # the deals we are sure of first (shoes and cosmetics first among them): the page's promise
    rows = deals.sure_first(got.get("deals") or [])
    n_store = n_sure = 0
    weights: list[float] = []
    for d, f in zip(rows, deals.facets(rows)):
        dom = coupons.domain_of(d["url"])
        stores[dom] = ((coupons.store_name(dom) if dom in coupons.STORE_NAMES else d["store"]) if ar
                       else english.store(d["url"], d["store"]))
        cats[d["category"]] = deals.category_name(d["category"]) if ar else english.category(d["category"])
        held = deals.sure(d, now)
        if held:  # what we saw ourselves on this page, never the store's crossed-out number
            n_sure += 1
            d = {**d, "was": held["was"], "pct": held["pct"], "was_from": "seen"}
        weights.append(_deal_weight({**d, "sure": held, "proven": deals.proven(d)}))
        ours = d.get("was_from") == "ours"  # the store shows no "before" price: ours isn't crossed out as if it were
        sure = bool(held) or deals.proven(d)  # we measured it: only then the big "-N%", the crossed-out price and "you save X"
        days = round((held["dropped"] - held["since"]) / 86400) if held else 0
        why = (L(f"💯 عرض حقيقي: شفناه بنفسنا بـ {_money(d['was'])} أو أكتر في نفس الصفحة {days} يوم قبل ما ينزل",
                 f"💯 Real deal: we saw it at {money(d['was'])} or more on the same page {days} days before it dropped")
               if held else
               L(f"أرخص سعر ليه في 30 يوم (كان {_money(d['was'])} عندنا)",
                 f"Lowest price in 30 days (we saw {money(d['was'])})") if ours else
               L("أرخص سعر ليه في 30 يوم", "Lowest price in 30 days") if d["kind"] == "drop" else
               L("خصم حقيقي: أقل من سعره في آخر 30 يوم", "Real discount: lower than its price in the last 30 days")
               if d.get("real") else
               L("المتجر كاتب سعره قبل الخصم وشفناه بيطلبه", "The store's price before the discount, and we saw it charge that")
               if sure else
               L(f"المتجر بيقول خصم {d['pct']}% (من سعر ماشفناهوش)",
                 f"The store says {d['pct']}% off (from a price we never saw)"))
        if not sure:
            n_store += 1
        save = max(0, d["was"] - d["price"])
        checked = (f'<span class="chk" data-ago="{d["checked_at"]:.0f}"></span>' if d.get("checked_at") else "")
        img = _pic(d.get("image"), "", _CATEGORY_ICON.get(d["category"], "🛍️"), ours=bool(d.get("pic")))
        q = deals.search_text(d, f, cats[d["category"]])
        good = bool(held or d.get("real") or d["kind"] == "drop")
        # the store's own "before" price we never saw: shown crossed out but faded and labelled as the store's word,
        # so it never reads as a discount we vouch for (mahdy 2026-12-09)
        strike = ("" if ours or d["was"] <= d["price"] else f"<s>{money(d['was'])}</s>" if sure else
                  f'<span class="claim"><s>{money(d["was"])}</s> {L("حسب المتجر", "says the store")}</span>')
        badge = f'<b class="pct">-{d["pct"]}%</b>' if sure else ""
        fresh = _dropped_today(d)
        # every card's price history opens on a tap (a sheet with the chart, /api/history): nothing on the card to decode
        hist = (f'<button type="button" class="hbtn" data-p="{d["price"]:.0f}" '
                f'data-o="{d["was"]:.0f}" data-s="{e(d["store"])}" data-img="{e(d.get("image") or "")}">'
                f'📈 {L("تاريخ السعر", "Price history")}</button>')
        # a friend gets a link to this deal on our page (they find the rest of today's deals there), not the store
        words = " ".join(d["title"].split()[:5])
        if ar:
            was_said = (f'كان {_money(d["was"])} أو أكتر في نفس المتجر {days} يوم قبل ما ينزل (-{d["pct"]}%) ' if held else
                        f'أقل سعر ليه في 30 يوم ({_money(d["was"])}) (-{d["pct"]}%) ' if ours else
                        f'بدل {_money(d["was"])} (-{d["pct"]}%) ' if sure else "")
            msg = f'بـ {_money(d["price"])} {was_said}في {stores[dom]}'
        else:
            was_said = (f'was {money(d["was"])} or more at the same store {days} days before (-{d["pct"]}%) ' if held else
                        f'lowest in 30 days ({money(d["was"])}) (-{d["pct"]}%) ' if ours else
                        f'instead of {money(d["was"])} (-{d["pct"]}%) ' if sure else "")
            msg = f'{money(d["price"])} {was_said}at {stores[dom]}'
        # only the price line rides on the card, as plain text: the tap adds the title and the link to this deal on our
        # page (WA_JS). 700 cards of inline icons and percent-encoded messages made the page 2 MB (mahdy 2026-12-20)
        hist = (f'<div class="acts">{hist}<a class="wa" href="https://wa.me/" data-m="{e(msg)}" target="_blank" '
                f'rel="noopener" aria-label="{L("ابعته لحد على واتساب", "Send it on WhatsApp")}">{WA_USE}</a></div>')
        cards.append(
            f'<div class="deal"{{HIDE}} data-i="{{I}}" data-store="{e(dom)}" data-cat="{e(d["category"])}" '
            f'data-brand="{e(f["brand"])}" data-bn="{e(f["brand_name"])}" data-price="{d["price"]:.0f}" '
            f'data-pct="{d["pct"]}" data-save="{save:.0f}" data-q="{e(q)}" '
            f'data-u="{e(d["url"])}" data-k="{"ok" if sure else "store"}"{" data-sure=1" if held else ""}'
            f'{" data-new=1" if fresh else ""}>'
            f'<a class="dl" {_store_href(d["url"], "deals")} '
            f'target="_blank" rel="noopener nofollow sponsored"><span class="pic">{img}'
            f'{badge}'
            + (f'<b class=nw>{L("📉 نزل النهارده", "📉 Dropped today")}</b>' if fresh else
               f'<b class=nw>{L("💯 عرض حقيقي", "💯 Real deal")}</b>' if held else "") +
            f'<span class="ok">{L("✓ السعر متأكد منه", "✓ Price checked")}</span></span>'
            f'<span class="t" dir="auto">{e(d["title"])}</span>'
            f'<span class="p">{money_h(d["price"])}</span>{strike}'
            + (f'<span class=save>{L("توفّر", "You save")} {money(save)}</span>' if save >= 1 and sure else "") +
            f'<span class="why{" real" if good else ""}">{"✓ " if good else ""}{e(why)}</span>{checked}'
            f'<span class="st">{e(stores[dom])}</span></a>{hist}</div>')
    when = got.get("checked_at")
    kd = "ok" if n_store and (len(cards) - n_store >= MIN_PROVEN_SHOWN or n_sure >= MIN_SURE_SHOWN) else "all"
    body = (f'{WA_SYMBOL if cards else ""}<div class="grid" id="grid">{GRID_SPOT if cards else ""}</div>'
            '<button type="button" class="moredeals" id="moredeals" hidden></button>'
            + L('<div class="empty" id="none" hidden>مفيش عروض بالفلاتر دي. <button type="button" class="reset">امسح '
                'الفلاتر</button> أو <a href="/">دوّر على اللي انت عايزه في كل المتاجر</a>.</div>',
                '<div class="empty" id="none" hidden>No deals with these filters. <button type="button" class="reset">'
                'Clear the filters</button> or <a href="/?lang=en">search for what you need in every store</a>.</div>')
            if cards else
            L('<p class="empty">لسه مفيش عروض متأكدين منها النهارده. بنراجع الأسعار مرتين في اليوم، ارجع كمان شوية '
              'أو <a href="/">دوّر على اللي انت عايزه</a>.</p>',
              '<p class="empty">No checked deals yet today. We check prices twice a day: come back soon or '
              '<a href="/?lang=en">search for what you need</a>.</p>'))
    tools = ""
    if cards:
        store_opts = "".join(f'<option value="{e(k)}">{e(v)}</option>'
                             for k, v in sorted(stores.items(), key=lambda x: x[1]))
        # what kind of discount: the ones we measured ourselves first (the page's promise), the stores' own claims
        # on their own tab (reviewer 2026-12-06: 97% of the cards were the stores' numbers, shown like ours)
        n_ok = len(cards) - n_store
        # one tab for every discount we measured ourselves, the real ones (💯) first in it (mahdy 2026-12-14: the
        # "real deals" and "measured" tabs were two names for the same promise); the stores' own claims on their tab
        kdef = "ok" if n_store and (n_ok >= MIN_PROVEN_SHOWN or n_sure >= MIN_SURE_SHOWN) else "all"
        kinds = (f'<div class="chips kinds" data-f="kind" role="group" aria-label="{L("نوع الخصم", "Kind of discount")}">'
                 f'<button type="button" data-v="ok" aria-pressed="{str(kdef == "ok").lower()}">'
                 f'{L(SURE_TAB, "💯 Confirmed discounts")} <span>({n_ok})</span></button>'
                 f'<button type="button" data-v="store" aria-pressed="false">{L(STORE_TAB, "🏷️ Store discounts")} '
                 f'<span>({n_store})</span></button>'
                 f'<button type="button" data-v="all" aria-pressed="{str(kdef == "all").lower()}">{L("الكل", "All")}</button></div>'
                 if n_ok and n_store else "")
        tools = (f'<div class="tools" id="dealsUI" data-kdef="{kdef}"><label class="search"><span aria-hidden="true">🔍</span>'
                 + L('<input type="search" id="q" placeholder="دوّر في العروض: سامسونج، غسالة، برفان…" '
                     'aria-label="دوّر في العروض" autocomplete="off" enterkeyhint="search"></label>',
                     '<input type="search" id="q" placeholder="Search the deals: Samsung, washing machine, perfume…" '
                     'aria-label="Search the deals" autocomplete="off" enterkeyhint="search"></label>') + kinds +
                 _chips("cat", L("القسم", "Section"), sorted(cats.items(), key=lambda x: x[1]), L("الكل", "All")) +
                 '<div id="sub"></div><div class="more"><button type="button" id="newbtn" class="newbtn" '
                 f'aria-pressed="false" hidden>{L("🆕 الجديد", "🆕 New")} <span></span></button>'
                 f'<select id="sort" aria-label="{L("رتّب", "Sort")}"><option value="">{L("الأحسن الأول", "Best first")}</option>'
                 f'<option value="pct">{L("أكبر خصم", "Biggest discount")}</option>'
                 f'<option value="low">{L("الأرخص الأول", "Cheapest first")}</option>'
                 f'<option value="high">{L("الأغلى الأول", "Most expensive first")}</option></select>'
                 + (f'<select id="store" aria-label="{L("المتجر", "Store")}"><option value="">{L("كل المتاجر", "All stores")}'
                    f'</option>{store_opts}</select>' if len(stores) > 1 else '<select id="store" hidden></select>') +
                 '<span class="count" aria-live="polite"><span id="count"></span> '
                 f'<button type="button" class="reset" hidden>{L("امسح", "Clear")}</button></span></div></div>'
                 f'<dialog id="hs" aria-labelledby="hst"><div class="hsh"><b id="hst">{L("تاريخ السعر", "Price history")}</b>'
                 f'<button type="button" class="x" aria-label="{L("اقفل", "Close")}">✕</button></div><div id="hsb"></div>'
                 f'<button type="button" class="follow" id="hfollow" hidden>🔔 <span>{L("نبّهني لما السعر ينزل", "Tell me when the price drops")}</span></button>'
                 + (FOLLOW_JS if ar else english.translate(FOLLOW_JS, english.FOLLOW)) + '</dialog>')
    stamp = (L(f'<p class="when">فتحنا صفحة كل عرض في المتجر وتأكدنا من سعره وإنه متوفر <span data-ts="{when:.0f}"></span>. '
               'الأسعار بتتغير، فبص على السعر في صفحة المتجر قبل ما تطلب.</p>',
               f'<p class="when">We opened each deal\'s page in the store and checked its price and stock '
               f'<span data-ts="{when:.0f}"></span>. Prices change, so check the store\'s page before you order.</p>')
             if when else "")
    if not ar:
        return (_fill(_shell_en("en/deals", site, "", "deals"),
                     "Today's best deals in Egypt: phones and appliances that dropped in price | Catchna",
                     "Today's deals from Amazon, Jumia, B.TECH, Cairo Sales and more: phones, TVs and appliances whose "
                     "price dropped below the last 30 days by our own measure, and store discounts marked as the "
                     "store's number. Every price checked on the store's page.", "Today's best deals in Egypt",
                     "💯 Real deals first: we saw on the same store page that the price was higher for a week or more "
                     "before it dropped. Then products below the lowest price we saw in 30 days, and a tab for the "
                     "stores' own discounts (the store's number, not our measure).", stamp + tools + body),
                cards, weights, kd)
    return (_shell("deals", site).replace("{TITLE}", "أحسن العروض النهارده في مصر: موبايلات وأجهزة نزل سعرها | Catchna")
            .replace("{DESC}", "عروض النهارده من أمازون وجوميا وبي تك وكايرو سيلز وغيرهم: موبايلات وشاشات وأجهزة نزل سعرها عن آخر 30 يوم "
                               "بقياسنا إحنا، وخصومات المتاجر مكتوب إنها رقم المتجر. واتأكدنا من سعر كل واحد في صفحة المتجر.")
            .replace("{H1}", "أحسن العروض النهارده")
            .replace("{LEAD}", "💯 العروض الحقيقية الأول: شفنا بعنينا في نفس صفحة المتجر إن سعرها كان أغلى أسبوع أو أكتر "
                              "قبل ما ينزل. بعدها منتجات نزل سعرها عن أقل سعر شفناه في آخر 30 يوم، وتاب لخصومات المتاجر "
                              "(الخصم ده رقم المتجر نفسه، مش قياسنا).")
            .replace("{BODY}", stamp + tools + body), cards, weights, kd)


def _coupons_html(rows: list[dict], site: str) -> str:
    from html import escape as e
    cards, stores = [], {}
    for c in rows:
        stores[c["store"]] = c["store_name"]
        ends = (f'<span data-day="{c["expires_at"]:.0f}"></span>' if c.get("expires_at") else "")
        code = (f'<button type="button" class="code" data-code="{e(c["code"])}" aria-label="انسخ الكود {e(c["code"])}">'
                f'<span dir="ltr">{e(c["code"])}</span><small>انسخ</small></button>' if c["code"] else
                '<span class="nocode">من غير كود: الخصم بيتطبق من اللينك</span>')
        cards.append(
            f'<div class="coupon" data-store="{e(c["store"])}"><div class="ch"><b>{e(c["store_name"])}</b>{ends}</div>'
            f'<p class="t" dir="auto">{e(c["title"])}</p>'
            + (f'<p class="bank">💳 الكود ده لكروت {e(c["bank"])} بس</p>' if c.get("bank") else "") + f'{code}'
            f'<a class="go" href="{e(c["link"])}" target="_blank" rel="noopener nofollow sponsored">افتح {e(c["store_name"])}</a>'
            f'<span class="src">{e(c["from"])}</span></div>')
    body = (f'<div class="cgrid">{"".join(cards)}</div>' if cards else
            '<p class="empty">مفيش أكواد خصم شغالة دلوقتي. بنحط هنا بس الأكواد اللي جاية من المتجر نفسه أو من شبكة '
            'التسويق الرسمية بتاعته، عشان كل كود تلاقيه يكون شغال فعلاً. بص على <a href="/deals">عروض النهارده</a>.</p>')
    note = ('<p class="when">كل كود هنا جاي من المتجر نفسه أو من شبكة التسويق الرسمية بتاعته (مكتوب تحت كل كود). '
            'المتجر ممكن يوقف الكود قبل ميعاده أو يحط له شروط، فاقرا الشروط في صفحة الدفع.</p>' if cards else "")
    # the title names only the stores the page really has codes for (it promised noon/Amazon/Jumia with one Kimo code)
    names = [v for _, v in sorted(stores.items(), key=lambda x: x[1])][:4]
    where = (" و".join(["، ".join(names[:-1]), names[-1]]) if len(names) > 1 else names[0]) if names else ""
    return (_shell("coupons", site).replace("{TITLE}", (f"أكواد خصم شغالة من {where}" if where else
                                                        "أكواد خصم من المتاجر نفسها") + " | Catchna")
            .replace("{DESC}", (f"أكواد خصم من {where}: " if where else "أكواد خصم ") +
                     "جاية من المتجر نفسه أو شبكته الرسمية بس، ومفيش كود منتهي.")
            .replace("{H1}", "أكواد الخصم")
            .replace("{LEAD}", "انسخ الكود وافتح المتجر، وحطه في صفحة الدفع.")
            .replace("{BODY}", note + _chips("store", "المتجر", sorted(stores.items(), key=lambda x: x[1])) + body))


def _shell(page: str, site: str, head: str = "") -> str:
    # the price index is a tab too: every page of the site links it, so search engines find and index it
    # the same sections as every page (theme.SECTIONS): header tabs on wide screens, the bottom bar on phones
    extra = ""
    en = english.twin(page)
    if en:  # the page's English twin: Google shows each to searches in its language (hreflang), visitors switch here
        head = english.alternates(site, page, en) + head
        extra = f'<a href="/{en}" hreflang="en" lang="en">{theme.icon("lang", 17)}<span>English</span></a>'
    return (DEALS_PAGE.replace("{HEAD}", theme.themed(head)).replace("{SITE}", site).replace("{PAGE}", page)
            .replace("{TABS}", theme.top_tabs(page, "ar", extra)).replace("{BNAV}", theme.bottom_nav(page, "ar", extra)).replace("{PIC_JS}", PIC_JS + CLICK_JS).replace("{AFF}", _aff_note()).replace("{CHART_STYLE}", pricechart.STYLE))  # the price chart's look, once


DEALS_PAGE = """<!doctype html><html lang="ar" dir="rtl" translate="no"><head><meta charset="utf-8"><meta name="google" content="notranslate">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{TITLE}</title>
<meta name="description" content="{DESC}">
<link rel="canonical" href="{SITE}/{PAGE}"><link rel="icon" href="/logo.svg?v=2" type="image/svg+xml">
<meta property="og:site_name" content="Catchna"><meta property="og:type" content="website">
<meta property="og:url" content="{SITE}/{PAGE}"><meta property="og:title" content="{TITLE}">
<meta property="og:description" content="{DESC}"><meta property="og:image" content="{SITE}/logo-512.png?v=2">
<meta property="og:locale" content="ar_EG"><meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{TITLE}"><meta name="twitter:description" content="{DESC}">
<meta name="twitter:image" content="{SITE}/logo-512.png?v=2">{PIC_JS}{HEAD}<meta name="theme-color" content="#0F766E">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Arabic:wght@400;500;600;700&family=Rubik:wght@500;600;700&display=swap" rel="stylesheet">
<style>
{THEME_TOKENS}
*{box-sizing:border-box}html{overflow-x:clip}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.65 "IBM Plex Sans Arabic",system-ui,Tahoma,sans-serif;-webkit-font-smoothing:antialiased}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
main{max-width:1120px;margin:0 auto;padding:0 16px 56px}
header{position:sticky;top:0;z-index:10;display:flex;align-items:center;flex-wrap:wrap;gap:8px 14px;margin:0 -16px 10px;padding:10px 16px;background:var(--header);border-bottom:1px solid var(--border);backdrop-filter:saturate(1.4) blur(12px);-webkit-backdrop-filter:saturate(1.4) blur(12px)}
header>a{color:inherit;text-decoration:none;display:flex;align-items:center;gap:8px;font:700 20px/1 Rubik,"IBM Plex Sans Arabic",sans-serif;letter-spacing:-.01em}
.themebtn{order:3;flex:none;display:grid;place-items:center;width:40px;height:40px;border-radius:12px;border:1px solid var(--border);background:var(--card);color:var(--text);cursor:pointer;transition:border-color .2s,background .2s}
.themebtn:hover{border-color:var(--border2);background:var(--card2)}
nav.tabs{order:2;margin-inline-start:auto}
@media (max-width:760px){nav.tabs{display:none}.themebtn{margin-inline-start:auto}}
h1{font:700 clamp(22px,4.2vw,30px)/1.3 Rubik,"IBM Plex Sans Arabic",sans-serif;letter-spacing:-.01em;margin:14px 0 6px}.lead,.when{color:var(--muted);margin:0 0 14px;max-width:72ch}.when{font-size:13px}
.chips{display:flex;gap:6px;overflow-x:auto;padding:2px 0 8px;scrollbar-width:none}.chips button{flex:none;height:36px;padding:0 14px;border-radius:999px;border:1px solid var(--border);background:var(--card);color:var(--text);font:inherit;font-size:14px;cursor:pointer;transition:border-color .2s,background .2s}.chips button:hover{border-color:var(--border2)}
.chips button[aria-pressed=true]{background:var(--soft);border-color:var(--accent);color:var(--ink);font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(168px,1fr));gap:12px;margin-top:6px}
.deal,.offer,.coupon,.plist a,.empty{box-shadow:var(--shadow-sm);transition:box-shadow .2s,border-color .2s,transform .2s}
.deal{display:flex;flex-direction:column;background:var(--card);border:1px solid var(--border);border-radius:16px;padding:8px;color:inherit;min-width:0}
.deal:hover,.plist a:hover,.offer:hover{box-shadow:var(--shadow);transform:translateY(-2px)}
@media (prefers-reduced-motion:reduce){*{transition:none!important}.deal:hover,.plist a:hover,.offer:hover{transform:none}}
.pic{position:relative;display:block;aspect-ratio:1;background:#fff;border-radius:12px;overflow:hidden;margin-bottom:8px}
.pic img{width:100%;height:100%;object-fit:contain}.pic>.ph{display:grid;place-items:center;width:100%;height:100%;font-size:44px;background:var(--soft)}.pct{position:absolute;top:6px;inset-inline-start:6px;background:var(--deal-bg);color:#fff;font-size:13px;padding:1px 8px;border-radius:8px}
.ok{position:absolute;bottom:6px;inset-inline-start:6px;background:var(--ok);color:#fff;font-size:11.5px;padding:1px 8px;border-radius:8px}
.t{font-weight:600;font-size:14px;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.p{font:700 18px/1.3 Rubik,"IBM Plex Sans Arabic",sans-serif}.deal s{font-size:13px;color:var(--muted)}.claim{font-size:12px;color:var(--muted);opacity:.75}.claim s{font-size:12px}
.st{font-size:12.5px;color:var(--ink)}
.cgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:10px}
.coupon{display:flex;flex-direction:column;gap:8px;background:var(--card);border:1px dashed var(--accent);border-radius:16px;padding:14px}
.ch{display:flex;justify-content:space-between;gap:8px;font-size:13px;color:var(--muted)}.ch b{color:var(--text);font-size:16px}
.coupon .t{margin:0;-webkit-line-clamp:3}.coupon .bank{margin:0;font-size:13px;font-weight:600;color:var(--ink)}.code{display:flex;justify-content:space-between;align-items:center;gap:8px;border:1px solid var(--border);border-radius:10px;background:var(--soft);color:var(--ink);padding:8px 12px;font:700 17px/1.2 ui-monospace,monospace;cursor:pointer}
.code small{font:600 13px "IBM Plex Sans Arabic",system-ui,sans-serif}.nocode{font-size:13px;color:var(--muted)}
.go{text-align:center;background:var(--accent);color:var(--on);padding:10px;border-radius:12px;text-decoration:none;font-weight:600;transition:background .2s}.go:hover{background:var(--accent-hover)}.src{font-size:12px;color:var(--muted)}
.empty{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:20px}a{color:var(--accent)}[hidden]{display:none!important}
.cta{display:inline-block;margin:16px 0 0;color:var(--accent);font-weight:600}
.dlink{display:block;margin:14px 0 0;padding:12px 14px;background:var(--card);border:1px dashed var(--accent);border-radius:14px;color:var(--ink);text-decoration:none;font-size:14.5px}.dlink b{color:var(--accent)}
.sf .aff{flex-basis:100%;margin:0;color:var(--muted)}.sf{display:flex;flex-wrap:wrap;gap:6px 18px;border-top:1px solid var(--border);margin-top:36px;padding-top:16px;font-size:13px}.sf a{color:var(--muted)}
.crumbs{font-size:13px;color:var(--muted);margin:0 0 10px}.crumbs a{color:var(--muted)}
.offers{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:10px}
.offer{display:flex;gap:12px;align-items:center;background:var(--card);border:1px solid var(--border);border-radius:16px;padding:12px;flex-wrap:wrap}
.offer.best{border-color:var(--accent)}.offer .pic{width:84px;flex:none;margin:0}.od{flex:1 1 200px;min-width:0;display:flex;flex-direction:column;gap:2px}
.od .p s{font-size:13px;color:var(--muted);font-weight:400;margin-inline-start:6px}.ok2{font-size:12px;color:var(--ok-text)}
.oa{display:flex;gap:8px;flex:1 1 100%;flex-wrap:wrap}.oa .go{flex:1 1 140px}
.follow{flex:1 1 120px;border:1px solid var(--accent);background:var(--card);color:var(--ink);border-radius:10px;padding:8px;font:inherit;font-weight:600;cursor:pointer}
.follow.on{background:var(--soft)}.hist{flex:1 1 100%;min-width:0}.fmsg{background:var(--soft);color:var(--ink);border-radius:10px;padding:8px 12px;margin:10px 0 0}#gbtn{margin-top:8px}
h2{font-size:18px;margin:18px 0 8px}.plist{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:8px}
.plist a{display:flex;justify-content:space-between;gap:8px;background:var(--card);border:1px solid var(--border);border-radius:14px;padding:12px 14px;color:inherit;text-decoration:none}.plist b{color:var(--ink);white-space:nowrap;font-size:14px}
@media (min-width:640px){.oa{flex:0 0 auto;flex-direction:column;width:170px}.oa .go,.follow{flex:none}}
.chk{font-size:12px}.save{font-size:13px;font-weight:700}
.chk,.save{color:var(--ok-text)}
.tools{display:flex;flex-direction:column;gap:2px;margin-bottom:6px}
.search{display:flex;align-items:center;gap:8px;background:var(--card);border:1px solid var(--border);border-radius:14px;padding:0 14px;margin-bottom:10px;box-shadow:var(--shadow-sm);transition:border-color .2s,box-shadow .2s}
.search:focus-within{border-color:var(--accent);box-shadow:0 0 0 3px var(--soft)}.search input{flex:1;min-width:0;height:44px;border:0;background:none;color:var(--text);font:inherit;font-size:16px;outline:none}
#sub .chips button{height:30px;font-size:13px;padding:0 12px}.chips .lbl{flex:none;align-self:center;font-size:13px;color:var(--muted)}
.more{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.more select{height:36px;border:1px solid var(--border);border-radius:999px;background:var(--card);color:var(--text);font:inherit;font-size:14px;padding:0 10px}
.count{margin-inline-start:auto;font-size:13px;color:var(--muted)}
.reset{border:0;background:none;color:var(--accent);font:inherit;font-weight:600;cursor:pointer;padding:0}
.deal .dl{display:flex;flex-direction:column;gap:2px;color:inherit;text-decoration:none;flex:1}
.grid>.deal{content-visibility:auto;contain-intrinsic-size:auto 360px}
.why{align-self:flex-start;font-size:12px;color:var(--muted);background:var(--bg);border-radius:6px;padding:1px 6px;margin:2px 0}
.why.real{color:var(--ok-text);background:var(--soft);font-weight:600}

.hbtn{margin-top:6px;border:1px solid var(--border);background:none;color:var(--ink);border-radius:8px;padding:5px;font:inherit;font-size:13px;font-weight:600;cursor:pointer}
.hbtn:hover{border-color:var(--accent)}
.moredeals{display:block;width:100%;max-width:420px;margin:16px auto 0;height:44px;border:1px solid var(--accent);border-radius:12px;background:var(--card);color:var(--ink);font:inherit;font-weight:600;cursor:pointer}.moredeals[hidden]{display:none}
.nw{position:absolute;top:6px;inset-inline-end:6px;background:var(--new);color:#fff;font-size:11.5px;padding:1px 7px;border-radius:8px}
.newbtn{height:36px;border:1px solid var(--new-text);border-radius:999px;background:var(--card);color:var(--new-text);font:inherit;font-size:14px;font-weight:600;padding:0 12px;cursor:pointer}
.newbtn[aria-pressed=true]{background:var(--new);border-color:var(--new);color:#fff}.newbtn[hidden]{display:none}.acts{display:flex;gap:6px;margin-top:6px}.acts .hbtn{flex:1;margin:0}
.wa{flex:none;display:grid;place-items:center;width:34px;border:1px solid var(--border);border-radius:8px;color:#16A34A}
.wa:hover{border-color:#16A34A}.wa svg{width:18px;height:18px}#hfollow{display:block;width:100%;margin-top:12px;padding:10px}
#hfollow[hidden]{display:none}#hs .fmsg{margin-top:8px}#hs #gbtn{display:flex;justify-content:center}
#hs{border:0;border-radius:18px;padding:16px;width:min(520px,calc(100% - 24px));background:var(--card);color:var(--text)}
#hs::backdrop{background:var(--scrim)}
@media (max-width:560px){#hs{margin:auto 0 0;width:100%;max-width:100%;border-radius:18px 18px 0 0}}
.hsh{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}.hsh b{font-size:16px}
.x{border:0;background:var(--bg);color:var(--text);width:32px;height:32px;border-radius:50%;font-size:15px;cursor:pointer}
.hname{font-size:13px;color:var(--muted);margin:0 0 10px;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.verdict{display:flex;gap:10px;align-items:center;border-radius:12px;padding:10px 12px;margin-bottom:12px;background:var(--bg)}
.verdict b{font-size:15px}.verdict span{font-size:13px;color:var(--muted)}.verdict i{font-style:normal;font-size:22px}
.verdict.low{background:var(--soft)}.verdict.low b{color:var(--ok-text)}.verdict.high b{color:var(--deal)}

#hs .pc{max-width:440px;margin:0 auto}
.hstats{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:12px}
.hstats div{background:var(--bg);border-radius:10px;padding:8px;text-align:center}.hstats small{display:block;font-size:12px;color:var(--muted)}
.hstats b{font-size:14px}.hnote{font-size:12px;color:var(--muted);margin:10px 0 0}
{THEME_TOGGLE_CSS}
</style>{CHART_STYLE}</head><body><main>
<header><a href="/"><img src="/logo.svg?v=2" width="34" height="34" alt="">Catchna</a><nav class="tabs" aria-label="أقسام الموقع">{TABS}</nav>{THEME_TOGGLE}</header>
<h1>{H1}</h1><p class="lead">{LEAD}</p><!--sp-->
{BODY}
<!--spb--><a class="cta" href="/">مش لاقي اللي عايزه؟ دوّر على أرخص سعر لأي حاجة ←</a>
<footer class="sf"><a href="/about">عن Catchna</a><a href="/for-stores">عندك متجر؟</a><a href="/contact">تواصل معانا</a><a href="/privacy">الخصوصية</a><a href="/terms">شروط الاستخدام</a>{AFF}</footer>
</main>{BNAV}<script>
document.querySelectorAll('[data-ts]').forEach(function(el){var d=new Date(el.dataset.ts*1000);
el.textContent='الساعة '+d.toLocaleTimeString('ar-EG',{hour:'numeric',minute:'2-digit'})+' يوم '+d.toLocaleDateString('ar-EG',{weekday:'long'});});
document.querySelectorAll('[data-day]').forEach(function(el){var d=new Date(el.dataset.day*1000-1);
el.textContent='لحد '+d.toLocaleDateString('ar-EG',{day:'numeric',month:'long',timeZone:'Africa/Cairo'});});
document.querySelectorAll('[data-ago]').forEach(function(el){var m=Math.max(0,Math.round((Date.now()/1000-el.dataset.ago)/60)),h=Math.round(m/60);
el.textContent='✓ اتشيّك '+(m<60?(m<2?'من دقيقة':'من '+m+' دقيقة'):h<24?(h<2?'من ساعة':'من '+h+' ساعة'):'من '+Math.round(h/24)+' يوم');});
var picked={};
if(!document.getElementById('dealsUI'))document.querySelectorAll('.chips').forEach(function(row){row.addEventListener('click',function(e){var b=e.target.closest('button');if(!b)return;
row.querySelectorAll('button').forEach(function(x){x.setAttribute('aria-pressed',x===b?'true':'false');});picked[row.dataset.f]=b.dataset.v;
document.querySelectorAll('.deal,.coupon').forEach(function(c){c.hidden=Object.keys(picked).some(function(k){return picked[k]&&c.dataset[k]!==picked[k];});});});});
(function(){var ui=document.getElementById('dealsUI');if(!ui)return;
var grid=document.getElementById('grid'),cards=[].slice.call(grid.children),sub=document.getElementById('sub'),
qi=document.getElementById('q'),sortI=document.getElementById('sort'),storeI=document.getElementById('store'),
countEl=document.getElementById('count'),resets=document.querySelectorAll('.reset'),none=document.getElementById('none');
var kdef=ui.dataset.kdef||'all',kr=ui.querySelector('.kinds');
var st={q:'',cat:'',brand:'',store:'',sort:'',fresh:'',kind:kdef},nb=document.getElementById('newbtn');
// the first PAGE cards, then more on a tap: a phone doesn't lay out every deal at once
var PAGE=40,limit=PAGE,laid='',more=document.getElementById('moredeals');
more.addEventListener('click',function(){limit+=PAGE;render(true);});
// new since this visitor's last visit (this browser only), besides the deals whose price went down today
try{var seen=JSON.parse(localStorage.getItem('dealsSeen')||'null');
if(seen&&seen.length){var had={};seen.forEach(function(u){had[u]=1;});cards.forEach(function(c){if(!had[c.dataset.u]&&!c.dataset.new){
c.dataset.new='1';var pic=c.querySelector('.pic');if(pic)pic.insertAdjacentHTML('beforeend','<b class="nw">🆕 جديد</b>');}});}
localStorage.setItem('dealsSeen',JSON.stringify(cards.map(function(c){return c.dataset.u;}).slice(0,3000)));}catch(e){}
var fresh=cards.filter(function(c){return c.dataset.new;}).length;
if(fresh){nb.hidden=false;nb.querySelector('span').textContent='('+fresh.toLocaleString('ar-EG')+')';}
nb.addEventListener('click',function(){st.fresh=st.fresh?'':'1';render();});
function fold(t){return (t||'').toLowerCase().replace(/[ً-ٰٟـ]/g,'').replace(/[أإآ]/g,'ا').replace(/ة/g,'ه').replace(/ى/g,'ي')
.replace(/[٠-٩]/g,function(d){return '٠١٢٣٤٥٦٧٨٩'.indexOf(d);}).replace(/[’`]/g,"'");}
var wq=null,wl=[];function words(){if(wq!==st.q){wq=st.q;wl=fold(st.q).split(/[\\s،,]+/).filter(Boolean);}return wl;}
function hasWord(c,w){var q=c.dataset.q;if(q.indexOf(w)>=0)return true;
var bare=w.replace(/^(وال|بال|لل|ال|و)/,'');return bare.length>1&&bare!==w&&q.indexOf(bare)>=0;}
function ok(c,skip){var d=c.dataset;
if(st.store&&d.store!==st.store)return false;if(st.cat&&d.cat!==st.cat)return false;
if(skip!=='brand'&&st.brand&&d.brand!==st.brand)return false;if(st.fresh&&!d.new)return false;
if(skip!=='kind'&&st.kind!=='all'&&d.k!==st.kind)return false;
return words().every(function(w){return hasWord(c,w);});}
function brands(){
var n={},names={};cards.forEach(function(c){if(!ok(c,'brand'))return;var k=c.dataset.brand;if(!k)return;n[k]=(n[k]||0)+1;names[k]=c.dataset.bn;});
var keys=Object.keys(n).filter(function(k){return n[k]>=2||k===st.brand;}).sort(function(a,b){return n[b]-n[a];}).slice(0,12);
if(keys.length<2&&!st.brand)return '';
function b(v,t){return '<button type="button" data-v="'+v.replace(/"/g,'&quot;')+'" aria-pressed="'+(st.brand===v)+'">'+t.replace(/</g,'&lt;')+'</button>';}
return '<div class="chips" data-f="brand" role="group" aria-label="الماركة"><span class="lbl">الماركة:</span>'+b('','الكل')+
keys.map(function(k){return b(k,names[k]||k);}).join('')+'</div>';}
function render(keep){if(!keep)limit=PAGE;
var shown=0;cards.forEach(function(c){var y=ok(c);c.hidden=!y;if(y)shown++;});
var by={pct:function(a,b){return b.dataset.pct-a.dataset.pct;},
low:function(a,b){return a.dataset.price-b.dataset.price;},high:function(a,b){return b.dataset.price-a.dataset.price;}}[st.sort]
||function(a,b){return a.dataset.i-b.dataset.i;};
var k=0,order=cards;if(st.sort!==laid){order=cards.slice().sort(by);var fr=document.createDocumentFragment();
order.forEach(function(c){fr.appendChild(c);});grid.appendChild(fr);laid=st.sort;}else order=[].slice.call(grid.children);
order.forEach(function(c){if(!c.hidden&&++k>limit)c.hidden=true;});
more.hidden=shown<=limit;more.textContent='اعرض '+Math.min(PAGE,shown-limit).toLocaleString('ar-EG')+' كمان (باقي '+(shown-limit).toLocaleString('ar-EG')+')';
sub.innerHTML=st.cat?brands():'';
var any=Object.keys(st).some(function(k){return k==='kind'?st.kind!==kdef:st[k];});
if(kr){var kn={ok:0,store:0};cards.forEach(function(c){if(ok(c,'kind'))kn[c.dataset.k]++;});
kr.querySelectorAll('button span').forEach(function(x){var v=x.parentNode.dataset.v;x.textContent='('+kn[v].toLocaleString('ar-EG')+')';});}
countEl.textContent=shown.toLocaleString('ar-EG')+' عرض';
resets.forEach(function(r){r.hidden=!any;});nb.setAttribute('aria-pressed',st.fresh?'true':'false');none.hidden=shown>0;grid.hidden=shown===0;
ui.querySelectorAll('.chips').forEach(function(row){var f=row.dataset.f;row.querySelectorAll('button').forEach(function(x){x.setAttribute('aria-pressed',x.dataset.v===st[f]?'true':'false');});});
try{var u=new URLSearchParams();Object.keys(st).forEach(function(k){if(st[k]&&!(k==='kind'&&st[k]===kdef))u.set(k,st[k]);});
history.replaceState(null,'',location.pathname+(u.toString()?'?'+u:''));}catch(e){}}
ui.addEventListener('click',function(e){var b=e.target.closest('.chips button');if(!b)return;var f=b.closest('.chips').dataset.f;
st[f]=b.dataset.v;if(f==='cat')st.brand='';render();});
var t;qi.addEventListener('input',function(){clearTimeout(t);t=setTimeout(function(){st.q=qi.value.trim();render();},150);});
[[sortI,'sort'],[storeI,'store']].forEach(function(p){p[0].addEventListener('change',function(){st[p[1]]=p[0].value;if(p[1]==='store')st.brand='';render();});});
resets.forEach(function(r){r.addEventListener('click',function(){Object.keys(st).forEach(function(k){st[k]='';});st.kind=kdef;qi.value=sortI.value=storeI.value='';render();});});
try{var u=new URLSearchParams(location.search);Object.keys(st).forEach(function(k){if(u.get(k))st[k]=u.get(k).slice(0,80);});
if(u.get('q')&&!u.get('kind'))st.kind='all';}catch(e){}
if(st.kind==='sure')st.kind='ok';if(['ok','store','all'].indexOf(st.kind)<0)st.kind=kdef;
qi.value=st.q;sortI.value=st.sort;storeI.value=st.store;render();
var dlg=document.getElementById('hs'),hb=document.getElementById('hsb');
function money(n){var c=Math.round(Math.abs(n)*100),w=Math.floor(c/100),f=c%100;return w.toLocaleString('en-US')+(f?'<span class=dp>.</span><sup class=fr>'+(f<10?'0':'')+f+'</sup>':'')+' ج.م'};
function day(t){var d=new Date(t*1000);return d.getDate()+'/'+(d.getMonth()+1);}
dlg.querySelector('.x').addEventListener('click',function(){dlg.close();});
dlg.addEventListener('click',function(e){if(e.target===dlg)dlg.close();});
grid.addEventListener('click',function(e){var w=e.target.closest('.wa');if(w&&w.dataset.m){var tt=w.closest('.deal').querySelector('.t').textContent;
w.href='https://wa.me/?text='+encodeURIComponent(tt.slice(0,90)+'\\n'+w.dataset.m+'\\n'+location.origin+location.pathname+'?q='+encodeURIComponent(tt.split(/\\s+/).slice(0,5).join(' ')));return;}
var b=e.target.closest('.hbtn');if(!b)return;e.preventDefault();
var card=b.closest('.deal'),url=card.dataset.u,name=card.querySelector('.t').textContent,price=+b.dataset.p,fb=document.getElementById('hfollow');
fb.hidden=false;fb.classList.remove('on');fb.querySelector('span').textContent='نبّهني لما السعر ينزل';
fb.dataset.url=url;fb.dataset.title=name;fb.dataset.store=b.dataset.s;fb.dataset.image=b.dataset.img;fb.dataset.price=price;
var fm=document.getElementById('fmsg');if(fm){fm.hidden=true;}
hb.innerHTML='<p class="hname" dir="auto"></p><p class="hnote">لحظة…</p>';hb.querySelector('.hname').textContent=name;
if(dlg.showModal)dlg.showModal();else dlg.setAttribute('open','');
fetch('/api/history?url='+encodeURIComponent(url)+'&price='+price+'&old='+b.dataset.o).then(function(r){return r.json();}).then(function(h){
var now=Date.now()/1000,pts=(h.points||[]).filter(function(p){return p.price&&now-p.seen_at<=90*86400;});
var ps=pts.map(function(p){return p.price;}).concat([price]),lo=Math.min.apply(null,ps),hi=Math.max.apply(null,ps);
var loAt=pts.filter(function(p){return p.price===lo;}).pop(),since=pts.length?Math.max(1,Math.round((now-pts[0].seen_at)/86400)):0;
var v=h.verdict||{},kind={real:'low',usual:'mid',higher:'high',fake:'high'}[v.kind]||'mid';
var head={low:['🟢','السعر النهارده منخفض'],mid:['⚪','ده سعره العادي'],high:['🟠','كان أرخص من كده']}[kind];
if(!v.kind)head=['⏳','لسه بنتابع سعره'];
var txt=v.text||((since>=1?'بنسجّل سعره من '+since+' يوم. ':'لسه بادئين نسجّل سعره. ')+'محتاجين أسبوع على الأقل عشان نقولك ده سعر كويس ولا لأ.');
hb.innerHTML='<p class="hname" dir="auto"></p><div class="verdict '+kind+'"><i>'+head[0]+'</i><div><b>'+head[1]+'</b><br><span></span></div></div>'
+(h.svg||'')+'<div class="hstats"><div><small>أرخص سعر</small><b>'+money(lo)+'</b>'+(loAt?'<small>'+day(loAt.seen_at)+'</small>':'')+'</div>'
+'<div><small>النهارده</small><b>'+money(price)+'</b></div><div><small>أغلى سعر</small><b>'+money(hi)+'</b></div></div>'
+'<p class="hnote">الأسعار من صفحة المنتج في المتجر نفسه'+(since>=1?'، آخر '+Math.min(since,90)+' يوم.':'. لسه بادئين نتابعه.')+'</p>';
hb.querySelector('.hname').textContent=name;hb.querySelector('.verdict span').textContent=txt;
}).catch(function(){hb.querySelector('.hnote').textContent='معرفناش نجيب تاريخ السعر دلوقتي، جرّب تاني.';});});
})();
document.addEventListener('click',function(e){var b=e.target.closest('.code');if(!b)return;var s=b.querySelector('small');
(navigator.clipboard?navigator.clipboard.writeText(b.dataset.code):Promise.reject()).then(function(){s.textContent='اتنسخ ✓';},function(){s.textContent='انسخه بإيدك';});});
</script></body></html>"""
# one look for every page: colour tokens, the dark-mode switch (theme.py); old dark-only rules follow the switch too
DEALS_PAGE = theme.themed(DEALS_PAGE.replace("{THEME_TOKENS}", theme.TOKENS).replace("{THEME_TOGGLE_CSS}", theme.TOGGLE_CSS + FRACTION_CSS + theme.NAV_CSS)
                          .replace("{THEME_TOGGLE}", theme.TOGGLE).replace("<meta charset=\"utf-8\">", "<meta charset=\"utf-8\">" + theme.HEAD_JS, 1)
                          .replace("</body>", theme.TOGGLE_JS + theme.NAV_JS + "</body>", 1))



@app.get("/bot")
def bot_info():
    """Who our crawler is (its name points here, as stores ask crawlers to say who runs them)."""
    return Response(BOT_PAGE, media_type="text/html; charset=utf-8")


BOT_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DealHunterBot</title><body style="font-family:system-ui,sans-serif;max-width:640px;margin:40px auto;padding:0 16px;
line-height:1.6"><h1>DealHunterBot</h1><p>DealHunterBot is the crawler of <a href="/">Catchna</a>, a price-comparison
site for shoppers in Egypt. Once or twice a day it reads a few public category pages of large online stores (for
example the mobile phones category) to know their current prices, and it sends shoppers to the store's own page to
buy.</p><ul><li>It obeys robots.txt.</li><li>It opens one page at a time per store, with a pause between pages (a
few dozen pages per store per day).</li><li>It never signs in, never adds to cart and never reads personal data.</li>
</ul><p>To ask us to slow down or stop, write to us on our <a href="/contact">contact page</a>.</p>"""


def _page_title(html: str) -> str:
    m = re.search(r"<title[^<>]*>(.*?)</title>", html, re.S | re.I)
    return " ".join(m.group(1).split())[:60] if m else "-"


_STARTED = time.monotonic()


def server_state() -> dict:
    """This server's memory (MB in use now, and its peak) and how long it has run: the live check prints it, so a
    search that ran the free 512 MB server out of memory, or a restart, can be seen without Render's logs."""
    state = {"up_s": round(time.monotonic() - _STARTED)}
    try:
        with open("/proc/self/status") as f:
            for row in f:
                if row.startswith(("VmRSS:", "VmHWM:")):
                    state["rss_mb" if row.startswith("VmRSS") else "peak_mb"] = round(int(row.split()[1]) / 1024)
    except OSError:  # not Linux
        pass
    state.update(net_mb())
    return state


def net_mb() -> dict:
    """MB this container received and sent since it started (/proc/net/dev, every interface but loopback): Render
    counts what leaves and what the server itself asks for (free plan: 5 GB a month for the whole workspace), so each
    clock job logs what it used."""
    rx = tx = 0
    try:
        with open("/proc/net/dev") as f:
            for row in f.readlines()[2:]:
                name, _, data = row.partition(":")
                if name.strip() == "lo":
                    continue
                cols = data.split()
                rx += int(cols[0])
                tx += int(cols[8])
    except (OSError, ValueError, IndexError):
        return {}
    return {"net_in_mb": round(rx / 1e6, 1), "net_out_mb": round(tx / 1e6, 1)}


@app.api_route("/health", methods=["GET", "HEAD"])  # uptime monitors (UptimeRobot) ask with HEAD
async def health():
    # async: answered on the event loop itself, never queued behind the worker threads (Render's health check
    # gives 5 s before it counts the server as down)
    return {"ok": True}


# ---- English pages (/en ...): the same checked prices for searches in English (app/english.py) ----

def _money_en(n: float) -> str:
    return text_en(n)


def _money_en_h(n: float) -> str:
    return html_en(n)


def _shell_en(page: str, site: str, head: str = "", ar_page: str | None = None) -> str:
    """The site's page frame in English: left to right, English tabs (price pages in English, the rest Arabic-only for
    now), its Arabic twin named for search engines (hreflang) and one tap away."""
    extra = ""
    if ar_page is not None:
        head = english.alternates(site, ar_page, page) + head
        extra = f'<a href="/{ar_page}" hreflang="ar" lang="ar">{theme.icon("lang", 17)}<span>عربي</span></a>'
    rules = affiliate.rules()
    aff = (f'<p class="aff">{english.AFF_NOTE}{english.AMAZON_NOTE if any("amazon." in d for d in rules) else ""}</p>'
           if rules else "")
    page_html = (DEALS_PAGE.replace("{HEAD}", theme.themed(head)).replace("{SITE}", site).replace("{PAGE}", page)
                 .replace("{TABS}", theme.top_tabs(page, "en", extra)).replace("{BNAV}", theme.bottom_nav(page, "en", extra))
                 .replace("{PIC_JS}", PIC_JS + CLICK_JS).replace("{AFF}", aff)
                 .replace("{CHART_STYLE}", pricechart.STYLE))
    return english.translate(page_html, english.FRAME)


def _fill(shell: str, title: str, desc: str, h1: str, lead: str, body: str) -> str:
    from html import escape as e
    return (shell.replace("{TITLE}", e(title)).replace("{DESC}", e(desc)).replace("{H1}", e(h1))
            .replace("{LEAD}", lead).replace("{BODY}", body))


def _html(page: str, cache: str = "public, max-age=600") -> Response:
    return Response(page, media_type="text/html; charset=utf-8", headers={"Cache-Control": cache})


EN_HOME_STYLE = """<style>
.hero form{display:flex;gap:8px;margin:8px 0 6px}.hero input{flex:1;min-width:0;font:inherit;padding:12px 14px;border-radius:24px;
border:1px solid var(--border);background:var(--card);color:var(--text)}.hero button{font:inherit;font-weight:600;padding:0 20px;
border-radius:24px;border:0;background:var(--accent);color:var(--on);cursor:pointer}
.how{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:10px;margin:8px 0}
.how div{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:12px 14px}.how b{display:block}
</style>"""


@app.get("/en")
async def english_home(request: Request):
    """Catchna in English: what it does, the search box (the shopper can type in English), and the price pages."""
    from html import escape as e
    site = _site(request)
    listed = await _db(pages.listed, default=[]) or []
    index = await _price_index(listed)
    secs = priceindex.sections(index)
    ld = {"@context": "https://schema.org", "@type": "WebSite", "@id": f"{site}/#site", "url": f"{site}/en",
          "name": "Catchna", "alternateName": "كاتشنا", "inLanguage": "en",
          "potentialAction": {"@type": "SearchAction", "target": {"@type": "EntryPoint",
                                                                   "urlTemplate": f"{site}/?q={{search_term_string}}"},
                              "query-input": "required name=search_term_string"}}
    head = (EN_HOME_STYLE + '<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
            + "</script>")
    links = "".join(f'<li><a href="/en/prices/{e(g["path"])}"><span>{e(english.label(g))} prices</span>'
                    f'<b>avg {_money_en(round(g["avg"]))}</b></a></li>' for g in secs)
    body = ('<div class="hero"><form action="/" method="get" role="search">'
            '<input type="search" name="q" placeholder="iPhone 16 128GB, Samsung 55-inch TV, Nike Air Force size 43…" '
            'aria-label="What are you looking for?" required enterkeyhint="search">'
            '<input type="hidden" name="lang" value="en"><button type="submit">Search</button></form>'
            '<p class="when">Type in English or Arabic. Catchna opens each store\'s page and only shows prices it saw '
            'there.</p></div>'
            '<h2>How it works</h2><div class="how">'
            '<div><b>1. Say what you need</b>A model, a budget, a size: "a phone under EGP 10,000 with a good camera".</div>'
            '<div><b>2. We check every store</b>Amazon, noon, Jumia, B.TECH, 2B, Egyptian brands and more, from the '
            'store page itself.</div>'
            '<div><b>3. Cheapest real price</b>In stock, in your size, with its price history, so you know if a '
            'discount is real.</div></div>'
            + (f'<h2>Today\'s prices in Egypt</h2><ul class="plist">{links}</ul>' if links else "")
            + '<p><a href="/en/p">All product prices →</a> · <a href="/en/deals">Today\'s deals</a> · '
              '<a href="/en/brands">Egyptian clothing brands</a></p>')
    page = _fill(_shell_en("en", site, head, ""), "Catchna | Cheapest price of anything in Egyptian online stores",
                 "Catchna compares prices across Amazon, noon, Jumia, B.TECH and more stores in Egypt. Every price is "
                 "checked on the store's own page, with price history to tell real discounts from fake ones.",
                 "The cheapest price in Egypt, checked in every store",
                 "Catchna (<bdi lang=\"ar\">كاتشنا</bdi>) searches Egypt's online stores for you and compares real, checked prices.", body)
    return _html(page)


_DEALS_PAGE_EN: dict = {}


@app.get("/en/deals")
async def english_deals(request: Request):
    """Today's deals in English: the same list and cards as /deals."""
    got = await _deals_now()
    site = _site(request)
    if got is None:
        raise HTTPException(503, "Getting the deals ready, try again in a moment", headers={"Retry-After": "15"})
    _deals_later(got)
    key = (got.get("checked_at"), len(got.get("deals") or []), site)
    if _DEALS_PAGE_EN.get("key") != key:
        _DEALS_PAGE_EN.update(key=key, parts=await asyncio.to_thread(_deals_parts, got, site, "en"))
    return _html(_deals_join(_DEALS_PAGE_EN["parts"], random.Random()), "private, no-cache" if got.get("deals") else "no-store")


@app.get("/en/p")
async def english_products(request: Request):
    """Every product page with checked offers, in English."""
    from html import escape as e
    site = _site(request)
    rows = await _db(pages.listed, default=[]) or []
    by: dict[str, list[tuple]] = {}
    sheets: dict[str, list[dict]] = {}
    for p in pages.distinct(rows):
        offers = sorted(pages.fresh_offers(p), key=lambda o: o["price"])
        best = offers[0]
        doms = {coupons.domain_of(o["url"]) for o in offers}
        bname = english.store(best["url"], best["store"])
        pic = next((o["image"] for o in offers if str(o.get("image") or "").startswith("https://")), "")
        img = _pic(pic, p["name"], _CATEGORY_ICON.get(p["category"], "🛒"))
        where = f'at <b>{e(bname)}</b>' + (f' · compare {len(doms)} stores' if len(doms) > 1 else "")
        q = " ".join([p["name"], p.get("brand") or "", english.category(p["category"]), bname]).lower()
        sheet = specsheet.sheet(p, offers)
        sheets.setdefault(p["category"], []).append(sheet)
        used = pages.is_used(p)  # (after the new ones, whatever its price)
        by.setdefault(p["category"], []).append((1 if used else -len(doms), best["price"], (
            f'<a class="prod" href="/en/p/{e(p["slug"])}" data-q="{e(q)}" data-price="{best["price"]:.0f}" '
            f'data-n="{len(doms)}" data-s="{" ".join(specsheet.tokens(sheet, p["category"]))}"><span class="pic">{img}{'<b class="usd">Used</b>' if used else ""}</span>'
            f'<span class="t" dir="auto">{e(p["name"])}</span>{_spec_line(sheet, p["category"], en=True)}'
            f'<span class="from">Cheapest price</span><span class="p">{_money_en_h(best["price"])}</span>'
            f'<span class="st">{where}</span><span class="cmp">Compare prices and history →</span></a>')))
    order = {c: i for i, c in enumerate(pages.CATEGORY_ORDER)}
    cats = sorted(by, key=lambda c: (order.get(c, 99), c))
    sections = "".join(
        f'<section class="psec" data-cat="{e(c)}"><h2>{e(english.category(c))}<small>{len(by[c])} products</small></h2>'
        f'<div class="pgrid">{"".join(x[2] for x in sorted(by[c], key=lambda x: (x[0], x[1])))}</div></section>'
        for c in cats)
    if not sections:
        body = '<p class="empty">We\'re still preparing the product pages. <a href="/en">Search for what you need</a>.</p>'
    else:
        chips = "".join(f'<button type="button" data-v="{e(c)}" aria-pressed="false">{e(english.category(c))}</button>'
                        for c in cats)
        tools = ('<div class="ptools" id="prodUI"><label class="search"><span aria-hidden="true">🔍</span>'
                 '<input type="search" id="pq" placeholder="Search a phone or appliance: Samsung, A56, TV…" '
                 'aria-label="Search the prices" autocomplete="off" enterkeyhint="search"></label>'
                 + (f'<div class="pchips chips" role="group" aria-label="Section"><button type="button" data-v="" '
                    f'aria-pressed="true">All</button>{chips}</div>' if len(cats) > 1 else "")
                 + '<div class="more"><label>Sort<select id="psort"><option value="">Most stores</option>'
                 '<option value="low">Cheapest first</option><option value="high">Most expensive first</option></select>'
                 '</label><span class="prange">Price from <input id="pmin" inputmode="numeric" size="7" maxlength="9" '
                 'aria-label="Lowest price"> to <input id="pmax" inputmode="numeric" size="7" maxlength="9" '
                 'aria-label="Highest price"></span></div>'
                 + _spec_filters(sheets, cats, en=True) + '</div>')
        body = (tools + sections + '<div class="empty" id="pnone" hidden>No product fits these choices here. '
                '<a id="pask" href="/">Search for it in every store</a>.</div>'
                '<p class="when">We opened each store\'s page and read the price there. Tap a product to see its price '
                'in every store and its price history.</p>' + PRODUCTS_JS)
    page = _fill(_shell_en("en/p", site, PRODUCTS_STYLE, "p"), "Mobile phone and appliance prices in Egypt today | Catchna",
                 "Prices of phones, TVs, washing machines and laptops on Amazon, noon, Jumia and more, each checked on "
                 "the store's page.", "Today's prices in Egypt",
                 "The cheapest checked price of each product in Egypt's big stores. Tap a product to compare stores "
                 "and see how its price changed.", body)
    return _html(page)


@app.get("/en/p/{slug}")
async def english_product(slug: str = UrlPart(..., max_length=100, pattern="^[a-z0-9-]+$"), request: Request = None):
    """"<product> price in Egypt": one product's checked prices in every store, in English."""
    from html import escape as e
    from urllib.parse import quote
    page = await _product(slug)
    if not page:
        raise HTTPException(404, "No page for this product")
    if not pages.named_page(page):  # an old page that gathered different products under one address
        raise HTTPException(410, "This page was removed")
    if to := pages.twin(slug, await _db(pages.listed, default=[]) or []):
        return RedirectResponse(f"/en/p/{to}", status_code=301)  # the same product under its kept address
    page = await pages.refresh(page, wait=not is_bot(request))
    offers = pages.fresh_offers(page)
    hist = (await _db(db.histories, [o["url"] for o in offers], time.time() - 90 * 86400, default={}) if offers else {}) or {}
    site, name = _site(request), page["name"]
    links = priceindex.for_product(_kept_index(), page)
    deals_n = _deals_in(await _deals_now(), page.get("category"))

    def shop(o: dict) -> str:
        return english.store(o["url"], o["store"])
    rows = []
    for i, o in enumerate(offers):
        sname = shop(o)
        img = _pic(o.get("image"), "", _CATEGORY_ICON.get(page.get("category"), "🛒"))
        was = (f'<s title="Price before the discount, as the store writes it">{_money_en(o["old_price"])}</s>'
               if o.get("old_price") and o["old_price"] > o["price"] else "")
        points = hist.get(o["url"]) or []
        v = pricechart.verdict(points, o["price"], o.get("old_price"))
        label = (f'<span class="why{" real" if v["kind"] == "real" else ""}">{e(english.verdict(v, _money_en))}</span>'
                 if v else "")
        chart = english.chart(pricechart.svg(points, height=90, title=f"{sname} price history", style=False))
        rows.append(
            f'<li class="offer{" best" if i == 0 else ""}" data-c="{specsheet.colour(o["title"]) or ""}"><span class="pic">{img}</span><div class="od">'
            f'<span class="st">{e(sname)}{" · cheapest" if i == 0 and len(offers) > 1 else ""}</span>'
            f'<span class="t" dir="auto">{e(o["title"])}</span><span class="p">{_money_en_h(o["price"])} {was}</span>{label}'
            f'<span class="ok2">✓ This price was on the store\'s page <span data-ts="{o["checked_at"]:.0f}"></span></span>{_delivery_html(o, en=True)}</div>'
            f'<div class="oa"><a class="go" {_store_href(o["url"], "p")} target="_blank" rel="noopener nofollow sponsored">'
            f'Open at {e(sname)}</a><button type="button" class="follow" data-url="{e(o["url"])}" data-title="{e(o["title"])}" '
            f'data-store="{e(o["store"])}" data-image="{e(o.get("image") or "")}" data-price="{o["price"]}">'
            f'🔔 <span>Follow the price</span></button></div>'
            + (f'<div class="hist">{chart}</div>' if chart else "") + '</li>')
    cat = english.category(page["category"])
    sec_link = next((g for g in links if g["facet"] is None), None)
    crumbs = ('<nav class="crumbs" aria-label="You are here"><a href="/en">Catchna</a> › <a href="/en/p">Prices</a> › '
              + (f'<a href="/en/prices/{e(sec_link["path"])}">{e(cat)}</a>' if sec_link else f'<span>{e(cat)}</span>')
              + '</nav>')
    more = "".join(f'<li><a href="/en/prices/{e(g["path"])}"><span>{e(english.label(g))} prices</span>'
                   f'<b>{g["count"]} products</b></a></li>' for g in links)
    search = f'/?q={quote(name)}'
    if offers:
        stores = {coupons.domain_of(o["url"]) for o in offers}
        lo, hi = offers[0]["price"], offers[-1]["price"]
        lead = (f"Cheapest checked price: {_money_en(lo)} at {e(shop(offers[0]))}"
                + (f", from {len(offers)} offers in {len(stores)} stores." if len(offers) > 1 else "."))
        body = (_condition_html(page, en=True)
                + _sizes_html(priceindex.sizes(_PRICE_INDEX.get("index") or {}, page), page["slug"], en=True)
                + _market_html(_market(offers, hist), en=True) + _colours_html(offers, en=True) + f'<ul class="offers">{"".join(rows)}</ul><p class="when">We opened each offer\'s page in the store and '
                'read the price there. Prices change, so check the store\'s page before you order. Tap "Follow the price" '
                'and we\'ll tell you when it drops.</p>' + _specs_html(page, offers, en=True))
        ld = {"@context": "https://schema.org", "@type": "Product", "name": name,
              **({"brand": {"@type": "Brand", "name": page["brand"]}} if page.get("brand") else {}),
              **({"image": [o["image"] for o in offers if str(o.get("image") or "").startswith("https://")][:3]}
                 if any(str(o.get("image") or "").startswith("https://") for o in offers) else {}),
              **_specs_ld(page, offers, en=True),
              "offers": {"@type": "AggregateOffer", "priceCurrency": "EGP", "lowPrice": lo, "highPrice": hi,
                         "offerCount": len(offers),
                         "offers": [{"@type": "Offer", "url": o["url"], "price": o["price"], "priceCurrency": "EGP",
                                     "availability": "https://schema.org/InStock",
                                     "itemCondition": _condition_ld(page),
                                     "seller": {"@type": "Organization", "name": o["store"]}} for o in offers]}}
        head = MARKET_STYLE + '<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/") + "</script>"
        desc = (f"✓ Price {VERIFIED_EN}. {name} price in Egypt today: cheapest {_money_en(lo)} at {shop(offers[0])}"
                + (f", from {len(offers)} offers in {len(stores)} stores" if len(offers) > 1 else "")
                + ". We opened each offer's page and read the price there.")
    else:
        lead = "No checked price for this product right now."
        body = (f'<p class="empty">We check prices on the store pages every two hours and only show a price we saw '
                f'there. Come back soon or <a href="{e(search)}">search for it in every store now</a>.</p>')
        head = '<meta name="robots" content="noindex">'
        desc = f"{name} price in Egypt on Amazon, Jumia, noon and more."
    cheaper = _cheaper(page, offers[0]["price"] if offers else None, _PRICE_INDEX.get("index") or {})
    body = (crumbs + body + _cheaper_html(cheaper, en=True) + _deals_link(page.get("category"), deals_n, en=True)
            + (f'<h2>Compare with market prices</h2><ul class="plist">{more}</ul>' if more else "")
            + f'<a class="cta" href="{e(search)}">Search {e(name)} in every store now →</a>'
            + english.translate(FOLLOW_JS, english.FOLLOW))
    html = _fill(_shell_en(f"en/p/{slug}", site, head, f"p/{slug}"), _price_title(name, bool(offers), en=True), desc,
                 f"{name} price in Egypt", lead, body)
    return _html(html)


@app.get("/en/prices")
async def english_price_index_home(request: Request):
    index = await _price_index(await _db(pages.listed, default=[]) or [])
    return _html(await asyncio.to_thread(_index_html_en, index, None, _site(request)))


@app.get("/en/prices/{section}")
@app.get("/en/prices/{section}/{facet}")
async def english_price_index(request: Request, section: str = UrlPart(..., max_length=40, pattern="^[a-z0-9_-]+$"),
                              facet: str | None = None):
    if facet is not None and not re.fullmatch(r"[a-z0-9-]{1,40}", facet):
        raise HTTPException(404)
    index = await _price_index(await _listed())
    path = section + (f"/{facet}" if facet else "")
    if path not in index:
        return _moved_up(request, "/en/prices", *([section] if facet and section in index else []))
    return _html(await asyncio.to_thread(_index_html_en, index, path, _site(request)))


def _pct_en(change: float | None) -> str:
    if change is None:
        return '<span class="muted">—</span>'
    if abs(change) < 0.005:
        return "steady"
    cls, arrow = ("up", "▲") if change > 0 else ("down", "▼")
    return f'<span class="{cls}">{arrow} {abs(change) * 100:.0f}%</span>'


def _in_stores_en(item: dict) -> str:
    return f" · in {item['stores']} stores" if item["stores"] > 1 else ""


def _index_links_en(groups: list[dict]) -> str:
    from html import escape as e
    return '<ul class="plist">' + "".join(
        f'<li><a href="/en/prices/{e(g["path"])}"><span>{e(english.label(g))} prices<small>{g["count"]} products'
        + (f' · {_pct_en(g["advice"]["change"])}' if g.get("advice") else "") + '</small></span>'
        f'<b>avg {_money_en(round(g["avg"]))}</b></a></li>' for g in groups) + "</ul>"


def _index_html_en(index: dict, path: str | None, site: str) -> str:
    """priceindex pages in English (same numbers as _index_html)."""
    from html import escape as e
    if path is None:
        secs = priceindex.sections(index)
        body = "".join(f'<h2><a href="/en/prices/{e(g["path"])}">{e(english.label(g))} prices</a></h2>'
                       + _index_links_en([g] + priceindex.children(index, g["section"], "size")
                                         + priceindex.children(index, g["section"], "brand")) for g in secs)
        if not secs:
            body = '<p class="empty">We\'re still collecting prices. <a href="/en/p">See today\'s prices</a>.</p>'
        ld = {"@context": "https://schema.org", "@type": "ItemList", "name": "Price index in Egypt",
              "itemListElement": [{"@type": "ListItem", "position": n + 1, "url": f"{site}/en/prices/{g['path']}",
                                   "name": f"{english.label(g)} prices"} for n, g in enumerate(secs)]}
        head = INDEX_STYLE + '<script type="application/ld+json">' + json.dumps(ld).replace("</", "<\\/") + "</script>"
        crumbs = ('<nav class="crumbs" aria-label="You are here"><a href="/en">Catchna</a> › <a href="/en/p">Prices</a> › '
                  '<span>Price index</span></nav>')
        return _fill(_shell_en("en/prices", site, head, "prices"),
                     "Price index in Egypt: average prices of phones and appliances | Catchna",
                     "Average prices of phones, TVs and appliances in Egypt by size and brand, and whether prices are "
                     "going up or down, from prices checked on the store pages.", "Price index",
                     "The market average for each kind, size and brand, and where prices went in the last 30 days.",
                     crumbs + body)
    g = index[path]
    sec = index.get(g["section"])
    label, cheap, adv = english.label(g), g["cheapest"], g["advice"]
    basis = f"from the price history of {adv['known']} products" if adv else "we need a longer history"
    tiles = (f'<div class="tiles"><div class="tile"><small>Average price</small><b>{_money_en(round(g["avg"]))}</b>'
             f'<i>{g["count"]} products</i></div>'
             f'<div class="tile"><small>Lowest price</small><b>{_money_en_h(g["low"])}</b><i dir="auto">{e(cheap["name"])}</i></div>'
             f'<div class="tile"><small>Range</small><b>{_money_en_h(g["low"])} – {_money_en_h(g["high"])}</b></div>'
             f'<div class="tile"><small>Change, last {adv["days"] if adv else priceindex.DAYS} days</small>'
             f'<b>{_pct_en(adv["change"]) if adv else "collecting"}</b><i>{basis}</i></div></div>')
    advice = (f'<div class="advice"><b>Buy now or wait?</b>{e(english.advice(adv))}</div>' if adv else
              '<div class="advice"><b>Buy now or wait?</b>We\'re still recording the price history here and won\'t '
              'guess without enough numbers. You can follow any product\'s price and we\'ll tell you when it drops.</div>')
    rows = "".join(
        f'<tr><td><a href="/en/p/{e(i["slug"])}" dir="auto">{e(i["name"])}</a></td><td class="n">{_money_en_h(i["price"])}</td>'
        f'<td>{e(english.store(i["url"], i["store"]))}{_in_stores_en(i)}</td>'
        f'<td class="n">{_pct_en(i["change"])}</td></tr>' for i in g["items"])
    table = ('<h2>Products, cheapest first</h2><table class="itable"><thead><tr><th>Product</th><th>Lowest price</th>'
             f'<th>Where</th><th>Last {priceindex.DAYS} days</th></tr></thead><tbody>{rows}</tbody></table>')
    if g["facet"] is None:
        sizes = priceindex.children(index, g["section"], "size")
        brands = priceindex.children(index, g["section"], "brand")
        more = ((f'<h2>By size</h2>{_index_links_en(sizes)}' if sizes else "")
                + (f'<h2>By brand</h2>{_index_links_en(brands)}' if brands else ""))
    else:
        sibs = [s for s in priceindex.children(index, g["section"], g["facet"]) if s["path"] != path]
        more = ((f'<h2>Other {"sizes" if g["facet"] == "size" else "brands"}</h2>{_index_links_en(sibs)}' if sibs else "")
                + (f'<h2>All {e(english.label(sec))}</h2>{_index_links_en([sec])}' if sec else ""))
    note = ('<p class="when">Every price here was on the store\'s page in the last few hours (we check every two hours). '
            'The average uses each product\'s cheapest price; the change comes from the price history we record for '
            f'each product over {priceindex.DAYS} days. Prices change, so check the store\'s page before you order.</p>')
    crumbs = ('<nav class="crumbs" aria-label="You are here"><a href="/en">Catchna</a> › <a href="/en/prices">Price index</a> › '
              + (f'<a href="/en/prices/{e(sec["path"])}">{e(english.label(sec))}</a> › ' if g["facet"] and sec else "")
              + f'<span>{e(label)}</span></nav>')
    filters = f'<a class="dlink" href="/en/p#{e(g["section"])}">🎛️ Filter {e(english.category(g["section"]))} by specs and price →</a>'
    body = (crumbs + tiles + advice + filters + table + _deals_link(g["section"], _kept_deals_in(g["section"]), en=True) + more + note
            + f'<a class="cta" href="/?q={e(quote_plus(label))}">Search {e(label)} in every store now →</a>')
    crumb_ld = [("Price index", "/en/prices")] + ([(english.label(sec), f"/en/prices/{sec['path']}")]
                                                  if g["facet"] and sec else []) + [(label, f"/en/prices/{path}")]
    ld = [{"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
              {"@type": "ListItem", "position": n + 1, "name": nm, "item": site + u} for n, (nm, u) in enumerate(crumb_ld)]},
          {"@context": "https://schema.org", "@type": "ItemList", "name": f"{label} prices in Egypt",
           "numberOfItems": g["count"], "itemListOrder": "https://schema.org/ItemListOrderAscending",
           "itemListElement": [
               {"@type": "ListItem", "position": n + 1, "url": f"{site}/en/p/{i['slug']}",
                "item": {"@type": "Product", "name": i["name"], "url": f"{site}/en/p/{i['slug']}",
                         **({"brand": {"@type": "Brand", "name": i["brand"]}} if i["brand"] else {}),
                         **({"image": i["image"]} if i["image"] else {}),
                         "offers": {"@type": "AggregateOffer", "priceCurrency": "EGP", "lowPrice": i["price"],
                                    "highPrice": i["high"], "offerCount": i["offers"]}}}
               for n, i in enumerate(g["items"])]}]
    head = INDEX_STYLE + '<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/") + "</script>"
    trend = (f", prices {'going up' if adv['change'] >= priceindex.FLAT else 'going down' if adv['change'] <= -priceindex.FLAT else 'steady'}"
             f" over the last {adv['days']} days" if adv else "")
    desc = (f"✓ Prices {VERIFIED_EN}. {label} prices in Egypt today: {g['count']} products from {_money_en(g['low'])} to {_money_en(g['high'])}, "
            f"average {_money_en(round(g['avg']))}{trend}.")
    lead = (f"{g['count']} products with prices checked on the store's page. The cheapest is {e(cheap['name'])} at "
            f"{_money_en(cheap['price'])} at {e(english.store(cheap['url'], cheap['store']))}.")
    return _fill(_shell_en(f"en/prices/{path}", site, head, f"prices/{path}"),
                 _price_title(label, True, en=True, base=f"{label} prices in Egypt today"),
                 desc, f"{label} prices in Egypt", lead, body)
