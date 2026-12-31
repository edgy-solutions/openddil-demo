"""The link-control route's service-token step, run through the real PEP.

The exercises' own account changes links with an OAuth2 client_credentials
Bearer token on /proxies/ only. The token's audience must be
OPENDDIL_WAN_CONTROL_AUDIENCE, its client (`azp`) must be in
OPENDDIL_WAN_CONTROL_CLIENTS, and the subject is the token's `sub`, which then
goes through the same PDP ask and role gate as any subject. Every refusal and
every allowed change is one DECISION record, and no token text appears in any
log line or record. Upstreams are loopback fakes; the JWKS cache is seeded with
a test key so nothing touches a network (the way test_pep_picture_route.py does).

Run:  py -3 -m pytest gateway/test_pep_wan_service_token.py -q
"""
from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ISSUER = "https://idp.example/realms/openddil"
AUDIENCE = "openddil-link-control"
KID = "wan-test-key"
CLIENT = "exercise-link"
SERVICE_SUB = "service-account-exercise-link"

# subject -> role at the fake PDP.
SUBJECT_ROLES = {SERVICE_SUB: "link-control", "service-observer": "observer",
                 "service-granted": "edge-operator", "service-ungranted": "edge-operator"}
# subject -> grants the fake PDP answers with.
SUBJECT_GRANTS = {"service-granted": ["link_control"]}

state = {"wan_calls": []}


