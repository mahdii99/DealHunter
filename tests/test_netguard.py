"""Pages opened for other people's addresses (pasted links, search results) reach only the public internet, on
every redirect too (outside review 2026-12-19 of the pasted-link check)."""
import asyncio

import httpx
import pytest

from app import agent, netguard


def _addr(ip):
    async def resolve(host):
        return [(0, 0, 0, "", (ip, 443))]
    return resolve


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/admin", "http://localhost:10000/", "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.5/x", "http://[::1]/x", "http://[::ffff:127.0.0.1]/x", "file:///etc/passwd",
    "https://shop.com:6379/x", "ftp://shop.com/x", "https://user:pw@shop.com/x", "http://0.0.0.0/",
])
def test_internal_or_odd_addresses_refused(url):
    assert asyncio.run(netguard.allowed(url)) is False


def test_public_store_allowed():
    assert asyncio.run(netguard.allowed("https://www.jumia.com.eg/x.html")) is True


def test_name_resolving_to_private_address_refused(monkeypatch):
    monkeypatch.setattr(netguard, "resolve", _addr("192.168.1.10"))
    assert asyncio.run(netguard.allowed("https://evil-shop.com/p/1")) is False


def test_redirect_to_internal_address_never_followed(monkeypatch):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if request.url.host == "evil-shop.com":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(200, text="secret")

    async def go():
        async with netguard.guarded_client(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            await c.get("https://evil-shop.com/p/1")
    with pytest.raises(netguard.BlockedAddress):
        asyncio.run(go())
    assert seen == ["https://evil-shop.com/p/1"]


def test_shopper_link_to_internal_address_not_opened(monkeypatch):
    opened = []

    async def never(*a, **k):
        opened.append(a)
        raise AssertionError("opened")
    monkeypatch.setattr(agent, "_open_page", never)
    assert asyncio.run(agent.check_link("http://127.0.0.1:10000/api/admin")) == (None, "open")
    assert not opened


def test_a_huge_file_is_never_read_whole(monkeypatch):
    monkeypatch.setattr(netguard, "MAX_BODY_BYTES", 1000)

    async def public(host):
        return [(2, 1, 6, "", ("93.184.216.34", 443))]
    monkeypatch.setattr(netguard, "resolve", public)
    sent = []

    async def chunks():
        for _ in range(50):
            sent.append(1)
            yield b"x" * 100

    def handler(request):
        return {"/page": httpx.Response(200, text="ok"), "/said": httpx.Response(200, content=b"x" * 2000),
                "/chunked": httpx.Response(200, content=chunks())}[request.url.path]

    async def run(path):
        async with netguard.guarded_client(transport=httpx.MockTransport(handler)) as c:
            return (await c.get("https://store.example.com" + path)).text
    assert asyncio.run(run("/page")) == "ok"
    for path in ("/said", "/chunked"):
        with pytest.raises(netguard.TooBig):
            asyncio.run(run(path))
    assert len(sent) == 11


def test_a_menu_file_is_not_read_as_a_page():
    from app import agent
    req = httpx.Request("GET", "https://r.example.com/menu.pdf")
    for kind in ("application/pdf", "image/jpeg"):
        with pytest.raises(httpx.RequestError):
            agent._parse_page(str(req.url), httpx.Response(200, content=b"%PDF", headers={"content-type": kind}, request=req))
