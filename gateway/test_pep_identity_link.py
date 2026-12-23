"""The callback refuses a sign-in whose `upstream_sub` differs from `sub`.

Reuses the fake provider of test_pep_login_state.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from test_pep_login_state import _begin, _fresh_oidc  # noqa: E402


@pytest.fixture
def oidc(monkeypatch):
    return _fresh_oidc(monkeypatch)


def _signin(monkeypatch, oidc, claims):
    """Run the real callback and the real _deny; capture the response and the
    decision records."""
    os.environ.setdefault("OPENDDIL_ELECTRIC_URL", "http://127.0.0.1:9")
    os.environ.setdefault("OPENDDIL_TOPAZ_URL", "http://127.0.0.1:9")
    import pep as _pep
    _, state, _, nv = _begin(oidc)
    monkeypatch.setattr(oidc, "verify_id_token",
                        lambda tok, nonce=None: dict(claims))
    monkeypatch.setattr(_pep, "AUTH_MODE", "oidc")
    records = []
    monkeypatch.setattr(_pep, "record_decision",
                        lambda **k: records.append(k))
    h = object.__new__(_pep.Pep)
    h.headers = {"Cookie": nv}
    out = {}

    def send(status, body, headers=None):
        out.update(status=status, body=body, headers=list(headers or []))
    h._send = send
    h._handle_auth(urllib.parse.urlparse(
        "/auth/callback?" + urllib.parse.urlencode(
            {"code": "c", "state": state})))
    out["records"] = records
    out["state"] = state
    out["cookies"] = [v for k, v in out["headers"] if k == "Set-Cookie"]
    return out


def _has_session_cookie(oidc, out):
    return any(c.startswith(oidc.COOKIE_NAME + "=") for c in out["cookies"])


def _login_cookie_cleared(out):
    return any(c.startswith("openddil_login_" + out["state"][:16] + "=;")
               and "Max-Age=0" in c for c in out["cookies"])


@pytest.mark.parametrize("extra", [
    {}, {"upstream_sub": None}, {"upstream_sub": "s"}])
def test_accepted(monkeypatch, oidc, extra):
    out = _signin(monkeypatch, oidc, {"sub": "s", **extra})
    assert out["status"] == 302
    assert _has_session_cookie(oidc, out)
    assert _login_cookie_cleared(out)
    outcomes = [r["outcome"] for r in out["records"]]
    assert outcomes == ["login"]


@pytest.mark.parametrize("value, fields", [
    ("other", {"upstream_sub": "other"}),
    ("", {"upstream_sub": ""}),
    ("S", {"upstream_sub": "S"}),
    ("s ", {"upstream_sub": "s "}),
    (["s"], {"upstream_sub_type": "list"}),
    (7, {"upstream_sub_type": "int"}),
    ({"a": 1}, {"upstream_sub_type": "dict"}),
    (True, {"upstream_sub_type": "bool"}),
])
def test_refused(monkeypatch, oidc, value, fields):
    out = _signin(monkeypatch, oidc, {"sub": "s", "upstream_sub": value})
    assert out["status"] == 403
    assert not _has_session_cookie(oidc, out)
    assert _login_cookie_cleared(out)
    assert len(out["records"]) == 1
    rec = out["records"][0]
    assert rec["outcome"] == "deny"
    assert rec["cause"] == "identity_link_mismatch"
    assert rec["token_sub"] == "s"
    for k, v in fields.items():
        assert rec[k] == v
    if "upstream_sub_type" in fields:
        assert "upstream_sub" not in rec
    assert not any(r.get("outcome") == "login" for r in out["records"])
    assert json.loads(out["body"])["cause"] == "identity_link_mismatch"


# --- the pure function -------------------------------------------------------
def test_link_mismatch_pure():
    from identity_link import link_mismatch as f
    assert f({"sub": "s"}) is None
    assert f({"sub": "s", "upstream_sub": None}) is None
    assert f({"sub": "s", "upstream_sub": "s"}) is None
    assert f({"sub": "s", "upstream_sub": "t"}) == {
        "token_sub": "s", "upstream_sub": "t"}
    assert f({"sub": "s", "upstream_sub": ""}) == {
        "token_sub": "s", "upstream_sub": ""}
    assert f({"sub": "s", "upstream_sub": " s"})["upstream_sub"] == " s"
    assert f({"sub": "s", "upstream_sub": 0}) == {
        "token_sub": "s", "upstream_sub_type": "int"}
    assert f({"sub": "s", "upstream_sub": []}) == {
        "token_sub": "s", "upstream_sub_type": "list"}
    assert f({"sub": "s", "upstream_sub": False}) == {
        "token_sub": "s", "upstream_sub_type": "bool"}
