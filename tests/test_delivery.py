"""An offer's delivery as its store page writes it (app/delivery.py)."""
import datetime as dt
import time

from app import agent, db, delivery, main, pages

DAY = dt.date(2026, 12, 23)
JUMIA = ('<title>Free Returns - Cash on Delivery</title><div>Pickup Station: Ready for pickup between <em>26 December</em></div>'
         '<div>Delivery Fees <em>EGP 30.00</em></div><div>Ready for delivery between <em>27 December</em> and '
         '<em>28 December</em> if you place your order within the next 16hrs</div>'
         '<script>x="products will be delivered within 1-3 business days"</script>')
RAYA = ('<span>Delivery Time Inside Cairo &amp; Giza</span><span>Next Day</span><span>Delivery Time Outside Cairo &amp; Giza'
        '</span><span>5 - 7 Business Days</span><span>Cash On Delivery</span>')
LOCAL = '<p>التوصيل لحد باب البيت خلال <b>3 إلى 5 أيام</b> لكل المحافظات</p><b>الدفع عند الاستلام</b>'


def test_reads_what_the_page_writes():
    got = delivery.read(JUMIA, DAY)
    assert got == {"fee": 30.0, "dates": ["2026-12-27", "2026-12-28"]}  # (cash on delivery only in the page's title)
    assert delivery.text(got) == "يوصل بين 27 و28 ديسمبر · رسوم التوصيل 30 ج.م وبتختلف حسب العنوان"
    got = delivery.read("<b>Free delivery</b><div>Ready for delivery on <em>24 December</em> if you order</div>", DAY)
    assert delivery.text(got) == "يوصل 24 ديسمبر · توصيل مجاني لبعض العناوين"
    got = delivery.read(RAYA, DAY)
    assert got == {"cairo": [1, 1], "outside": [5, 7], "cod": True}
    assert delivery.text(got, True) == "Delivery: Cairo & Giza next day, elsewhere 5-7 days · cash on delivery"
    assert delivery.read(LOCAL, DAY) == {"days": [3, 5], "cod": True}
    assert delivery.read("<label>Estimated Delivery:</label> <span>Dec 28 - Jan 01</span>", DAY)["dates"] == ["2026-12-28", "2027-01-01"]


def test_says_nothing_it_did_not_read():
    for html in ("", '{"cash_on_delivery":"Cash on delivery","title":"Delivery fee"}', "<p>Fast delivery all over Egypt</p>",
                 "<p>الشحن USB-C بقدرة 15 وات</p>", "<p>Ready for delivery between 1 March and 3 March</p>",
                 "<script>delivered within 1-3 business days</script>"):
        assert delivery.read(html, DAY) == {}, html
    assert delivery.text({}) == "" and delivery.text(None) == ""


def test_kept_with_the_offer_and_shown(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app import llm
    monkeypatch.setattr(agent, "_DELIVERY_KEPT", agent.OrderedDict())
    url = "https://www.rayashop.com/en/a17"
    agent._delivery_on_page(url, RAYA)
    offer = pages._offer(agent.Product(store="Raya Shop", title="Galaxy A17 128GB", price=9000, url=url), time.time())
    assert offer["delivery"]["cod"]
    agent._delivery_on_page(url, "<p>nothing now</p>")
    assert agent.delivery_of(url) == {}  # a page that no longer says it
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.save_product_page("a17", "EG", "Samsung Galaxy A17 128GB", "phones", "Samsung", [url], [offer], time.time())
    c = TestClient(main.app, base_url="https://example.test")
    assert "القاهرة والجيزة تاني يوم" in c.get("/p/a17").text and "cash on delivery" in c.get("/en/p/a17").text
    assert "الدفع عند الاستلام" in c.get("/api/products/a17").json()["offers"][0]["delivery"]


def test_a_shopify_shops_days_come_from_two_of_its_pages(monkeypatch):
    import asyncio
    monkeypatch.setattr(agent, "_SHOP_DELIVERY", {})
    monkeypatch.setattr(agent, "_DELIVERY_KEPT", agent.OrderedDict())

    async def allowed(client, url):
        return True
    monkeypatch.setattr(agent.fetchers, "robots_allows", allowed)
    opened = []

    class Client:
        async def get(self, url, **kw):
            opened.append(url)
            days = "2 - 9 days" if "odd" in url else "3 - 5 days"
            return type("R", (), {"status_code": 200, "text": f"<b>Delivery Time</b> <i>{days}</i>"})()

    async def sample(*urls):
        for u in urls:
            await agent._sample_shop_delivery(Client(), asyncio.Semaphore(2), u)
    asyncio.run(sample("https://shop.eg/products/a"))
    assert agent.delivery_of("https://shop.eg/products/c") == {}  # one page isn't the shop
    asyncio.run(sample("https://shop.eg/products/b", "https://shop.eg/products/c"))
    assert agent.delivery_of("https://shop.eg/products/c") == {"days": [3, 5]} and len(opened) == 2
    asyncio.run(sample("https://other.eg/products/a", "https://other.eg/products/odd"))
    assert agent.delivery_of("https://other.eg/products/a") == {}  # they differ: it's per product
    monkeypatch.setattr(agent, "_shop_day", lambda: "2030-01-01")
    assert agent.delivery_of("https://shop.eg/products/c") == {}  # yesterday's days aren't today's
