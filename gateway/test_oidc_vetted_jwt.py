"""Token verification through PyJWT (gateway/oidc.py `_verify`).

Keys are generated here with `cryptography`; the JWKS is served by a fake
`_http_json` / `metadata`, so the refresh behaviour (exactly one fetch on an
unknown kid, none for a foreign issuer) is observed, not assumed.

Run:  python -m pytest gateway/test_oidc_vetted_jwt.py -q
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import types

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

import oidc

ISSUER = "https://idp.example/realms/openddil"
CLIENT_ID = "openddil-pep"
SVC_AUD = "openddil-egress"
KID = "k1"
NOW = 1_800_000_000


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _int_b64(i: int) -> str:
    return b64u(i.to_bytes((i.bit_length() + 7) // 8, "big"))


def _jwk(pub, kid=KID) -> dict:
    n = pub.public_numbers()
    return {"kty": "RSA", "kid": kid, "alg": "RS256", "use": "sig",
            "n": _int_b64(n.n), "e": _int_b64(n.e)}


def _pem(priv) -> bytes:
    return priv.private_bytes(serialization.Encoding.PEM,
                              serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption())


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def other_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def env(monkeypatch, rsa_key):
    """oidc configured, clock frozen at NOW, JWKS served by a counting fake."""
    monkeypatch.setattr(oidc, "ISSUER", ISSUER)
    monkeypatch.setattr(oidc, "CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(oidc, "INTERNAL_BASE", "")
    monkeypatch.setattr(oidc, "_jwks", {})
    monkeypatch.setattr(oidc, "_jwks_fetched_at", 0.0)
    monkeypatch.setattr(oidc, "time", types.SimpleNamespace(time=lambda: NOW))
    served = {"keys": [_jwk(rsa_key.public_key())], "fetches": 0}

    def fake_http_json(url, data=None, headers=None):
        served["fetches"] += 1
        return {"keys": served["keys"]}

    monkeypatch.setattr(oidc, "_http_json", fake_http_json)
    monkeypatch.setattr(oidc, "metadata",
                        lambda: {"jwks_uri": ISSUER + "/certs"})
    return served


def mint(key, *, alg="RS256", kid=KID, drop=(), **over) -> str:
    claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": "user-1",
              "azp": "svc-client", "exp": NOW + 300, "iat": NOW}
    claims.update(over)
    for d in drop:
        claims.pop(d, None)
    return jwt.encode(claims, _pem(key), algorithm=alg, headers={"kid": kid})


def svc(key, **kw):
    kw.setdefault("aud", SVC_AUD)
    return mint(key, **kw)


def test_valid_token_is_accepted(env, rsa_key):
    assert oidc.verify_id_token(mint(rsa_key))["sub"] == "user-1"
    assert env["fetches"] == 1  # cold cache: one fetch for the first kid


def test_valid_service_token_is_accepted(env, rsa_key):
    assert oidc.verify_service_token(svc(rsa_key), audience=SVC_AUD)["azp"] == "svc-client"


def test_alg_none_is_refused(env, rsa_key):
    h = b64u(json.dumps({"alg": "none", "kid": KID}).encode())
    p = b64u(json.dumps({"iss": ISSUER, "aud": CLIENT_ID, "sub": "x",
                         "exp": NOW + 300}).encode())
    with pytest.raises(oidc.AuthError, match="algorithm"):
        oidc.verify_id_token(f"{h}.{p}.")


def test_hs256_with_public_key_as_secret_is_refused(env, rsa_key):
    pem = rsa_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo)
    h = b64u(json.dumps({"alg": "HS256", "kid": KID}).encode())
    p = b64u(json.dumps({"iss": ISSUER, "aud": CLIENT_ID, "sub": "x",
                         "exp": NOW + 300}).encode())
    sig = b64u(hmac.new(pem, f"{h}.{p}".encode(), hashlib.sha256).digest())
    with pytest.raises(oidc.AuthError, match="algorithm"):
        oidc.verify_id_token(f"{h}.{p}.{sig}")


def test_rs512_is_refused(env, rsa_key):
    with pytest.raises(oidc.AuthError, match="algorithm"):
        oidc.verify_id_token(mint(rsa_key, alg="RS512"))


def test_unknown_kid_refreshes_exactly_once_then_is_refused(env, rsa_key):
    with pytest.raises(oidc.AuthError, match="unknown key id"):
        oidc.verify_id_token(mint(rsa_key, kid="rotated-away"))
    assert env["fetches"] == 1


def test_known_kid_causes_no_refresh(env, rsa_key):
    oidc._jwks[KID] = _jwk(rsa_key.public_key())
    oidc.verify_id_token(mint(rsa_key))
    assert env["fetches"] == 0


def test_foreign_issuer_is_refused_with_no_jwks_fetch(env, rsa_key):
    with pytest.raises(oidc.AuthError, match="issuer"):
        oidc.verify_id_token(mint(rsa_key, iss="https://evil.example/realms/x",
                                  kid="never-seen"))
    assert env["fetches"] == 0


def test_wrong_audience_is_refused(env, rsa_key):
    with pytest.raises(oidc.AuthError, match="audience"):
        oidc.verify_id_token(mint(rsa_key, aud="some-other-client"))


def test_expired_token_is_refused(env, rsa_key):
    with pytest.raises(oidc.AuthError, match="expired"):
        oidc.verify_id_token(mint(rsa_key, exp=NOW - 1))


def test_token_at_exactly_exp_is_refused(env, rsa_key):
    with pytest.raises(oidc.AuthError, match="expired"):
        oidc.verify_id_token(mint(rsa_key, exp=NOW))


def test_missing_exp_is_refused(env, rsa_key):
    with pytest.raises(oidc.AuthError):
        oidc.verify_id_token(mint(rsa_key, drop=("exp",)))


def test_nbf_30s_ahead_is_accepted(env, rsa_key):
    assert oidc.verify_id_token(mint(rsa_key, nbf=NOW + 30))["sub"] == "user-1"


def test_nbf_120s_ahead_is_refused(env, rsa_key):
    with pytest.raises(oidc.AuthError, match="not yet valid"):
        oidc.verify_id_token(mint(rsa_key, nbf=NOW + 120))


@pytest.mark.parametrize("claim", ["exp", "nbf"])
def test_a_time_claim_too_large_for_a_float_is_refused(env, rsa_key, claim):
    """An integer too large for a float makes `float()` raise OverflowError; the time check
    turns that into the same AuthError as any other malformed time claim. The token must carry
    a valid signature to get this far."""
    with pytest.raises(oidc.AuthError, match="malformed time claim"):
        oidc.verify_id_token(mint(rsa_key, **{claim: 10 ** 400}))


@pytest.mark.parametrize("claim", ["exp", "nbf"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"),
                                   "nan", "inf", "-inf", "Infinity"])
def test_a_non_finite_time_claim_is_refused(env, rsa_key, claim, value):
    """A time claim that is not a finite number is never accepted: NaN compares false against
    every time and inf never expires. Whatever refuses it, it is an AuthError."""
    with pytest.raises(oidc.AuthError):
        oidc.verify_id_token(mint(rsa_key, **{claim: value}))


def test_missing_sub_is_refused(env, rsa_key):
    with pytest.raises(oidc.AuthError, match="subject"):
        oidc.verify_id_token(mint(rsa_key, drop=("sub",)))


def test_nonce_mismatch_is_refused(env, rsa_key):
    with pytest.raises(oidc.AuthError, match="nonce"):
        oidc.verify_id_token(mint(rsa_key, nonce="aaa"), nonce="bbb")


def test_matching_nonce_is_accepted(env, rsa_key):
    assert oidc.verify_id_token(mint(rsa_key, nonce="aaa"), nonce="aaa")


def test_service_token_without_azp_is_refused(env, rsa_key):
    with pytest.raises(oidc.AuthError, match="authorized party"):
        oidc.verify_service_token(svc(rsa_key, drop=("azp",)), audience=SVC_AUD)


def test_service_token_with_wrong_audience_is_refused(env, rsa_key):
    with pytest.raises(oidc.AuthError, match="audience"):
        oidc.verify_service_token(svc(rsa_key, aud="x"), audience=SVC_AUD)


def test_ec_key_in_jwks_is_refused(env, rsa_key):
    ec_pub = ec.generate_private_key(ec.SECP256R1()).public_key().public_numbers()
    env["keys"] = [{"kty": "EC", "kid": KID, "crv": "P-256",
                    "x": _int_b64(ec_pub.x), "y": _int_b64(ec_pub.y)}]
    with pytest.raises(oidc.AuthError, match="key type"):
        oidc.verify_id_token(mint(rsa_key))


def test_token_signed_by_a_different_rsa_key_is_refused(env, other_key):
    with pytest.raises(oidc.AuthError, match="signature"):
        oidc.verify_id_token(mint(other_key))


@pytest.mark.parametrize("bad", [
    "not-a-jwt",
    "a.b.c",
    "!!!.@@@.###",
    "",
    "eyJhbGciOiJSUzI1NiJ9.bm90LWpzb24.c2ln",
])
def test_malformed_tokens_raise_auth_error(env, bad):
    with pytest.raises(oidc.AuthError):
        oidc.verify_id_token(bad)
    with pytest.raises(oidc.AuthError):
        oidc.verify_service_token(bad, audience=SVC_AUD)
    assert env["fetches"] == 0


# --- claims that are not strings ------------------------------------------------
# PyJWT checks `sub` is a string and `aud` is a string or a list of strings. Whatever it
# raises must reach the caller as an AuthError, never a bare TypeError or a jwt exception.
@pytest.mark.parametrize("sub", [123, 1.5, True, ["user-1"], {"id": "user-1"}, None])
def test_a_sub_that_is_not_a_string_is_refused_as_an_auth_error(env, rsa_key, sub):
    with pytest.raises(oidc.AuthError):
        oidc.verify_id_token(mint(rsa_key, sub=sub))
    with pytest.raises(oidc.AuthError):
        oidc.verify_service_token(svc(rsa_key, sub=sub), audience=SVC_AUD)


@pytest.mark.parametrize("aud", [{"id": CLIENT_ID}, [123], [CLIENT_ID, 123], None, []])
def test_an_aud_that_is_not_a_string_or_list_of_strings_is_refused_as_an_auth_error(
        env, rsa_key, aud):
    with pytest.raises(oidc.AuthError):
        oidc.verify_id_token(mint(rsa_key, aud=aud))
    with pytest.raises(oidc.AuthError):
        oidc.verify_service_token(svc(rsa_key, aud=aud), audience=SVC_AUD)


@pytest.mark.parametrize("aud", [123, True, 1.5, {"a": 1}])
def test_a_non_string_aud_is_refused_as_an_auth_error(env, rsa_key, aud):
    with pytest.raises(oidc.AuthError, match="audience"):
        oidc.verify_id_token(mint(rsa_key, aud=aud))


def test_an_aud_list_of_strings_naming_the_audience_is_accepted(env, rsa_key):
    assert oidc.verify_id_token(mint(rsa_key, aud=["other", CLIENT_ID]))["sub"] == "user-1"


def test_an_aud_list_of_strings_without_the_audience_is_refused(env, rsa_key):
    with pytest.raises(oidc.AuthError, match="audience"):
        oidc.verify_id_token(mint(rsa_key, aud=["other", "another"]))
