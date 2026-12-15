"""Own pages (about, contact, privacy) carry share tags with a picture."""
from fastapi.testclient import TestClient

from app import main


def test_own_pages_have_one_share_picture():
    client = TestClient(main.app)
    for path in ("/about", "/contact", "/privacy"):
        page = client.get(path).text
        assert page.count('property="og:image"') == 1, path
        assert 'property="og:title"' in page, path


def test_share_tags_keep_existing_picture():
    page = '<html><head><title>x</title><meta property="og:image" content="a.png"></head></html>'
    assert main._share_tags(page) == page


def test_asked_form_before_other_forms():
    """"كريم مرطب": the cream comes before cheaper lotions of the same brand (launch audit 2026-12-15)."""
    from app import agent
    from app.models import Product
    lotion = Product("Amazon.eg", "CeraVe Daily Moisturising Lotion 473ml", 600, "https://www.amazon.eg/dp/L1")
    cream = Product("Jumia", "CeraVe Moisturising Cream 454g", 764, "https://www.jumia.com.eg/c.html")
    shown = agent._ordered(agent._label_other_models([lotion, cream], "كريم مرطب سيرافي"))
    assert [p.title for p in shown] == [cream.title, lotion.title]
    assert lotion.variant == "لوشن" and cream.variant in ("", None)


def test_one_brand_only_for_open_requests():
    from app import agent
    from app.models import Product
    picks = [Product("Amazon.eg", "LATTAFA ASAD EDP 100ML", 1099, "https://www.amazon.eg/dp/A"),
             Product("Jumia", "Lattafa Khamrah EDP 100ml", 1400, "https://www.jumia.com.eg/k.html")]
    open_plan = {"product": {"kind": "perfume", "brand": None, "model": None}}
    assert agent._one_brand(picks, open_plan) == "lattafa"
    assert agent._one_brand(picks, {"product": {"kind": "perfume", "brand": "Lattafa"}}) == ""
    mixed = picks + [Product("Amazon.eg", "Armaf Club De Nuit Intense Man EDT", 1450, "https://www.amazon.eg/dp/C")]
    assert agent._one_brand(mixed, open_plan) == ""


def test_form_named_first_decides():
    from app.query import other_form
    assert other_form("CeraVe Body Lotion with Pump | Moisturising Body Cream", "كريم مرطب سيرافي") == "لوشن"
    assert other_form("CeraVe Moisturising Cream 454g, richer than a lotion", "كريم مرطب سيرافي") is None
