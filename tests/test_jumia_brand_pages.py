"""Jumia's phone brand pages are read too (live 2026-12-25: iPhone 17 Pro Max 256GB from seller 2B at 89,899 was on
Apple's page 2, past the 8 phone pages we read, so our page said 93,300 was the cheapest checked price)."""
import json

from app import catalog, pages


def test_jumia_phones_read_each_big_brand_page_page_by_page():
    addrs = catalog.CATEGORIES["phones"]["stores"]["jumia.com.eg"]
    assert "https://www.jumia.com.eg/mobile-phones/?page={n}" in addrs
    brands = [a for a in addrs if a.startswith("https://www.jumia.com.eg/mobile-phones/") and a.count("/") == 5]
    assert any("/apple/" in a for a in brands) and all(a.endswith("?page={n}") for a in brands)
    assert all("sort=" not in a and "/catalog/" not in a for a in addrs)  # closed to crawlers in its robots.txt


def test_a_seller_listing_without_colour_joins_the_same_product_page():
    titles = ["Apple iPhone 17 Pro Max - 256GB - 6.9 Super Retina XDR OLED 120Hz - A19 Pro - 48MP Pro Fusion Triple Camera - 5G",
              "Apple iPhone 17 Pro Max 256GB Cosmic Orange"]
    rows = [{"url": f"https://www.jumia.com.eg/{i}", "store": "Jumia", "title": t, "price": p, "category": "phones",
             "attrs": json.dumps(catalog.guess_attrs(t, "phones"))} for i, (t, p) in enumerate(zip(titles, (89899, 93300)))]
    got = pages.groups(rows)
    assert len(got) == 1 and got[0]["slug"] == "apple-iphone-17-pro-max-256gb"
    assert [r["price"] for r in got[0]["rows"]] == [89899, 93300]
