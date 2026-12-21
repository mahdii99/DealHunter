"""noon's public product sitemaps as "see it on noon" links without a price (app/noon_index.py)."""
import asyncio
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db, llm, noon_index


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("NOON_LINKS", "1")  # switched off on the site (noon's terms), on for these tests
    yield
    db.close()


def _url(slug, sku, ver="1700000000"):
    return (f"<url><loc>https://www.noon.com/egypt-en/{slug}/{sku}/p/</loc><lastmod>2026-11-20T00:00:00+00:00</lastmod>"
            f'<xhtml:link rel="alternate" href="https://www.noon.com/egypt-ar/{slug}/{sku}/p/" hreflang="ar-eg" />'
            f"<image:image><image:loc>https://f.nooncdn.com/p/v{ver}/{sku}_1.jpg</image:loc></image:image></url>")


SITEMAP = ("<?xml version='1.0' encoding='utf-8'?><urlset>" +
           _url("samsung-galaxy-a56-5g-dual-sim-awesome-graphite-8gb-ram-256gb", "N70100001V") +
           _url("samsung-galaxy-a56-5g-dual-sim-awesome-pink-8gb-ram-128gb", "N70100002V") +
           _url("samsung-galaxy-a56-case-shockproof-cover-black", "Z11111111111111111111Z") +
           _url("samsung-galaxy-a36-5g-dual-sim-8gb-ram-256gb", "N70100003V") +
           _url("refurbished-galaxy-a56-5g-graphite-8gb-ram-256gb", "Z33333333333333333333Z") +
           _url("galaxy-a56-5g-dual-sim-awesome-olive-8gb-ram-256gb-middle-east-version", "Z44444444444444444444Z") +
           _url("", "Z22222222222222222222Z") + _url("None", "N70100004A") +
           "<url><loc>https://www.noon.com/egypt-en/samsung-tv/N1/p/</loc></url></urlset>")
INDEX = ("<sitemapindex><sitemap><loc>https://www.noon.com/sitemap/sitemap-eg-pdp-0.xml</loc></sitemap>"
         "<sitemap><loc>https://www.noon.com/sitemap/sitemap-ae-pdp-0.xml</loc></sitemap></sitemapindex>")


