"""Shoppers' searches of 2026-12-29: one dishwasher for "غسالة اطباق", cables first for "شاحن", and price warnings
between two models of one speaker line."""
import pytest

from app import agent, query
from app.models import Product


def test_a_dishwasher_is_never_searched_as_a_washer():
    plan = {"action": "search", "queries": ["automatic washing machine"], "web_queries": ["غسالة"],
            "requirements": ["7 kg"], "product": {"kind": "washing machine", "brand": None}}
    agent.keep_kind(plan, "غسالة اطباق")
    assert plan["queries"] == ["dishwasher"] and plan["product"]["kind"] == "dishwasher"
    assert plan["web_queries"][0] == "غسالة اطباق" and plan["requirements"] == []


@pytest.mark.parametrize("said,kind,queries", [
    ("غسالة اطباق", "dishwasher", ["dishwasher"]), ("منظف غسالة", "cleaner", ["washing machine cleaner"]),
    ("أرخص شوية", "washing machine", ["washing machine"]), ("ايفون 15", "phone", ["iphone 15"])])
def test_the_planners_kind_stays_when_it_agrees(said, kind, queries):
    plan = {"action": "search", "queries": list(queries), "web_queries": ["x"], "product": {"kind": kind}}
    agent.keep_kind(plan, said)
    assert plan["queries"] == queries and plan["web_queries"] == ["x"]


@pytest.mark.parametrize("title,cable", [
    ("Vidvie VIDVIE-VI-C510 Fast Charging Cable Micro USB Android Charger Data Sync", True),
    ("BUKU USB Type C Fast Charging Data Cable Six Amp", True), ("كابل شحن تايب سي", True),
    ("BUDDY BUL31 2.4A Wall Charger Dual Port with Micro-USB Cable", False),
    ("LDNIO A1206C 27W USB-C PD Fast Charger with USB-C to USB-C Cable", False),
    ("USB-C Cable with 20W Wall Charger", False), ("شاحن سامسونج 25 وات مع كابل", False)])
def test_only_a_cable(title, cable):
    assert bool(query.only_a_cable(title, "شاحن")) is cable
    assert query.only_a_cable(title, "كابل شحن") is None and query.only_a_cable(title, "ايفون 15") is None


def test_chargers_come_before_cables():
    cable = Product("Jumia", "Vidvie Fast Charging Cable Micro USB", 79, "https://j.example/1")
    charger = Product("Amazon", "45W GaN Wall Charger", 199, "https://a.example/2")
    picks = agent._label_other_models([cable, charger], "شاحن")
    assert cable.variant == query.CABLE_LABEL and agent._fit_order(picks)[0] is charger


def test_two_models_of_a_line_arent_priced_against_each_other():
    prices = [("Oraimo SpaceBox OBS‑382 Portable", 986.95), ("SpaceBox | OBS-382 - اسود", 1099), ("SpaceBox OBS_382", 1195),
              ("SpaceBox Active OBS-680-BK", 1791), ("SpaceBox Active - OBS-680", 2500), ("SpaceBox Active OBS-680", 2828)]
    picks = [Product("s", t, p, f"https://s.example/{i}") for i, (t, p) in enumerate(prices)]
    agent._flag_price_outliers(picks)
    assert not any(p.suspect or p.note for p in picks)
