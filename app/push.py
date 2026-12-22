"""Phone notifications through Firebase Cloud Messaging (free, no card): a price-drop alert reaches the shopper's
phone at once, with sound, even when the app is closed (mahdy 2026-12-22, "زي اشعارات جوميا").

Set FIREBASE_SERVICE_ACCOUNT on the server to the service account key file's JSON (Firebase console > Project
settings > Service accounts > Generate new private key). Without it nothing is sent and the app keeps checking the
alerts itself in the background.

FCM's HTTP v1 API wants an OAuth token made from that key: a JWT signed with RS256, traded at Google's token address
for an access token valid an hour. RSA PKCS#1 v1.5 signing is a few lines of integer maths, done here in plain Python
so the server needs no new compiled library (C libraries were the cause of the 2026-12-10 crashes, see
requirements.txt).
"""
import base64
import hashlib
import json
import logging
import os
import time

import httpx

from . import accounts

log = logging.getLogger("push")

SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
CHANNEL = "price_drops"  # the app's notification channel (mobile/lib/notify.dart)
_TOKEN: dict = {}


def _account() -> dict | None:
    raw = os.getenv("FIREBASE_SERVICE_ACCOUNT", "").strip()
    if not raw:
        return None
    try:
        acc = json.loads(raw)
    except ValueError:
        log.error("FIREBASE_SERVICE_ACCOUNT is not the key file's JSON")
        return None
    return acc if acc.get("private_key") and acc.get("client_email") and acc.get("project_id") else None


def enabled() -> bool:
    return _account() is not None


# ---------- RS256 in plain Python ----------

def _der(data: bytes, i: int = 0) -> tuple[int, bytes, int]:
    """One DER element at i: (tag, contents, index after it)."""
    tag, n = data[i], data[i + 1]
    i += 2
    if n & 0x80:
        size = n & 0x7F
        n = int.from_bytes(data[i:i + size], "big")
        i += size
    return tag, data[i:i + n], i + n


def _ints(seq: bytes) -> list[int]:
    out, i = [], 0
    while i < len(seq):
        tag, body, i = _der(seq, i)
        if tag == 0x02:
            out.append(int.from_bytes(body, "big"))
    return out


def rsa_key(pem: str) -> tuple[int, int]:
    """(n, d) from a PEM private key: PKCS#8 ("BEGIN PRIVATE KEY", Google's key files) or PKCS#1."""
    body = "".join(line for line in pem.strip().splitlines() if not line.startswith("-----"))
    der = base64.b64decode(body)
    _, top, _ = _der(der)
    if "BEGIN RSA PRIVATE KEY" not in pem:  # PKCS#8: version, algorithm, then the RSA key in an octet string
        i = 0
        while i < len(top):
            tag, part, i = _der(top, i)
            if tag == 0x04:
                _, top, _ = _der(part)
                break
    nums = _ints(top)  # version, n, e, d, p, q, ...
    return nums[1], nums[3]


_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def rs256(message: bytes, n: int, d: int) -> bytes:
    size = (n.bit_length() + 7) // 8
    t = _SHA256_PREFIX + hashlib.sha256(message).digest()
    em = b"\x00\x01" + b"\xff" * (size - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(size, "big")


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def jwt(acc: dict, now: float | None = None) -> str:
    now = int(now or time.time())
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64(json.dumps({"iss": acc["client_email"], "scope": SCOPE, "aud": acc.get("token_uri") or
                              "https://oauth2.googleapis.com/token", "iat": now, "exp": now + 3600}).encode())
    n, d = rsa_key(acc["private_key"])
    return f"{head}.{claims}.{_b64(rs256(f'{head}.{claims}'.encode(), n, d))}"


async def _access_token(client: httpx.AsyncClient, acc: dict) -> str:
    if _TOKEN.get("value") and _TOKEN.get("until", 0) > time.time() + 60:
        return _TOKEN["value"]
    r = await client.post(acc.get("token_uri") or "https://oauth2.googleapis.com/token",
                          data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": jwt(acc)})
    r.raise_for_status()
    got = r.json()
    _TOKEN.update(value=got["access_token"], until=time.time() + int(got.get("expires_in", 3600)))
    return _TOKEN["value"]


# ---------- tokens and sending ----------

def save_token(user_id: str, token: str, platform: str) -> None:
    accounts._db.run("INSERT INTO push_tokens (token, user_id, platform, updated_at) VALUES (?, ?, ?, ?) "
               "ON CONFLICT (token) DO UPDATE SET user_id = excluded.user_id, platform = excluded.platform, "
               "updated_at = excluded.updated_at", (token, user_id, platform, time.time()))


def drop_token(token: str) -> None:
    accounts._db.run("DELETE FROM push_tokens WHERE token = ?", (token,))


def tokens(user_id: str) -> list[str]:
    return [r[0] for r in accounts._db.run("SELECT token FROM push_tokens WHERE user_id = ?", (user_id,))]


def message(token: str, n: dict) -> dict:
    """One alert as an FCM message: shown by the phone itself (sound, channel) and carrying the alert's id, so the
    app never shows it a second time."""
    data = {"id": str(n.get("id") or ""), "url": n.get("url") or "", "kind": n.get("kind") or ""}
    return {"message": {
        "token": token,
        "notification": {"title": n["title"][:200], "body": n["body"][:500]},
        "data": data,
        "android": {"priority": "HIGH", "notification": {"channel_id": CHANNEL, "sound": "default",
                                                         "icon": "ic_stat_notify", "tag": f"alert-{data['id']}"}},
        "apns": {"payload": {"aps": {"sound": "default"}}},
    }}


async def send(client: httpx.AsyncClient, n: dict) -> int:
    """The alert to every phone of its shopper; tokens Firebase no longer knows are forgotten. Returns how many
    phones got it."""
    acc = _account()
    if acc is None:
        return 0
    import asyncio
    phones = await asyncio.to_thread(tokens, n["user_id"])
    if not phones:
        return 0
    try:
        auth = {"Authorization": f"Bearer {await _access_token(client, acc)}"}
    except Exception as e:
        log.error("push: no access token (%s)", type(e).__name__)
        return 0
    sent = 0
    url = f"https://fcm.googleapis.com/v1/projects/{acc['project_id']}/messages:send"
    for t in phones:
        try:
            r = await client.post(url, json=message(t, n), headers=auth)
        except httpx.HTTPError as e:
            log.info("push: %s", type(e).__name__)
            continue
        if r.status_code == 200:
            sent += 1
        elif r.status_code in (404, 400) and ("UNREGISTERED" in r.text or "INVALID_ARGUMENT" in r.text):
            await asyncio.to_thread(drop_token, t)  # the app was removed or its token changed
        else:
            log.info("push: FCM answered %s %s", r.status_code, r.text[:200])
    return sent
