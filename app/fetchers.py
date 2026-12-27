"""Second way to read a store page when our own request fails (blocked, timed out, server error, or a page
that only renders with JavaScript).

It works like the page readers AI assistants use: a reader service fetches the page from its own infrastructure and
returns the readable text, which the LLM then reads for products and prices.
  1. Jina Reader (https://r.jina.ai, free, no key needed; JINA_API_KEY optional for higher limits)
  2. Tavily Extract (same TAVILY_API_KEY as search, 5 pages = 1 credit of its small monthly quota): only for the
     pages Jina couldn't give us in its share of the time

Site rules are respected: a page is only sent to a reader if the store's robots.txt allows crawling it.
"""
import asyncio
import logging
import os
import time
from urllib.parse import urlparse
import re

import httpx

log = logging.getLogger("uvicorn.error")
_ROBOTS: dict[str, tuple[float, "Robots | None"]] = {}
ROBOTS_TTL = 6 * 3600
MIN_TEXT = 300  # less than this is an empty shell / error page


class Robots:
    """robots.txt read the standard way (RFC 9309, as Google and Bing read it): the group for any crawler ("*"),
    `*` and `$` in paths, and the most specific (longest) matching rule wins, Allow on a tie. Python's own
    parser takes the first rule listed and no wildcards, which wrongly blocks pages on big stores whose files
    list a broad Disallow before a longer Allow."""

    def __init__(self, text: str):
        self.rules: list[tuple[int, bool, re.Pattern, str]] = []
        groups, agents, in_rules = [], [], False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (x.strip() for x in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if in_rules:
                    agents, in_rules = [], False
                agents.append(value.lower())
                if len(agents) == 1:
                    groups.append((agents, []))
            elif key in ("allow", "disallow") and groups:
                in_rules = True
                groups[-1][1].append((key == "allow", value))
        for names, rules in groups:
            if "*" in names:
                for allow, path in rules:
                    if path:  # an empty Disallow allows everything
                        self.rules.append((len(path), allow, self._pattern(path), path))

    @staticmethod
    def _pattern(path: str) -> re.Pattern:
        end = path.endswith("$")
        body = re.escape(path.rstrip("$")).replace(r"\*", ".*")
        return re.compile(body + ("$" if end else ""))

    def rule_for(self, url: str) -> tuple[bool, str]:
        u = urlparse(url)
        target = (u.path or "/") + ("?" + u.query if u.query else "")
        best = None
        for length, allow, pattern, path in self.rules:
            if pattern.match(target) and (best is None or (length, allow) > (best[0], best[1])):
                best = (length, allow, path)
        return (True, "") if best is None else (best[1], ("Allow: " if best[1] else "Disallow: ") + best[2])

    def can_fetch(self, url: str) -> bool:
        return self.rule_for(url)[0]


async def _robots_via_reader(client: httpx.AsyncClient, robots_url: str) -> "Robots | None":
    """The store didn't answer us (timeout/blocked): read its robots.txt through the reader service instead."""
    try:
        r = await client.get("https://r.jina.ai/" + robots_url, timeout=6,
                             headers={"Accept": "text/plain", "X-Return-Format": "text"})
    except httpx.HTTPError:
        return None
    if r.status_code != 200 or "user-agent" not in r.text.lower():
        return None
    return Robots(r.text)


async def robots_allows(client: httpx.AsyncClient, url: str) -> bool:
    """Standard crawler rules: robots.txt missing (4xx) = allowed; unreachable (5xx/timeout) = read it through
    the reader service, and if that fails too = not allowed."""
    parts = urlparse(url)
    host = f"{parts.scheme}://{parts.netloc}"
    hit = _ROBOTS.get(host)
    if not hit or time.time() - hit[0] > ROBOTS_TTL:
        rp: Robots | None
        try:
            r = await client.get(host + "/robots.txt", timeout=4, follow_redirects=True,
                                 headers={"User-Agent": "Mozilla/5.0 (compatible; price-agent)"})
            rp = None if r.status_code >= 500 else Robots(r.text if r.status_code < 400 else "")
        except httpx.HTTPError:
            rp = None
        if rp is None:
            rp = await _robots_via_reader(client, host + "/robots.txt")
        _ROBOTS[host] = hit = (time.time(), rp)
    rp = hit[1]
    return rp is not None and rp.can_fetch(url)


def robots_reason(url: str) -> str:
    """Why robots_allows said no (after it ran for this site): the rule that matched, or that we couldn't read
    the file at all."""
    parts = urlparse(url)
    hit = _ROBOTS.get(f"{parts.scheme}://{parts.netloc}")
    if not hit:
        return "robots.txt not read yet"
    if hit[1] is None:
        return "robots.txt unreachable"
    return hit[1].rule_for(url)[1] or "allowed"


MAX_TEXT_CHARS = 600_000  # a reader copy longer than this is cut: memory and reading time on a small server
JINA_SHARE = 0.5  # part of the time Jina (free) has alone before the monthly-quota readers (READERS) are asked too


def _refused(name: str, r: httpx.Response) -> None:
    """A page reader with a monthly quota answered no: 401/402/403 = its free credits are used up or the key is refused
    (live 2026-12-10: Firecrawl's 1,000 credits ran out while our own count, from the 1st of the month, saw room: its
    cycle renews on the 10th), so it isn't asked again until websearch.QUOTA_REST passes (and it's saved, so a restart
    doesn't ask it again either); 429/5xx = busy for a minute. The page goes to the next reader."""
    from . import websearch
    if r.status_code in (401, 402, 403):
        websearch._REST[name] = time.time() + websearch.QUOTA_REST
        websearch._mark_out(name, websearch._REST[name])
        log.warning("%s reader: free credits used up or key refused (%s): skipped for %d h", name, r.status_code,
                    websearch.QUOTA_REST // 3600)
    elif r.status_code == 429 or r.status_code >= 500:
        websearch._REST[name] = time.time() + websearch.BUSY_REST


def _reader_off(name: str) -> bool:
    from . import websearch
    websearch.load_out()
    now = time.time()
    return websearch._QUOTA_OUT.get(name, 0) > now or websearch._REST.get(name, 0) > now


async def _tavily_extract(client: httpx.AsyncClient, urls: list[str]) -> dict[str, str]:
    key = os.getenv("TAVILY_API_KEY")
    if not key or not urls:
        return {}
    from . import websearch
    for _ in range(0, len(urls), 5):  # 5 pages = 1 credit, counted with the searches on /admin
        websearch._count("tavily", "tavily_extract", 1)
    r = await client.post("https://api.tavily.com/extract", timeout=15,
                          headers={"Authorization": f"Bearer {key}"},
                          json={"urls": urls, "extract_depth": "basic", "format": "markdown"})
    if r.status_code != 200:
        log.warning("tavily extract %s: %s", r.status_code, r.text[:150])
        _refused("tavily", r)
        return {}
    return {x["url"]: (x.get("raw_content") or "")[:MAX_TEXT_CHARS] for x in r.json().get("results", [])}


async def _exa_contents(client: httpx.AsyncClient, urls: list[str]) -> dict[str, str]:
    key = os.getenv("EXA_API_KEY")
    if not key or not urls:
        return {}
    from . import websearch
    websearch._count("exa", "exa_contents", 1)
    # crawled now, not Exa's stored copy: a price from an old copy may differ from the store page
    r = await client.post("https://api.exa.ai/contents", timeout=15, headers={"x-api-key": key},
                          json={"urls": urls, "text": {"maxCharacters": MAX_TEXT_CHARS}, "livecrawl": "always"})
    if r.status_code != 200:
        log.warning("exa contents %s: %s", r.status_code, r.text[:150])
        _refused("exa", r)
        return {}
    return {x["url"]: (x.get("text") or "")[:MAX_TEXT_CHARS] for x in r.json().get("results", []) if x.get("url")}


async def _firecrawl_scrape(client: httpx.AsyncClient, urls: list[str]) -> dict[str, str]:
    key = os.getenv("FIRECRAWL_API_KEY")
    if not key or not urls:
        return {}
    from . import websearch

    async def one(u):
        if _reader_off("firecrawl"):  # (another page of this batch was just refused)
            return u, ""
        websearch._count("firecrawl", "firecrawl_scrape", 1)  # 1 credit a page
        r = await client.post("https://api.firecrawl.dev/v2/scrape", timeout=15,
                              headers={"Authorization": f"Bearer {key}"},
                              json={"url": u, "formats": ["markdown"], "maxAge": 0})  # fresh, not a stored copy
        if r.status_code != 200:
            log.warning("firecrawl scrape %s: %s", r.status_code, r.text[:150])
            _refused("firecrawl", r)
            return u, ""
        return u, ((r.json().get("data") or {}).get("markdown") or "")[:MAX_TEXT_CHARS]
    got = await asyncio.gather(*(one(u) for u in urls), return_exceptions=True)
    return {u: t for x in got if not isinstance(x, BaseException) for u, t in [x] if t}


ANT_AT_ONCE = 1  # ScrapingAnt's free plan: one request at a time
_ANT_SEMS: dict[int, asyncio.Semaphore] = {}
_ANT_NO_DOMAIN: dict[str, float] = {}  # host -> until when the free plan's "domain not allowed" holds


def _ant_sem() -> asyncio.Semaphore:  # one per event loop (the tests start several)
    key = id(asyncio.get_running_loop())
    if key not in _ANT_SEMS:
        if len(_ANT_SEMS) > 50:
            _ANT_SEMS.clear()
        _ANT_SEMS[key] = asyncio.Semaphore(ANT_AT_ONCE)
    return _ANT_SEMS[key]


async def _scrapingant(client: httpx.AsyncClient, urls: list[str]) -> dict[str, str]:
    """ScrapingAnt (scrapingant.com: 10,000 free credits a month, no card): the page as markdown, without a browser
    (1 credit a page; a browser would cost 10)."""
    key = os.getenv("SCRAPINGANT_API_KEY")
    if not key or not urls:
        return {}
    from . import websearch

    async def one(u):
        host = urlparse(u).hostname or ""
        if _reader_off("scrapingant") or _ANT_NO_DOMAIN.get(host, 0) > time.time():
            return u, ""
        async with _ant_sem():  # the free plan takes one page at a time: more at once all came back 409 (2026-12-27)
            websearch._count("scrapingant", "scrapingant_read", 1)
            r = await client.get("https://api.scrapingant.com/v2/markdown", timeout=15,
                                 params={"url": u, "browser": "false"}, headers={"x-api-key": key})
        if r.status_code == 422 and "not allowed" in r.text:  # a site the free plan never opens (noon...): skipped
            _ANT_NO_DOMAIN[host] = time.time() + 7 * 86400
            log.info("scrapingant: %s not open to the free plan, skipped for a week", host)
            return u, ""
        if r.status_code != 200:
            log.warning("scrapingant %s: %s", r.status_code, r.text[:150])
            _refused("scrapingant", r)
            return u, ""
        return u, (r.json().get("markdown") or "")[:MAX_TEXT_CHARS]
    got = await asyncio.gather(*(one(u) for u in urls), return_exceptions=True)
    return {u: t for x in got if not isinstance(x, BaseException) for u, t in [x] if t}


# the page readers with a monthly quota, after Jina (free): pages go to the one with the most of today's share left,
# then the next for the pages it missed, so no one service runs out while the others sit unused (2026-12-02: Tavily
# over its share by noon while Exa and Firecrawl read nothing)
READERS = {"tavily": _tavily_extract, "exa": _exa_contents, "firecrawl": _firecrawl_scrape, "scrapingant": _scrapingant}


def _readers_by_room() -> list[str]:
    from . import websearch
    room = []
    for name in READERS:
        if not os.getenv(websearch.KEYS[name]) or not websearch.within_allowance(name) or _reader_off(name):
            continue
        allow = websearch.daily_allowance(name)
        used = websearch._MONTH.get((websearch._today(), name), 0)
        room.append((float("inf") if allow is None else allow - used, name))
    return [name for _, name in sorted(room, key=lambda x: -x[0])]


async def _metered_read(client: httpx.AsyncClient, urls: list[str]) -> dict[str, str]:
    texts: dict[str, str] = {}
    for name in _readers_by_room():
        if not (todo := [u for u in urls if u not in texts]):
            break
        try:
            got = await READERS[name](client, todo)
        except (httpx.HTTPError, ValueError) as e:
            log.warning("%s reader failed: %s", name, type(e).__name__)
            continue
        texts.update({u: t for u, t in got.items() if u in todo and len(t) >= MIN_TEXT})
    return texts


async def _jina_response(client: httpx.AsyncClient, url: str) -> httpx.Response:
    headers = {"Accept": "text/plain", "X-Return-Format": "markdown"}
    if key := os.getenv("JINA_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"
    return await client.get("https://r.jina.ai/" + url, headers=headers, timeout=15)


# the reader answers 200 even when the store refused it, with the store's error page as the text ("Warning: Target URL
# returned error 503", a "Just a moment..." challenge): that's no page (live 2026-11-28: Amazon 503, Jumia 403)
_READER_ERROR = re.compile(r"Target URL returned error [45]\d\d|^Title: (?:Just a moment|Attention Required|Access Denied)",
                           re.I | re.M)


JINA_REST_SECONDS = 6 * 3600
_jina_off_until = 0.0  # the reader said our key's balance is used up (402): Tavily alone until then


async def _jina(client: httpx.AsyncClient, url: str) -> str:
    global _jina_off_until
    if _jina_off_until > time.time():
        return ""  # done at once, so Tavily starts on the page right away instead of after Jina's share of the time
    r = await _jina_response(client, url)
    if r.status_code == 402:  # "InsufficientBalanceError" (live 2026-12-02): every page would fail the same way
        if _jina_off_until <= time.time():  # (the pages asked together all get 402: said once)
            log.warning("jina reader: key balance used up, resting it for %d h", JINA_REST_SECONDS // 3600)
        _jina_off_until = time.time() + JINA_REST_SECONDS
        return ""
    if r.status_code != 200:
        log.warning("jina reader %s for %s: %s", r.status_code, urlparse(url).netloc, r.text[:150])
        return ""
    if _READER_ERROR.search(r.text[:2000]):
        log.info("jina reader: %s refused it too", urlparse(url).netloc)
        return ""
    return r.text[:MAX_TEXT_CHARS]


def _owned(task: asyncio.Task) -> asyncio.Task:
    """A task whose result may never be asked for (its search gave up or was cancelled): its exception is taken here,
    so it doesn't end up in the log as "Task exception was never retrieved"."""
    task.add_done_callback(lambda t: t.cancelled() or t.exception())
    return task


async def read_pages(client: httpx.AsyncClient, urls: list[str], deadline: float = 12) -> tuple[dict[str, str], dict[str, str]]:
    """Returns ({url: page text}, {url: why it couldn't be read}) within `deadline` seconds.
    Both readers work on every page at the same time and the first good text wins, so one slow reader or one
    slow page doesn't cost the others; whatever is ready when time is up is used."""
    t0 = time.monotonic()
    why: dict[str, str] = {}

    async def check(u):
        try:
            return await asyncio.wait_for(robots_allows(client, u), timeout=max(2.0, deadline / 2))
        except asyncio.TimeoutError:
            return False

    allowed = []
    for u, ok in zip(urls, await asyncio.gather(*(check(u) for u in urls))):
        (allowed.append(u) if ok else why.__setitem__(u, "robots.txt disallows (or unreachable)"))
    if not allowed:
        return {}, why
    texts: dict[str, str] = {}
    jina = {u: _owned(asyncio.ensure_future(_jina(client, u))) for u in allowed}
    metered = None

    def take(task):
        if task.cancelled() or task.exception() is not None:
            if task is metered:
                log.warning("page readers failed: %s", type(task.exception()).__name__)
            return
        if task is metered:
            texts.update({u: x for u, x in task.result().items() if u in jina and len(x) >= MIN_TEXT and u not in texts})
        else:
            u = next(k for k, v in jina.items() if v is task)
            if len(task.result()) >= MIN_TEXT and u not in texts:
                texts[u] = task.result()
    pending = set(jina.values())
    try:
        while len(texts) < len(allowed):
            spent = time.monotonic() - t0
            if metered is None and (spent >= deadline * JINA_SHARE or not pending):
                # Jina (free) had its share of the time, or is done: a quota reader only for the pages still missing
                metered = _owned(asyncio.ensure_future(_metered_read(client, [u for u in allowed if u not in texts])))
                pending.add(metered)
            left = deadline - spent if metered else deadline * JINA_SHARE - spent
            if not pending or deadline - spent <= 0:
                break
            done, pending = await asyncio.wait(pending, timeout=max(left, 0.01), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                take(task)
    finally:  # also when the search that asked was cancelled: its client closes, and nothing may go on using it
        for task in pending:
            task.cancel()
    for u in allowed:
        if u not in texts:
            why[u] = "reader couldn't open it" if time.monotonic() - t0 < deadline else "reader too slow"
    log.info("reader: opened %d of %d pages in %.1fs %s", len(texts), len(urls), time.monotonic() - t0,
             [urlparse(u).netloc for u in texts])
    return texts, why
