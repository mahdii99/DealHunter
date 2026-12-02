"""Popular models with thin answers (live 2026-12-02: Realme 12 Pro+ 0 results, iPhone 16 Pro 1, Toshiba washer 10 kg
2): a phone line named by its number alone counts as a named model, so the same brand's other models are offered,
checked and marked as alternatives, under one to three exact offers too; and an Arabic comma after a brand word no
longer hides that brand from the no-model checks."""
import asyncio

from app import agent
from app.models import Product
from app.query import english_words, named_model, other_variant, why_not

REALME = english_words("ريلمي 12 برو بلس")
IPHONE = english_words("ايفون 16 برو 256")


def _p(title, price, store="B.TECH", url=None):
    return Product(store=store, title=title, price=price, url=url or f"https://btech.com/en/p/{price}", trusted=True)


def test_arabic_comma_after_the_brand_still_names_it():
    washer = english_words("غسالة توشيبا 10 كيلو فول اتوماتيك")
    assert why_not("غسالة ملابس فوق اتوماتيك توشيبا، تحميل علوي، 10 كجم، أبيض، A", washer) is None
    assert why_not("غسالة ملابس فوق اتوماتيك توشيبا، تحميل علوي، 8 كجم، أبيض", washer) == "size"
    assert why_not("ثلاجة شارب، 16 قدم", english_words("ثلاجة شارب 16 قدم")) is None
    assert why_not("سامسونج جالاكسي A56، 256 جيجا", english_words("سامسونج A56 256")) is None


def test_a_phone_lines_number_is_a_named_model():
    assert named_model(REALME) and named_model(IPHONE)
    assert named_model(english_words("شاومي ريدمي نوت 13"))
    assert not named_model(english_words("شاشة سامسونج 55"))  # a size
    assert not named_model(english_words("ثلاجة توشيبا 16 قدم"))
    assert not named_model(english_words("كوتشي نايكي مقاس 46"))
    assert other_variant("Realme 15T 256GB 12GB", REALME, codes_only=True)
    assert other_variant("Realme 12 Pro 5G", REALME, codes_only=True)  # the plain Pro is another model
    assert not other_variant("Realme 12 Pro+ 5G 512GB", REALME, codes_only=True)
    assert not other_variant("Apple iPhone 16 Pro ,256 GB ,8 GB ,5G", IPHONE, codes_only=True)
    assert other_variant("Apple iPhone 16 Pro Max 256GB", IPHONE, codes_only=True)


def test_arabic_titles_write_the_variant_in_arabic():
    assert not other_variant("ابل ايفون 16 برو ، سعة 256 جيجا بايت", IPHONE, codes_only=True)
    assert other_variant("ابل ايفون 16 برو ماكس ، سعة 256 جيجا بايت", IPHONE, codes_only=True)


def test_galaxy_number_read_without_its_letter():
    s24 = english_words("جالاكسي اس 24 الترا")
    assert not other_variant("Samsung Galaxy S24 Ultra 512GB", s24, codes_only=True)
    assert other_variant("Samsung Galaxy S25 Ultra 512GB", s24, codes_only=True)


def test_thin_answer_gets_the_brands_other_models_from_this_search(monkeypatch):
    exact = _p("Apple iPhone 16 Pro 256GB", 63899)
    max_ = _p("Apple iPhone 16 Pro Max 256GB", 74999)
    seventeen = _p("Apple iPhone 17 Pro 256GB", 79999, url="https://www.amazon.eg/dp/B0X")
    unknown = _p("Apple iPhone 15 Pro 256GB", 40000, url="https://random-shop.example/p/1")
    unknown.trusted = False
    other_brand = _p("Samsung Galaxy S25 Ultra", 60000)
    monkeypatch.setattr(agent, "_shelf_offers", lambda raw, request, exact=True: [max_])

    async def checked(picks, options="", **kw):
        return list(picks), [], 0
    monkeypatch.setattr(agent, "checked_only", checked)
    got = asyncio.run(agent._other_models_instead("ايفون 16 برو 256", "ايفون 16 برو 256", None, None,
                                                  found=[exact, seventeen, unknown, other_brand], have=[exact], most=4))
    assert got == [max_, seventeen]  # the nearest price to the model's own offer first
    assert all(p.alternative and p.other_model for p in got)
    assert "بدائل" in agent._honest_summary("", [exact] + got)


def test_our_price_list_offers_the_brands_nearest_models_for_a_numbered_line():
    from app import db
    db.save_catalog([{"url": f"https://www.jumia.com.eg/realme-{i}.html", "store": "Jumia", "title": t, "price": p}
                     for i, (t, p) in enumerate([("Realme 15 Pro 5G 256GB 12GB", 28999), ("Realme C75 128GB", 7999),
                                                 ("Realme 16 Pro+ 5G 512GB", 34999),
                                                 ("Xiaomi Redmi Note 15 Pro 256GB", 20999)])], "EG", "phones")
    got = agent._shelf_offers("ريلمي 12 برو بلس", "ريلمي 12 برو بلس", exact=False)
    titles = [p.title for p in got]
    assert "Xiaomi Redmi Note 15 Pro 256GB" not in titles
    assert {"Realme 15 Pro 5G 256GB 12GB", "Realme 16 Pro+ 5G 512GB", "Realme C75 128GB"} <= set(titles)
    assert agent._shelf_offers("شاشة سامسونج 55", "شاشة سامسونج 55", exact=False) == []