class FakeTopaz(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        subject = json.loads(body["input"])["subject"]
        role = SUBJECT_ROLES.get(subject)
        x = {"allow": True, "allowed_nations": [], "subject_known": role is not None,
             "policy_version": "p1", "corpus_version": "c1", "role": role or "observer"}
        if subject in SUBJECT_GRANTS:
            x["grants"] = SUBJECT_GRANTS[subject]
        out = json.dumps({"response": {"result": [{"bindings": {"x": x}}]}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class FakeWan(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0) or 0)
        state["wan_calls"].append((self.path, self.rfile.read(length) if length else b""))
        out = b'{"enabled": false}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def _serve(handler) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def env(key):
    topaz = _serve(FakeTopaz)
    wan = _serve(FakeWan)
    os.environ["OPENDDIL_ELECTRIC_URL"] = "http://127.0.0.1:1"
    os.environ["OPENDDIL_TOPAZ_URL"] = f"http://127.0.0.1:{topaz.server_port}"
    os.environ["OPENDDIL_WAN_CONTROL_URL"] = f"http://127.0.0.1:{wan.server_port}"
    os.environ.pop("OPENDDIL_OIDC_ISSUER", None)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.modules.pop("pep", None)
    import oidc  # noqa: PLC0415
    import pep  # noqa: PLC0415

    saved_issuer = oidc.ISSUER
    oidc.ISSUER = ISSUER
    pub = key.public_key().public_numbers()
    oidc._jwks[KID] = {
        "kty": "RSA", "kid": KID,
        "n": b64u(pub.n.to_bytes((pub.n.bit_length() + 7) // 8, "big")),
        "e": b64u(pub.e.to_bytes((pub.e.bit_length() + 7) // 8, "big")),
    }
    oidc._jwks_fetched_at = time.time() + 10_000
    srv = _serve(pep.Pep)
    yield pep, f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    topaz.shutdown()
    wan.shutdown()
    oidc.ISSUER = saved_issuer
    os.environ.pop("OPENDDIL_WAN_CONTROL_URL", None)


@pytest.fixture
def url(env, monkeypatch):
    pep, base = env
    import oidc  # noqa: PLC0415
    # Configured by hand here, not by env: the record stamps the issuer.
    monkeypatch.setattr(oidc, "enabled", lambda: True)
    monkeypatch.setattr(pep, "AUTH_MODE", "oidc")
    monkeypatch.setattr(pep, "WAN_UPLINK", "uplink-region-east")
    monkeypatch.setattr(pep, "WAN_UPLINK_PARENT", "hq")
    monkeypatch.setattr(pep, "WAN_CHILDREN", ("edge-01",))
    monkeypatch.setattr(pep, "WAN_CONTROL_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(pep, "WAN_CONTROL_CLIENTS", frozenset({CLIENT}))
    state["wan_calls"] = []
    return base


def mint(key, **overrides) -> str:
    import jwt
    claims = {"iss": ISSUER, "aud": AUDIENCE, "azp": CLIENT, "sub": SERVICE_SUB,
              "exp": int(time.time()) + 300, "iat": int(time.time())}
    claims.update(overrides)
    for k in [k for k, v in claims.items() if v is None]:
        del claims[k]
    pem = key.private_bytes(serialization.Encoding.PEM,
                            serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    return jwt.encode(claims, pem, algorithm="RS256", headers={"kid": KID})


def _post(url: str, token: str | None, body: dict, headers: dict | None = None):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def _decisions(caplog) -> list[dict]:
    return [json.loads(r.getMessage()[len("DECISION "):]) for r in caplog.records
            if r.getMessage().startswith("DECISION ")]


def _no_token_text(caplog, token: str) -> None:
    for r in caplog.records:
        assert token not in r.getMessage()
        assert token.split(".")[1] not in r.getMessage()


SEVER = {"enabled": False}
PATH = "/proxies/uplink"


def test_entitled_client_with_link_control_role_can_sever(url, key, caplog):
    token = mint(key)
    with caplog.at_level("INFO"):
        code, _, _ = _post(url + PATH, token, SEVER,
                           {"X-OpenDDIL-On-Behalf-Of": "  supervisor.1  "})
    assert code == 200
    assert [c[0] for c in state["wan_calls"]] == ["/proxies/uplink-region-east"]
    recs = _decisions(caplog)
    assert len(recs) == 1
    rec = recs[0]
    assert rec["outcome"] == "allow" and rec["action"] == "link.sever"
    assert rec["via"] == "service-token" and rec["client"] == CLIENT
    assert rec["subject"] == SERVICE_SUB and rec["role"] == "link-control"
    assert rec["on_behalf_of_claimed"] == "supervisor.1"
    _no_token_text(caplog, token)


def test_service_account_with_link_control_grant_can_sever(url, key, caplog):
    token = mint(key, sub="service-granted")
    with caplog.at_level("INFO"):
        code, _, _ = _post(url + PATH, token, SEVER)
    assert code == 200
    assert [c[0] for c in state["wan_calls"]] == ["/proxies/uplink-region-east"]
    recs = _decisions(caplog)
    assert len(recs) == 1
    rec = recs[0]
    assert rec["outcome"] == "allow" and rec["action"] == "link.sever"
    assert rec["via"] == "service-token" and rec["client"] == CLIENT
    assert rec["role"] == "edge-operator" and rec["grants"] == ["link_control"]
    assert rec["allowed_by"] == "grant:link_control"
    _no_token_text(caplog, token)


def test_service_account_without_the_grant_is_403_and_recorded(url, key, caplog):
    token = mint(key, sub="service-ungranted")
    with caplog.at_level("INFO"):
        code, _, _ = _post(url + PATH, token, SEVER)
    assert code == 403 and state["wan_calls"] == []
    recs = _decisions(caplog)
    assert len(recs) == 1 and recs[0]["outcome"] == "deny"
    assert recs[0]["via"] == "service-token" and recs[0]["grants"] == []
    _no_token_text(caplog, token)


def test_on_behalf_of_is_capped_and_decides_nothing(url, key, caplog):
    # A claimed identity with a better role changes nothing: the role is the
    # service account's own.
    token = mint(key, sub="service-observer")
    with caplog.at_level("INFO"):
        code, _, _ = _post(url + PATH, token, SEVER,
                           {"X-OpenDDIL-On-Behalf-Of": "supervisor.1"})
    assert code == 403 and state["wan_calls"] == []
    rec = _decisions(caplog)[0]
    assert rec["outcome"] == "deny" and rec["role"] == "observer"
    assert rec["on_behalf_of_claimed"] == "supervisor.1"
    token = mint(key)
    with caplog.at_level("INFO"):
        _post(url + PATH, token, SEVER, {"X-OpenDDIL-On-Behalf-Of": "x" * 500})
    assert len(_decisions(caplog)[-1]["on_behalf_of_claimed"]) == 128


def test_unentitled_client_is_403_and_recorded(url, key, caplog):
    token = mint(key, azp="someone-else")
    with caplog.at_level("INFO"):
        code, body, _ = _post(url + PATH, token, SEVER)
    assert code == 403
    assert json.loads(body)["error"] == "client not entitled to link control"
    assert state["wan_calls"] == []
    recs = _decisions(caplog)
    assert len(recs) == 1 and recs[0]["outcome"] == "deny"
    assert recs[0]["via"] == "service-token" and recs[0]["client"] == "someone-else"
    _no_token_text(caplog, token)


def test_bad_audience_is_401_with_challenge_and_recorded(url, key, caplog):
    token = mint(key, aud="openddil-picture")
    with caplog.at_level("INFO"):
        code, _, headers = _post(url + PATH, token, SEVER)
    assert code == 401
    assert headers["WWW-Authenticate"] == 'Bearer realm="openddil", error="invalid_token"'
    assert state["wan_calls"] == []
    recs = _decisions(caplog)
    assert len(recs) == 1 and recs[0]["outcome"] == "deny"
    _no_token_text(caplog, token)


def test_token_with_no_sub_is_401_and_recorded(url, key, caplog):
    token = mint(key, sub=None)
    with caplog.at_level("INFO"):
        code, _, _ = _post(url + PATH, token, SEVER)
    assert code == 401 and state["wan_calls"] == []
    recs = _decisions(caplog)
    assert len(recs) == 1 and recs[0]["outcome"] == "deny"
    _no_token_text(caplog, token)


def test_bearer_in_header_mode_is_401_and_recorded(url, key, env, monkeypatch, caplog):
    pep, _ = env
    monkeypatch.setattr(pep, "AUTH_MODE", "header")
    token = mint(key)
    with caplog.at_level("INFO"):
        code, _, _ = _post(url + PATH, token, SEVER, {"X-OpenDDIL-Subject": SERVICE_SUB})
    assert code == 401 and state["wan_calls"] == []
    recs = _decisions(caplog)
    assert len(recs) == 1 and recs[0]["outcome"] == "deny" and recs[0]["via"] == "header"
    _no_token_text(caplog, token)


def test_pins_current_behaviour_a_lower_case_bearer_scheme_gets_no_bearer_handling(
        url, key, caplog):
    """Pins what the PEP does today; it does not say this is right. The Bearer
    check is case-sensitive ("Bearer " only), so `Authorization: bearer <valid
    token>` is not read as a service token. It falls through to the session
    path, and with no session the call is refused as unauthenticated (401),
    nothing forwarded, and no service-token decision is recorded for it."""
    token = mint(key)
    req = urllib.request.Request(url + PATH, data=json.dumps(SEVER).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"bearer {token}")
    with caplog.at_level("INFO"):
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
    assert code == 401
    assert state["wan_calls"] == []
    assert all(d.get("via") != "service-token" for d in _decisions(caplog))
    _no_token_text(caplog, token)


def test_garbage_token_is_401_and_not_logged(url, caplog):
    with caplog.at_level("INFO"):
        code, _, _ = _post(url + PATH, "not.a.jwt-secret-material", SEVER)
    assert code == 401
    assert len(_decisions(caplog)) == 1
    for r in caplog.records:
        assert "jwt-secret-material" not in r.getMessage()


def test_missing_origin_is_not_cross_site(url, key):
    # _post sends no Origin header at all, as a server-side caller does.
    code, _, _ = _post(url + PATH, mint(key), SEVER)
    assert code == 200
