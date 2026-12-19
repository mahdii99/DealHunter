"""Look-alike photos in the local brands (app/lookalike.py): product pictures get fingerprints on GitHub's machines,
a shopper's photo gets one on the server, the closest products are shown on /brands?look=..., and the chat's photo
search links to them for clothes. A fake picture model here: its fingerprint is the picture's average color."""
import asyncio
import base64
import io
import time

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import brands, db, llm, lookalike, main

RED, BLUE, DARK_RED = (220, 20, 20), (20, 20, 220), (170, 40, 40)


def _jpeg(color) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (300, 400), color).save(out, "JPEG")
    return out.getvalue()


class FakeModel:
    """A fingerprint from the picture's average color (spread over 512 numbers), so alike colors are close."""
    calls = 0

    def get_inputs(self):
        return [type("I", (), {"name": "pixel_values"})()]

    def run(self, _, feed):
        FakeModel.calls += 1
        x = feed["pixel_values"]
        assert x.shape[1:] == (3, 256, 256) and 0 <= x.min() and x.max() <= 1
        mean = x.mean(axis=(2, 3)) - 0.4  # (n, 3)
        return [np.tile(mean, (1, 171))[:, :512].astype(np.float32)]


@pytest.fixture(autouse=True)
def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(lookalike, "_session", lambda: FakeModel())
    monkeypatch.setattr(lookalike, "ENABLED", True)
    lookalike._index.update(at=0.0, urls=[], kinds=[], genders=[], mat=None)
    lookalike._tokens.clear()
    main._BRANDS_PAGE.clear()
    main._sent.clear()
    yield
    db.close()


def _products():
    now = time.time()
    db.brand_add("mavin-wear.com", "MavinWear", "active", "owner", "shopify")
    rows = [("red-jacket", "Red Jacket", "jacket", "women", 900, "|M|"), ("blue-hoodie", "Blue Hoodie", "hoodie", "men", 700, "|L|"),
            ("dark-red-hoodie", "Dark Red Hoodie", "hoodie", "women", 800, "|M|")]
    db.brand_products_save("mavin-wear.com", [
        {"url": f"https://mavin-wear.com/products/{h}", "domain": "mavin-wear.com", "title": t, "kind": k, "gender": g,
         "price": p, "old_price": None, "image": f"https://cdn.shopify.com/{h}.jpg", "sizes": z, "all_sizes": z,
         "seen_at": now} for h, t, k, g, p, z in rows], now - 1)


def _fingerprint_all():
    pics = {"red-jacket": RED, "blue-hoodie": BLUE, "dark-red-hoodie": DARK_RED}

    def shop(req: httpx.Request):
        assert req.url.params.get("width") == "320"  # the small picture, not the full one
        name = req.url.path.strip("/").removesuffix(".jpg")
        return httpx.Response(200, content=_jpeg(pics[name])) if name in pics else httpx.Response(404)
    return asyncio.run(brands.make_looks(client=httpx.AsyncClient(transport=httpx.MockTransport(shop))))


def test_fingerprints_are_made_once_per_picture_and_packed_small():
    _products()
    assert _fingerprint_all() == {"todo": 3, "made": 3, "unreadable": 0, "removed": 0}
    rows = db.brand_looks_current(brands.shown_since())
    assert len(rows) == 3 and all(len(r[1]) == 684 for r in rows)
    v = lookalike.unpack(rows[0][1])
    assert v.dtype == np.int8 and v.shape == (512,)
    assert db.brand_looks_missing(brands.shown_since(), 10) == []  # nothing to do the next run
    assert _fingerprint_all()["todo"] == 0


def test_fingerprints_of_gone_products_removed_and_a_failed_cleanup_keeps_the_run(monkeypatch):
    _products()
    _fingerprint_all()
    url = db.brand_looks_current(brands.shown_since())[0][0]
    db._db.run("DELETE FROM brand_products WHERE url = ?", (url,))
    assert db.brand_looks_clean() == 1
    assert url not in {r[0] for r in db.brand_looks_current(0)}

    def slow():
        raise RuntimeError("canceling statement due to statement timeout")
    monkeypatch.setattr(db, "brand_looks_clean", slow)
    assert _fingerprint_all()["removed"] == -1  # the fingerprints made are kept, the job doesn't fail


