"""What the link gate does when nothing is configured.

Pins the shipped defaults: no OPENDDIL_WAN_CONTROL_* variable set, the shipped
policy/users.yaml. The role rule itself is ON by default (supervisor and
link-control may change a link); only the link_control grant, the service-token
path (no client is admitted) and the exercise path are off.

Run through the real PEP handler in header mode, with loopback fakes for the PDP
(built from the shipped users file) and the sever mechanism, the way
test_pep_wan_control.py does. The service-token cases seed the JWKS cache with a
test key, as test_pep_wan_service_token.py does, so nothing touches a network.

Run:  py -3 -m pytest gateway/test_pep_wan_defaults.py -q
"""
from __future__ import annotations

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
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_pep_wan_service_token import AUDIENCE, ISSUER, KID, b64u, mint  # noqa: E402

USERS_FILE = HERE.parent / "policy" / "users.yaml"
DEFAULT_ROLES = frozenset({"supervisor", "link-control"})
DEFAULT_AUDIENCE = "openddil-link-control"
VARS = ("OPENDDIL_WAN_CONTROL_ROLES", "OPENDDIL_WAN_CONTROL_CLIENTS",
        "OPENDDIL_WAN_CONTROL_AUDIENCE")


def shipped_users() -> dict:
    return yaml.safe_load(USERS_FILE.read_text(encoding="utf-8"))["users"]


state = {"wan_calls": []}


