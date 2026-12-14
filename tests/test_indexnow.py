"""IndexNow: search engines are told which product and price pages changed, only on the site's own domain."""
import asyncio

from fastapi.testclient import TestClient

from app import indexnow, main


def test_key_file_and_addresses_only_on_the_own_domain(monkeypatch):
    assert TestClient(main.app).get(f"/{indexnow.KEY}.txt").text == indexnow.KEY
    monkeypatch.setenv("SITE_URL", "https://dealhunter-opk9.onrender.com")
    assert indexnow.page_urls([{"slug": "a"}], ["tvs"]) == []
    monkeypatch.setenv("SITE_URL", "https://catchna.com")
    urls = indexnow.page_urls([{"slug": "a"}], ["tvs"])
    assert "https://catchna.com/p/a" in urls and "https://catchna.com/en/p/a" in urls
    assert "https://catchna.com/en/prices/tvs" in urls


def test_each_address_sent_once_a_day(monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://catchna.com")
    indexnow._SENT.clear()
    sent = []

    class Client:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json, headers):
            sent.append(json)
            return type("R", (), {"status_code": 202, "text": ""})()
    monkeypatch.setattr(indexnow.httpx, "AsyncClient", Client)
    urls = ["https://catchna.com/p/a", "https://catchna.com/p/b"]
    assert asyncio.run(indexnow.submit(urls, now=1000))["sent"] == 2
    assert sent[0]["host"] == "catchna.com" and sent[0]["keyLocation"] == f"https://catchna.com/{indexnow.KEY}.txt"
    assert asyncio.run(indexnow.submit(urls, now=2000))["sent"] == 0  # same day: not again
    assert asyncio.run(indexnow.submit(urls, now=1000 + 21 * 3600))["sent"] == 2
