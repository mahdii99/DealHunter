"""A pizza search on Monday 2026-12-28: "Sunday Offer" came first with no word on the day, and "ايه في نطاق بتاعي" was
answered as if we knew where the shopper is."""
from datetime import datetime

import pytest

from app import agent
from app.models import Product


@pytest.mark.parametrize("title,days", [
    ("Roma Pizza Sunday Offer – Medium Pizza + V-Cola", [6]), ("عرض يوم الأحد", [6]), ("عروض الجمعة", [4]),
    ("Roma Black Friday offer", []), ("Cyber Monday Deals", []), ("Sunday Riley Good Genes", []), ("Special One", []),
    ("حذاء الاحد الرياضي", [])])
def test_offer_days(title, days):
    assert agent._offer_days(title) == days


@pytest.mark.parametrize("day,noted", [(28, True), (27, False)])  # Monday, Sunday
def test_another_days_offer_says_so(monkeypatch, day, noted):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, day, 21, 44, tzinfo=tz)

    monkeypatch.setattr(agent, "datetime", Clock)
    p = Product("roma", "Sunday Offer", 185, "https://r.example/x", note="سعر معقول")
    agent._flag_other_day([p]); agent._flag_other_day([p])
    assert ("باسم يوم الأحد" in p.note) is noted and p.note.count("باسم يوم") == noted and "سعر معقول" in p.note


@pytest.mark.parametrize("text,near", [
    ("ايه في نطاق بتاعي كمطاعم عمالين عروض حلوه", True), ("مطاعم قريبة مني", True), ("pizza near me", True),
    ("بيتزا في المعادي", False), ("تلاجة قريبة من 10000", False), ("عايز نطاق عريض راوتر", False)])
def test_near_me(text, near):
    assert bool(agent._NEAR_ME.search(text)) is near
