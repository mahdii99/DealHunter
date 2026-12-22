"""Phone notifications through Firebase Cloud Messaging (app/push.py): plain-Python RS256, tokens, sending."""
import asyncio
import json

import httpx
import pytest

from app import accounts, push
from tests.test_accounts import _accounts_in_tmp, _signed_in  # noqa: F401  (fixture: accounts in a temp database)

# a throwaway 1024-bit test key (never used anywhere else); SIG = `openssl dgst -sha256 -sign` of b"a.b" with it
KEY = """-----BEGIN PRIVATE KEY-----
MIICdgIBADANBgkqhkiG9w0BAQEFAASCAmAwggJcAgEAAoGBAMDYJNB0oxr50epi
No9xx0q12OZOTU8eNLIeDR8/N0eehZbKjT+6t6ccXiV23WADPsiYgopKpj/FmHyi
GJTcuSZcZEsgIGqRQCcj/dZxGLRmrjH6pmQ0GMq+FDbV3/qasuii0r7vJmt/jheF
JhpoaYJs4PkLEuS7GC/Rnm1o5M1/AgMBAAECgYAzai0+iqpl6c9Gv1KuofYxfBRN
Kvk/q9z+1DZJa3BQnvoc/vnz0NNgMZcERBG3pIXbs5WySz7R59vE9u642bRfCE+e
6aYfSy1OtPWg7hlZSRBBoQIgRliw7XbpPORecHJSzDDGCY4j5edJCeABaULDnRvG
4FgWmXhALeVjSdq7uQJBAOhwlNL8xIJ+GMxQOwhENDL33/Uxh8cj6jfhQrGYIqIh
o/KHAuiQLEDRoFQEXOrsdX+DcjqL7PA7QHlVlTJIG40CQQDUZCCXdtMAyWIg77q8
2bnCq6EpwEQ45sOSOuJjK1PdMBkfiKpWQeTCPhIccZW81mysrLdpJidfDBZq2ps/
CUQ7AkABVkx03kFfIsyPuFJunL3UITrnlS5bxegeBCy3CtIALsNbrM0me1XV1Z7f
fNrv+wY+AoqQradiRmT7jbN7A5EtAkBOuMoHuegde4celByP0Nd0Wy8CDZx7xrSo
Z6DvhuivrBszv/D6xbOnd2A5ILSSaJuhKOdWVujy5sUMV/iA1ctvAkEAwHcOKzZV
K4He2CDjn3tyAV69wH53S8oG0lGlOAqeGA1KfWXx9h9VlNd9O8Yi/3iXjM5f3kWQ
TDH84/FPbFNUng==
-----END PRIVATE KEY-----
"""
SIG = "38e9a7f437a814d8d6bec2ff656aa61d7deb98d789ca166f52ef0d7720d0eda81553fda6c765d1050ad794d14bf580ce434e0309168f83c8651a0fa23b7cd8e6ef6d6bf782112655db7dea2c3680245d11e2df6d9a35d9095855f24d173f973e9f60a5d2a12ed793bfaa5ee8136491442932c5971e6ec035e1913c96379adc94"
ACCOUNT = {"type": "service_account", "project_id": "catchna-test", "client_email": "push@catchna-test.iam.gserviceaccount.com",
           "private_key": KEY, "token_uri": "https://oauth2.googleapis.com/token"}


def test_rs256_signature_is_the_same_as_openssl():
    n, d = push.rsa_key(KEY)
    assert push.rs256(b"a.b", n, d).hex() == SIG
    token = push.jwt(ACCOUNT, now=1_000)
    head, claims, _ = token.split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)  # noqa: E731
    import base64
    got = json.loads(base64.urlsafe_b64decode(pad(claims)))
    assert got["iss"] == ACCOUNT["client_email"] and got["exp"] == 4_600 and "firebase.messaging" in got["scope"]
    assert json.loads(base64.urlsafe_b64decode(pad(head)))["alg"] == "RS256"


def test_off_without_the_service_account(monkeypatch):
    monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT", raising=False)
    assert not push.enabled()
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", "not json")
    assert not push.enabled()
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", json.dumps(ACCOUNT))
    assert push.enabled()


def test_the_app_registers_its_phone_and_alerts_reach_it(monkeypatch):
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", json.dumps(ACCOUNT))
    push._TOKEN.clear()
    c = _signed_in(monkeypatch)
    phone, gone = "p" * 40, "g" * 40
    assert c.post("/api/push/token", json={"token": phone}).json() == {"ok": True, "enabled": True}
    c.post("/api/push/token", json={"token": gone, "platform": "ios"})
    assert sorted(push.tokens("g:123")) == [gone, phone]
    n = accounts.notify("g:123", "price_drop", "Kettle got cheaper", "1,100 -> 900", "https://btech.com/k")
    assert n["id"]
    sent = []

    def answer(req: httpx.Request):
        if req.url.host == "oauth2.googleapis.com":
            assert b"jwt-bearer" in req.content
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
        assert req.headers["authorization"] == "Bearer at" and "catchna-test" in req.url.path
        msg = json.loads(req.content)["message"]
        sent.append(msg)
        if msg["token"] == gone:
            return httpx.Response(404, json={"error": {"status": "NOT_FOUND", "details": [{"errorCode": "UNREGISTERED"}]}})
        return httpx.Response(200, json={"name": "x"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await push.send(client, n)
    assert asyncio.run(go()) == 1
    ok = next(m for m in sent if m["token"] == phone)
    assert ok["android"]["priority"] == "HIGH" and ok["android"]["notification"]["channel_id"] == "price_drops"
    assert ok["data"] == {"id": str(n["id"]), "url": "https://btech.com/k", "kind": "price_drop"}
    assert push.tokens("g:123") == [phone]  # the removed app's token is forgotten
    # signed out on the phone: no more notifications there
    assert c.request("DELETE", "/api/push/token", json={"token": phone}).json() == {"ok": True}
    assert push.tokens("g:123") == []


def test_signed_out_cant_register_and_deleting_the_account_drops_tokens(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    assert TestClient(main.app).post("/api/push/token", json={"token": "p" * 40}).status_code == 401
    c = _signed_in(monkeypatch)
    c.post("/api/push/token", json={"token": "p" * 40})
    accounts.delete_user("g:123")
    assert push.tokens("g:123") == []


@pytest.mark.parametrize("bad", ["short", "x" * 5000])
def test_token_size_is_checked(monkeypatch, bad):
    c = _signed_in(monkeypatch)
    assert c.post("/api/push/token", json={"token": bad}).status_code == 422