class FakeTopaz(BaseHTTPRequestHandler):
    """The PDP's answer for a shipped user: its shipped role and grants."""

    def log_message(self, *a):
        pass

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        subject = json.loads(body["input"])["subject"]
        rec = shipped_users().get(subject)
        x = {"allow": True, "allowed_nations": [], "subject_known": rec is not None,
             "policy_version": "p1", "corpus_version": "c1",
             "role": (rec or {}).get("role", "observer"),
             "grants": list((rec or {}).get("grants") or [])}
        out = json.dumps({"response": {"result": [{"bindings": {"x": x}}]}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class FakeWan(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _handle(self, method):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length:
            self.rfile.read(length)
        state["wan_calls"].append((method, self.path))
        out = b'{"uplink-region-east": {"enabled": true}}' if self.path == "/proxies" \
            else b'{"enabled": true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):  # noqa: N802
        self._handle("GET")

    def do_POST(self):  # noqa: N802
        self._handle("POST")


def _serve(handler) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def env(key):
    """The PEP imported under a clean environment (none of the link-control
    variables set)."""
    saved = {k: os.environ.pop(k, None) for k in VARS}
    topaz, wan = _serve(FakeTopaz), _serve(FakeWan)
    os.environ["OPENDDIL_ELECTRIC_URL"] = "http://127.0.0.1:1"
    os.environ["OPENDDIL_TOPAZ_URL"] = f"http://127.0.0.1:{topaz.server_port}"
    os.environ["OPENDDIL_WAN_CONTROL_URL"] = f"http://127.0.0.1:{wan.server_port}"
    os.environ.pop("OPENDDIL_OIDC_ISSUER", None)
    sys.modules.pop("pep", None)
    import oidc  # noqa: PLC0415
    import pep  # noqa: PLC0415

    saved_issuer = oidc.ISSUER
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
    for k, v in saved.items():
        if v is not None:
            os.environ[k] = v


@pytest.fixture
def tier(env, monkeypatch):
    pep, base = env
    import oidc  # noqa: PLC0415
    monkeypatch.setattr(oidc, "ISSUER", "")
    monkeypatch.setattr(pep, "AUTH_MODE", "header")
    monkeypatch.setattr(pep, "WAN_UPLINK", "uplink-region-east")
    monkeypatch.setattr(pep, "WAN_UPLINK_PARENT", "hq")
    monkeypatch.setattr(pep, "WAN_CHILDREN", ("edge-01",))
    state["wan_calls"] = []
    return base


def _call(url, method, subject=None, bearer=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if subject:
        req.add_header("X-OpenDDIL-Subject", subject)
    if bearer:
        req.add_header("Authorization", f"Bearer {bearer}")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


# 1 -----------------------------------------------------------------------

def test_defaults_with_variables_unset(env):
    pep, _ = env
    assert all(k not in os.environ for k in VARS)
    assert pep.WAN_CONTROL_CLIENTS == frozenset()
    assert pep.WAN_CONTROL_ROLES == DEFAULT_ROLES
    assert pep.WAN_CONTROL_AUDIENCE == DEFAULT_AUDIENCE
    assert pep.LINK_CONTROL_GRANT == "link_control"


def test_default_strings_parse_to_the_defaults(env):
    pep, _ = env
    assert pep._parse_roles_csv("supervisor,link-control") == DEFAULT_ROLES
    assert pep._parse_roles_csv("") == frozenset()


# 2 -----------------------------------------------------------------------

def _supervisor_sub() -> str:
    return next(s for s, u in shipped_users().items() if u.get("role") in DEFAULT_ROLES)


@pytest.mark.parametrize("client", ["exercise-link", "openddil-ui", "link-control"])
def test_no_client_is_admitted_at_defaults(env, key, monkeypatch, client):
    pep, base = env
    import oidc  # noqa: PLC0415
    monkeypatch.setattr(oidc, "ISSUER", ISSUER)
    monkeypatch.setattr(oidc, "enabled", lambda: True)
    monkeypatch.setattr(pep, "AUTH_MODE", "oidc")
    monkeypatch.setattr(pep, "WAN_UPLINK", "uplink-region-east")
    monkeypatch.setattr(pep, "WAN_UPLINK_PARENT", "hq")
    monkeypatch.setattr(pep, "WAN_CHILDREN", ("edge-01",))
    state["wan_calls"] = []
    # A well-formed token for the default audience, from a subject whose shipped
    # role may change a link, so only the client list can refuse it.
    token = mint(key, aud=DEFAULT_AUDIENCE, azp=client, sub=_supervisor_sub())
    assert DEFAULT_AUDIENCE == AUDIENCE
    code, body = _call(base + "/proxies/uplink", "POST", bearer=token,
                       body={"enabled": False})
    assert code == 403
    assert json.loads(body)["error"] == "client not entitled to link control"
    assert state["wan_calls"] == []


# 3 -----------------------------------------------------------------------

def test_no_shipped_user_holds_the_grant():
    users = shipped_users()
    assert users
    for sub, rec in users.items():
        assert "link_control" not in (rec.get("grants") or []), sub
    # The shipped file declares no grants at all.
    assert not any("grants" in rec for rec in users.values())


# 4 and 5 ------------------------------------------------------------------

def test_who_may_change_a_link_is_exactly_the_default_roles(tier):
    """The role rule is on by default: a shipped user whose role is in the
    default role list may change a link; nobody else may. Only the grant, the
    service-token path and the exercise path are off."""
    users = shipped_users()
    allowed = set()
    for sub in users:
        code, _ = _call(tier + "/proxies/uplink", "POST", subject=sub,
                        body={"enabled": False})
        assert code in (200, 403), (sub, code)
        if code == 200:
            allowed.add(sub)
    expected = {s for s, u in users.items() if u.get("role") in DEFAULT_ROLES}
    assert allowed == expected
    assert allowed and allowed != set(users)
    assert [c for c in state["wan_calls"] if c[0] == "POST"] == \
        [("POST", "/proxies/uplink-region-east")] * len(allowed)


def test_reading_a_link_stays_open_to_every_shipped_user(tier):
    for sub in shipped_users():
        assert _call(tier + "/proxies/uplink", "GET", subject=sub)[0] == 200, sub
        assert _call(tier + "/proxies/", "GET", subject=sub)[0] == 200, sub
