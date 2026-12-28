"""A seller's ad on a buy-and-sell site is not a shop's offer (live 2026-12-27: a 9-month-old ad for a used iPhone XS
Max shown as "in stock, checked", with nothing saying it was used or a private seller's)."""
import asyncio
import datetime as dt
import re

from app import ads, agent, extract, trust
from app.models import Product

TODAY = dt.date(2026, 12, 27)


def ad(posted: str, extra: str = "Report Ad Similar Ads") -> str:
    return ('<html><head><script type="application/ld+json">{"@type":"Product","name":"iPhone XS Max","offers":{"@type":'
            '"Offer","priceCurrency":"EGP","price":"11500","itemCondition":"https://schema.org/UsedCondition"}}</script>'
            f"</head><body><h1>iPhone XS Max</h1> 11,500 EGP {posted} Ads description {extra}</body></html>")


def test_ads_are_told_from_shops_by_what_the_page_says():
    assert ads.is_ad(ad("Published on 14 March 2026"))
    assert ads.is_ad("رقم الإعلان AD-1150 · اتنشر منذ شهر وصف البائع حالته نظيفة إعلانات شبهه")
    assert ads.is_ad("تفاصيل الإعلان تاريخ النشر ١٨ أكتوبر ٢٠٢٦ بائع خاص إعلانات مشابهة")
    assert not ads.is_ad("<body><h1>iPhone 17</h1> 60,000 EGP Add to cart Sponsored ad Similar products</body>")
    assert not ads.is_ad("شاهد إعلان المنتج الجديد أضف للسلة منتجات مشابهة")


def test_the_ads_age_is_read_however_it_is_written():
    for text, days in (("Published on 14 March 2026", 288), ("نُشر في ١٤ مارس ٢٠٢٦", 288), ("تاريخ النشر ١٨ أكتوبر ٢٠٢٦", 70),
                       ("اتنشر منذ شهر", 30), ("نشر منذ 3 أيام", 3), ("نشر منذ شهرين", 60), ("Posted 5 days ago", 5),
                       ("Posted on March 14, 2026", 288), ("تاريخ النشر 2026-12-20", 7), ("السعر 11,500", None)):
        assert ads.age_days(f"<body>{text}</body>", TODAY) == days, text


def check(page: str, monkeypatch) -> Product:
    url = "https://ads.example/en/ad/iphone-xs-max-35746026"

    async def fetch(client, sem, u, **k):
        return extract.extract_products(page, "ads.example", url), page
    monkeypatch.setattr(agent, "VERIFY_PICKS", True)
    monkeypatch.setattr(agent, "_fetch_page", fetch)
    monkeypatch.setattr(agent.shopify, "maybe", lambda u: False)
    p = Product(store="ads.example", title="iPhone XS Max", price=11500, url=url)
    asyncio.run(agent.checked_only([p], use_llm=False))
    return p


def test_an_old_ad_is_not_shown_and_a_new_one_says_what_it_is(monkeypatch):
    long_ago = dt.date.today() - dt.timedelta(days=200)
    assert check(ad(f"Published on {long_ago.day} {long_ago:%B %Y}"), monkeypatch).verified is False
    new = check(ad("Posted 5 days ago"), monkeypatch)
    assert new.verified and new.seller_ad and new.condition == "used" and agent.SELLER_AD_NOTE in new.note
    shop = check(ad("", extra=""), monkeypatch)
    assert shop.verified and not shop.seller_ad


def test_the_offers_own_condition_is_read():
    d = {"name": "iPhone XS Max", "offers": {"itemCondition": "https://schema.org/UsedCondition"}}
    assert extract._condition(d) == "used"
    d["offers"]["itemCondition"] = "https://schema.org/NewCondition"
    assert extract._condition(d) is None
    assert extract._condition(d | {"name": "iPhone XS Max مستعمل"}) == "used"


def test_a_price_guide_is_not_an_offer():
    assert not trust.is_shop_candidate("https://vatix.store/price-guide/816-iphone-xs-max")
    assert trust.is_shop_candidate("https://vatix.store/products/iphone-xs-max-23")


def test_the_summary_never_calls_an_ad_a_trusted_store():
    p = Product(store="ads.example", title="iPhone XS Max", price=12150, url="https://ads.example/1", verified=True,
                seller_ad=True, condition="used")
    got = agent._honest_summary("لقيت لك جهاز iPhone XS Max مستعمل من متاجر موثوقة. افحص البطارية بنفسك.", [p])
    assert "موثوقة" not in got and "الإعلان لسه ساري" in got and "البطارية" in got


