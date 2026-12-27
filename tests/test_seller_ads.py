"""A seller's ad on a buy-and-sell site is not a shop's offer (live 2026-12-27: a 9-month-old ad for a used iPhone XS
Max shown as "in stock, checked", with nothing saying it was used or a private seller's)."""
import asyncio
import datetime as dt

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
