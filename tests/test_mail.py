"""The emails we send (app/mail.py): a card and a link per product, plain text beside it, and a link that stops them."""
import asyncio
import io
import re
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app import accounts, interests, mail, main
from tests.test_accounts import _accounts_in_tmp, _signed_in  # noqa: F401  (the same temporary database)
from tests.test_interests import ROWS

SITE = "https://catchna.com"


def _note(rows=None, **more):
    return {"user_id": "g:1", "name": "Mona <b>", "title": "t", "url": "/deals", "rows": rows or [
        {"title": 'Galaxy A15 "128GB" <x>', "price": 5000, "was": 6000, "pct": 17, "store": "B.TECH",
         "url": "https://btech.com/a15?x=1&y=2", "image": "https://cdn.x/a.png"},
        {"title": "شاحن سريع", "price": 300, "was": None, "pct": None, "store": "Shop", "url": "https://s/2", "image": None}],
        **more}


def test_every_deal_has_its_own_card_and_link():
    subject, html, text = mail.interest_deals(_note(), SITE)
    links = [unescape(u) for u in re.findall(r'href="([^"]+)"', html)]
    goes = [parse_qs(urlsplit(u).query) for u in links if "/go?" in u]
    assert {g["u"][0] for g in goes} == {"https://btech.com/a15?x=1&y=2", "https://s/2"}
    assert all(g["src"] == ["email"] for g in goes)
    assert f"{SITE}/deals" in links and all(u.startswith(SITE) for u in links)
    assert "<x>" not in html and "Mona <b>" not in html
    assert html.count("<img") == 1 and "f=jpg" in html  # no picture: no broken box
    assert subject.startswith("نزل لـ 5,000 ج.م بدل 6,000 ج.م: Galaxy A15")
    assert "https://s/2" in unescape(text).replace("%3A", ":").replace("%2F", "/") and "/email/stop?t=" in text


def test_english_names_read_left_to_right_and_arabic_ones_right_to_left():
    html = mail.interest_deals(_note(), SITE)[1]
    assert re.search(r'<div dir="ltr"[^>]*><a [^>]*>Galaxy', html) and re.search(r'<div dir="rtl"[^>]*><a [^>]*>شاحن', html)


def test_messages_carry_what_the_email_shows(monkeypatch):
    c = _signed_in(monkeypatch)
    c.patch("/api/me", json={"market": "EG", "prefs": {"interests": ["phones"]}})
    made = interests.make_all(ROWS)[0]
    assert [r["url"] for r in made["rows"]] == ["https://s/a15", "https://s/a25"] and made["rows"][0]["was"] == 6000
    assert "Galaxy A25" in mail.interest_deals(made, SITE)[1]


def test_the_stop_link_asks_first_and_turns_off_only_emails(monkeypatch):
    c = _signed_in(monkeypatch)
    me = c.patch("/api/me", json={"market": "EG", "email_alerts": True, "prefs": {"interests": ["phones"]}}).json()["user"]
    uid = accounts._db.run("SELECT id FROM users")[0][0]
    out = TestClient(main.app)  # not signed in: opened from the mail app
    t = {"t": mail.stop_token(uid)}
    assert me["email_alerts"] and "<form" in out.get("/email/stop", params=t).text
    assert accounts.get_user(uid)["email_alerts"]  # a mail scanner opening the link changes nothing
    assert out.post("/email/stop", params=t).status_code == 200
    user = accounts.get_user(uid)
    assert not user["email_alerts"] and user["prefs"]["interests"] == ["phones"]


@pytest.mark.parametrize("token", ["", "g:1", "g:1|", "g:1|" + "0" * 64, "|x", "g:1|é"])
def test_a_made_up_stop_token_is_refused(token):
    assert mail.read_stop_token(token) is None
    assert TestClient(main.app).post("/email/stop", params={"t": token}).status_code == 400


def test_a_stop_token_is_not_a_session():
    assert mail.read_stop_token(mail.stop_token("g:1")) == "g:1"
    with_session = accounts.make_session("g:1")
    assert mail.read_stop_token(with_session) is None
    try:
        assert accounts.read_session(mail.stop_token("g:1")) is None
    except ValueError:
        pytest.fail("a stop token crashes the session reader")


def test_email_pictures_are_jpeg_on_white(monkeypatch):
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGBA", (20, 20), (0, 0, 0, 0)).save(out, "WEBP")

    async def thumb(u):
        return out.getvalue(), "image/webp"
    monkeypatch.setattr(main, "_thumb", thumb)
    c = TestClient(main.app)
    r = c.get("/img", params={"u": "https://cdn.x/a.png", "f": "jpg"})
    assert r.headers["content-type"] == "image/jpeg"
    assert min(Image.open(io.BytesIO(r.content)).getpixel((5, 5))) > 250
    assert c.get("/img", params={"u": "https://cdn.x/a.png"}).headers["content-type"] == "image/webp"


def test_interest_emails_go_out_with_both_parts(monkeypatch):
    c = _signed_in(monkeypatch)
    c.patch("/api/me", json={"market": "EG", "email_alerts": True, "prefs": {"interests": ["phones"]}})
    monkeypatch.setenv("BREVO_API_KEY", "k")
    monkeypatch.setenv("MAIL_FROM", "a@b.c")
    monkeypatch.setattr(main.deals, "current", lambda: {"deals": ROWS})
    sent = []

    class Client:
        async def post(self, url, **kw):
            import httpx
            sent.append(kw["json"])
            return httpx.Response(201, request=httpx.Request("POST", url))
    monkeypatch.setattr(main, "_mail_client", Client())
    assert asyncio.run(main._alert_interests()) == 1
    assert "Galaxy A15" in sent[0]["htmlContent"] and "Galaxy A15" in sent[0]["textContent"] and "A15" in sent[0]["subject"]


def test_amazon_is_linked_straight_with_our_code(monkeypatch):
    # Amazon Associates forbids sending its links through a redirect of ours (app/affiliate.py)
    monkeypatch.setenv("AFFILIATE_TAGS", "amazon.eg: tag=ef-21")
    d = {"title": "Kettle", "price": 900, "was": 1000, "pct": 10, "store": "Amazon.eg", "image": None,
         "url": "https://www.amazon.eg/dp/B0X"}
    html = mail.interest_deals(_note([d]), SITE)[1]
    assert "https://www.amazon.eg/dp/B0X?tag=ef-21" in html and "/go?" not in html
