"""mahdy 2026-12-23: the comparison under "أحسن موبايل من 20 لـ 40 ألف" said "very strong for games" from a model's
memory. The specs now come from the stores' pages, read with no LLM, and order the models too."""
import asyncio
import json

from app import agent, devicespecs
from app.models import Product

# what the pages really wrote on 2026-12-23
BTECH = ("Display: 6.83-inch 1.5K AMOLED - Up to 120Hz refresh rate - 3200 nits peak brightness Processor: MediaTek "
         "Dimensity 7400-Ultra 4nm, Octa-core Rear Camera: -200MP HPE sensor, 1/1.4\" sensor size -8MP ultra-wide camera "
         "Front Camera: 20MP Battery Capacity: 6580mAh, 45W turbo charging")
KIMO = ("Display Type: OLED, 1B Colors, 120Hz, 2160Hz PWM Size: 6.84 inches Camera Main Camera: 50 MP, f/1.9, 1/1.56\" "
        "Selfie Camera: 8 MP CPU: Huawei Kirin 8000 Octa-Core Battery Type: 8500mAh Charging: 40W Wired")
DREAM_AR = ("الشاشة شاشة AMOLED مقاس 6.59 بوصة ومعدل تحديث 120 هرتز البروسيسور معالج MediaTek Dimensity 8500 Ultra (4nm) "
            "الكاميرا الرئيسية كاميرا لايت فيوجن 800 بدقة 50 ميجابكسل الكاميرا الأماميه 32 ميجابكسل "
            "سعة البطارية ٦٥٠٠ مللي أمبير مع شحن فائق السرعة بقوة 67 واط")


def test_specs_read_from_store_words():
    assert devicespecs.read(BTECH) == {"chip": "Dimensity 7400 Ultra", "camera": 200, "battery": 6580, "charge": 45,
                                       "screen": 6.83, "hz": 120, "panel": "AMOLED"}
    got = devicespecs.read(KIMO)
    assert (got["chip"], got["camera"], got["battery"], got["charge"], got["hz"]) == ("Kirin 8000", 50, 8500, 40, 120)
    got = devicespecs.read(DREAM_AR)
    assert (got["chip"], got["camera"], got["battery"], got["charge"], got["screen"]) == \
        ("Dimensity 8500 Ultra", 50, 6500, 67, 6.59)


def test_nothing_is_guessed():
    assert devicespecs.read("Front Camera: 32 MP") == {}  # not the main camera
    # a gift's power bank is not the phone's battery
    assert "battery" not in devicespecs.read("Redmi Note 17 Pro + Buds 8 + power bank 10000 mAh 22.5W")
    # in the whole page's words (menus, other products) two chips with no label say nothing; a labelled one does
    menus = "Galaxy A56 Exynos 1580 phone, Poco X7 Dimensity 7300 phone"
    assert "chip" not in devicespecs.read("", lambda: menus)
    assert devicespecs.read("", lambda: menus + " Processor: Snapdragon 8s Gen 4")["chip"] == "Snapdragon 8s Gen 4"
    # the page's own words settle it: the rest of the page isn't read
    devicespecs.read(BTECH, lambda: 1 / 0)


def test_one_models_pages_fill_each_other():
    got = devicespecs.merged([{"chip": "Exynos 1580", "battery": 5000}, None, {"chip": "Exynos 1580", "charge": 45},
                              {"chip": "Exynos 1480"}])
    assert got == {"chip": "Exynos 1580", "battery": 5000, "charge": 45}


def P(price, title, rank):
    p = Product("B.TECH", title, price, f"https://btech.com/p/{price}")
    p.fit_rank = rank
    return p


def compare(monkeypatch, picks, specs, answer):
    asked = []

    async def fake(prompt, **kw):
        asked.append(prompt)
        return answer
    monkeypatch.setattr(agent.llm, "ask_json", fake)
    monkeypatch.setattr(agent.llm, "available", lambda: True)

    async def go():
        monkeypatch.setattr(agent, "_SPECS_KEPT", agent.OrderedDict(specs))
        return await agent.best_compare(picks, {"request": "أحسن موبايل"})
    return asyncio.run(go()), asked[0]


def test_table_and_order_use_the_pages_specs(monkeypatch):
    picks = [P(24769, "Xiaomi Redmi Note 15 Pro , 256 GB , 12 GB", 0), P(38800, "Xiaomi 17T 5G 12GB / 256GB", 1)]
    got, prompt = compare(monkeypatch, picks, {picks[0].url: devicespecs.read(BTECH), picks[1].url: devicespecs.read(DREAM_AR)},
                          {"order": [1, 2], "rows": [["المعالج", "صاروخ", "كويس"], ["مناسب لـ", "الألعاب", "التصوير"]],
                           "pick": "خد 17T لو بتلعب كتير"})
    assert "Dimensity 8500 Ultra" in prompt and "6580 mAh" in prompt
    rows = {r[0]: r[1:] for r in got["rows"]}
    assert rows["المعالج"] == ["Dimensity 8500 Ultra", "Dimensity 7400 Ultra"]  # the pages', in the order
    assert rows["الكاميرا الأساسية"] == ["50 ميجابكسل", "200 ميجابكسل"]
    assert rows["البطارية والشحن"][0] == "6500 مللي أمبير، شحن 67 وات"
    assert rows["مناسب لـ"] == ["الألعاب", "التصوير"] and got["from_pages"] and "17T" in got["pick"]
    assert len(rows) == 6


