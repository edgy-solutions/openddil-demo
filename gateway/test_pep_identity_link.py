"""The callback refuses a sign-in whose `upstream_sub` differs from `sub`.

Reuses the fake provider of test_pep_login_state.
"""
from __future__ import annotations

import base64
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


def _gateway():
    """The gateway module. It reads two addresses at import, so they get a
    default first: every test here must pass when it is the only one run."""
    os.environ.setdefault("OPENDDIL_ELECTRIC_URL", "http://127.0.0.1:9")
    os.environ.setdefault("OPENDDIL_TOPAZ_URL", "http://127.0.0.1:9")
    import pep as _pep
    return _pep


def _signin(monkeypatch, oidc, claims):
    """Run the real callback and the real _deny; capture the response and the
    decision records."""
    _pep = _gateway()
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


def test_refusal_writes_no_token_code_or_secret(monkeypatch, oidc, capfd):
    """The refusal's log line, its decision record, its response and anything
    it prints carry the two identities and nothing from the token exchange:
    not the id token, the access token, the refresh token, the authorization
    code, the state value or the client secret (plain, or as the Basic header
    carries it)."""
    import logging
    _pep = _gateway()
    idt, rt, code = "IDT-MARKER-5f1c", "RT-MARKER-9a2e", "CODE-MARKER-77d0"
    at = "AT-MARKER-c41b"
    monkeypatch.setattr(oidc, "_http_json", lambda *a, **k: {
        "id_token": idt, "access_token": at, "refresh_token": rt,
        "refresh_expires_in": 60})
    monkeypatch.setattr(oidc, "verify_id_token",
                        lambda tok, nonce=None: {"sub": "s",
                                                 "upstream_sub": "other"})
    monkeypatch.setattr(_pep, "AUTH_MODE", "oidc")
    lines = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())
    keep = Keep(level=logging.DEBUG)
    before = [(lg, lg.level) for lg in (_pep.log, _pep.decisions)]
    for lg, _ in before:
        lg.addHandler(keep)
        lg.setLevel(logging.DEBUG)
    try:
        _, state, _, nv = _begin(oidc)
        h = object.__new__(_pep.Pep)
        h.headers = {"Cookie": nv}
        out = {}

        def send(status, body, headers=None):
            out.update(status=status, body=body, headers=list(headers or []))
        h._send = send
        capfd.readouterr()  # drop what was printed before the callback
        h._handle_auth(urllib.parse.urlparse(
            "/auth/callback?" + urllib.parse.urlencode(
                {"code": code, "state": state})))
        printed = "".join(capfd.readouterr())
    finally:
        for lg, level in before:
            lg.removeHandler(keep)
            lg.setLevel(level)
    assert out["status"] == 403
    text = "\n".join(lines)
    # Both the warning and the decision record were captured.
    assert "cause=identity_link_mismatch" in text
    assert "DECISION " in text and '"upstream_sub": "other"' in text
    sent = out["body"].decode() + repr(out["headers"])
    basic = base64.b64encode(
        f"{oidc.CLIENT_ID}:test-only-secret".encode()).decode()
    # The state value is the provider's to send back: the whole value must
    # not be written. Its first 16 characters are, on purpose: they name the
    # login cookie that the refusal clears.
    assert len(state) > 16 and state[:16] in sent
    for secret in (idt, at, rt, code, state, "test-only-secret", basic):
        assert secret not in text
        assert secret not in sent
        assert secret not in printed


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
