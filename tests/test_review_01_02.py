"""Found in the daily review of 2027-01-01's customer searches."""
import pytest

from app import agent
from app.query import english_words, narrower_kind, other_variant

NEO = "Laptop Apple MacBook Neo - A18 Pro chip with 6-core CPU and 5-core GPU - 8GB - 512GB SSD - 13\" - Citrus"


@pytest.mark.parametrize("request_, title, other", [
    ("Macbook air m5", NEO, True),
    ("Macbook air m5", "ابل ماك بوك نيو 13 بوصة A18 Pro، 5-core GPU", True),
    ("Macbook air m5", "Apple MacBook Pro 14 M5 chip 16GB 512GB", True),
    ("Macbook air m5", "13-inch MacBook Air: Apple M5 chip with 10-core CPU and 8-core GPU", False),
    ("ماك بوك اير m5", "Apple MacBook Air M5 - 512GB - 16GB Ram", False),
    ("Macbook air m5", "Apple New 2026 MacBook Air Laptop, Apple M5 Air Chip with 8-Core", False),
    ("Macbook air m5", "Apple MacBook 14 M5 Pro chip", True),
    ("macbook pro m4", "Apple MacBook Neo A18 Pro chip", True),
    ("macbook air", "Apple MacBook Pro 14", True),
    ("ipad air", "Apple iPad 11-inch Air M3 128GB", False),
    ("ipad air", "Apple iPad 10th Gen 64GB", True),
    ("macbook", NEO, False),
    ("samsung galaxy a15", "سامسونج جالاكسي ايه 15 ثنائي الشريحة", False),  # (its number alone, in Arabic)
])
def test_a_line_s_other_model_is_told_apart(request_, title, other):
    assert other_variant(title, english_words(request_), codes_only=True) is other


def test_with_no_judge_only_the_model_asked_for_is_kept():
    neo, air = (agent.Product(store="s", title=t, price=1.0, url=f"https://s.eg/{i}")
                for i, t in enumerate([NEO, "Apple MacBook Air 13 M5 10C CPU 8C GPU / 16GB / 512GB"]))
    assert [agent._matches_request(p, "macbook air m5") for p in (neo, air)] == [False, True]
    agent._label_other_models([neo, air], "Macbook air m5")
    assert neo.other_model and not air.other_model


def test_a_coffee_whisk_is_not_a_plain_blender():
    label = narrower_kind("GENERIC Home Coffee Blender RT-209 - Blue", "خلاط كهربائي")
    assert label and not narrower_kind("Tornado Blender 500W with Coffee Grinder", "خلاط كهربائي")
    assert narrower_kind("Home Coffee Blender", "خلاط قهوة") is None


@pytest.mark.parametrize("ranks", [(0, 1), (None, None)])
def test_the_lead_names_the_first_card_not_a_narrower_kind_below_it(ranks):
    whisk = agent.Product(store="Kimo", title="Home Coffee Blender RT-209", price=349.0, url="https://s.eg/1")
    blender = agent.Product(store="Wazen", title="Fresh Blender 360W", price=935.0, url="https://s.eg/2")
    whisk.fit_rank, blender.fit_rank = ranks
    agent._label_other_models([whisk, blender], "خلاط كهربائي")
    assert agent._show_order([whisk, blender])[0] is blender
    lead = agent._honest_summary("", [whisk, blender])
    assert "935" in lead and "349" not in lead
