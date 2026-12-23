"""Brand pictures that stayed blank (mahdy, 2026-12-23): the free resizer sometimes takes 20 s or more and never
fails, so the card waited on it with nothing shown. Now the shop's own picture comes next, straight from the shop,
and the page moves on when the resizer hasn't answered in a few seconds; products with no picture come last."""
import re
import time
from pathlib import Path

import pytest

from app import brands, db, llm, main

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield
    db.close()


def test_a_resized_picture_falls_back_to_the_shops_own_then_our_copy():
    shop = "https://ezz-eg.com/assets/products/sweatpants/black1.jpeg"
    html = main._pic(brands.small_image(shop), "", "👕")
    alts = re.search(r'data-alt="([^"]*)"', html).group(1).split(" ")
    assert 'src="https://wsrv.nl/?url=' in html and 'data-slow="1"' in html
    assert alts[0] == shop  # straight from the shop: not through our server (small monthly bandwidth)
    assert alts[1] == "/img?u=https%3A%2F%2Fezz-eg.com%2Fassets%2Fproducts%2Fsweatpants%2Fblack1.jpeg"
    assert "wsrv" not in " ".join(alts)


def test_other_pictures_are_as_before():
    html = main._pic("https://cdn.shopify.com/s/files/1/x.jpg?width=480", "", "👕")
    assert "data-slow" not in html and 'data-alt="/img?u=' in html
    assert "PIC_WAIT" in main.PIC_JS and "img[data-slow]" in main.PIC_JS


def test_products_without_a_picture_come_last():
    now = time.time()
    rows = [{"url": f"https://b{i}.com/p", "domain": f"b{i}.com", "title": f"Hoodie {i}", "kind": "hoodie",
             "gender": "", "season": "", "price": 500.0, "old_price": None, "image": "" if i == 0 else f"https://b{i}.com/a.jpg",
             "sizes": "|M|", "all_sizes": "|M|", "seen_at": now + (10 if i == 0 else 0)} for i in range(3)]
    for r in rows:
        db.brand_products_save(r["domain"], [r], now - 1)
    got = db.brand_products_find(now - 100)
    assert [r["url"] for r in got][-1] == "https://b0.com/p"


def test_the_app_moves_on_from_a_slow_resizer_too():
    tab = (ROOT / "mobile/lib/screens/brands.dart").read_text(encoding="utf-8")
    assert "Timer(_wait, _next)" in tab and "[u, shop, imgUrl(shop)]" in tab
