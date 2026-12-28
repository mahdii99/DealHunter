"""Price database: every price the agent shows is saved with the date, so we can:
  - answer the same request again from the cache without spending the free quotas,
  - show a product's price history and the lowest price we've seen,
  - skip sites whose pages never open, count each visitor's searches, keep "this result is wrong" reports
    and the complaints & suggestions box,
  - keep shopper accounts: Google sign-in, region, preferences, followed products, notifications (app/accounts.py),
  - count how the site is used for the owner's /admin page: visits, chat turns, clicks on store links (events).

Where it's stored:
  - DATABASE_URL set (a free Supabase Postgres): survives restarts and deploys. Needed on Render, whose free disk
    is wiped every time the service sleeps or updates.
  - not set: a local SQLite file, data/prices.db (your own PC, the tests).
"""
import asyncio
import calendar
import itertools
import json
import logging
import os
import sqlite3
import threading
import time
import traceback
from pathlib import Path

from . import pricechart

log = logging.getLogger("uvicorn.error")
DB_PATH = Path(os.getenv("PRICE_DB", Path(__file__).resolve().parent.parent / "data" / "prices.db"))
# {ID} and {FLOAT} differ between SQLite and Postgres; everything else is the same SQL on both
_SCHEMA = """
CREATE TABLE IF NOT EXISTS searches (
    key TEXT PRIMARY KEY,           -- normalized request + market
    market TEXT NOT NULL,
    saved_at {FLOAT} NOT NULL,
    payload TEXT NOT NULL           -- the JSON answer sent to the page
);
CREATE TABLE IF NOT EXISTS prices (
    id {ID},
    market TEXT NOT NULL,
    url TEXT NOT NULL,              -- the product page: one product at one store
    store TEXT NOT NULL,
    title TEXT NOT NULL,
    price {FLOAT} NOT NULL,
    old_price {FLOAT},
    in_stock INTEGER,               -- 1 / 0 / NULL (unknown)
    seen_at {FLOAT} NOT NULL
);
CREATE INDEX IF NOT EXISTS prices_url ON prices (url, seen_at);
CREATE TABLE IF NOT EXISTS blocked_sites (
    domain TEXT PRIMARY KEY,        -- a site whose pages we can't open (bot protection, JS-only, robots.txt...)
    fails INTEGER NOT NULL,         -- searches in a row where none of its pages opened
    reason TEXT NOT NULL,           -- the last error
    last_failed {FLOAT} NOT NULL,
    blocked INTEGER NOT NULL        -- 1 = skipped in new searches until unblocked (scripts/blocked_sites.py)
);
CREATE TABLE IF NOT EXISTS usage (
    day TEXT NOT NULL,              -- YYYY-MM-DD (UTC)
    client TEXT NOT NULL,           -- a hash of the visitor's IP, never the IP itself
    searches INTEGER NOT NULL,
    PRIMARY KEY (day, client)
);
CREATE TABLE IF NOT EXISTS reports (
    id {ID},
    at {FLOAT} NOT NULL,
    reason TEXT NOT NULL,           -- wrong_product / wrong_price / bad_store / sold_out / other
    request TEXT NOT NULL,          -- what the shopper asked for
    url TEXT NOT NULL,
    store TEXT NOT NULL,
    title TEXT NOT NULL,
    price {FLOAT},
    client TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feedback (
    id {ID},
    at {FLOAT} NOT NULL,
    kind TEXT NOT NULL,             -- complaint / suggestion / result / question
    message TEXT NOT NULL,
    contact TEXT NOT NULL,          -- email or phone the visitor chose to leave, "" if none
    lang TEXT NOT NULL,
    client TEXT NOT NULL
);
-- shopper accounts (app/accounts.py)
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,                -- 'g:' + the Google account id (never changes, unlike the email)
    email TEXT NOT NULL,
    name TEXT NOT NULL,
    picture TEXT NOT NULL,
    market TEXT,                        -- EG / SA / AE, chosen at sign-up (NULL until chosen)
    email_alerts INTEGER NOT NULL DEFAULT 1,
    prefs TEXT NOT NULL DEFAULT '{{}}', -- JSON, see PREFS
    created_at {FLOAT} NOT NULL,
    last_login {FLOAT} NOT NULL
);
CREATE TABLE IF NOT EXISTS watches (
    id {ID},
    user_id TEXT NOT NULL,
    url TEXT NOT NULL,                  -- the product page: one product at one store
    title TEXT NOT NULL,
    store TEXT NOT NULL,
    image TEXT NOT NULL,
    market TEXT NOT NULL,
    first_price {FLOAT} NOT NULL,       -- when the shopper started following it
    price {FLOAT} NOT NULL,             -- the last price we saw
    target_price {FLOAT},               -- tell me only at or below this (NULL = any drop)
    wanted TEXT NOT NULL DEFAULT '',    -- the option the shopper wants (e.g. "مقاس 46"): alerts only when it's in stock
    created_at {FLOAT} NOT NULL,
    checked_at {FLOAT} NOT NULL,
    UNIQUE (user_id, url)
);
CREATE INDEX IF NOT EXISTS watches_url ON watches (url);
CREATE TABLE IF NOT EXISTS notifications (
    id {ID},
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL,                 -- price_drop / info
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    url TEXT NOT NULL,
    created_at {FLOAT} NOT NULL,
    seen INTEGER NOT NULL DEFAULT 0,
    deals TEXT NOT NULL DEFAULT ''      -- JSON list of the products it names, shown as cards (app/accounts.py CARD_KEYS)
);
CREATE INDEX IF NOT EXISTS notifications_user ON notifications (user_id, created_at);
CREATE TABLE IF NOT EXISTS push_tokens (
    token TEXT PRIMARY KEY,             -- the phone app's Firebase Cloud Messaging token (app/push.py)
    user_id TEXT NOT NULL,
    platform TEXT NOT NULL,             -- android / ios
    updated_at {FLOAT} NOT NULL
);
CREATE INDEX IF NOT EXISTS push_tokens_user ON push_tokens (user_id);
CREATE TABLE IF NOT EXISTS interest_sent (
    user_id TEXT NOT NULL,              -- a deal named to this shopper in a deals message (app/interests.py)
    url TEXT NOT NULL,                  -- its product page: not named to them again for interests.SENT_DAYS
    sent_at {FLOAT} NOT NULL
);
CREATE INDEX IF NOT EXISTS interest_sent_user ON interest_sent (user_id, sent_at);
CREATE TABLE IF NOT EXISTS chats (
    id TEXT NOT NULL,                   -- made by the page (random), so it can save before the server answers
    user_id TEXT NOT NULL,
    title TEXT NOT NULL,                -- the shopper's first message
    data TEXT NOT NULL,                 -- JSON: the conversation and the answers shown, as the page keeps them
    updated_at {FLOAT} NOT NULL,
    PRIMARY KEY (user_id, id)
);
CREATE INDEX IF NOT EXISTS chats_user ON chats (user_id, updated_at);
-- small owner settings kept as JSON (app/trending.py: the search-box ideas the owner hid, reworded or added)
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    at {FLOAT} NOT NULL
);
-- site usage for the owner's /admin page (kept EVENTS_DAYS days)
CREATE TABLE IF NOT EXISTS events (
    id {ID},
    at {FLOAT} NOT NULL,
    kind TEXT NOT NULL,                 -- visit / turn (a chat message or search) / click (a store link opened) / follow / problem (app/problems.py)
    client TEXT NOT NULL,               -- a hash of the visitor's IP, never the IP itself
    member INTEGER NOT NULL,            -- 1 = signed in
    detail TEXT NOT NULL,               -- visit: the site they came from, turn: their message, click: the page
    request TEXT NOT NULL,              -- turn / click: the search request it was about
    store TEXT NOT NULL,                -- click: the store
    title TEXT NOT NULL,                -- click: the product
    price {FLOAT},                      -- click: the price shown
    action TEXT NOT NULL,               -- turn: search / ask / recommend / answer / limit, visit: mobile / desktop
    results INTEGER,                    -- turn: results shown (search), click: its place in the list (0 = first)
    cached INTEGER                      -- turn: 1 = answered from the price database
);
CREATE INDEX IF NOT EXISTS events_at ON events (kind, at);
CREATE INDEX IF NOT EXISTS events_client ON events (client, at);
-- a visit (one page opened, sent by the page's own script): detail = the site before ours ('self' = a move inside
-- ours), request = the page, action = mobile / desktop, store = browser and system, title = the browser's time zone.
-- client = 'v' + the visitor number the script keeps in a cookie, else a hash of the IP
-- visitors the owner took out of the /admin numbers (their own devices, friends, outside checkers)
CREATE TABLE IF NOT EXISTS hidden_visitors (
    client TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    at {FLOAT} NOT NULL
);
-- which account a visitor was signed in to, so /admin names a signed-in visitor (deleted with the account)
CREATE TABLE IF NOT EXISTS visitor_accounts (
    client TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    at {FLOAT} NOT NULL
);
-- noon's public product sitemaps (app/noon_index.py): name and address of every product noon lists, no price. A
-- search shows the few that fit as a "see it on noon" link. Rebuilt one sitemap file at a time (`file`, with no index on
-- it: ~1.2M rows on the free database, a weekly delete can read the table).
CREATE TABLE IF NOT EXISTS noon_index (
    market TEXT NOT NULL,
    file INTEGER NOT NULL,              -- the sitemap file it came from (sitemap-eg-pdp-<file>.xml)
    head TEXT NOT NULL,                 -- the first word of its name (usually the brand): what a search looks it up by
    sku TEXT NOT NULL,
    slug TEXT NOT NULL,                 -- its name as noon writes it in the address, e.g. samsung-galaxy-a56-5g-...
    img TEXT NOT NULL                   -- the version part of its picture's address, or ''
);
CREATE INDEX IF NOT EXISTS noon_index_head ON noon_index (market, head);
-- our own price list: the big stores' category pages read on a schedule (app/catalog.py). Latest row per product page,
-- every price change also goes to `prices`, which keeps the history.
CREATE TABLE IF NOT EXISTS catalog (
    url TEXT PRIMARY KEY,               -- the product page: one product at one store
    market TEXT NOT NULL,
    category TEXT NOT NULL,             -- phones / tvs / ... (catalog.CATEGORIES)
    store TEXT NOT NULL,
    title TEXT NOT NULL,
    price {FLOAT} NOT NULL,             -- as the store's own listing showed it at seen_at
    old_price {FLOAT},
    image TEXT NOT NULL,
    first_seen {FLOAT} NOT NULL,
    seen_at {FLOAT} NOT NULL
);
CREATE INDEX IF NOT EXISTS catalog_seen ON catalog (market, seen_at);
-- how to read one store's product page without the LLM (app/recipes.py): CSS selectors the LLM picked once on a page
-- it had read, confirmed on more pages before use, learned again when they stop working
CREATE TABLE IF NOT EXISTS recipes (
    domain TEXT PRIMARY KEY,
    recipe TEXT NOT NULL,               -- JSON: CSS selectors of the price, the buy button, a sold-out mark
    ok INTEGER NOT NULL DEFAULT 0,      -- pages where it gave the price the LLM read (in a row)
    fails INTEGER NOT NULL DEFAULT 0,   -- pages where it gave nothing or another price (in a row)
    uses INTEGER NOT NULL DEFAULT 0,    -- pages read with it instead of the LLM
    learned_at {FLOAT} NOT NULL,
    checked_at {FLOAT} NOT NULL
);
-- pages whose main price is known (an LLM read or a clear read), described the way the learned price reader
-- (app/pricemodel.py) sees them: training examples for it, from every store the agent opens
CREATE TABLE IF NOT EXISTS price_examples (
    url TEXT PRIMARY KEY,
    domain TEXT NOT NULL,
    price {FLOAT} NOT NULL,             -- the page's known main price
    how TEXT NOT NULL,                  -- llm / clear: where the known price came from
    candidates TEXT NOT NULL,           -- JSON: [[number, facts], ...] as pricemodel.candidates gave them
    at {FLOAT} NOT NULL
);
CREATE INDEX IF NOT EXISTS price_examples_domain ON price_examples (domain);
-- the LLM judge's verdicts, one row per candidate it saw: lessons for the small learned judge (app/judgemodel.py)
CREATE TABLE IF NOT EXISTS judge_examples (
    key TEXT PRIMARY KEY,               -- request + candidate
    request TEXT NOT NULL,              -- the request's key (the same for all candidates of one request)
    candidate TEXT NOT NULL,            -- JSON: store, trust, condition, price, discount, title, link
    context TEXT NOT NULL,              -- JSON: the shopper's words, the plan's request/requirements/codes, median price
    fit INTEGER NOT NULL,               -- the LLM kept it (1) or dropped it (0)
    sure INTEGER NOT NULL,
    model TEXT NOT NULL,                -- the model that judged
    at {FLOAT} NOT NULL
);
CREATE INDEX IF NOT EXISTS judge_examples_at ON judge_examples (at);
-- store promo codes (app/coupons.py): only from an affiliate network's feed or added by the owner from the store
-- itself / a network's offer page. `source` says which, and the page shows it.
CREATE TABLE IF NOT EXISTS coupons (
    id {ID},
    market TEXT NOT NULL,
    store TEXT NOT NULL,                -- the store's domain: noon.com, amazon.eg, ...
    code TEXT NOT NULL,                 -- '' = a discount that needs no code (the link applies it)
    title TEXT NOT NULL,                -- what it gives: "10% off electronics, up to 300 EGP"
    link TEXT NOT NULL,                 -- where the shopper uses it (a network's tracking link or the store page)
    source TEXT NOT NULL,               -- admitad / owner:<where it came from>
    ext_id TEXT NOT NULL DEFAULT '',    -- the feed's own id, so a re-read replaces instead of adding twice
    expires_at {FLOAT},                 -- NULL = the source gave no end date
    added_at {FLOAT} NOT NULL
);
CREATE INDEX IF NOT EXISTS coupons_market ON coupons (market, store);
-- one page per product for shoppers coming from Google (app/pages.py): the offers checked on their store page
CREATE TABLE IF NOT EXISTS product_pages (
    slug TEXT NOT NULL,                 -- the page address: /p/<slug>
    market TEXT NOT NULL,
    name TEXT NOT NULL,                 -- "Samsung Galaxy A56 256GB"
    category TEXT NOT NULL,
    brand TEXT NOT NULL,
    urls TEXT NOT NULL,                 -- JSON: the store pages of this product (its price history)
    offers TEXT NOT NULL,               -- JSON: the offers whose page showed their price at their checked_at
    checked_at {FLOAT} NOT NULL,        -- when the offers were last checked
    first_made {FLOAT} NOT NULL,
    PRIMARY KEY (slug, market)
);
-- our own small copy of product pictures (app/main._thumb: 320 px WEBP, base64), so a card's picture never
-- depends on the store's image server at the moment a shopper looks (deals cards went blank for ~1 h at a time,
-- 2026-12-01..05). key = pic_key(the store's picture address), rows not used for PICTURE_DAYS are removed
CREATE TABLE IF NOT EXISTS pictures (
    key TEXT PRIMARY KEY,
    body TEXT NOT NULL,
    ctype TEXT NOT NULL,
    used_at {FLOAT} NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_usage (
    day TEXT NOT NULL,                  -- the free-quota day (starts at midnight US Pacific, app/llm.quota_day)
    model TEXT NOT NULL,
    step TEXT NOT NULL,                 -- plan / judge / read_price / understand / ... (what the call was for)
    provider TEXT NOT NULL,
    calls INTEGER NOT NULL,
    tokens INTEGER NOT NULL,
    PRIMARY KEY (day, model, step)
);
CREATE TABLE IF NOT EXISTS search_usage (
    day TEXT NOT NULL,                  -- UTC day, the free searches are counted per month (app/websearch.py)
    service TEXT NOT NULL,              -- tavily / exa / firecrawl / brave
    calls INTEGER NOT NULL,
    PRIMARY KEY (day, service)
);
CREATE TABLE IF NOT EXISTS quota_state (
    name TEXT PRIMARY KEY,              -- what a free limit counts: a model, 'openrouter:*', 'search:tavily'
    provider TEXT NOT NULL,
    lim INTEGER,                        -- the limit the provider itself reported (NULL = it didn't say)
    remaining INTEGER,                  -- left of it, as the provider said at 'at'
    reset_at {FLOAT},                   -- when the provider said it renews
    out_until {FLOAT},                  -- the provider said it's used up: skip it until then (kept across restarts)
    at {FLOAT} NOT NULL
);
-- Egyptian local clothing brands (app/brands.py): their own shops are read on GitHub's machines (not the server)
CREATE TABLE IF NOT EXISTS brands (
    domain TEXT PRIMARY KEY,            -- the shop's site (www. dropped), or ig:<handle> for a brand on Instagram only
    name TEXT NOT NULL,
    platform TEXT NOT NULL,             -- shopify / woo / instagram / '' (not known yet)
    status TEXT NOT NULL,               -- new / active / rejected / ig_new (an Instagram brand the owner hasn't okayed)
    source TEXT NOT NULL,               -- where we heard of it: submit / owner / search / seed
    note TEXT NOT NULL,                 -- why it was turned down, or what the last read said
    instagram TEXT NOT NULL,
    products INTEGER NOT NULL,          -- products for sale at the last read
    checked_at {FLOAT},
    added_at {FLOAT} NOT NULL
);
CREATE TABLE IF NOT EXISTS brand_products (
    url TEXT PRIMARY KEY,               -- the product page on the brand's own shop
    domain TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,                 -- brands.KINDS key, or ''
    gender TEXT NOT NULL,               -- women / men / kids / ''
    season TEXT NOT NULL DEFAULT '',    -- summer / winter / '' (all year): brands.season_of
    price {FLOAT} NOT NULL,             -- the cheapest size for sale, as the shop's own data said at seen_at
    old_price {FLOAT},
    image TEXT NOT NULL,
    sizes TEXT NOT NULL,                -- |S|M|L|: the sizes for sale ('' = the shop doesn't say per size)
    all_sizes TEXT NOT NULL,            -- |S|M|L|XL|: every size it comes in
    seen_at {FLOAT} NOT NULL
);
CREATE INDEX IF NOT EXISTS brand_products_domain ON brand_products (domain, seen_at);
CREATE TABLE IF NOT EXISTS brand_looks (
    url TEXT PRIMARY KEY,               -- a brand_products row
    image TEXT NOT NULL,                -- the picture the fingerprint is of (a new picture gets a new one)
    vec TEXT NOT NULL,                  -- app/lookalike.pack: 512 8-bit numbers, base64 ('' = the picture couldn't be read)
    made_at {FLOAT} NOT NULL
)
"""
# columns added after a table first went live (CREATE TABLE IF NOT EXISTS doesn't add them to an existing table)
_ADDED_COLUMNS = ["ALTER TABLE watches ADD COLUMN wanted TEXT NOT NULL DEFAULT ''",
                  "ALTER TABLE notifications ADD COLUMN deals TEXT NOT NULL DEFAULT ''",
                  # catalog: a shop's trust score (NULL = a big store read from its category pages), what the LLM
                  # made of the title (JSON) and the words a search finds it by (English and Arabic), when it did
                  "ALTER TABLE catalog ADD COLUMN trust INTEGER",
                  "ALTER TABLE catalog ADD COLUMN attrs TEXT NOT NULL DEFAULT ''",
                  "ALTER TABLE catalog ADD COLUMN keywords TEXT NOT NULL DEFAULT ''",
                  "ALTER TABLE catalog ADD COLUMN norm_at DOUBLE PRECISION",
                  "ALTER TABLE brand_products ADD COLUMN season TEXT NOT NULL DEFAULT ''"]