def _build():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        assert request.headers["user-agent"].startswith("DealHunterBot/")
        return httpx.Response(200, text=INDEX if request.url.path.endswith("sitemap-index.xml") else SITEMAP)
    report = asyncio.run(noon_index.build(mk="EG", client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    return report, seen


def test_sitemap_read_skips_products_without_a_name():
    rows = noon_index.read_sitemap(SITEMAP)
    assert [r[1] for r in rows] == ["N70100001V", "N70100002V", "Z11111111111111111111Z", "N70100003V", "Z33333333333333333333Z", "Z44444444444444444444Z", "N1"]
    assert rows[0] == ("samsung", "N70100001V", "samsung-galaxy-a56-5g-dual-sim-awesome-graphite-8gb-ram-256gb", "1700000000")
    assert rows[-1][3] == ""  # no picture listed


def test_build_reads_only_the_markets_files_and_replaces_them():
    report, seen = _build()
    assert report["products"] == 7 and report["files"] == {0: 7}
    assert seen[-1].endswith("/sitemap-eg-pdp-0.xml") and not any("ae-pdp" in u for u in seen)
    _build()  # next week's run puts the file's products in place of the old ones, not next to them
    assert db.noon_count("eg") == 7


def test_links_fit_the_request_and_leave_out_accessories():
    _build()
    got = noon_index.links({"brand": "Samsung", "kind": "smartphone", "model": "Galaxy A56", "size": "256GB"}, mk="eg")
    # noon's own catalogue product first, then a seller's listing found by the product line; never the refurbished one
    assert [g["url"].split("/")[-3] for g in got] == ["N70100001V", "Z44444444444444444444Z"]
    assert got[0]["title"].startswith("Samsung Galaxy A56 5G") and "price" not in got[0]
    assert got[0]["image"] == "https://f.nooncdn.com/p/v1700000000/N70100001V_1.jpg"
    assert got[0]["go"] == "/go?src=noon&u=" + quote(got[0]["url"], safe="")
    both = noon_index.links({"brand": "Samsung", "kind": "smartphone", "model": "Galaxy A56"}, mk="eg")
    assert len(both) == 3  # the colours, never the case
    case = noon_index.links({"brand": "Samsung", "kind": "phone case", "model": "Galaxy A56"}, mk="eg")
    assert any("case" in g["url"] for g in case)
    assert noon_index.links({"brand": "Samsung", "model": "Galaxy A56"}, mk="EG") == both  # the site's market code
    assert noon_index.links({"kind": "smartphone"}, mk="eg") == []  # no brand: too vague to point anywhere
    assert noon_index.links({"brand": "Samsung", "model": "A56"}, mk="sa") == []  # no index for that market yet


def test_go_opens_only_noon_products_from_the_index(monkeypatch):
    from app import main
    _build()
    c = TestClient(main.app)
    good = "https://www.noon.com/egypt-ar/samsung-galaxy-a36-5g-dual-sim-8gb-ram-256gb/N70100003V/p/"
    r = c.get("/go", params={"u": good, "src": "noon"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith(good)
    made_up = "https://www.noon.com/egypt-ar/samsung-galaxy-a36-5g-dual-sim-8gb-ram-256gb/N99999999V/p/"
    r = c.get("/go", params={"u": made_up, "src": "noon"}, follow_redirects=False)
    assert r.status_code == 200 and "مش منتج احنا عرضناه" in r.text


def test_index_endpoint_needs_the_cron_secret(monkeypatch):
    from app import main
    monkeypatch.setenv("CRON_SECRET", "s3cret")
    assert TestClient(main.app).post("/api/cron/noon-index").status_code == 403


WRONG = ("<?xml version='1.0' encoding='utf-8'?><urlset>" +
         _url("lenovo-ideapad-slim-3-15iau7-laptop-intel-core-i3-1215u-8gb-ram-256gb-ssd", "N80000001V") +
         _url("lenovo-ideapad-slim-3-15iah8-laptop-intel-core-i5-12450h-8gb-ram-512gb-ssd", "N80000002V") +
         _url("lenovo-ideapad-slim-3-laptop-15-6-inch-fhd-8gb-ram-512gb", "N80000003V") +
         _url("dior-sauvage-after-shave-balm-100ml", "N80000004V") +
         _url("dior-sauvage-eau-de-parfum-for-men-100ml", "N80000005V") +
         _url("dior-sauvage-eau-de-toilette-tester-100ml", "Z80000006V") +
         _url("12-12-realme-12-pro-plus-realme-12-pro", "Z80000007V") +
         _url("realme-12-pro-plus-5g-dual-sim-12gb-ram-512gb-blue", "N80000008V") +
         _url("realme-12-pro-5g-dual-sim-8gb-ram-256gb-beige", "N80000009V") +
         "</urlset>")


def _build_wrong():
    def handler(request):
        return httpx.Response(200, text=INDEX if request.url.path.endswith("sitemap-index.xml") else WRONG)
    asyncio.run(noon_index.build(mk="EG", client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))


def _skus(got):
    return [g["url"].split("/")[-3] for g in got]


def test_links_keep_the_chip_the_shopper_asked_for():
    """Live 2026-11-28: an IdeaPad Slim 3 i5 search showed i3 laptops on noon."""
    _build_wrong()
    got = noon_index.links({"brand": "Lenovo", "kind": "laptop", "model": "IdeaPad Slim 3"}, mk="eg",
                           request="لابتوب لينوفو ايدياباد سليم 3 i5")
    assert _skus(got) == ["N80000002V"]  # never the i3 one, nor the one whose name doesn't say its chip
    every = noon_index.links({"brand": "Lenovo", "kind": "laptop", "model": "IdeaPad Slim 3"}, mk="eg",
                             request="لابتوب لينوفو ايدياباد سليم 3")
    assert len(every) == 3  # no chip asked: all of them


def test_links_for_a_perfume_never_show_an_after_shave_or_a_tester():
    """Live 2026-11-28: a Dior Sauvage 100 ml search showed "After Shave Balm"."""
    _build_wrong()
    got = noon_index.links({"brand": "Dior", "kind": "perfume", "model": "Sauvage", "size": "100 ml"}, mk="eg",
                           request="برفان ديور سوفاج 100 مل")
    assert _skus(got) == ["N80000005V"]


def test_links_show_tidy_names_and_the_right_variant():
    """Live 2026-11-28: "12 12 Realme 12 Pro Plus Realme 12 Pro" shown as a noon name."""
    _build_wrong()
    got = noon_index.links({"brand": "Realme", "kind": "smartphone", "model": "12 Pro Plus"}, mk="eg",
                           request="ريلمي 12 برو بلس")
    assert _skus(got)[0] == "N80000008V" and "N80000009V" not in _skus(got)  # never the plain 12 Pro
    assert all("12 12" not in g["title"] and g["title"].count("Realme") == 1 for g in got)
    assert noon_index.title("12-12-realme-12-pro-plus-realme-12-pro", "realme") == "Realme 12 Pro Plus"


def test_a_storage_number_is_not_read_as_a_model_number():
    from app.query import english_words, why_not
    eng = english_words("Apple iPhone 16 Pro 256GB smartphone ايفون 16 برو 256")
    assert why_not("apple iphone 16 pro 256gb desert titanium", eng) is None
    assert why_not("apple iphone 16 pro max 256gb", eng) == "model"


def test_noon_links_are_off_unless_switched_on(monkeypatch):
    """noon's support said reading its sitemaps breaks its terms (2026-12-21): off by default, nothing fetched."""
    _build()
    product = {"brand": "Samsung", "kind": "smartphone", "model": "Galaxy A56"}
    assert noon_index.links(product, mk="eg")
    monkeypatch.delenv("NOON_LINKS")

    def handler(request):
        raise AssertionError("noon must not be read while switched off")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert noon_index.links(product, mk="eg") == []
    assert "skipped" in asyncio.run(noon_index.build(mk="EG", client=client))
    assert "skipped" in asyncio.run(noon_index.probe())