USED = {"EG": [("https://used.example/search?q={q}", re.compile("")),
               ("https://apple-used.example/search?q={q}", re.compile("iphone|apple", re.I))]}


def test_used_sites_are_searched_only_for_a_used_device(monkeypatch):
    monkeypatch.setattr(agent, "USED_SEARCHES", USED)
    xs = {"request": "ايفون XS Max مستعمل", "product": {"brand": "Apple", "model": "iPhone XS Max", "kind": "smartphone"}}
    assert agent.used_searches(xs, "ايفون X Max") == ["https://used.example/search?q=iPhone+XS+Max",
                                                      "https://apple-used.example/search?q=iPhone+XS+Max"]
    s22 = {"request": "سامسونج S22 مستعمل", "product": {"brand": "Samsung", "model": "Galaxy S22", "kind": "smartphone"}}
    assert agent.used_searches(s22, "") == ["https://used.example/search?q=Samsung+Galaxy+S22"]
    assert agent.used_searches({**s22, "request": "سامسونج S22"}, "سامسونج S22") == []
    assert agent.used_searches({"request": "جراب ايفون XR مستعمل", "product": {"kind": "phone case"}}, "جراب ايفون XR مستعمل") == []
    assert agent.used_searches({"request": "كنبة مستعملة", "product": {"kind": "sofa"}}, "كنبة مستعملة") == []


def test_one_card_of_a_used_sites_search_is_read(monkeypatch):
    monkeypatch.setattr(agent, "USED_SEARCHES", USED)
    html = ('<body><div><a class="w-card" href="https://apple-used.example/listing/f1d56e44"><img alt="iPhone 13" src="/a.jpg">'
            '<span class="w-card-price">23,600 جنيه</span><span class="w-card-title">iPhone 13</span></a></div></body>')

    async def fetch(client, sem, u, **k):
        return [], html
    monkeypatch.setattr(agent, "_fetch_page", fetch)
    got, _ = asyncio.run(agent._store_search([], extra=["https://apple-used.example/search?q=iPhone+13"]))
    assert [(p.title, p.price) for p in got] == [("iPhone 13", 23600)]


def test_only_old_ads_found_says_so():
    old = {"store": "a", "title": "x", "url": "u", "old_ad": True}
    assert agent._unconfirmed_line([old]) == agent.OLD_ADS_ONLY
    assert "عرض واحد" in agent._unconfirmed_line([old, {"store": "b", "title": "y", "url": "v"}])


def test_a_shops_money_is_read_on_the_offers_page_when_its_home_names_none(monkeypatch):
    class Client:
        async def get(self, url, **kw):
            text = '"priceCurrency":"EGP"' if "/products/" in url else "<html>home</html>"
            return type("R", (), {"status_code": 200, "text": text})()

    async def allowed(client, url):
        return True
    monkeypatch.setattr(agent.fetchers, "robots_allows", allowed)
    agent._SHOP_CURRENCY.clear()
    assert asyncio.run(agent._foreign_shop(Client(), "https://used.example/products/a")) is None


def test_an_ad_at_a_joke_price_is_left_out():
    offers = [Product(store="a", title="S22 Ultra", price=x, url=f"https://a.example/{x}") for x in (19000, 22000, 23000, 111111)]
    assert [p.price for p in agent._without_joke_prices(offers)] == [19000, 22000, 23000]
    assert len(agent._without_joke_prices(offers[2:])) == 2  # (two say nothing about each other)


def test_no_warning_of_copies_over_offers_with_none():
    p = Product(store="Amazon.eg", title="Infinix NOTE 60 Pro", price=24800, url="https://www.amazon.eg/dp/B0A", verified=True)
    said = "الأسعار متقاربة. تجنب العروض المكتوب عليها كوبي."
    assert "كوبي" not in agent._honest_summary(said, [p]) and "متقاربة" in agent._honest_summary(said, [p])
    p.suspect = True
    assert "كوبي" in agent._honest_summary(said, [p])


def test_a_short_name_never_ends_on_a_preposition():
    assert agent._short_name("Philips ماكينة حلاقة ون بليد للوجه والجسم من فيليبس، موديل QP2824/10") == \
        "Philips ماكينة حلاقة ون بليد للوجه والجسم"
