"""Pages we open for other people's addresses (a link a shopper pasted in the chat, a web-search result, a followed
product) must only ever reach the public internet: never this server itself, Render's private network, a cloud
metadata address or any other internal one, and never through a redirect that points there.

`guarded_client()` is an httpx client that checks every request it sends, redirects included (httpx runs request
hooks for each hop): http/https only, standard ports only, and the host must resolve to public addresses alone.
After the connection opens, the address it really reached is checked again (a name that answered with a public
address to our check and a private one to the connection is refused before its page is read)."""
import asyncio
import ipaddress
import logging
import os
import time
from urllib.parse import urlparse

import httpx

log = logging.getLogger(__name__)

PORTS = {None, 80, 443}
DNS_TTL = 300.0  # a host's checked addresses are kept this long (a search opens many pages of the same store)
_PROXY_VARS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
_CHECKED: dict[str, tuple[float, bool]] = {}


class BlockedAddress(httpx.RequestError):
    """The address points at a private or local network (or an odd scheme/port): never fetched."""


async def resolve(host: str) -> list:
    return await asyncio.get_running_loop().getaddrinfo(host, 443)


def _public_ip(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_global and not a.is_multicast


async def public_host(host: str) -> bool:
    """Every address the host name resolves to is a public internet address."""
    host = (host or "").strip("[]").lower()
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return _public_ip(host)  # a bare IP address: no lookup
    except ValueError:
        pass
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    hit = _CHECKED.get(host)
    if hit and time.time() - hit[0] < DNS_TTL:
        return hit[1]
    try:
        infos = await resolve(host)
        ok = bool(infos) and all(_public_ip(i[4][0]) for i in infos)
    except OSError:
        ok = False
    _CHECKED[host] = (time.time(), ok)
    return ok


async def allowed(url: str) -> bool:
    """The address may be opened: http(s), a standard port, a public host."""
    try:
        u = urlparse(url)
        port = u.port
    except ValueError:
        return False
    return u.scheme in ("http", "https") and port in PORTS and not u.username and await public_host(u.hostname or "")


async def _check_request(request: httpx.Request) -> None:
    if not await allowed(str(request.url)):
        log.warning("netguard: refused %s (not a public address)", request.url.host)
        raise BlockedAddress("address not allowed", request=request)


async def _check_peer(response: httpx.Response) -> None:
    if any(os.environ.get(k) for k in _PROXY_VARS):  # through a proxy, the connection's address is the proxy's
        return
    stream = response.extensions.get("network_stream")
    peer = stream.get_extra_info("server_addr") if stream is not None else None
    if peer and not _public_ip(str(peer[0])):
        await response.aclose()
        log.warning("netguard: %s connected to a private address", response.request.url.host)
        raise BlockedAddress("address not allowed", request=response.request)


def guarded_client(**kwargs) -> httpx.AsyncClient:
    """An httpx.AsyncClient that only reaches public addresses, on every hop."""
    hooks = kwargs.pop("event_hooks", {}) or {}
    kwargs["event_hooks"] = {"request": [_check_request, *hooks.get("request", [])],
                             "response": [_check_peer, *hooks.get("response", [])]}
    return httpx.AsyncClient(**kwargs)
