"""Signing in for real: a passkey made and used by a software authenticator, behind a Cloudflare
Access login, with nothing in the app or its packages replaced. Package updates merge once the
tests pass, so this is what says that signing in still works with the new versions."""
import base64
import hashlib
import io
import json
import struct
import time
import urllib.request

import cbor2
import jwt
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient

from test_app import H, make_settings  # first: it puts the app on the path

from app.main import create_app

SITE, TEAM, AUD = "https://finance.example.com", "team.cloudflareaccess.com", "aud-1"
CODE = "correct-horse-battery"
UP, UV, SYNCED, NEW_KEY = 0x01, 0x04, 0x18, 0x40  # flags: touched, Face ID, kept in the cloud, a new passkey


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Phone:
    """What a phone does for a passkey: an EC P-256 key, no attestation, and answers in the shape
    the sign-in page sends them (credentialToJSON in app.js)."""

    def __init__(self):
        self.key, self.id = ec.generate_private_key(ec.SECP256R1()), hashlib.sha256(b"a passkey").digest()

    def _answer(self, response: dict) -> dict:
        return {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key", "clientExtensionResults": {},
                "authenticatorAttachment": "platform", "response": response}

    @staticmethod
    def _client_data(kind: str, options: dict, origin: str) -> bytes:
        return json.dumps({"type": kind, "challenge": options["challenge"], "origin": origin, "crossOrigin": False}).encode()

    def create(self, options: dict, origin: str = SITE) -> dict:
        assert -7 in [p["alg"] for p in options["pubKeyCredParams"]]
        assert options["authenticatorSelection"]["userVerification"] == "required"
        self.user = options["user"]["id"]
        n = self.key.public_key().public_numbers()
        public_key = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        auth = (hashlib.sha256(options["rp"]["id"].encode()).digest() + bytes([UP | UV | SYNCED | NEW_KEY])
                + struct.pack(">I", 0) + bytes(16) + struct.pack(">H", len(self.id)) + self.id + public_key)
        return self._answer({"clientDataJSON": b64(self._client_data("webauthn.create", options, origin)),
                             "attestationObject": b64(cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})),
                             "transports": ["internal", "hybrid"]})

    def get(self, options: dict, origin: str = SITE, flags: int = UP | UV | SYNCED, key=None) -> dict:
        auth = hashlib.sha256(options["rpId"].encode()).digest() + bytes([flags]) + struct.pack(">I", 0)
        client = self._client_data("webauthn.get", options, origin)
        signature = (key or self.key).sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return self._answer({"clientDataJSON": b64(client), "authenticatorData": b64(auth),
                             "signature": b64(signature), "userHandle": self.user})


@pytest.fixture
def device(tmp_path, monkeypatch):
    """device() is a browser that has passed the Access login and isn't signed in to the app yet."""
    key = rsa.generate_private_key(65537, 2048)
    keys = {"keys": [json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())) | {"kid": "k1", "use": "sig", "alg": "RS256"}]}

    def cloudflare(self, request, data=None, timeout=None):
        assert request.full_url == f"https://{TEAM}/cdn-cgi/access/certs"
        return io.BytesIO(json.dumps(keys).encode())
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", cloudflare)
    now = int(time.time())
    access = jwt.encode({"aud": [AUD], "iss": f"https://{TEAM}", "iat": now, "exp": now + 600}, key, algorithm="RS256",
                        headers={"kid": "k1"})
    settings = make_settings(tmp_path, monkeypatch, public_url=SITE, setup_code=CODE, cf_access_team_domain=TEAM, cf_access_aud=AUD)
    app = create_app(settings, background_sync=False)
    clients = []

    def make(access=access):
        clients.append(TestClient(app, base_url=SITE, headers={**H, **({"Cf-Access-Jwt-Assertion": access} if access else {})},
                                  follow_redirects=False).__enter__())
        return clients[-1]
    yield make
    for c in clients:
        c.__exit__(None, None, None)


def set_up(c, phone, code=CODE):
    r = c.post("/api/register/options", json={"code": code})
    return c.post("/api/register/verify", json={"credential": phone.create(r.json()), "label": "Phone"}) if r.status_code == 200 else r


def sign_in(c, phone, **kw):
    return c.post("/api/auth/verify", json={"credential": phone.get(c.post("/api/auth/options").json(), **kw)})


def test_a_passkey_is_set_up_and_signs_in(device):
    phone, first, later = Phone(), device(), device()
    # A new server: the setup page, the setup code, and the passkey, which signs this device in.
    assert first.get("/").headers["location"] == "/setup" and 'id="setup-form"' in first.get("/setup").text
    assert first.get("/api/inbox").status_code == 401
    assert set_up(first, phone).json() == {"ok": True}
    assert first.get("/api/inbox").status_code == 200
    # From then on: the sign-in page and Face ID.
    assert later.get("/").headers["location"] == "/login?next=/" and 'id="signin"' in later.get("/login").text
    assert later.get("/api/inbox").status_code == 401
    assert sign_in(later, phone).json() == {"ok": True}
    assert later.get("/api/inbox").status_code == 200 and later.get("/").status_code == 200
    assert later.post("/api/logout").status_code == 200 and later.get("/api/inbox").status_code == 401
    assert sign_in(later, phone).status_code == 200 and later.get("/api/inbox").status_code == 200


def test_only_that_passkey_on_this_site_signs_in(device):
    phone = Phone()
    assert set_up(device(), phone, code="another code").status_code == 403
    assert set_up(device(), phone).status_code == 200
    c = device()
    for wrong in ({"key": ec.generate_private_key(ec.SECP256R1())}, {"origin": "https://other.example.com"}, {"flags": UP | SYNCED}):
        assert sign_in(c, phone, **wrong).status_code == 401, wrong
    used = phone.get(c.post("/api/auth/options").json())
    assert c.post("/api/auth/verify", json={"credential": used}).status_code == 200
    c.post("/api/logout")
    assert c.post("/api/auth/verify", json={"credential": used}).status_code == 400  # an answer works once
    c.post("/api/auth/options")
    assert c.post("/api/auth/verify", json={"credential": used}).status_code == 401  # and only to its own question
    assert c.get("/api/inbox").status_code == 401
    # Without Cloudflare's login, not even the sign-in page.
    assert device(access=None).get("/login").status_code == 403 and device(access="not-a-token").get("/login").status_code == 403


def test_a_question_for_signing_in_adds_no_passkey(device):
    """Without a passkey anyone may ask to sign in: the answer to that isn't the setup code."""
    c, phone = device(), Phone()
    options = c.post("/api/register/options", json={"code": CODE}).json()
    asked = c.post("/api/auth/options").json()  # takes the other one's place in the cookie
    r = c.post("/api/register/verify", json={"credential": phone.create({**options, "challenge": asked["challenge"]}), "label": "Phone"})
    assert r.status_code == 400 and c.get("/api/inbox").status_code == 401
    assert set_up(c, phone).status_code == 200  # with the code it still works