def test_closest_products_first_with_kind_and_gender_nudges(monkeypatch):
    _products()
    _fingerprint_all()
    lookalike.load_index(db.brand_looks_current(brands.shown_since()))
    vec = lookalike.fingerprints([_jpeg(RED)])[0] * 127
    hits = lookalike.similar(vec)
    order = [u.rsplit("/", 1)[1] for u, _ in hits]
    assert 0.95 < hits[0][1] < 1.05  # a cosine (8-bit rounding)
    assert order[0] == "red-jacket" and order[-1] == "blue-hoodie"
    # the photo is of a hoodie: a hoodie that looks a bit less alike comes before the jacket (a big nudge here,
    # since the fake model's colors are far apart)
    monkeypatch.setattr(lookalike, "KIND_BONUS", 0.5)
    assert [u.rsplit("/", 1)[1] for u, _ in lookalike.similar(vec, kind="hoodie")][0] == "dark-red-hoodie"
    monkeypatch.setattr(lookalike, "KIND_BONUS", 0.04)
    monkeypatch.setattr(lookalike, "GENDER_MALUS", 1.0)
    plain, men = dict(lookalike.similar(vec)), dict(lookalike.similar(vec, gender="men"))
    assert all(abs(plain[u] - men[u] - (0 if "blue" in u else 1)) < 1e-4 for u in plain)  # the women's ones later


def test_brands_photo_button_shows_look_alikes_with_filters(monkeypatch):
    _products()
    _fingerprint_all()

    async def words(prompt, b64, mime="image/jpeg", **kw):
        return {"product": True, "query": "جاكيت احمر حريمي", "kind": "jacket"}
    monkeypatch.setattr(llm, "ask_image_json", words)
    c = TestClient(main.app)
    photo = "data:image/jpeg;base64," + base64.b64encode(_jpeg(RED)).decode()
    got = c.post("/api/image", json={"image": photo, "look": True}).json()
    assert got["look"] and got["look_n"] == 3
    page = c.get("/brands", params={"look": got["look"]}).text
    assert "أقرب المنتجات لصورتك" in page and page.index("Red Jacket") < page.index("Blue Hoodie")
    assert f'name="look" value="{got["look"]}"' in page  # the filters apply to the look-alikes
    sized = c.get("/brands", params={"look": got["look"], "size": "L"}).text
    assert "Blue Hoodie" in sized and "Red Jacket" not in sized
    assert "ابعتها تاني" in c.get("/brands", params={"look": "expired-token1"}).text


def test_chat_photo_of_clothes_links_look_alikes_and_other_things_do_not(monkeypatch):
    _products()
    _fingerprint_all()
    said = {"kind": "jacket", "query": "جاكيت احمر حريمي"}

    async def words(prompt, b64, mime="image/jpeg", **kw):
        return {"product": True, **said}
    monkeypatch.setattr(llm, "ask_image_json", words)
    photo = "data:image/jpeg;base64," + base64.b64encode(_jpeg(RED)).decode()
    with TestClient(main.app) as c:
        token = c.post("/api/image", json={"image": photo}).json()["look"]  # (made while the chat's search runs)
        page = c.get("/brands", params={"look": token}).text
        assert "أقرب المنتجات لصورتك" in page and page.index("Red Jacket") < page.index("Blue Hoodie")
        said.update(kind="phone", query="سامسونج جالاكسي A56")
        FakeModel.calls = 0
        got = c.post("/api/image", json={"image": photo}).json()
    assert "look" not in got and FakeModel.calls == 0  # a phone: no picture model, no CPU spent


def test_brands_button_still_answers_when_no_model_can_look(monkeypatch):
    _products()
    _fingerprint_all()

    async def busy(*a, **kw):
        raise llm.LLMError(details="every model is resting")
    monkeypatch.setattr(llm, "ask_image_json", busy)
    photo = "data:image/jpeg;base64," + base64.b64encode(_jpeg(RED)).decode()
    got = TestClient(main.app).post("/api/image", json={"image": photo, "look": True}).json()
    assert got["look"] and got["query"] == ""


def test_the_model_is_let_go_when_unused(monkeypatch):
    lookalike._model.update(session=object(), used=time.time() - lookalike.LOOK_IDLE - 1)
    assert lookalike.let_go_if_idle() and lookalike._model["session"] is None


def test_an_empty_fingerprint_list_is_read_again_soon():
    lookalike.load_index([])
    assert not lookalike.index_stale()
    lookalike._index["at"] -= lookalike.INDEX_EMPTY_SECONDS + 1
    assert lookalike.index_stale()  # (not 3 hours later: the first fingerprints were being made)