PG_RETRY = 300  # seconds on the local file after Postgres couldn't be reached, before trying it again
BLOCK_AFTER = 2  # failed searches in a row before a site is skipped (one failure can be a slow moment)


QUERY_TIMEOUT = 60  # seconds one Postgres query may take (a hung one would hold the only connection)
SCHEMA_LOCK_WAIT = 5  # seconds a table/column check at start waits for a busy table
_SCHEMA_DONE = [False]
LOOP_LOCK_WAIT = 1  # (from the event loop) everything else waits meanwhile
_LOOP_WARNED: set[str] = set()


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


LOCK_WAIT = 90  # seconds a query waits for the one connection before it gives up


VALUES_AT_ONCE = 200  # rows in one statement (run_values)


class _Store:
    """One connection, to Postgres (DATABASE_URL) or SQLite. Queries are written once, with ? placeholders."""

    def __init__(self):
        self._lock = threading.Lock()
        self._conn = None
        self._key = None
        self.pg = False
        self._pg_down_until = 0.0

    def _connect(self):
        url = os.getenv("DATABASE_URL", "")
        if url and time.time() < self._pg_down_until:
            url = ""  # Postgres failed a moment ago: keep the site working on the local file meanwhile
        key = url or str(DB_PATH)
        if self._conn is not None and self._key == key:
            return self._conn
        if self._key is not None and self._key != key:
            # rows kept in memory came from the other database (not on a reconnect to the same one: Supabase's
            # pooler drops idle connections all day, and each drop emptied the memory, read whole again)
            _forget_memory()
        self.close()  # the setting changed (tests): don't leave the old connection open
        conn = None
        if url:
            try:
                conn = self._connect_pg(url)
            except Exception as e:  # wrong DATABASE_URL, or the database is down/paused: searches must still work
                log.error("price db: can't reach DATABASE_URL (%s), using the local file for %d min",
                          type(e).__name__, PG_RETRY // 60)
                self._pg_down_until = time.time() + PG_RETRY
                url, key = "", str(DB_PATH)
                _forget_memory()  # the local file meanwhile: nothing kept from Postgres
        if conn is None:
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
            conn.create_function("md5", 1, _md5, deterministic=True)  # Postgres has it built in (seeded shuffles)
            conn.executescript(_SCHEMA.format(ID="INTEGER PRIMARY KEY", FLOAT="REAL"))
            for stmt in _ADDED_COLUMNS:
                try:
                    conn.execute(stmt)
                except sqlite3.OperationalError:  # duplicate column: already there
                    pass
        self._conn, self._key, self.pg = conn, key, bool(url)
        return conn

    @staticmethod
    def _connect_pg(url: str):
        import psycopg  # only needed with Postgres
        # prepare_threshold=None: Supabase's pooler can't keep prepared statements between connections
        # a connection the network dropped silently (no reply, no reset) must fail, not wait forever with the lock
        # held: every other query, and with it the whole server, would wait behind it (live 2026-11-28)
        conn = psycopg.connect(url, autocommit=True, prepare_threshold=None, connect_timeout=10, keepalives=1,
                               keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
                               tcp_user_timeout=30_000)
        conn.execute(f"SET statement_timeout = {QUERY_TIMEOUT * 1000}")
        if _SCHEMA_DONE[0]:
            return conn
        # tables and columns: once per start, not on every reconnect. ALTER TABLE takes the table's strongest lock
        # and waits for every query on it (a server restarting while its old copy still runs one): every later
        # query then queues behind it and the site stops answering. A short lock wait, and a table that's busy is
        # simply left as it is (its columns are there already)
        conn.execute(f"SET lock_timeout = {SCHEMA_LOCK_WAIT * 1000}")
        stmts = [x for x in _SCHEMA.format(ID="BIGSERIAL PRIMARY KEY", FLOAT="DOUBLE PRECISION").split(";") if x.strip()]
        # (Postgres only: SQLite has no md5 of its own, and a local file opened by another tool couldn't be written)
        stmts.append("CREATE INDEX IF NOT EXISTS catalog_key ON catalog (substr(md5(url), 1, 12))")  # _URL_KEY
        for stmt in stmts + [x.replace("ADD COLUMN", "ADD COLUMN IF NOT EXISTS") for x in _ADDED_COLUMNS]:
            try:
                conn.execute(stmt)
            except psycopg.errors.LockNotAvailable:
                log.warning("price db: table busy, schema step skipped: %s", " ".join(stmt.split())[:80])
        conn.execute("SET lock_timeout = 0")
        _SCHEMA_DONE[0] = True
        return conn

    def _do(self, work, wait: float = LOCK_WAIT):
        if _on_event_loop():  # should never happen: while a query runs here, the server answers nobody
            where = "".join(traceback.format_stack(limit=6)[:-2])
            if where not in _LOOP_WARNED:
                _LOOP_WARNED.add(where)
                log.warning("price db: query on the event loop (use asyncio.to_thread):\n%s", where)
            wait = LOOP_LOCK_WAIT
        if not self._lock.acquire(timeout=wait):  # a query stuck ahead: fail this one instead of waiting
            raise TimeoutError(f"price db busy for {wait} s")
        try:
            return self._run(work)
        finally:
            self._lock.release()

    def _run(self, work):
        for attempt in (1, 2):
            conn = self._connect()
            try:
                return work(conn)
            except sqlite3.Error:
                raise
            except Exception as e:  # a Postgres connection the server dropped: connect again once
                if attempt == 2 or not self.pg or "Operational" not in type(e).__name__:
                    raise
                log.warning("price db: reconnecting after %s", type(e).__name__)
                self.close()

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.pg else sql

    def run(self, sql: str, args: tuple = (), wait: float = LOCK_WAIT) -> list[tuple]:
        def work(conn):
            cur = conn.execute(self._sql(sql), args)
            return cur.fetchall() if cur.description else []
        return self._do(work, wait)

    def count(self, sql: str, args: tuple = ()) -> int:
        """Runs a change and says how many rows it touched."""
        return self._do(lambda conn: conn.execute(self._sql(sql), args).rowcount)

    def run_many(self, sql: str, rows: list[tuple]) -> None:
        if rows:
            self._do(lambda conn: conn.cursor().executemany(self._sql(sql), rows))

    def run_values(self, sql: str, rows: list[tuple], args: tuple = ()) -> None:
        """One statement for many rows ({VALUES} in `sql` becomes "(?, ?), (?, ?), ..."), `args` after the rows.
        executemany sends the whole statement again with every row, and the free plan counts each byte the server
        sends (live 2026-12-27: a price list run sent ~24 MB, most of it the same SQL text over and over)."""
        for i in range(0, len(rows), VALUES_AT_ONCE):
            part = rows[i:i + VALUES_AT_ONCE]
            marks = ", ".join(["(" + ", ".join("?" * len(part[0])) + ")"] * len(part))
            self.run(sql.replace("{VALUES}", marks), tuple(x for r in part for x in r) + args)

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None


_db = _Store()


def close() -> None:
    _db.close()


def cache_key(request: str, market: str) -> str:
    return f"{market}:{' '.join(request.lower().split())}"


def cached_search(key: str, max_age: float) -> dict | None:
    row = next(iter(_db.run("SELECT saved_at, payload FROM searches WHERE key = ?", (key,))), None)
    if row and time.time() - row[0] < max_age:
        return json.loads(row[1])
    return None


# The deployed version (Render sets RENDER_GIT_COMMIT on every deploy): a saved answer made by an older version isn't
# served as a new one (launch audit 2026-12-18: "برفان رجالي" still showed the all-Lattafa answer saved before the fix)
BUILD = (os.environ.get("RENDER_GIT_COMMIT") or "")[:12]


def cached_answer(key: str, max_age: float) -> dict | None:
    """A saved search answer (cached_search) only when this version of the site made it."""
    got = cached_search(key, max_age)
    return got if got is not None and got.get("_build", "") == BUILD else None


def searches_like(prefix: str, limit: int = 2000) -> list[tuple[str, dict]]:
    """(key, payload) of the saved rows under one key prefix (our own notes, e.g. stores' search addresses)."""
    return [(k, json.loads(p)) for k, p in _db.run("SELECT key, payload FROM searches WHERE key LIKE ? LIMIT ?",
                                                    (prefix + "%", limit))]


def cached_search_at(key: str, max_age: float) -> tuple[float, dict] | None:
    """Like cached_search, with the time it was saved."""
    row = next(iter(_db.run("SELECT saved_at, payload FROM searches WHERE key = ?", (key,))), None)
    if row and time.time() - row[0] < max_age:
        return row[0], json.loads(row[1])
    return None


TRENDING_KEY = "__trending__"  # the request ideas under the search box are kept in `searches` under this request


def recent_requests(market: str, days: int = 14, limit: int = 80) -> list[str]:
    """What shoppers searched lately (one row per distinct request), newest first."""
    rows = _db.run("SELECT key FROM searches WHERE market = ? AND saved_at > ? ORDER BY saved_at DESC LIMIT ?",
                   (market, time.time() - days * 86400, limit + 1))
    prefix = f"{market}:"
    # only shoppers' requests: other keys keep our own notes (checked prices, re-read pages)
    return [k.removeprefix(prefix) for (k,) in rows
            if k.startswith(prefix) and k != cache_key(TRENDING_KEY, market)][:limit]


SEARCH_TOPIC_PEOPLE = 3  # a kind or brand reaches the search-box ideas only once this many different people searched it


def search_topics(days: int = 14, min_people: int = SEARCH_TOPIC_PEOPLE, limit: int = 30) -> list[tuple[str, int]]:
    """What real people searched on the site lately, as product kinds and brands only ("phone", "apple",
    "washing machine toshiba"), each with how many different people searched it, most searched first, and only
    those at least min_people different people searched. No shopper's own words leave this function: they feed the
    search-box ideas, which go to an outside LLM, and one person's request (even with a count of 1) must never reach
    it (outside review 2026-12-22). Only people (db.real_clients): our own live checks and warm-up searches call the
    API too, and once filled the ideas with their phone models ("موبايل Nubia Z70 Ultra سعر", live 2026-12-22)."""
    from . import query
    now = time.time()
    people = set(real_clients(now - days * 86400, now))
    rows = _db.run("SELECT request, client FROM events WHERE kind = 'turn' AND action = 'search' AND at > ? "
                   "AND request <> ''", (now - days * 86400,))
    who: dict[str, set] = {}
    for request, client in rows:
        if client not in people:
            continue
        eng = query.english_words(str(request))
        kinds = query.kinds_in(str(request)) | query.kinds_in(eng)
        brands = [w for w in dict.fromkeys(eng.split()) if w in query.BRANDS]
        topics = set(kinds) | set(brands) | {f"{k} {b}" for k in kinds for b in brands}
        for t in topics:
            who.setdefault(t, set()).add(client)
    top = sorted((t for t in who if len(who[t]) >= min_people), key=lambda t: (-len(who[t]), t))[:limit]
    return [(t, len(who[t])) for t in top]


def get_setting(key: str) -> dict | None:
    row = next(iter(_db.run("SELECT value FROM settings WHERE key = ?", (key,))), None)
    try:
        return json.loads(row[0]) if row else None
    except ValueError:
        return None


def set_setting(key: str, value: dict) -> None:
    _db.run("INSERT INTO settings (key, value, at) VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE SET "
            "value = excluded.value, at = excluded.at", (key, json.dumps(value, ensure_ascii=False), time.time()))


# How long saved requests are kept (the privacy page states these, keep them in step):
SEARCHES_DAYS = 180   # saved answers / search cache: every live use is hours to days old, older rows are only kept text
TRAINING_DAYS = 365   # lessons for the learned readers/judge (judge_examples: the shopper's words + offers judged)
_searches_pruned = [0.0]
_training_pruned = [0.0]


def save_search(key: str, market: str, payload: dict) -> None:
    now = time.time()
    _db.run("INSERT INTO searches (key, market, saved_at, payload) VALUES (?, ?, ?, ?) ON CONFLICT (key) "
            "DO UPDATE SET market = excluded.market, saved_at = excluded.saved_at, payload = excluded.payload",
            (key, market, now, json.dumps(payload, ensure_ascii=False)))
    if now - _searches_pruned[0] > 3600:  # about once an hour
        _searches_pruned[0] = now
        _db.run("DELETE FROM searches WHERE saved_at < ?", (now - SEARCHES_DAYS * 86400,))


def drop_old_searches(prefix: str, older_than: float) -> None:
    """Removes saved rows under one key prefix (e.g. the web search cache) saved before `older_than`."""
    _db.run("DELETE FROM searches WHERE key LIKE ? AND saved_at < ?", (prefix + "%", older_than))


def recent_prices_like(word: str, market: str, since: float, limit: int = 6) -> list[dict]:
    """Prices we saw lately (in anyone's search) on pages whose title has this word, e.g. a model number: what we
    already know for free before spending a web search on it. Newest first."""
    rows = _db.run("SELECT title, store, price, url FROM prices WHERE market = ? AND seen_at > ? AND LOWER(title) LIKE ? "
                   "ORDER BY seen_at DESC LIMIT ?", (market, since, f"%{word.lower()}%", limit))
    return [{"title": t, "store": s, "price": p, "url": u} for t, s, p, u in rows]


def _last_prices(urls: list[str]) -> dict[str, tuple]:
    """{url: (price, seen_at)} of the latest saved price of each page, in one query (the database may be far away)."""
    if not urls:
        return {}
    # only each page's latest row comes back (every row of every page was ~8 million rows in six weeks), and on
    # Postgres as the page's place in the list, not its address (most of each row's bytes)
    if _on_pg():
        rows = _db.run("SELECT u.i, p.price, p.seen_at FROM unnest(?::text[]) WITH ORDINALITY AS u(url, i) "
                       "JOIN LATERAL (SELECT price, seen_at FROM prices WHERE prices.url = u.url ORDER BY seen_at DESC "
                       "LIMIT 1) p ON true", (list(urls),))
        return {urls[i - 1]: (price, at) for i, price, at in rows}
    marks = ", ".join("?" * len(urls))
    rows = _db.run(f"SELECT p.url, p.price, p.seen_at FROM prices p JOIN (SELECT url, MAX(seen_at) AS at FROM prices "
                   f"WHERE url IN ({marks}) GROUP BY url) m ON p.url = m.url AND p.seen_at = m.at", tuple(urls))
    return {url: (price, at) for url, price, at in rows}


def record_prices(results: list[dict], market: str) -> None:
    """Save the prices shown to the shopper. The same price seen again within a day isn't saved twice."""
    now = time.time()
    results = [r for r in results if r.get("url") and r.get("price")]
    last = _last_prices(list({r["url"] for r in results}))
    rows, seen = [], set()
    for r in results:
        before = last.get(r["url"])
        if r["url"] in seen or (before and before[0] == r["price"] and now - before[1] < 24 * 3600):
            continue
        seen.add(r["url"])
        stock = r.get("in_stock")
        rows.append((market, r["url"], r.get("store") or "", r.get("title") or "", r["price"], r.get("old_price"),
                     None if stock is None else int(bool(stock)), now))
    _db.run_many("INSERT INTO prices (market, url, store, title, price, old_price, in_stock, seen_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)


THIN_AFTER_DAYS = 40  # older readings that only repeat the price before them are removed (thin_prices)


def thin_prices(older_than_days: float = THIN_AFTER_DAYS, batch: int = 20_000) -> int:
    """Removes old readings that say nothing new: the same price and stock as the page's reading before, when it isn't
    the page's last reading. A price holds until the next reading (pricechart), so every chart, lowest price and
    "since when" stays the same; every page keeps all its readings of the last THIN_AFTER_DAYS (deals count those,
    and judge 30 days). The price list re-reads every product once a day even when nothing changed (~13,000 rows a
    day, three in four of them repeats), which grew the table past the free plan's database size on its own."""
    cut = time.time() - older_than_days * 86400
    gone = 0
    while True:
        n = _db.count(
            "DELETE FROM prices WHERE id IN (SELECT id FROM (SELECT id, seen_at, price, in_stock, "
            "LAG(price) OVER w AS was, LAG(in_stock) OVER w AS was_stock, LEAD(id) OVER w AS later FROM prices "
            "WINDOW w AS (PARTITION BY url ORDER BY seen_at)) x WHERE seen_at < ? AND later IS NOT NULL "
            "AND price = was AND COALESCE(in_stock, -1) = COALESCE(was_stock, -1) LIMIT ?)", (cut, batch))
        gone += max(n, 0)
        if n < batch:
            return gone


def history(url: str, limit: int = 200) -> list[dict]:
    """Oldest first: [{"price", "in_stock", "seen_at"}]."""
    rows = _db.run("SELECT price, in_stock, seen_at FROM prices WHERE url = ? ORDER BY seen_at DESC LIMIT ?",
                   (url, limit))
    return [{"price": p, "in_stock": None if s is None else bool(s), "seen_at": t} for p, s, t in reversed(rows)]


def histories(urls: list[str], since: float) -> dict[str, list[dict]]:
    """{url: history points since `since`, oldest first, plus the last one before it (the price that held then)},
    asked in chunks: one page of deals or a product page with several stores costs a few queries, not one each."""
    out: dict[str, list[dict]] = {}
    for part in history_chunks(urls, since):
        out.update(part)
    return out


def history_chunks(urls: list[str], since: float, size: int = 400):
    """histories(), one chunk of urls at a time: today's deals reads every price list product's 30 days (thousands
    of pages, ~60 points each), and holding all of them at once took the free server's whole memory (512 MB: it
    restarted mid-run, live 2026-11-29 night). Each chunk is used and dropped before the next one is read."""
    urls = list(dict.fromkeys(u for u in urls if u))
    for i in range(0, len(urls), size):
        part = urls[i:i + size]
        out: dict[str, list[dict]] = {}
        for url, price, stock, at in _held_before(part, since) + _points_since(part, since):
            out.setdefault(url, []).append({"price": price, "in_stock": None if stock is None else bool(stock),
                                            "seen_at": at})
        yield out


def _on_pg() -> bool:
    """Whether the database is Postgres (connected first: which one it is is known only then)."""
    _db._do(lambda conn: None)
    return _db.pg


def _held_before(urls: list[str], since: float) -> list[tuple]:
    """(url, price, in_stock, seen_at) of each page's last reading before then: the price that held when `since`
    began. On Postgres each row names its page by its place in the list, not its address."""
    if _on_pg():
        rows = _db.run("SELECT u.i, p.price, p.in_stock, p.seen_at FROM unnest(?::text[]) WITH ORDINALITY AS u(url, i) "
                       "JOIN LATERAL (SELECT price, in_stock, seen_at FROM prices WHERE prices.url = u.url "
                       "AND seen_at < ? ORDER BY seen_at DESC LIMIT 1) p ON true", (list(urls), since))
        return [(urls[i - 1], price, stock, at) for i, price, stock, at in rows]
    marks = ", ".join("?" * len(urls))
    return list(_db.run(f"SELECT p.url, p.price, p.in_stock, p.seen_at FROM prices p JOIN (SELECT url, MAX(seen_at) AS at "
                        f"FROM prices WHERE url IN ({marks}) AND seen_at < ? GROUP BY url) m "
                        "ON p.url = m.url AND p.seen_at = m.at", (*urls, since)))


def _points_since(urls: list[str], since: float) -> list[tuple]:
    """(url, price, in_stock, seen_at) of these pages since then, oldest first. On Postgres each page's points come
    back as one text row named by the page's place in the list (its address on every point was ~85% of the bytes,
    and the histories of deals, product and price-index pages are read all day). Times come back in whole seconds."""
    if not _on_pg():
        marks = ", ".join("?" * len(urls))
        return list(_db.run(f"SELECT url, price, in_stock, seen_at FROM prices WHERE url IN ({marks}) AND seen_at >= ? "
                            "ORDER BY seen_at", (*urls, since)))
    rows = _db.run("SELECT u.i, string_agg(CONCAT(p.price, ',', p.in_stock, ',', CAST(p.seen_at AS BIGINT)), ';' "
                   "ORDER BY p.seen_at) FROM unnest(?::text[]) WITH ORDINALITY AS u(url, i) "
                   "JOIN prices p ON p.url = u.url AND p.seen_at >= ? GROUP BY u.i", (list(urls), since))
    out = []
    for i, packed in rows:
        for point in (packed or "").split(";"):
            price, stock, at = point.split(",")
            out.append((urls[i - 1], float(price), int(stock) if stock else None, float(at)))
    out.sort(key=lambda r: r[3])
    return out


def known_product(url: str) -> dict | None:
    """The store, title and latest price of a product page we showed or listed (our prices or price list), or None:
    our /go link only sends shoppers to pages like these (never anywhere a link someone made up points to)."""
    rows = _db.run("SELECT store, title, price FROM prices WHERE url = ? ORDER BY seen_at DESC LIMIT 1", (url,)) or \
        _db.run("SELECT store, title, price FROM catalog WHERE url = ? LIMIT 1", (url,))
    return {"store": rows[0][0], "title": rows[0][1], "price": rows[0][2]} if rows else None


NOON_COLS = ("market", "file", "head", "sku", "slug", "img")


def noon_replace_file(market: str, file: int, rows: list[tuple]) -> None:
    """The products of one noon sitemap file, in place of what that file had before (rows: head, sku, slug, img)."""
    full = [(market, file, *r) for r in rows]

    def work(conn):
        if _db.pg:
            with conn.transaction():
                conn.execute("DELETE FROM noon_index WHERE market = %s AND file = %s", (market, file))
                with conn.cursor().copy(f"COPY noon_index ({', '.join(NOON_COLS)}) FROM STDIN") as cp:
                    for r in full:
                        cp.write_row(r)
        else:
            conn.execute("BEGIN")
            conn.execute("DELETE FROM noon_index WHERE market = ? AND file = ?", (market, file))
            conn.executemany(f"INSERT INTO noon_index ({', '.join(NOON_COLS)}) VALUES (?, ?, ?, ?, ?, ?)", full)
            conn.execute("COMMIT")
    _db._do(work)


def noon_find(market: str, head: str, words: list[str], limit: int = 400) -> list[dict]:
    """noon products whose name starts with `head` and has every one of `words` as a whole word of the name."""
    likes = " ".join("AND ('-' || slug || '-') LIKE ?" for _ in words)
    return _rows(f"SELECT sku, slug, img FROM noon_index WHERE market = ? AND head = ? {likes} LIMIT ?",
                 (market, head, *(f"%-{w}-%" for w in words), limit), "sku slug img")


def noon_known(market: str, head: str, sku: str, slug: str) -> bool:
    return bool(_db.run("SELECT 1 FROM noon_index WHERE market = ? AND head = ? AND sku = ? AND slug = ? LIMIT 1",
                        (market, head, sku, slug)))


def noon_count(market: str) -> int:
    return _db.run("SELECT COUNT(*) FROM noon_index WHERE market = ?", (market,))[0][0]


def size_mb() -> float | None:
    """How big the database is (Postgres only: the free plan has a size limit)."""
    _db.run("SELECT 1")  # connected, so we know which database it is
    if not _db.pg:
        return None
    return round(_db.run("SELECT pg_database_size(current_database())")[0][0] / 1e6, 1)


def add_price_context(results: list[dict]) -> None:
    """Adds to each result what we saw before: lowest_seen, previous_price (to say 'dropped from X') and
    price_verdict (app/pricechart.verdict: is its discount real, judged on the last 30 days of this page)."""
    urls = list({r["url"] for r in results if r.get("url")})
    if not urls:
        return
    lowest = dict(_db.run(f"SELECT url, MIN(price) FROM prices WHERE url IN ({', '.join('?' * len(urls))}) "
                          "GROUP BY url", tuple(urls)))
    last = _last_prices(urls)
    past = histories(urls, time.time() - (pricechart.DAYS + 1) * 86400)
    for r in results:
        if not r.get("url"):
            continue
        prev = last.get(r["url"])
        r["lowest_seen"] = lowest.get(r["url"])
        r["previous_price"] = prev[0] if prev and prev[0] != r.get("price") else None
        r["price_verdict"] = pricechart.verdict(past.get(r["url"], []), r.get("price"), r.get("old_price"))


FOUND = "found"  # catalog category of offers a search found on the web and checked on their own page


_URL_KEY = "substr(md5(catalog.url), 1, 12)"  # a page's short name in the price list: 12 letters instead of its address


def save_catalog(rows: list[dict], market: str, category: str, history: bool = True) -> int:
    """Products just read from a store's category page (or checked on their own page by a search: category FOUND,
    with the shop's trust score): the latest price per page, plus the price history. A page's category from the
    stores' own lists is kept when a search finds it again. A new title is understood again (norm_at back to NULL).

    Most products are the same as in the last run, so only what changed is sent in full; the others are only marked
    as seen, by their short names (what the server sends is counted by the free plan, what it receives isn't)."""
    now = time.time()
    rows = [r for r in rows if r.get("url") and r.get("price") and r.get("title")]
    by_key = {_md5(r["url"])[:12]: r for r in rows}
    if not by_key:
        return 0
    keys = tuple(by_key)
    named = f"{_URL_KEY} IN ({', '.join('?' * len(keys))})"
    last = "(SELECT p.{} FROM prices p WHERE p.url = catalog.url ORDER BY p.seen_at DESC LIMIT 1)"
    saved = {r[0]: r[1:] for r in _db.run(
        f"SELECT {_URL_KEY}, market, category, store, price, old_price, trust, md5(title), md5(image)"
        + (f", {last.format('price')}, {last.format('seen_at')}" if history else "") + f" FROM catalog WHERE {named}", keys)}
    changed = [r for k, r in by_key.items() if k not in saved or not _same_product(r, saved[k], market, category)]
    keep_cat = "CASE WHEN catalog.category <> 'found' THEN catalog.category ELSE excluded.category END" \
        if category == FOUND else "excluded.category"
    _db.run_values("INSERT INTO catalog (url, market, category, store, title, price, old_price, image, first_seen, seen_at,"
                   " trust) VALUES {VALUES} ON CONFLICT (url) DO UPDATE SET "
                   f"market = excluded.market, category = {keep_cat}, store = excluded.store, "
                   "norm_at = CASE WHEN catalog.title = excluded.title THEN catalog.norm_at ELSE NULL END, "
                   "title = excluded.title, price = excluded.price, old_price = excluded.old_price, "
                   "image = CASE WHEN excluded.image <> '' THEN excluded.image ELSE catalog.image END, "
                   "seen_at = excluded.seen_at, "
                   "trust = CASE WHEN catalog.trust IS NULL AND catalog.category <> 'found' THEN NULL ELSE excluded.trust END",
                   [(r["url"], market, category, r.get("store") or "", r["title"][:300], r["price"], r.get("old_price"),
                     (r.get("image") or "")[:1000], now, now, r.get("trust")) for r in changed])
    if len(changed) < len(by_key):
        _db.run(f"UPDATE catalog SET seen_at = ? WHERE {named}", (now, *keys))
    if history:
        # the same price seen again within a day isn't saved twice (as in record_prices); the reading is copied from
        # the row just saved above, so its address and title aren't sent a second time
        due: dict = {}
        for k, r in by_key.items():
            price, at = saved[k][-2:] if k in saved else (None, None)
            if at is None or price != r["price"] or now - at >= 24 * 3600:
                stock = r.get("in_stock")
                due.setdefault(None if stock is None else int(bool(stock)), []).append(k)
        for stock, some in due.items():
            _db.run("INSERT INTO prices (market, url, store, title, price, old_price, in_stock, seen_at) "
                    f"SELECT market, url, store, title, price, old_price, {'NULL' if stock is None else stock}, seen_at "
                    f"FROM catalog WHERE {_URL_KEY} IN ({', '.join('?' * len(some))})", tuple(some))
    return len(by_key)


def _same_product(r: dict, saved: tuple, market: str, category: str) -> bool:
    """The product as just read says nothing the price list doesn't have already (save_catalog)."""
    mk, cat, store, price, old, trust, title, image = saved[:8]
    return (mk == market and (cat == category or (category == FOUND and cat != FOUND))
            and store == (r.get("store") or "") and price == r["price"] and old == r.get("old_price")
            and title == _md5(r["title"][:300]) and (not r.get("image") or image == _md5(r["image"][:1000]))
            and (trust == r.get("trust") or (trust is None and cat != FOUND)))


_CATALOG_COLS = ("url", "store", "title", "price", "old_price", "image", "category", "seen_at", "trust", "attrs",
                 "keywords")


def catalog_like(words: list[str], market: str, since: float, limit: int = 300, found_since: float | None = None,
                 categories: tuple[str, ...] = (), min_price: float | None = None,
                 max_price: float | None = None) -> list[dict]:
    """Catalog products seen since `since` (offers a search found: since `found_since`) whose title or the words the
    LLM gave it (keywords, English and Arabic) have any of these words, or that a store lists in one of these
    `categories` (a phone's title often doesn't say "phone"), the ones with most of the words first."""
    words = [w.lower() for w in words if w][:8]
    categories = tuple(c for c in categories if c)[:8]
    if not words:
        return []
    text = "LOWER(title || ' ' || keywords)"
    like = " OR ".join([f"{text} LIKE ?" for _ in words] + ([f"category IN ({', '.join('?' * len(categories))})"]
                                                            if categories else []))
    # the products with the most of these words first (the words come rarest first, so the first ones weigh more):
    # with thousands of products, "samsung" alone matches TVs and fridges too, and a newest-first cut lost the phone
    score = " + ".join(f"(CASE WHEN {text} LIKE ? THEN {len(words) - i} ELSE 0 END)" for i in range(len(words)))
    fresh = "(seen_at > ? OR (category = 'found' AND seen_at > ?))"
    # a budget is read in the database: with hundreds of laptops, the newest 300 were the dear ones of the stores read
    # last, and the cheap ones of the store read first never reached the budget check (live 2026-12-10)
    prices = [float(x) for x in (min_price, max_price) if x is not None]
    band = (" AND price >= ?" if min_price is not None else "") + (" AND price <= ?" if max_price is not None else "")
    pats = [f"%{w}%" for w in words]
    rows = _db.run(f"SELECT {', '.join(_CATALOG_COLS)} FROM catalog "
                   f"WHERE market = ? AND {fresh}{band} AND ({like}) ORDER BY ({score}) DESC, seen_at DESC LIMIT ?",
                   (market, since, since if found_since is None else found_since, *prices, *pats, *categories, *pats,
                    limit))
    return [dict(zip(_CATALOG_COLS, r)) for r in rows]


def catalog_to_understand(market: str, limit: int) -> list[dict]:
    """Catalog products the LLM hasn't understood yet (new, or their title changed), newest first."""
    return _rows("SELECT url, title, category FROM catalog WHERE market = ? AND norm_at IS NULL "
                 "ORDER BY seen_at DESC LIMIT ?", (market, limit), "url title category")


def save_understood(items: list[tuple[str, str, str]]) -> None:
    """(url, attrs JSON, keywords) for products the LLM read the title of."""
    now = time.time()
    # a title the LLM skipped ("{}") keeps what was read of it with no LLM (catalog.guess_attrs)
    _db.run_values("WITH v(attrs, words, url) AS (VALUES {VALUES}) UPDATE catalog SET "
                   "attrs = CASE WHEN v.attrs = '{}' AND catalog.attrs <> '' THEN catalog.attrs ELSE v.attrs END, "
                   "keywords = CASE WHEN v.attrs = '{}' AND catalog.attrs <> '' THEN catalog.keywords ELSE v.words END, "
                   "norm_at = ? FROM v WHERE catalog.url = v.url",
                   [(attrs[:2000], words[:1000], url) for url, attrs, words in items], (now,))
    _CATALOG_TOUCHED.update(url for url, _, _ in items)


def catalog_unread(market: str, categories: tuple[str, ...], limit: int) -> list[dict]:
    """The big stores' products in these sections that nothing has read yet (no LLM reading, no guess), newest first."""
    if not categories:
        return []
    return _rows(f"SELECT url, title, category FROM catalog WHERE market = ? AND norm_at IS NULL AND attrs = '' "
                 f"AND category IN ({', '.join('?' * len(categories))}) ORDER BY seen_at DESC LIMIT ?",
                 (market, *categories, limit), "url title category")


def save_guessed(items: list[tuple[str, str, str]]) -> None:
    """(url, attrs JSON, keywords) read with no LLM: saved while the LLM hasn't read the title (norm_at stays NULL, so
    it still does, and its reading replaces this)."""
    _db.run_values("WITH v(attrs, words, url) AS (VALUES {VALUES}) UPDATE catalog SET attrs = v.attrs, "
                   "keywords = v.words FROM v WHERE catalog.url = v.url AND norm_at IS NULL",
                   [(attrs[:2000], words[:1000], url) for url, attrs, words in items])
    _CATALOG_TOUCHED.update(url for url, _, _ in items)


PICTURE_DAYS = 14        # a picture no list used for this long is removed
PICTURES_KEPT = 3000     # ~20 KB each (~60 MB): the oldest go first past this
PICTURE_WAIT = 3         # seconds a shopper's picture waits for the database before the page tries the store's own


def pic_key(url: str) -> str:
    import hashlib
    return hashlib.sha1(url.encode()).hexdigest()[:24]


def picture(url: str) -> tuple[bytes, str] | None:
    """Our saved copy of the picture at `url`, or None (also when the database is busy: the page has other copies)."""
    import base64
    try:
        rows = _db.run("SELECT body, ctype FROM pictures WHERE key = ?", (pic_key(url),), wait=PICTURE_WAIT)
    except Exception as e:
        log.info("pictures: not read (%s)", type(e).__name__)
        return None
    return (base64.b64decode(rows[0][0]), rows[0][1]) if rows else None


def pictures_saved(urls: list[str]) -> set[str]:
    """Which of these pictures we have a copy of."""
    keys = {pic_key(u): u for u in urls if u}
    have: set[str] = set()
    ks = list(keys)
    for i in range(0, len(ks), 400):
        part = ks[i:i + 400]
        rows = _db.run(f"SELECT key FROM pictures WHERE key IN ({', '.join('?' * len(part))})", tuple(part))
        have |= {keys[k] for (k,) in rows}
    return have


def save_picture(url: str, body: bytes, ctype: str) -> None:
    import base64
    _db.run("INSERT INTO pictures (key, body, ctype, used_at) VALUES (?, ?, ?, ?) ON CONFLICT (key) "
            "DO UPDATE SET body = excluded.body, ctype = excluded.ctype, used_at = excluded.used_at",
            (pic_key(url), base64.b64encode(body).decode(), ctype, time.time()))


def pictures_used(urls: list[str]) -> None:
    """These pictures are still shown (kept), and the ones nothing showed for PICTURE_DAYS are removed."""
    now = time.time()
    ks = sorted({pic_key(u) for u in urls if u})
    for i in range(0, len(ks), 400):
        part = ks[i:i + 400]
        _db.run(f"UPDATE pictures SET used_at = ? WHERE key IN ({', '.join('?' * len(part))})", (now, *part))
    _db.run("DELETE FROM pictures WHERE used_at < ?", (now - PICTURE_DAYS * 86400,))
    over = _db.run("SELECT COUNT(*) FROM pictures")[0][0] - PICTURES_KEPT
    if over > 0:
        _db.run("DELETE FROM pictures WHERE key IN (SELECT key FROM pictures ORDER BY used_at LIMIT ?)", (over,))


def get_recipe(domain: str) -> dict | None:
    rows = _db.run("SELECT recipe, ok, fails, uses FROM recipes WHERE domain = ?", (domain,))
    if not rows:
        return None
    recipe, ok, fails, uses = rows[0]
    return {"recipe": recipe, "ok": ok, "fails": fails, "uses": uses}


def save_recipe(domain: str, recipe: str) -> None:
    """A recipe just learned (and already right on the page it was learned on: ok = 1)."""
    now = time.time()
    _db.run("INSERT INTO recipes (domain, recipe, ok, fails, uses, learned_at, checked_at) VALUES (?, ?, 1, 0, 0, ?, ?) "
            "ON CONFLICT (domain) DO UPDATE SET recipe = excluded.recipe, ok = 1, fails = 0, uses = 0, "
            "learned_at = excluded.learned_at, checked_at = excluded.checked_at", (domain, recipe, now, now))


def recipe_result(domain: str, right: bool | None) -> None:
    """right: the recipe agreed with the LLM's read of a page (True), didn't (False), or was used instead of it (None)."""
    if right is None:
        sql = "UPDATE recipes SET uses = uses + 1 WHERE domain = ?"
    elif right:
        sql = "UPDATE recipes SET ok = ok + 1, fails = 0, checked_at = ? WHERE domain = ?"
    else:
        sql = "UPDATE recipes SET fails = fails + 1, ok = 0, checked_at = ? WHERE domain = ?"
    _db.run(sql, (domain,) if right is None else (time.time(), domain))


MAX_EXAMPLES_PER_STORE = 30


def save_price_example(url: str, domain: str, price: float, how: str, candidates: str) -> None:
    """A training example for the learned price reader; a store's first MAX_EXAMPLES_PER_STORE pages are enough."""
    have = _db.run("SELECT COUNT(*) FROM price_examples WHERE domain = ?", (domain,))
    if have and have[0][0] >= MAX_EXAMPLES_PER_STORE:
        return
    _db.run("INSERT INTO price_examples (url, domain, price, how, candidates, at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (url) DO UPDATE SET price = excluded.price, how = excluded.how, "
            "candidates = excluded.candidates, at = excluded.at", (url, domain, price, how, candidates, time.time()))


def save_judge_examples(rows: list[tuple]) -> None:
    """rows: (key, request, candidate, context, fit, sure, model, at); a candidate judged again keeps the newest."""
    _db.run_many("INSERT INTO judge_examples (key, request, candidate, context, fit, sure, model, at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (key) DO UPDATE SET candidate = excluded.candidate, "
                 "context = excluded.context, fit = excluded.fit, sure = excluded.sure, model = excluded.model, "
                 "at = excluded.at", rows)
    now = time.time()
    if now - _training_pruned[0] > 3600:
        _training_pruned[0] = now
        _db.run("DELETE FROM judge_examples WHERE at < ?", (now - TRAINING_DAYS * 86400,))
        _db.run("DELETE FROM price_examples WHERE at < ?", (now - TRAINING_DAYS * 86400,))


def judge_examples(since: float = 0) -> list[dict]:
    return _rows("SELECT key, request, candidate, context, fit, sure, model, at FROM judge_examples WHERE at >= ? "
                 "ORDER BY at", (since,), "key request candidate context fit sure model at")


def price_examples(since: float = 0) -> list[dict]:
    return _rows("SELECT url, domain, price, how, candidates, at FROM price_examples WHERE at >= ? ORDER BY at",
                 (since,), "url domain price how candidates at")


def recipes_list() -> list[dict]:
    return _rows("SELECT domain, ok, fails, uses, learned_at FROM recipes ORDER BY uses DESC", (),
                 "domain ok fails uses learned_at")


def save_product_page(slug: str, market: str, name: str, category: str, brand: str, urls: list[str],
                      offers: list[dict], now: float) -> None:
    """A product page after a check. A check that confirmed no offer keeps the offers of the last good one (they stop
    being shown once that check is too old, app/pages.SHOW_HOURS)."""
    keep = "product_pages.offers" if not offers else "excluded.offers"
    when = "product_pages.checked_at" if not offers else "excluded.checked_at"
    _db.run("INSERT INTO product_pages (slug, market, name, category, brand, urls, offers, checked_at, first_made) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (slug, market) DO UPDATE SET name = excluded.name, "
            f"category = excluded.category, brand = excluded.brand, urls = excluded.urls, offers = {keep}, "
            f"checked_at = {when}",
            (slug, market, name, category, brand, json.dumps(urls), json.dumps(offers, ensure_ascii=False),
             now if offers else 0, now))
    _remember_page(slug, market, name, category, brand, json.dumps(urls), json.dumps(offers, ensure_ascii=False), now)


_PAGE_COLS = ("slug", "name", "category", "brand", "urls", "offers", "checked_at", "first_made")


def _page_row(r: tuple) -> dict:
    d = dict(zip(_PAGE_COLS, r))
    d["urls"], d["offers"] = json.loads(d["urls"] or "[]"), json.loads(d["offers"] or "[]")
    return d


def product_page(slug: str, market: str) -> dict | None:
    rows = _db.run(f"SELECT {', '.join(_PAGE_COLS)} FROM product_pages WHERE slug = ? AND market = ?", (slug, market))
    return _page_row(rows[0]) if rows else None


PAGES_KEEP_SECONDS = 1800  # product_pages() answers from memory this long (this server's own saves update it at once)
_PAGES_MEM: dict[str, dict] = {}  # market -> {"at": when read, "since": window read, "rows": {slug: row tuple}}


def product_pages(market: str, since: float) -> list[dict]:
    """Product pages whose offers were checked since then, newest check first.

    Every /p, /prices, store page and sitemap visit (crawlers included) asks for this list: from memory for
    PAGES_KEEP_SECONDS, read with an hour's margin so the next visits' later windows fit in it. A page this server
    checks again updates the memory as it is saved (save_product_page), so nothing shown is older than the database."""
    now = time.time()
    mem = _PAGES_MEM.get(market)
    if mem is None or now - mem["at"] > PAGES_KEEP_SECONDS or mem["since"] > since:
        wide = since - 3600
        rows = _db.run(f"SELECT {', '.join(_PAGE_COLS)} FROM product_pages WHERE market = ? AND checked_at >= ? "
                       "ORDER BY checked_at DESC LIMIT 5000", (market, wide))
        mem = {"at": now, "since": wide, "rows": {r[0]: tuple(r) for r in rows}}
        _PAGES_MEM[market] = mem
    at = _PAGE_COLS.index("checked_at")
    rows = sorted((r for r in mem["rows"].values() if (r[at] or 0) >= since), key=lambda r: -(r[at] or 0))
    return [_page_row(r) for r in rows[:5000]]


def _remember_page(slug: str, market: str, name: str, category: str, brand: str, urls: str, offers: str,
                   now: float) -> None:
    """save_product_page's change, made in the memory product_pages() answers from too (same rules as the SQL)."""
    mem = _PAGES_MEM.get(market)
    if mem is None:
        return
    old = mem["rows"].get(slug)
    if old is None and offers == "[]":
        return  # a page that never had an offer isn't listed
    keep = dict(zip(_PAGE_COLS, old)) if old else {"offers": "[]", "checked_at": 0, "first_made": now}
    row = {"slug": slug, "name": name, "category": category, "brand": brand, "urls": urls,
           "offers": offers if offers != "[]" else keep["offers"],
           "checked_at": now if offers != "[]" else keep["checked_at"], "first_made": keep["first_made"]}
    mem["rows"][slug] = tuple(row[c] for c in _PAGE_COLS)


CATALOG_KEEP_HOURS = 48  # catalog_since() keeps this much of the price list in memory (deals 26 h, pages 40 h)
_CATALOG_MEM: dict[str, dict] = {}  # market -> {"rows": {url: tuple}, "seen": newest seen_at, "asked": when last read}
_CATALOG_TOUCHED: set[str] = set()  # pages whose reading (attrs) changed here since the last read
_CATALOG_LOCK = threading.Lock()
_MEM_GEN = [0]  # bumped whenever the memory is dropped (another database)
CATALOG_OVERLAP = 900  # seconds re-asked before the last read (see catalog_since)


def catalog_since(market: str, since: float) -> list[dict]:
    """catalog_since_iter's rows as a list (see there)."""
    return list(catalog_since_iter(market, since))


def catalog_since_iter(market: str, since: float):
    """Yields the rows one at a time (a dict each): a job that keeps only some of them (the price pages) never holds
    a dict for every row of the price list at once (live 2026-12-22: the free server ran out of its 512 MB right as
    the price pages job read the whole list).

    The big stores' products read from their category pages since then (not offers searches found).

    Deals and product pages read this every hour or two, and reading all of it every time (~12,000 rows) was ~40% of
    what the free plan lets leave the database in a month. So the server keeps the last CATALOG_KEEP_HOURS in memory
    and asks only for the rows that changed since its last read: rows a store's list saw again (seen_at), rows read
    by the LLM (norm_at, also when another process did it) and rows this server re-read without it. The result is the
    same rows the full query gives."""
    now = time.time()
    if since < now - CATALOG_KEEP_HOURS * 3600:  # an older window (a rare check): straight from the database
        rows = _db.run(f"SELECT {', '.join(_CATALOG_COLS)} FROM catalog "
                       "WHERE market = ? AND seen_at > ? AND category <> 'found'", (market, since))
        for r in rows:
            yield dict(zip(_CATALOG_COLS, r))
        return
    with _CATALOG_LOCK:  # one reader at a time (never taken while holding the database's own lock)
        for attempt in (1, 2):
            gen = _MEM_GEN[0]
            mem, got = _catalog_changes(market, now)
            if _MEM_GEN[0] == gen:
                break
            _CATALOG_MEM.pop(market, None)  # the database changed under the read (tests): read it whole again
        at = _CATALOG_COLS.index("seen_at")
        for r in got:
            mem["rows"][r[0]] = tuple(r)
            mem["seen"] = max(mem["seen"], r[at] or 0)
        old = now - CATALOG_KEEP_HOURS * 3600
        mem["rows"] = {u: r for u, r in mem["rows"].items() if (r[at] or 0) > old}
        _CATALOG_MEM[market] = mem
        picked = [r for r in mem["rows"].values() if (r[at] or 0) > since]  # (the tuples themselves: no copies)
    for r in picked:  # (outside the lock: the caller works between rows)
        yield dict(zip(_CATALOG_COLS, r))


def _catalog_changes(market: str, now: float) -> tuple[dict, list]:
    """(the market's memory, or a new one, and the rows to put in it)."""
    mem = _CATALOG_MEM.get(market)
    cols = ", ".join(_CATALOG_COLS)
    if mem is None:
        touched = set(_CATALOG_TOUCHED)
        got = _db.run(f"SELECT {cols} FROM catalog WHERE market = ? AND seen_at > ? AND category <> 'found'",
                      (market, now - CATALOG_KEEP_HOURS * 3600))
        _CATALOG_TOUCHED.difference_update(touched)
        return {"rows": {}, "seen": 0.0, "asked": now}, list(got)
    # an overlap: a store's rows are written one by one with the time its read began, so rows that arrive a while
    # after their time aren't missed
    after = min(mem["seen"], mem["asked"]) - CATALOG_OVERLAP
    touched = sorted(_CATALOG_TOUCHED)
    got = list(_db.run(f"SELECT {cols} FROM catalog WHERE market = ? AND category <> 'found' "
                       "AND (seen_at > ? OR norm_at > ?)", (market, after, after)))
    for i in range(0, len(touched), 400):
        part = touched[i:i + 400]
        got += _db.run(f"SELECT {cols} FROM catalog WHERE market = ? AND category <> 'found' AND url IN "
                       f"({', '.join('?' * len(part))})", (market, *part))
    _CATALOG_TOUCHED.difference_update(touched)
    mem["asked"] = now
    return mem, got


def _forget_memory() -> None:
    """Drop what is kept in memory from the database (another database: tests, or Postgres down for a while). Takes
    no lock: it runs while the database's own lock is held, and a reader waiting for that lock may hold another."""
    _MEM_GEN[0] += 1
    _CATALOG_MEM.clear()
    _CATALOG_TOUCHED.clear()
    _PAGES_MEM.clear()


def job_beats() -> dict[str, dict]:
    """{cron endpoint: {"start": last start, "ok": last good finish, "failed": last failed finish}}: the heartbeat
    each scheduled job leaves when GitHub actually runs it (main.py's middleware), so a dead schedule can't hide
    behind data a visitor's page refreshed."""
    out: dict[str, dict] = {}
    for action, detail, at in _db.run("SELECT action, detail, MAX(at) FROM events WHERE kind = 'job' "
                                      "GROUP BY action, detail"):
        out.setdefault(action, {"start": None, "ok": None, "failed": None})[detail] = at
    return out


def sponsored_clicks(sources: list[str]) -> dict[str, tuple[int, int]]:
    """{source: (clicks, people)} for paid spots' links (the /go clicks whose request is "sp-<id>"), owner page only."""
    if not sources:
        return {}
    marks = ", ".join("?" for _ in sources)
    rows = _db.run(f"SELECT request, COUNT(*), COUNT(DISTINCT client) FROM events WHERE kind = 'click' "
                   f"AND request IN ({marks}) GROUP BY request", tuple(sources))
    return {r[0]: (int(r[1]), int(r[2])) for r in rows}


def count_searches(since: float) -> int:
    """Chat searches since then that weren't answered from the price database (they used the web search)."""
    return _db.run("SELECT COUNT(*) FROM events WHERE kind = 'turn' AND action = 'search' AND at > ? "
                   "AND (cached IS NULL OR cached = 0)", (since,))[0][0]


PRICES_READ = "prices_read:"  # + market: when a price list run last read a store (catalog.scrape)
PAGES_BUILT = "pages_built:"  # + market: when every product page was last checked (pages.build)


def last_job_runs(market: str) -> dict[str, float | None]:
    """When each scheduled job last left its mark (the owner's /admin page: GitHub runs many scheduled jobs hours late
    or not at all, live 2026-11-30..12-02). Read from what the jobs saved, so it survives a server restart."""
    one = lambda sql, args=(market,): next(iter(_db.run(sql, args)), (None,))[0]  # noqa: E731
    # (a search that finds a listed product again marks its row as seen too: only without a mark is that looked at)
    return {"prices": (get_setting(PRICES_READ + market) or {}).get("at") or one("SELECT MAX(seen_at) FROM catalog WHERE market = ? AND category <> 'found'"),
            # not the newest check of a page: a visit checks its own page again, so with visitors all day the job never
            # looked due, and 115 of 150 products had no fresh offer (live 2026-12-27/28)
            "pages": (get_setting(PAGES_BUILT + market) or {}).get("at"),
            "watches": one("SELECT MAX(checked_at) FROM watches WHERE market = ?")}


def catalog_stats(market: str, since: float) -> list[dict]:
    return _rows("SELECT store, category, COUNT(*), MAX(seen_at) FROM catalog WHERE market = ? AND seen_at > ? "
                 "GROUP BY store, category ORDER BY 1, 2", (market, since), "store category n last")


BLOCK_DAYS = 7  # a skipped site is tried again after this (sites change, and a block may have been a bad week)


def blocked_sites() -> set[str]:
    return {r[0] for r in _db.run("SELECT domain FROM blocked_sites WHERE blocked = 1 AND last_failed > ?",
                                  (time.time() - BLOCK_DAYS * 86400,))}


def site_failed(domain: str, reason: str, now_blocked: bool = False) -> None:
    """None of this site's pages opened in a search. After BLOCK_AFTER searches in a row (or right away when
    `now_blocked`, e.g. a store in another currency), new searches skip it."""
    row = _db.run("SELECT fails FROM blocked_sites WHERE domain = ?", (domain,))
    fails = (row[0][0] if row else 0) + 1
    _db.run("INSERT INTO blocked_sites (domain, fails, reason, last_failed, blocked) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (domain) DO UPDATE SET fails = excluded.fails, reason = excluded.reason, "
            "last_failed = excluded.last_failed, blocked = excluded.blocked",
            (domain, fails, reason[:300], time.time(), int(now_blocked or fails >= BLOCK_AFTER)))


def site_opened(domain: str) -> None:
    """A page of this site worked: its failures so far were a bad moment."""
    _db.run("DELETE FROM blocked_sites WHERE domain = ?", (domain,))


def list_blocked() -> list[dict]:
    rows = _db.run("SELECT domain, fails, reason, last_failed, blocked FROM blocked_sites "
                   "ORDER BY blocked DESC, last_failed DESC")
    return [{"domain": d, "fails": f, "reason": r, "last_failed": t, "blocked": bool(b)} for d, f, r, t, b in rows]


def unblock(domain: str) -> bool:
    return _db.count("DELETE FROM blocked_sites WHERE domain = ?", (domain,)) > 0


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def add_llm_usage(rows: list[tuple]) -> None:
    """rows: (day, model, step, provider, calls, tokens) to add to that day's counts."""
    _db.run_many("INSERT INTO llm_usage (day, model, step, provider, calls, tokens) VALUES (?, ?, ?, ?, ?, ?) "
                 "ON CONFLICT (day, model, step) DO UPDATE SET calls = llm_usage.calls + excluded.calls, "
                 "tokens = llm_usage.tokens + excluded.tokens, provider = excluded.provider", rows)


def llm_usage_day(day: str) -> list[dict]:
    rows = _db.run("SELECT model, step, provider, calls, tokens FROM llm_usage WHERE day = ?", (day,))
    return [dict(zip(("model", "step", "provider", "calls", "tokens"), r)) for r in rows]


def add_search_usage(rows: list[tuple]) -> None:
    """rows: (day, service, searches) to add to that day's counts."""
    _db.run_many("INSERT INTO search_usage (day, service, calls) VALUES (?, ?, ?) "
                 "ON CONFLICT (day, service) DO UPDATE SET calls = search_usage.calls + excluded.calls", rows)


def search_usage_month(month: str) -> list[dict]:
    rows = _db.run("SELECT day, service, calls FROM search_usage WHERE day LIKE ?", (month + "-%",))
    return [dict(zip(("day", "service", "calls"), r)) for r in rows]


def save_quota_state(rows: list[tuple]) -> None:
    """rows: (name, provider, lim, remaining, reset_at, out_until, at), what a provider last said about a limit."""
    _db.run_many("INSERT INTO quota_state (name, provider, lim, remaining, reset_at, out_until, at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (name) DO UPDATE SET provider = excluded.provider, "
                 "lim = excluded.lim, remaining = excluded.remaining, reset_at = excluded.reset_at, "
                 "out_until = excluded.out_until, at = excluded.at", rows)


def quota_states() -> list[dict]:
    names = ("name", "provider", "lim", "remaining", "reset_at", "out_until", "at")
    return [dict(zip(names, r)) for r in _db.run(f"SELECT {', '.join(names)} FROM quota_state")]


def searches_today(client: str) -> int:
    row = _db.run("SELECT searches FROM usage WHERE day = ? AND client = ?", (_today(), client))
    return row[0][0] if row else 0


def count_search(client: str) -> None:
    _db.run("INSERT INTO usage (day, client, searches) VALUES (?, ?, 1) "
            "ON CONFLICT (day, client) DO UPDATE SET searches = usage.searches + 1", (_today(), client))


def add_report(reason: str, request: str, url: str, store: str, title: str, price: float | None, client: str) -> None:
    """A shopper said a result is wrong: kept so we can see what to fix (scripts/reports.py lists them)."""
    _db.run("INSERT INTO reports (at, reason, request, url, store, title, price, client) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (time.time(), reason, request[:600], url[:1000], store[:100], title[:300], price, client))


def add_feedback(kind: str, message: str, contact: str, lang: str, client: str) -> None:
    """The complaints & suggestions box on the page (scripts/feedback.py lists them)."""
    _db.run("INSERT INTO feedback (at, kind, message, contact, lang, client) VALUES (?, ?, ?, ?, ?, ?)",
            (time.time(), kind, message[:2000], contact[:200], lang[:5], client))


def list_feedback(limit: int = 200) -> list[dict]:
    rows = _db.run("SELECT at, kind, message, contact, lang FROM feedback ORDER BY at DESC LIMIT ?", (limit,))
    return [dict(zip(("at", "kind", "message", "contact", "lang"), r)) for r in rows]


def list_reports(limit: int = 200) -> list[dict]:
    rows = _db.run("SELECT at, reason, request, store, price, title, url FROM reports ORDER BY at DESC LIMIT ?",
                   (limit,))
    return [dict(zip(("at", "reason", "request", "store", "price", "title", "url"), r)) for r in rows]


EVENTS_DAYS = 180  # usage events older than this are deleted
_EVENT_FIELDS = ("detail", "request", "store", "title", "price", "action", "results", "cached")
_LIMITS = {"detail": 1000, "request": 600, "store": 100, "title": 300, "action": 20}
_pruned = [0.0]


def add_event(kind: str, client: str, member: bool = False, **fields) -> None:
    """One thing a visitor did (see the events table). Text is cut to its column's size; old events are deleted
    about once an hour."""
    now = time.time()
    vals = []
    for name in _EVENT_FIELDS:
        v = fields.get(name)
        if name in _LIMITS:
            v = str(v or "")[:_LIMITS[name]]
        elif name == "cached" and v is not None:
            v = int(bool(v))
        vals.append(v)
    _db.run(f"INSERT INTO events (at, kind, client, member, {', '.join(_EVENT_FIELDS)}) "
            f"VALUES (?, ?, ?, ?, {', '.join('?' * len(_EVENT_FIELDS))})", (now, kind, client, int(member), *vals))
    if now - _pruned[0] > 3600:
        _pruned[0] = now
        _db.run("DELETE FROM events WHERE at < ?", (now - EVENTS_DAYS * 86400,))


def _md5(text) -> str:
    import hashlib
    return hashlib.md5(str(text).encode()).hexdigest()


def _rows(sql: str, args: tuple, names: str) -> list[dict]:
    return [dict(zip(names.split(), r)) for r in _db.run(sql, args)]


ACTS = "('visit', 'turn', 'click', 'follow', 'save', 'share')"  # what a person does (the rest is the server's own)
SESSION_GAP = 30 * 60  # a visitor's actions this far apart are two visits


def hidden_visitors() -> list[dict]:
    """Visitors the owner took out of the numbers on /admin (their own phone, a friend, an outside checker)."""
    return _rows("SELECT client, label, at FROM hidden_visitors ORDER BY at DESC", (), "client label at")


def hide_visitor(client: str, label: str = "") -> None:
    _db.run("DELETE FROM hidden_visitors WHERE client = ?", (client,))
    _db.run("INSERT INTO hidden_visitors (client, label, at) VALUES (?, ?, ?)", (client[:40], label[:80], time.time()))


def link_visitor(client: str, user_id: str) -> None:
    """The visitor was signed in to this account (the latest account wins on a shared device)."""
    _db.run("DELETE FROM visitor_accounts WHERE client = ?", (client,))
    _db.run("INSERT INTO visitor_accounts (client, user_id, at) VALUES (?, ?, ?)", (client[:40], user_id, time.time()))


def visitor_names() -> dict[str, dict]:
    """client -> the signed-in account's name and email, for /admin."""
    rows = _db.run("SELECT v.client, u.name, u.email FROM visitor_accounts v JOIN users u ON u.id = v.user_id")
    return {c: {"name": n, "email": e} for c, n, e in rows}


def unhide_visitor(client: str) -> None:
    _db.run("DELETE FROM hidden_visitors WHERE client = ?", (client,))


def real_clients(since: float, until: float, egypt: bool = False) -> list[str]:
    """The people of a period: a browser that ran the page's own script (its visit beacon, or the visitor number the
    script keeps: the 'v' ids, the app has one too), minus the visitors the owner hid. A script or a scheduled check
    that calls the API straight (the live check, warm-up searches, link checkers following /go) never runs the
    page, so it's no visitor: it made 49 of 65 "visitors" of a day (live 2026-12-19). egypt: only visitors whose
    browser clock is on Cairo time (outside tools usually run on UTC)."""
    if egypt:
        rows = _db.run("SELECT DISTINCT client FROM events WHERE kind = 'visit' AND title IN ('Africa/Cairo', 'EET', "
                       "'EEST') AND at > ? AND at <= ?", (since - 86400, until))  # (the app gives EET)
    else:
        rows = _db.run(f"SELECT DISTINCT client FROM events WHERE kind IN {ACTS} AND at > ? AND at <= ? "
                       "AND (kind = 'visit' OR SUBSTR(client, 1, 1) = 'v')", (since - 86400, until))
    hidden = {r[0] for r in _db.run("SELECT client FROM hidden_visitors")}
    hidden |= set(automated_clients(since, until))
    return [r[0] for r in rows if r[0] not in hidden]


# a visit whose browser looks like a program, not a person: an unknown time zone (Etc/Unknown: cloud machines and
# crawlers that run pages, Edge on Windows twice in 5 minutes at 6 AM, live 2026-12-21), or a browser that says it's a
# phone while the page found a mouse, not a touch screen (an iPhone on Los Angeles time at 2 AM). The phone app
# says 'app' and is always a person. mahdy 2026-12-21: /admin shows only real people.
def automated_clients(since: float, until: float) -> list[str]:
    """Visitors all of whose page visits in the period look like a program (shown again with "ضم الفحوصات الآلية")."""
    rows = _db.run("SELECT client FROM events WHERE kind = 'visit' AND at > ? AND at <= ? GROUP BY client "
                   "HAVING SUM(CASE WHEN COALESCE(request, '') = 'app' OR (COALESCE(title, '') <> 'Etc/Unknown' AND NOT "
                   "(COALESCE(action, '') = 'desktop' AND (COALESCE(store, '') LIKE ? OR COALESCE(store, '') LIKE ?))) "
                   "THEN 1 ELSE 0 END) = 0",
                   (since - 86400, until, "%iPhone%", "%Android%"))
    return [r[0] for r in rows]


def _who(since: float, until: float, auto: bool, egypt: bool = False) -> tuple[str, tuple]:
    """The SQL that keeps a query to the period's people (nothing when the owner asked to see everything)."""
    if auto:
        return "", ()
    real = real_clients(since, until, egypt)
    if not real:
        return " AND 1 = 0", ()
    return f" AND client IN ({', '.join('?' * len(real))})", tuple(real)


def _bucket(since: float, until: float) -> int:
    return 3600 if until - since <= 3 * 86400 else 86400  # a short period by the hour, a longer one by the day


def usage_stats(days: int = 7, tz_minutes: int = 0, top: int = 25, *, since: float | None = None,
                until: float | None = None, auto: bool = False, egypt: bool = False) -> dict:
    """Everything the /admin page shows for a period (since..until, or the last `days` days). tz_minutes = the
    viewer's offset from UTC, so the chart's days start at their midnight (Cairo is +120 or +180). Only real
    visitors are counted (real_clients) unless auto: then scripts and checks too."""
    now = time.time()
    until = min(until or now, now)
    since = since if since is not None else now - days * 86400
    off, bucket = tz_minutes * 60, _bucket(since, until)
    F, FA = _who(since, until, auto, egypt)
    W, WA = "at > ? AND at <= ?", (since, until)
    A = WA + FA
    daily = _rows(f"SELECT CAST(at + ? AS BIGINT) / {bucket} AS d, kind, COUNT(*), COUNT(DISTINCT client) FROM events "
                  f"WHERE kind IN {ACTS} AND {W}{F} GROUP BY d, kind ORDER BY d", (off,) + A, "day kind n people")
    daily_people = _rows(f"SELECT CAST(at + ? AS BIGINT) / {bucket} AS d, COUNT(DISTINCT client) FROM events "
                         f"WHERE kind IN {ACTS} AND {W}{F} GROUP BY d ORDER BY d", (off,) + A, "day people")
    totals = _rows(f"SELECT kind, COUNT(*), COUNT(DISTINCT client), SUM(member) FROM events WHERE kind IN {ACTS} "
                   f"AND {W}{F} GROUP BY kind", A, "kind n people members")
    everything = _rows(f"SELECT kind, COUNT(*), COUNT(DISTINCT client) FROM events WHERE kind IN {ACTS} AND {W} "
                       "GROUP BY kind", WA, "kind n people")
    turn = f"FROM events WHERE kind = 'turn' AND {W}{F}"
    actions = _rows(f"SELECT action, COUNT(*) {turn} GROUP BY action ORDER BY 2 DESC", A, "action n")
    searches = _rows(f"SELECT LOWER(request), COUNT(*), COUNT(DISTINCT client), MAX(at), AVG(results), SUM(cached) "
                     f"{turn} AND action = 'search' AND request <> '' GROUP BY LOWER(request) ORDER BY 2 DESC, 4 DESC "
                     "LIMIT ?", A + (top,), "request n people last avg_results cached")
    empty = _rows(f"SELECT LOWER(request), COUNT(*), MAX(at) {turn} AND action = 'search' AND results = 0 "
                  "GROUP BY LOWER(request) ORDER BY 2 DESC, 3 DESC LIMIT ?", A + (top,), "request n last")
    click = f"FROM events WHERE kind = 'click' AND {W}{F}"
    stores = _rows(f"SELECT store, COUNT(*), COUNT(DISTINCT client) {click} GROUP BY store ORDER BY 2 DESC LIMIT ?",
                   A + (top,), "store n people")
    products = _rows(f"SELECT detail, MAX(title), MAX(store), MIN(price), COUNT(*), MAX(at) {click} "
                     "GROUP BY detail ORDER BY 5 DESC, 6 DESC LIMIT ?", A + (top,), "url title store price n last")
    ranks = _rows(f"SELECT results, COUNT(*) {click} AND results IS NOT NULL GROUP BY results ORDER BY 1",
                  A, "rank n")
    visit = f"FROM events WHERE kind = 'visit' AND {W}{F}"
    # where people came from: the first page of a visit (a move inside the site is saved as 'self')
    sources = _rows(f"SELECT detail, COUNT(*), COUNT(DISTINCT client) {visit} AND detail <> 'self' "
                    "GROUP BY detail ORDER BY 2 DESC LIMIT ?", A + (top,), "source n people")
    pages = _rows(f"SELECT request, COUNT(*), COUNT(DISTINCT client) {visit} AND request <> '' "
                  "GROUP BY request ORDER BY 2 DESC LIMIT ?", A + (top,), "page n people")
    devices = _rows(f"SELECT action, COUNT(DISTINCT client) {visit} GROUP BY action", A, "device people")
    browsers = _rows(f"SELECT store, COUNT(DISTINCT client) {visit} AND store <> '' GROUP BY store ORDER BY 2 DESC "
                     "LIMIT ?", A + (top,), "browser people")
    zones = _rows(f"SELECT title, COUNT(DISTINCT client) {visit} AND title <> '' GROUP BY title ORDER BY 2 DESC "
                  "LIMIT ?", A + (top,), "tz people")
    recent = _rows("SELECT at, kind, client, member, detail, request, store, title, price, action, results, cached "
                   f"FROM events WHERE kind IN ('turn', 'click', 'follow', 'save', 'share') AND {W}{F} "
                   "ORDER BY at DESC LIMIT 80", A,
                   "at kind client member detail request store title price action results cached")
    names = visitor_names()
    for r in recent:
        r["account"] = names.get(r["client"])
    people = _db.run(f"SELECT COUNT(DISTINCT client) FROM events WHERE kind IN {ACTS} AND {W}{F}", A)[0][0]
    no_visit = _db.run(f"SELECT COUNT(DISTINCT client) FROM events WHERE kind = 'turn' AND {W} AND client NOT IN "
                       f"(SELECT client FROM events WHERE kind = 'visit' AND {W})", WA + WA)[0][0]
    # where store links were opened: the chat's results (?q=), /deals (src=deals) or the product pages (src=p)
    click_sources = _rows("SELECT CASE WHEN request IN ('deals', 'p', 'brands', 'app', 'email') THEN request ELSE 'chat' END "
                          f"AS src, COUNT(*), COUNT(DISTINCT client) {click} GROUP BY src ORDER BY 2 DESC", A,
                          "source n people")
    first_at = _db.run(f"SELECT MIN(at) FROM events WHERE kind IN {ACTS}")[0][0]
    accounts = {
        "users": _db.run("SELECT COUNT(*) FROM users")[0][0],
        "new_users": _db.run("SELECT COUNT(*) FROM users WHERE created_at > ? AND created_at <= ?", WA)[0][0],
        "active_users": _db.run("SELECT COUNT(*) FROM users WHERE last_login > ? AND last_login <= ?", WA)[0][0],
        "watches": _db.run("SELECT COUNT(*) FROM watches")[0][0],
        "alerts": _db.run("SELECT COUNT(*) FROM notifications WHERE kind = 'price_drop' AND created_at > ? "
                          "AND created_at <= ?", WA)[0][0],
        "saved_chats": _db.run("SELECT COUNT(*) FROM chats")[0][0],
        # picked sections at sign-up (app/interests.py) and the deals messages sent in the period
        "interest_users": _db.run("SELECT COUNT(*) FROM users WHERE prefs LIKE ?", ('%"interests": ["%',))[0][0],
        "deal_alerts": _db.run("SELECT COUNT(*) FROM notifications WHERE kind = 'deal' AND created_at > ? "
                               "AND created_at <= ?", WA)[0][0],
    }
    feedback = _rows(f"SELECT at, kind, message, contact FROM feedback WHERE {W} ORDER BY at DESC LIMIT 20",
                     WA, "at kind message contact")
    reports = _rows(f"SELECT at, reason, request, store, title, price, url FROM reports WHERE {W} "
                    "ORDER BY at DESC LIMIT 20", WA, "at reason request store title price url")
    # the server's own problems (free quotas used up, every model busy, errors): see app/problems.py
    problems = _rows(f"SELECT action, COUNT(*), MAX(at) FROM events WHERE kind = 'problem' AND {W} GROUP BY action "
                     "ORDER BY 3 DESC", WA, "kind n last")
    problem_log = _rows(f"SELECT at, action, detail, request FROM events WHERE kind = 'problem' AND {W} "
                        "ORDER BY at DESC LIMIT 40", WA, "at kind detail request")
    # errors shoppers saw in the chat, site and app (app/chaterrors.py): counts per kind and per place, the latest ones
    ce = f"FROM events WHERE kind = 'chat_error' AND {W}"
    chat_errors = {
        "by_kind": _rows(f"SELECT action, COUNT(*), COUNT(DISTINCT client), MAX(at) {ce} GROUP BY action "
                         "ORDER BY 2 DESC", WA, "kind n people last"),
        "by_place": _rows(f"SELECT title, COUNT(*) {ce} GROUP BY title ORDER BY 2 DESC", WA, "place n"),
        "by_store": _rows(f"SELECT store, COUNT(*) {ce} AND store <> '' GROUP BY store ORDER BY 2 DESC LIMIT 10",
                          WA, "store n"),
        "today": _db.run("SELECT COUNT(*) FROM events WHERE kind = 'chat_error' AND at > ?", (now - 86400,))[0][0],
        "log": _rows(f"SELECT at, action, title, request, store, results, detail, client, member {ce} "
                     "ORDER BY at DESC LIMIT 60", WA, "at kind place request store status detail client member"),
    }
    for r in chat_errors["log"]:
        r["client"] = r["client"][:6]
        try:
            r.update({k: v for k, v in json.loads(r.pop("detail") or "{}").items() if k in ("step", "error", "code")})
        except ValueError:
            pass
    # LLM calls per step (main._track_llm): one 'turn' row per chat turn with its total, one row per step
    llm = f"FROM events WHERE kind = 'llm' AND {W}"
    llm_steps = _rows(f"SELECT action, COUNT(*), SUM(results), SUM(price) {llm} GROUP BY action ORDER BY 3 DESC",
                      WA, "step turns calls tokens")
    llm_by_action = _rows(f"SELECT detail, COUNT(*), SUM(results), SUM(price) {llm} AND action = 'turn' "
                          "GROUP BY detail ORDER BY 2 DESC", WA, "action turns calls tokens")
    llm_daily = _rows("SELECT CAST(at + ? AS BIGINT) / 86400 AS d, COUNT(*), SUM(results), SUM(price) "
                      f"{llm} AND action = 'turn' GROUP BY d ORDER BY d", (off,) + WA, "day turns calls tokens")
    llm_models = _rows(f"SELECT detail, SUM(results) {llm} AND action <> 'turn' AND detail <> '' "
                       "GROUP BY detail ORDER BY 2 DESC LIMIT 15", WA, "model calls")
    for r in llm_steps + llm_by_action + llm_daily + llm_models:  # Postgres SUM can be a Decimal
        for k in ("calls", "tokens"):
            if k in r:
                r[k] = int(r[k] or 0)
    for r in searches:  # Postgres gives AVG as a Decimal, which JSON can't carry
        r["avg_results"] = None if r["avg_results"] is None else round(float(r["avg_results"]), 1)
    for r in totals:
        r["members"] = int(r["members"] or 0)
    return {"days": max(1, round((until - since) / 86400)), "since": since, "until": until, "now": now,
            "tz_minutes": tz_minutes, "bucket": bucket, "auto": auto, "egypt": egypt,
            "daily": daily, "daily_people": daily_people, "totals": totals, "everything": everything,
            "actions": actions, "searches": searches, "empty_searches": empty, "stores": stores,
            "products": products, "ranks": ranks, "sources": sources, "pages": pages, "devices": devices, "recent": recent,
            "browsers": browsers, "zones": zones, "accounts": accounts, "feedback": feedback, "reports": reports,
            "problems": problems, "problem_log": problem_log, "chat_errors": chat_errors,
            "people": people, "chat_without_visit": no_visit, "click_sources": click_sources, "first_at": first_at,
            "hidden": hidden_visitors(),
            "llm": {"steps": llm_steps, "by_action": llm_by_action, "daily": llm_daily, "models": llm_models},
            "blocked_sites": _db.run("SELECT COUNT(*) FROM blocked_sites WHERE blocked = 1")[0][0]}


def llm_by_action(since: float) -> list[dict]:
    """LLM calls and tokens per chat turn kind since a time (the "searches left today" estimate)."""
    rows = _rows("SELECT detail, COUNT(*), SUM(results), SUM(price) FROM events WHERE kind = 'llm' AND action = 'turn' "
                 "AND at > ? GROUP BY detail ORDER BY 2 DESC", (since,), "action turns calls tokens")
    for r in rows:
        r["calls"], r["tokens"] = int(r["calls"] or 0), int(r["tokens"] or 0)
    return rows


_VISITOR_COLS = "client at kind member detail request store title price action results cached"


def visitors(since: float, until: float, auto: bool = False, egypt: bool = False, limit: int = 300) -> dict:
    """Each visitor of a period: when they came and left, from where (the site before ours, the first page), on
    what (phone or computer, browser, the browser's time zone), how many visits, pages, searches and store links,
    their first searches. Newest first."""
    F, FA = _who(since, until, auto, egypt)
    rows = _rows(f"SELECT {', '.join(_VISITOR_COLS.split())} FROM events WHERE kind IN {ACTS} AND at > ? AND at <= ?"
                 f"{F} ORDER BY at LIMIT 30000", (since, until) + FA, _VISITOR_COLS)
    hidden = {h["client"]: h["label"] for h in hidden_visitors()}
    names = visitor_names()
    real = set(FA) if not auto else set(real_clients(since, until))
    out: dict[str, dict] = {}
    for r in rows:
        v = out.get(r["client"])
        if v is None:
            v = out[r["client"]] = {"client": r["client"], "first": r["at"], "last": r["at"], "visits": 0, "pages": 0,
                                    "searches": 0, "messages": 0, "clicks": 0, "follows": 0, "member": False,
                                    "source": None, "landing": "", "device": "", "browser": "", "tz": "",
                                    "asked": [], "app": False, "hidden": hidden.get(r["client"]),
                                    "account": names.get(r["client"]),
                                    "auto": r["client"] not in real}
            v["_prev"] = None
        if v["_prev"] is None or r["at"] - v["_prev"] > SESSION_GAP:
            v["visits"] += 1
        v["_prev"] = v["last"] = r["at"]
        v["member"] = v["member"] or bool(r["member"])
        k = r["kind"]
        if k == "visit":
            v["pages"] += 1
            if v["source"] is None and r["detail"] != "self":
                v["source"] = r["detail"]
            v["landing"] = v["landing"] or r["request"]
            v["device"] = v["device"] or r["action"]
            v["browser"] = v["browser"] or r["store"]
            v["tz"] = v["tz"] or r["title"]
            v["app"] = v["app"] or r["request"] == "app"
        elif k == "turn":
            v["messages"] += 1
            if r["action"] == "search":
                v["searches"] += 1
            if len(v["asked"]) < 4 and r["detail"] and r["detail"] not in v["asked"]:
                v["asked"].append(r["detail"][:120])
        elif k == "click":
            v["clicks"] += 1
        elif k == "follow":
            v["follows"] += 1
    people = sorted(out.values(), key=lambda v: -v["last"])
    for v in people:
        v.pop("_prev", None)
        v["source"] = v["source"] or ""
    return {"visitors": people[:limit], "total": len(people), "truncated": len(rows) >= 30000}


def visitor_events(client: str, since: float, until: float | None = None) -> list[dict]:
    """Everything one visitor did, oldest first: the pages they opened, what they asked, the links they opened."""
    rows = _rows(f"SELECT {', '.join(_VISITOR_COLS.split())} FROM events WHERE client = ? AND kind IN {ACTS} "
                 "AND at > ? AND at <= ? ORDER BY at LIMIT 600", (client, since, until or time.time()), _VISITOR_COLS)
    for r in rows:
        r.pop("client", None)
    return rows


def _month_starts(months: int, tz_minutes: int, now: float) -> list[float]:
    """The UTC times the last `months` calendar months began at, in the viewer's time (oldest first), plus now."""
    t = time.gmtime(now + tz_minutes * 60)
    year, month, out = t.tm_year, t.tm_mon, []
    for _ in range(months):
        out.append(calendar.timegm((year, month, 1, 0, 0, 0, 0, 0, 0)) - tz_minutes * 60)
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return sorted(out) + [now]


def traffic_report(months: int = 6, tz_minutes: int = 0, top: int = 8) -> dict:
    """Traffic proof for affiliate applications (/admin): per calendar month, the people who used the site, their
    visits, searches and store links opened, which stores got them, where visitors came from and how many were on a
    phone. Counted from the same events as the rest of /admin (kept EVENTS_DAYS days), newest month first."""
    now = time.time()
    edges = _month_starts(months, tz_minutes, now)
    acts = ACTS
    out = []
    for start, end in itertools.pairwise(edges):
        if start < now - EVENTS_DAYS * 86400 - 31 * 86400:
            continue
        F, FA = _who(start, end, False)  # real visitors only: affiliate networks get honest numbers
        w, a = "at >= ? AND at < ?" + F, (start, end) + FA
        people = _db.run(f"SELECT COUNT(DISTINCT client) FROM events WHERE kind IN {acts} AND {w}", a)[0][0]
        if not people:
            continue

        def count(extra: str, w: str = w, a: tuple = a) -> int:
            return _db.run(f"SELECT COUNT(*) FROM events WHERE {extra} AND {w}", a)[0][0]
        visitors = _db.run(f"SELECT COUNT(DISTINCT client) FROM events WHERE kind = 'visit' AND {w}", a)[0][0]
        mobile = _db.run(f"SELECT COUNT(DISTINCT client) FROM events WHERE kind = 'visit' AND action = 'mobile' AND {w}",
                         a)[0][0]
        stores = _rows(f"SELECT store, COUNT(*), COUNT(DISTINCT client) FROM events WHERE kind = 'click' AND {w} "
                       "GROUP BY store ORDER BY 2 DESC LIMIT ?", a + (top,), "store n people")
        sources = _rows(f"SELECT detail, COUNT(DISTINCT client) FROM events WHERE kind = 'visit' AND detail <> 'self' "
                        f"AND {w} GROUP BY detail ORDER BY 2 DESC LIMIT ?", a + (top,), "source people")
        local = time.gmtime(start + tz_minutes * 60)
        out.append({"month": f"{local.tm_year}-{local.tm_mon:02d}", "start": start, "end": end,
                    "days": max(1, round((end - start) / 86400)), "people": people, "visitors": visitors,
                    "visits": count("kind = 'visit'"), "searches": count("kind = 'turn' AND action = 'search'"),
                    "messages": count("kind = 'turn'"), "clicks": count("kind = 'click'"),
                    "clickers": _db.run(f"SELECT COUNT(DISTINCT client) FROM events WHERE kind = 'click' AND {w}",
                                        a)[0][0],
                    "mobile_share": round(mobile / visitors * 100) if visitors else None,
                    "stores": stores, "sources": sources})
    last30 = now - 30 * 86400
    F, FA = _who(last30, now, False)
    a30 = (last30,) + FA
    recent = {"people": _db.run(f"SELECT COUNT(DISTINCT client) FROM events WHERE kind IN {acts} AND at > ?{F}",
                                a30)[0][0],
              "visits": _db.run(f"SELECT COUNT(*) FROM events WHERE kind = 'visit' AND at > ?{F}", a30)[0][0],
              "searches": _db.run(f"SELECT COUNT(*) FROM events WHERE kind = 'turn' AND action = 'search' AND at > ?{F}",
                                  a30)[0][0],
              "clicks": _db.run(f"SELECT COUNT(*) FROM events WHERE kind = 'click' AND at > ?{F}", a30)[0][0],
              "stores": _rows(f"SELECT store, COUNT(*) FROM events WHERE kind = 'click' AND at > ?{F} GROUP BY store "
                              "ORDER BY 2 DESC LIMIT ?", a30 + (top,), "store n")}
    return {"now": now, "tz_minutes": tz_minutes, "months": out[::-1], "last30": recent,
            "first_at": _db.run(f"SELECT MIN(at) FROM events WHERE kind IN {acts}")[0][0]}


# ---------- store promo codes (app/coupons.py) ----------
_COUPON_NAMES = "id store code title link source expires_at added_at"
_COUPON_COLS = ", ".join(_COUPON_NAMES.split())


def add_coupon(market: str, store: str, code: str, title: str, link: str, source: str,
               expires_at: float | None, ext_id: str = "") -> None:
    _db.run("INSERT INTO coupons (market, store, code, title, link, source, ext_id, expires_at, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (market, store, code, title, link, source, ext_id, expires_at, time.time()))


def replace_feed_coupons(market: str, source: str, rows: list[dict]) -> None:
    """A network's whole list, read again: what it no longer lists is gone (ended or withdrawn)."""
    _db.run("DELETE FROM coupons WHERE market = ? AND source = ?", (market, source))
    now = time.time()
    _db.run_many("INSERT INTO coupons (market, store, code, title, link, source, ext_id, expires_at, added_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 [(market, r["store"], r["code"], r["title"], r["link"], source, r.get("ext_id", ""),
                   r.get("expires_at"), now) for r in rows])


def live_coupons(market: str, now: float | None = None) -> list[dict]:
    now = now or time.time()
    return _rows(f"SELECT {_COUPON_COLS} FROM coupons WHERE market = ? AND (expires_at IS NULL OR expires_at > ?) "
                 "ORDER BY store, added_at DESC", (market, now), _COUPON_NAMES)


def all_coupons(market: str) -> list[dict]:
    return _rows(f"SELECT {_COUPON_COLS} FROM coupons WHERE market = ? ORDER BY added_at DESC LIMIT 500",
                 (market,), _COUPON_NAMES)


def delete_coupon(coupon_id: int) -> bool:
    return _db.count("DELETE FROM coupons WHERE id = ?", (coupon_id,)) > 0


# ---- Egyptian local clothing brands (app/brands.py) ----
_BRAND_COLS = "domain name platform status source note instagram products checked_at added_at"
_BP_COLS = "url domain title kind gender season price old_price image sizes all_sizes seen_at"


def brand_add(domain: str, name: str, status: str, source: str, platform: str = "", instagram: str = "") -> bool:
    """A brand we heard of (False: we already had it)."""
    return _db.count("INSERT INTO brands (domain, name, platform, status, source, note, instagram, products, added_at) "
                     "VALUES (?, ?, ?, ?, ?, '', ?, 0, ?) ON CONFLICT (domain) DO NOTHING",
                     (domain, name[:80], platform, status, source, instagram[:80], time.time())) > 0


def brand_list(statuses: tuple[str, ...] = ()) -> list[dict]:
    where = f" WHERE status IN ({', '.join('?' * len(statuses))})" if statuses else ""
    return _rows(f"SELECT {', '.join(_BRAND_COLS.split())} FROM brands{where} ORDER BY products DESC, name",
                 tuple(statuses), _BRAND_COLS)


def brand_set(domain: str, **fields) -> None:
    keys = [k for k in fields if k in _BRAND_COLS.split() and k != "domain"]
    if keys:
        _db.run(f"UPDATE brands SET {', '.join(f'{k} = ?' for k in keys)} WHERE domain = ?",
                (*[fields[k] for k in keys], domain))


def brand_delete(domain: str) -> bool:
    _db.run("DELETE FROM brand_products WHERE domain = ?", (domain,))
    return _db.count("DELETE FROM brands WHERE domain = ?", (domain,)) > 0


def brand_product_known(url: str) -> dict | None:
    """A local brand's product our /brands page lists (its store link goes straight there)."""
    rows = _db.run("SELECT b.name, p.title, p.price FROM brand_products p LEFT JOIN brands b ON b.domain = p.domain "
                   "WHERE p.url = ? LIMIT 1", (url,))
    return {"store": rows[0][0] or "", "title": rows[0][1], "price": rows[0][2]} if rows else None


def brand_delete_products(domain: str) -> None:
    _db.run("DELETE FROM brand_products WHERE domain = ?", (domain,))


def brand_products_save(domain: str, rows: list[dict], started: float) -> None:
    """One brand's products just read: the new ones in, the changed ones updated, the ones gone (sold out, taken
    off the shop) out."""
    cols = _BP_COLS.split()
    _db.run_many(f"INSERT INTO brand_products ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
                 "ON CONFLICT (url) DO UPDATE SET " + ", ".join(f"{c} = excluded.{c}" for c in cols[1:]),
                 [tuple(r.get(c, "") if c == "season" else r[c] for c in cols) for r in rows])
    _db.run("DELETE FROM brand_products WHERE domain = ? AND seen_at < ?", (domain, started))


BRAND_OTHER_GENDER = {"women": "men", "men": "women"}


def brand_products_find(since: float, words: tuple[str, ...] = (), kind: str = "", gender: str = "", size: str = "",
                        max_price: float | None = None, domain: str = "", limit: int = 120,
                        order: str = "new", unisex: bool = False, season: str = "", skip: int = 0,
                        seed: int | None = None, featured: tuple[str, ...] = ()) -> list[dict]:
    """Brand products seen since `since` that have all of these title words, the kind, gender (a men's search
    shows unisex too), season (with the ones worn all year), size for sale, price cap and shop asked for; `skip`
    leaves out that many first ones (a later page). Order "new" with a `seed`: brands in turn, but which brand and
    which of its products come first is shuffled by the seed (a new order each visit, the same one across its pages);
    `featured` shops get two turns in each round."""
    where, args = ["seen_at > ?"], [since]
    for w in words[:6]:
        where.append("LOWER(title) LIKE ?")
        args.append(f"%{w.lower()}%")
    if kind:
        where.append("kind = ?")
        args.append(kind)
    else:  # a product we can't tell the kind of is often not clothes at all (a sports shop's cones)
        where.append("kind <> ''")
    if gender and (unisex or gender not in BRAND_OTHER_GENDER):  # a search counts products for both too
        where.append("gender IN (?, '')" if unisex else "gender = ?")
        args.append(gender)
    elif gender:
        # the page's filter: that gender's products first, then the ones that say nothing from brands that never
        # write the other gender (most brands sell one gender and don't write it: Stem & Stitch showed nothing under
        # "حريمي", live 2026-12-14); a brand that marks some products "For Him" keeps its unmarked ones out of "رجالي"
        where.append("(gender = ? OR (gender = '' AND domain NOT IN (SELECT domain FROM brand_products "
                     "WHERE gender = ? AND seen_at > ?)))")
        args.extend([gender, BRAND_OTHER_GENDER[gender], since])
    if season:
        where.append("season IN (?, '')")
        args.append(season)
    # a shop's own test product ("Test orders", live 2026-12-14) is no product
    where.append("LOWER(title) NOT LIKE ?")  # (a parameter: a bare % in the text breaks Postgres's placeholders)
    args.append("test%")
    if size:
        where.append("sizes LIKE ?")
        args.append(f"%|{size}|%")
    if max_price:
        where.append("price <= ?")
        args.append(float(max_price))
    if domain:
        where.append("domain = ?")
        args.append(domain)
    cols = ", ".join(_BP_COLS.split())
    said = "CASE WHEN gender = '' THEN 1 ELSE 0 END, " if gender and not unisex else ""  # the sure ones first
    if season:  # that season's own products before the ones worn all year
        said += "CASE WHEN season = '' THEN 1 ELSE 0 END, "
    if order in ("cheap", "dear"):
        return _rows(f"SELECT {cols} FROM brand_products WHERE {' AND '.join(where)} "
                     f"ORDER BY {said}price {'ASC' if order == 'cheap' else 'DESC'}, url LIMIT ? OFFSET ?", (*args, limit, skip),
                     _BP_COLS)
    # brands in turn (each brand's newest first): newest-first alone filled the page with the brand read last, so
    # every filter seemed to show the same products (live 2026-12-13). Within a turn the brands read last come first
    # (the shops are read in no fixed order): by name, the brands starting with A led every page
    # products the shop gave no picture last (an empty box among photos looks broken, live 2026-12-23)
    bare = "CASE WHEN COALESCE(image, '') = '' THEN 1 ELSE 0 END"
    if seed is not None:
        # every visit sees other brands and products first (mahdy 2026-12-27: the same order each visit showed a
        # returning shopper only what they saw before); md5 of url/domain + seed is the same in SQLite and Postgres
        feat = [d for d in featured if d][:20]
        turn = (f"CASE WHEN domain IN ({', '.join('?' * len(feat))}) THEN (turn + 1) / 2 ELSE turn END" if feat else "turn")
        inner = list(args)
        return _rows(f"SELECT {cols} FROM (SELECT {cols}, ROW_NUMBER() OVER (PARTITION BY domain ORDER BY {bare}, "
                     f"md5(url || CAST(? AS TEXT))) AS turn FROM brand_products WHERE {' AND '.join(where)}) AS t "
                     f"ORDER BY {bare}, {said}{turn}, md5(domain || CAST(? AS TEXT)) LIMIT ? OFFSET ?",
                     (str(seed), *inner, *feat, str(seed), limit, skip), _BP_COLS)
    return _rows(f"SELECT {cols} FROM (SELECT {cols}, ROW_NUMBER() OVER (PARTITION BY domain ORDER BY {bare}, seen_at DESC, url) "
                 f"AS turn FROM brand_products WHERE {' AND '.join(where)}) AS t ORDER BY {bare}, {said}turn, seen_at DESC, domain "
                 "LIMIT ? OFFSET ?", (*args, limit, skip), _BP_COLS)


def brand_products_by_urls(urls: list[str]) -> list[dict]:
    """These brand products, in the order given (the ones gone from the list left out)."""
    if not urls:
        return []
    got = {r["url"]: r for r in _rows(f"SELECT {', '.join(_BP_COLS.split())} FROM brand_products WHERE url IN "
                                      f"({', '.join('?' * len(urls))})", tuple(urls), _BP_COLS)}
    return [got[u] for u in urls if u in got]


def brand_looks_missing(since: float, limit: int) -> list[tuple[str, str]]:
    """(url, image) of products on the page with no fingerprint of their current picture yet."""
    return [tuple(r) for r in _db.run(
        "SELECT p.url, p.image FROM brand_products p LEFT JOIN brand_looks l ON l.url = p.url "
        "WHERE p.seen_at > ? AND p.kind <> '' AND p.image <> '' AND (l.url IS NULL OR l.image <> p.image) "
        "ORDER BY p.seen_at DESC LIMIT ?", (since, limit))]


def brand_looks_save(rows: list[tuple[str, str, str, float]]) -> None:
    """(url, image, packed fingerprint, made_at) rows."""
    _db.run_many("INSERT INTO brand_looks (url, image, vec, made_at) VALUES (?, ?, ?, ?) ON CONFLICT (url) DO UPDATE "
                 "SET image = excluded.image, vec = excluded.vec, made_at = excluded.made_at", rows)


def brand_looks_clean() -> int:
    """Fingerprints of products no longer listed, removed. NOT EXISTS (an anti-join on brand_products' key), not
    NOT IN (SELECT ...): Postgres ran that one row by row once the table grew, past the statement timeout."""
    return _db.count("DELETE FROM brand_looks WHERE NOT EXISTS (SELECT 1 FROM brand_products p WHERE p.url = brand_looks.url)", ())


def brand_looks_current(since: float) -> list[tuple[str, str, str, str]]:
    """(url, packed fingerprint, kind, gender) of the products on the page that have one."""
    return [tuple(r) for r in _db.run(
        "SELECT p.url, l.vec, p.kind, p.gender FROM brand_products p JOIN brand_looks l ON l.url = p.url "
        "AND l.image = p.image WHERE p.seen_at > ? AND p.kind <> '' AND l.vec <> ''", (since,))]


def brand_facets(since: float) -> dict:
    """How many products each shop, kind and size has (the /brands page's filters)."""
    shops = dict(_db.run("SELECT domain, COUNT(*) FROM brand_products WHERE seen_at > ? AND kind <> '' GROUP BY domain",
                         (since,)))
    kinds = dict(_db.run("SELECT kind, COUNT(*) FROM brand_products WHERE seen_at > ? GROUP BY kind", (since,)))
    sizes: dict[str, int] = {}
    # each set of sizes once with how many products have it (every product's sizes was ~13 million rows in six weeks)
    for s, n in _db.run("SELECT sizes, COUNT(*) FROM brand_products WHERE seen_at > ? AND sizes <> '' GROUP BY sizes",
                        (since,)):
        for x in s.strip("|").split("|"):
            if x:
                sizes[x] = sizes.get(x, 0) + n
    # one picture per shop for its round avatar on the page (any of its products; MAX works in SQLite and Postgres)
    faces = dict(_db.run("SELECT domain, MAX(image) FROM brand_products WHERE seen_at > ? AND kind <> '' AND image <> '' "
                         "GROUP BY domain", (since,)))
    return {"shops": shops, "kinds": kinds, "sizes": sizes, "faces": faces}