def test_no_specs_on_the_pages_keeps_the_models_rows(monkeypatch):
    picks = [P(100, "Fridge A10", 0), P(200, "Fridge B20", 1)]
    got, _ = compare(monkeypatch, picks, {p.url: {} for p in picks}, {"order": [1, 2], "rows": [["الحجم", "كبير", "صغير"]]})
    assert got["rows"] == [["الحجم", "كبير", "صغير"]] and not got["from_pages"]


def test_a_model_no_page_was_opened_for_gets_one(monkeypatch):
    picks = [P(24769, "Xiaomi Redmi Note 15 Pro", 0), P(38800, "Xiaomi 17T 5G", 1)]
    opened = []

    async def page(client, sem, url, *a, **kw):
        opened.append(url)
        return [], '<script type="application/ld+json">' + json.dumps({"description": KIMO}) + "</script>"
    monkeypatch.setattr(agent, "_fetch_page", page)
    got, _ = compare(monkeypatch, picks, {picks[0].url: devicespecs.read(BTECH)}, {"order": [2, 1], "rows": []})
    assert opened == [picks[1].url] and got["rows"][0] == ["المعالج", "Dimensity 7400 Ultra", "Kirin 8000"]


def test_pages_specs_are_kept_for_devices_only(monkeypatch):
    monkeypatch.setattr(agent, "_SPECS_KEPT", agent.OrderedDict())
    monkeypatch.setattr(agent, "SPECS_KEPT_MAX", 2)
    html = '<script type="application/ld+json">' + json.dumps({"description": BTECH}) + "</script>"
    agent._specs_on_page("https://x/shoe", "Nike shoes 43", html)
    assert not agent._SPECS_KEPT
    agent._specs_on_page("https://x/1", "Redmi Note 15 Pro 256 GB", html)
    agent._shop_specs("https://x/2", "Xiaomi 17T", json.dumps({"description": DREAM_AR + " رام 12 جيجا"}))
    assert agent._SPECS_KEPT["https://x/1"]["battery"] == 6580
    assert agent._SPECS_KEPT["https://x/2"]["chip"] == "Dimensity 8500 Ultra"
    agent._specs_on_page("https://x/3", "Redmi 8GB", html)
    assert list(agent._SPECS_KEPT) == ["https://x/2", "https://x/3"]  # the oldest goes


def test_models_busy_still_compares_with_one_card_each_first(monkeypatch):
    """Live 2026-12-23: the judge and the comparison got no model: ten Galaxy A56 cards first, no table."""
    picks = [P(26000, "Samsung Galaxy A56 8GB 256GB", 2), P(25500, "Samsung Galaxy A56 256GB 8GB", 3),
             P(23999, "Infinix Note 60 Pro 256GB 12GB", None), P(38800, "Xiaomi 17T 5G 12GB / 256GB", None)]
    picks[3].note = "كاميرا 64MP وشحن سريع"

    async def busy(prompt, **kw):
        raise TimeoutError
    monkeypatch.setattr(agent.llm, "ask_json", busy)
    monkeypatch.setattr(agent.llm, "available", lambda: True)
    monkeypatch.setattr(agent, "_SPECS_KEPT", agent.OrderedDict(
        {picks[0].url: {"chip": "Exynos 1580", "battery": 5000}, picks[2].url: {}, picks[3].url: devicespecs.read(DREAM_AR)}))
    got = asyncio.run(agent.best_compare(picks, {}))
    assert [p.price for p in agent._show_order(picks)] == [38800, 25500, 23999, 26000]
    assert got["rows"][0] == ["المعالج", "Dimensity 8500 Ultra", "Exynos 1580", "مش مكتوب"] and got["from_pages"]
    assert picks[3].note is None  # (its page says 50 MP)


def test_main_camera_is_not_the_ultrawide():
    """Live 2026-12-23: a Poco X7 Pro (50 + 8 MP) shown with an 8 MP main camera."""
    assert devicespecs.read("50MP main camera with OIS + 8MP ultrawide; 20MP selfie camera")["camera"] == 50
    assert devicespecs.read("Rear cameras 50MP OIS + 8MP ultrawide Front camera 20MP")["camera"] == 50
    assert "camera" not in devicespecs.read("20MP front camera, rear camera 8MP ultrawide")


def test_price_pages_fill_a_thin_best_answer():
    picks = [P(38800, "Xiaomi 17T 5G 12GB / 256GB", 0), P(22499, "Xiaomi Poco X7 Pro 5G", 1)]
    shelf = [P(39000 - i, f"{b} 256GB", None) for i, b in enumerate(
        ("Xiaomi 17T Black", "Samsung Galaxy A57", "Oppo Reno16F", "Samsung Galaxy A56", "Honor X9d", "Tecno Z50"))]
    add = agent._more_models(picks, shelf, {})
    assert [p.title.split(" 256")[0] for p in add] == ["Samsung Galaxy A57", "Oppo Reno16F", "Samsung Galaxy A56", "Honor X9d"]
