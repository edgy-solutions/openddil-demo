#!/usr/bin/env python3
"""OIDC authentication for the read-path PEP — the BFF half.

AUTHENTICATION ONLY. This module answers *who is this*. It must never answer
*what may they see* — that is Topaz's job, decided against the git-asserted
entitlements corpus, and the two must not both hold entitlements or the
deployment has two truths to keep in sync. Keycloak may well carry group or
role claims; this module deliberately does not read them.

The one value that crosses the seam is a stable subject id, used as the join
key into `policy/users.yaml`.

-----------------------------------------------------------------------------
WHY BACKEND-FOR-FRONTEND, AND NOT THE SPA PATTERN THE SIBLING PROJECT USES
-----------------------------------------------------------------------------
The co-located reasoning plane runs a PUBLIC Keycloak client: the browser
performs the OIDC flow and holds the tokens, and every backend validates
bearer tokens independently. Read from its realm ConfigMap and gateway
(its auth module) on 2026-09-05 rather than assumed. What that reading
found, stated precisely because "how hardened is it" deserves specifics
rather than an impression:

  GOOD, and inherited here verbatim in shape:
    * `PyJWKClient` with a cached JWKS — the right primitive, and the one
      that makes severance-tolerant validation possible at all.
    * `algorithms=["RS256"]` PINNED, which closes algorithm confusion and
      the `alg: none` family. Their own security test says so explicitly.
    * Authorization identity separated from `email`, with email treated as
      display/audit only and allowed to be absent.
    * Topaz as the SOLE source of entitlements, with no JWT-claim reads
      left. That is the same seam this file keeps.

  WEAKER, and deliberately NOT inherited:
    * `options={"verify_aud": False}` — the audience is not checked, with a
      comment that it is relaxed "for compatibility across client types". In
      a realm that also holds service clients, a token minted for any of
      them is accepted by the user-facing gateway. Audience is verified here.
    * No issuer check on decode. Verified here.
    * The UI client is `publicClient: true` with `redirectUris: ["*"]` and
      `webOrigins: ["*"]`. A wildcard redirect on a public client is the
      classic path to handing an authorization code to somewhere else.
    * `directAccessGrantsEnabled: true` on that same UI client — the
      resource-owner password grant, which OAuth 2.1 removes, sitting
      alongside the browser flow as a second way in.
    * No PKCE enforcement attribute, so a public client's intercepted code
      can be redeemed without a verifier.

  The browser flow itself is authorization CODE, not implicit — that part of
  the concern turns out to be unfounded, and it is worth saying so plainly
  rather than leaving a vague worry attached to it.

This deployment therefore uses a CONFIDENTIAL client driven server-side. The
browser receives an httpOnly cookie and never sees a token, so an XSS in the
frontend cannot exfiltrate credentials — it can only ride the session while
the page is open, which is a strictly smaller blast radius. PKCE is used even
though a confidential client does not require it: it costs nothing and it
removes the code-interception window entirely.

None of the above is a criticism of the sibling project's shipped state; its
gateway is a bearer-token API where the SPA pattern is conventional. It is a
record of which parts were copied and which were not, so that neither answer
has to be re-derived — and if this BFF proves out, the pattern is available
to flow back the other way.

-----------------------------------------------------------------------------
DDIL: WHAT SURVIVES A SEVERED LINK, AND WHAT DOES NOT
-----------------------------------------------------------------------------
Authentication has the same locality problem authorization does, and Slice 1
answers it the same way: not yet, honestly.

  * EXISTING SESSIONS SURVIVE. Sessions are validated against a locally
    cached JWKS and a local session table; neither needs Keycloak.
  * NEW LOGINS DO NOT. The authorization-code exchange is a live call to the
    token endpoint. A severed tier cannot mint a session.
  * SESSION LIFETIME IS THEREFORE A DDIL PARAMETER, not a security constant:
    long enough to outlast a plausible severance window, short enough to
    bound a stolen cookie. It is a chart value for exactly that reason.

Per-tier identity — a Keycloak replica or a local IdP — rides the same seam
as per-tier Topaz and lands with the tier-bridge slice. They are one
passenger, not two, and should be designed together.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

import jwt

log = logging.getLogger("pep.oidc")


class AuthError(Exception):
    """Authentication failed, refused, or could not be completed.

    ONE type for every failure, because every one of them is a deny. The
    caller distinguishes them by `cause`, which reaches the decision record;
    it must never distinguish them by CONTROL FLOW, because that is how a
    branch that returns something other than a deny gets added later."""


class LoginStateError(AuthError):
    """The sign-in's own state was unusable: not an authorization decision.

    `cause` is one of missing | expired | bad_signature | state_mismatch |
    replayed. The caller shows a sign-in-again page for these rather than a
    refusal, because nothing was refused — the login simply cannot be
    continued. It is still an AuthError so that nothing treats it as success."""

    def __init__(self, cause: str, next_path: str | None = None):
        super().__init__(f"login state unusable: {cause}")
        self.cause = cause
        self.next_path = next_path


# --- configuration ----------------------------------------------------------
ISSUER = os.getenv("OPENDDIL_OIDC_ISSUER", "").rstrip("/")
CLIENT_ID = os.getenv("OPENDDIL_OIDC_CLIENT_ID", "openddil-pep")
CLIENT_SECRET = os.getenv("OPENDDIL_OIDC_CLIENT_SECRET", "")
# Where Keycloak sends the browser back. Must match the client's registered
# redirect URI EXACTLY — no wildcards. See the note above about what a
# wildcard redirect costs.
REDIRECT_URI = os.getenv("OPENDDIL_OIDC_REDIRECT_URI", "")
POST_LOGIN_PATH = os.getenv("OPENDDIL_OIDC_POST_LOGIN_PATH", "/")
# Where the identity provider sends the browser after a sign-out. Defaults to
# REDIRECT_URI because the provider only accepts a registered address, and
# that one is registered already: the callback sees no code and no error and
# sends the browser on to "/". A separate address would be a second
# registration to keep in step on every realm this gateway is pointed at.
POST_LOGOUT_REDIRECT_URI = os.getenv("OPENDDIL_OIDC_POST_LOGOUT_REDIRECT_URI",
                                     "") or REDIRECT_URI
SESSION_TTL = int(os.getenv("OPENDDIL_SESSION_TTL_SECONDS", "900"))  # 15min
# SESSION LIFETIME MODE, declared and never inferred. `fixed` (the default)
# ends a session at sign-in + SESSION_TTL whatever the viewer does. `sliding`
# ends it at whichever comes first: SESSION_IDLE seconds with no activity, or
# SESSION_MAX seconds after sign-in (activity never extends that ceiling).
# An unknown value or an inconsistent pair raises here, so the PEP fails at
# start rather than running in a mode nobody declared.
SESSION_MODE = os.getenv("OPENDDIL_SESSION_MODE", "fixed")
if SESSION_MODE not in ("fixed", "sliding"):
    raise ValueError(
        f"OPENDDIL_SESSION_MODE={SESSION_MODE!r}: expected 'fixed' or 'sliding'")
SESSION_IDLE = int(os.getenv("OPENDDIL_SESSION_IDLE_SECONDS", "900"))
SESSION_MAX = (int(os.getenv("OPENDDIL_SESSION_MAX_SECONDS", "0"))
               or SESSION_TTL)  # 0 = use SESSION_TTL
if SESSION_MODE == "sliding" and not 60 <= SESSION_IDLE <= SESSION_MAX:
    raise ValueError(
        f"OPENDDIL_SESSION_IDLE_SECONDS={SESSION_IDLE} must be between 60 and "
        f"the session maximum ({SESSION_MAX}) in sliding mode")
# The one absolute bound on a session: wherever SESSION_TTL used to bound it,
# this does. Equal to SESSION_TTL in fixed mode.
SESSION_CEILING = SESSION_MAX if SESSION_MODE == "sliding" else SESSION_TTL
# How long before `expires` renewal is attempted — see get_session. Renewing
# early, rather than exactly at expiry, is what lets a session survive on a
# tab that is making requests right up to the deadline: a renewal due only
# once already expired would still be correct for a live tab (the next
# request renews it), but EXPIRY ITSELF is a now-short TTL, and "renew on
# the request that is already too late" is a race the lead window removes.
REFRESH_LEAD_S = int(os.getenv("OPENDDIL_SESSION_REFRESH_LEAD_SECONDS", "60"))
COOKIE_NAME = os.getenv("OPENDDIL_SESSION_COOKIE", "openddil_session")
COOKIE_SECURE = os.getenv("OPENDDIL_COOKIE_SECURE", "false").lower() == "true"
# SameSite: Lax by DEFAULT, and this is a considered choice rather than a
# weaker one taken by habit.
#
# `Strict` is the instinctive answer and it breaks the login round trip when
# the identity provider is on a different site: Keycloak redirects the
# browser to /auth/callback, the callback sets the cookie and redirects to
# the app, and that second navigation is attributed to the cross-site
# initiator — so a Strict cookie is withheld and the user lands logged out.
# A reload fixes it, which is the worst kind of bug: intermittent, and
# indistinguishable from a flaky login.
#
# `Lax` sends cookies on top-level GET navigations (exactly this case) and
# still withholds them from cross-site POSTs and subresources, which is the
# CSRF surface that matters. Where the IdP is a subdomain of the app —
# same-site under the eTLD+1 rule — `Strict` works and is available here.
COOKIE_SAMESITE = os.getenv("OPENDDIL_COOKIE_SAMESITE", "Lax")
HTTP_TIMEOUT = float(os.getenv("OPENDDIL_OIDC_TIMEOUT", "5.0"))

# --- the two-address problem, and why it needs naming ------------------------
# The identity provider has TWO addresses that must not be conflated:
#
#   ISSUER          the address the BROWSER uses, and the exact string that
#                   appears in the `iss` claim. Validation compares against
#                   this and nothing else.
#   INTERNAL_BASE   the address THIS PROCESS uses for server-side calls
#                   (discovery, JWKS, token exchange). Optional; defaults to
#                   ISSUER.
#
# They differ whenever the IdP is reached through an ingress from outside and
# a Service from inside — which is the normal case in Kubernetes, and the
# normal way this goes wrong. Two failure shapes, both of which look like
# something else:
#
#   * Point everything at the internal Service and tokens carry an internal
#     issuer the browser can never reach; login appears to work until the
#     redirect, then fails somewhere that looks like a networking problem.
#   * Point everything at the external host and the pod must resolve and
#     hairpin back through its own ingress — which sometimes works, and
#     therefore sometimes stops working, in a way that reads as flakiness.
#
# Splitting them makes the `iss` check strict AND the server-side calls
# direct. Endpoints from discovery are rewritten onto INTERNAL_BASE for calls
# this process makes; the authorization endpoint the browser is sent to is
# left on ISSUER, because that one is for the browser.
INTERNAL_BASE = os.getenv("OPENDDIL_OIDC_INTERNAL_ISSUER", "").rstrip("/")


def _internalize(url: str) -> str:
    """Rewrite a discovery endpoint onto the internal base, when one is set."""
    if not INTERNAL_BASE or not url.startswith(ISSUER):
        return url
    return INTERNAL_BASE + url[len(ISSUER):]

# JWKS refresh floor. The cache is what keeps a severed tier validating, so
# it is deliberately long-lived and refreshed only when a key id is unknown —
# never on a timer that would turn an unreachable IdP into a session outage.
_JWKS_MIN_REFRESH_SECONDS = float(os.getenv("OPENDDIL_JWKS_MIN_REFRESH", "300"))


def enabled() -> bool:
    """OIDC is configured. Absence is a MODE, not a failure — see pep.py's
    auth-mode note. A half-configured OIDC is a failure though, and says so."""
    if not ISSUER:
        return False
    missing = [n for n, v in (("CLIENT_SECRET", CLIENT_SECRET),
                              ("REDIRECT_URI", REDIRECT_URI)) if not v]
    if missing:
        raise AuthError(
            "OPENDDIL_OIDC_ISSUER is set but " + ", ".join(missing) +
            " is not. Refusing to start half-configured: a gateway that "
            "silently fell back to another auth mode would be a fail-open "
            "wearing a configuration error as a disguise.")
    return True


# --- provider metadata + keys ------------------------------------------------
_meta_lock = threading.Lock()
_meta: dict | None = None
_jwks: dict[str, dict] = {}
_jwks_fetched_at = 0.0


def _http_json(url: str, data: bytes | None = None,
               headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        body = exc.read()[:400].decode("utf-8", "replace")
        err = AuthError(f"{url} returned HTTP {exc.code}: {body}")
        # Carried for callers that must tell a provider REJECTION apart from
        # an unreachable provider — session renewal is the one that cares;
        # see get_session. Not set for a non-HTTP failure (timeout, DNS,
        # connection refused), which is exactly the "unreachable" case.
        err.http_status = exc.code
        raise err from exc
    except Exception as exc:  # noqa: BLE001 — every failure is an AuthError
        raise AuthError(f"{url} unreachable: {exc}") from exc


def metadata() -> dict:
    """OIDC discovery document, fetched once and cached for the process.

    Cached rather than re-fetched because a severed tier must keep serving
    existing sessions, and the endpoints do not move."""
    global _meta
    with _meta_lock:
        if _meta is None:
            base = INTERNAL_BASE or ISSUER
            doc = _http_json(f"{base}/.well-known/openid-configuration")
            # A discovery document fetched internally may still advertise the
            # external issuer (Keycloak does when KC_HOSTNAME is set). Trust
            # our OWN configuration for the issuer string rather than the
            # document: the `iss` check must compare against what the
            # deployer declared, not against what the IdP says about itself.
            if doc.get("issuer") not in (ISSUER, None):
                log.info("discovery advertises issuer %r; validating against "
                         "the configured %r", doc.get("issuer"), ISSUER)
            _meta = doc
        return _meta


def _refresh_jwks(force: bool = False) -> None:
    global _jwks_fetched_at
    now = time.time()
    if not force and (now - _jwks_fetched_at) < _JWKS_MIN_REFRESH_SECONDS:
        return
    doc = _http_json(_internalize(metadata()["jwks_uri"]))
    _jwks.update({k["kid"]: k for k in doc.get("keys", []) if k.get("kid")})
    _jwks_fetched_at = now


def _signing_key(kid: str) -> dict:
    """Key lookup with a single refresh on a miss.

    Refresh ONLY on an unknown kid, never on a schedule. A timer would turn
    an unreachable IdP into an outage for sessions that were already
    validated, which is precisely the severance behaviour this design is
    trying to avoid."""
    if kid in _jwks:
        return _jwks[kid]
    _refresh_jwks(force=True)
    if kid not in _jwks:
        raise AuthError(f"token signed by unknown key id {kid!r}")
    return _jwks[kid]


# --- RS256 verification, PyJWT over `cryptography` ---------------------------
# This used to be a hand-written PKCS#1 v1.5 check, because the PEP ran as
# stdlib-only source on a stock python image. Hand-written signature code is
# the wrong thing to maintain in the component whose job is to refuse
# requests, so verification is now PyJWT with the `cryptography` backend, the
# same primitive the sibling project uses. The cost is a dependency: the PEP
# is built from gateway/Dockerfile with the hash-pinned wheels in
# gateway/requirements.txt, and no longer runs from a bare python image.
#
# Behaviour kept from the hand-written version:
#   * ALGORITHM IS FIXED AT RS256: `algorithms=["RS256"]` is passed to decode
#     and the key is built from a JWKS entry whose kty must be RSA, so `none`,
#     HS256 (including HS256 keyed with the public key) and every other
#     algorithm are refused.
#   * The issuer is read from the UNVERIFIED claims, only to refuse, BEFORE
#     the key lookup, so a foreign-issuer token costs no JWKS refresh.
#   * The JWKS refreshes once, and only on an unknown kid (`_signing_key`).
#   * `exp` is strict (no leeway); `nbf` is refused only beyond 60 s ahead.
_NBF_SKEW_S = 60


def _unverified(token: str) -> tuple[dict, dict]:
    """Header and claims, UNVERIFIED. Used only to refuse early."""
    if not isinstance(token, str):
        raise AuthError("malformed token")
    try:
        header = jwt.get_unverified_header(token)
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError as exc:
        raise AuthError(f"malformed token: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 — every failure is an AuthError
        raise AuthError(f"malformed token: {exc}") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise AuthError("malformed token")
    return header, claims


def _verify(token: str, *, audience: str, require: list[str]) -> tuple[dict, dict]:
    header, unverified = _unverified(token)
    if header.get("alg") != "RS256":
        raise AuthError(f"unexpected token algorithm {header.get('alg')!r}; "
                        "only RS256 is accepted")
    # Issuer BEFORE the key lookup. A token from a foreign issuer must be
    # refused for what it is, and must not cost a JWKS refresh:
    # `_signing_key` refreshes on an unknown kid, so a stream of
    # foreign-issuer tokens would otherwise hammer the IdP (and, at a
    # severed tier, an unreachable one), and the refusal would read
    # "unknown key id" when the real fault is the issuer. This reads an
    # unverified claim only to REFUSE; nothing is accepted until the
    # signature below verifies.
    if unverified.get("iss") != ISSUER:
        raise AuthError(f"issuer mismatch: token says {unverified.get('iss')!r}")
    kid = header.get("kid", "")
    key = _signing_key(kid if isinstance(kid, str) else "")
    if key.get("kty") != "RSA":
        raise AuthError(f"unsupported key type {key.get('kty')!r}")
    try:
        public_key = jwt.PyJWK(key, algorithm="RS256").key
    except Exception as exc:  # noqa: BLE001
        raise AuthError(f"unusable signing key: {exc}") from exc

    # exp/nbf are checked below so the strict-exp and 60 s nbf rules stay
    # exactly as before; PyJWT verifies signature, iss, aud and presence.
    try:
        claims = jwt.decode(
            token, public_key, algorithms=["RS256"],
            audience=audience, issuer=ISSUER,
            options={"require": require, "verify_exp": False,
                     "verify_nbf": False, "verify_iat": False})
    except jwt.InvalidSignatureError as exc:
        raise AuthError("token signature does not verify") from exc
    except jwt.InvalidAudienceError as exc:
        aud = unverified.get("aud")
        # `aud` is unverified and may be any JSON shape; never convert it
        # with anything that can raise here, or the refusal is lost.
        if isinstance(aud, list):
            aud = list(aud)
        elif aud is None:
            aud = []
        else:
            aud = [aud]
        raise AuthError(f"audience {aud!r} does not include {audience!r}") from exc
    except jwt.InvalidIssuerError as exc:
        raise AuthError(f"issuer mismatch: token says {unverified.get('iss')!r}") from exc
    except jwt.MissingRequiredClaimError as exc:
        if exc.claim == "sub":
            raise AuthError("token carries no subject") from exc
        if exc.claim == "aud":
            raise AuthError(f"audience [] does not include {audience!r}") from exc
        raise AuthError(f"token is missing the {exc.claim!r} claim") from exc
    except Exception as exc:  # noqa: BLE001 — every failure is an AuthError
        raise AuthError(f"token rejected: {exc}") from exc

    now = time.time()
    try:
        expired = float(claims["exp"]) <= now
        early = "nbf" in claims and float(claims["nbf"]) > now + _NBF_SKEW_S
        # NaN compares false against every time and inf never expires.
        if not math.isfinite(float(claims["exp"])) or (
                "nbf" in claims and not math.isfinite(float(claims["nbf"]))):
            raise ValueError("non-finite time claim")
    except (TypeError, ValueError, OverflowError) as exc:
        raise AuthError("malformed time claim") from exc
    if expired:
        raise AuthError("token has expired")
    if early:
        raise AuthError("token is not yet valid")
    return header, claims


def verify_id_token(token: str, *, nonce: str | None = None) -> dict:
    """Verify signature, issuer, audience and expiry. Return the claims.

    EVERY CHECK BELOW IS ONE THE SIBLING PROJECT EITHER PERFORMS OR WAS
    EXPLICITLY TOLD TO SKIP, and the two it skips (`aud`, `iss`) are the two
    that decide whether a token minted for a DIFFERENT client in the same
    realm is accepted here. In a realm that also holds service clients — as
    this one does — that is the difference between a user gateway and an
    anything-in-the-realm gateway."""
    _, claims = _verify(token, audience=CLIENT_ID,
                        require=["exp", "iss", "aud", "sub"])
    if nonce is not None and claims.get("nonce") != nonce:
        raise AuthError("nonce mismatch — possible replay of another login")
    if not claims.get("sub"):
        raise AuthError("token carries no subject")
    return claims


def verify_service_token(token: str, *, audience: str) -> dict:
    """Verify a client_credentials access token minted by this realm for a
    service client. Signature (RS256 only), issuer, audience, expiry and
    not-before are checked exactly as for an ID token; the audience is the
    one the caller names, and the token must carry a non-empty `azp` (the
    client it was issued to). No nonce: there is no login flow here."""
    _, claims = _verify(token, audience=audience, require=["exp", "iss", "aud"])
    azp = claims.get("azp")
    if not isinstance(azp, str) or not azp:
        raise AuthError("token carries no authorized party")
    return claims


# --- login flow --------------------------------------------------------------
# The per-login state (verifier, nonce, return path) rides in a signed cookie
# on the browser, not in this process: a restart or a different replica must
# not strand a login that began before it. Only the set of states already
# consumed stays in memory, to refuse a replay on the same pod.
LOGIN_STATE_TTL_S = int(os.getenv("OPENDDIL_LOGIN_STATE_TTL_SECONDS", "600"))
LOGIN_COOKIE_PREFIX = "openddil_login_"
_LOGIN_STATE_LABEL = b"openddil login-state v1"
_consumed: dict[str, float] = {}
_consumed_lock = threading.Lock()
_clock = time.time


def _login_cookie_path() -> str:
    return urllib.parse.urlsplit(REDIRECT_URI).path or "/"


_STATE_SHAPE = re.compile(r"[A-Za-z0-9_-]{16,128}")


def _login_cookie_name(state: str) -> str:
    # The callback's state is caller-supplied and lands in a Set-Cookie
    # header name; only the url-safe alphabet begin_login emits gets there.
    return LOGIN_COOKIE_PREFIX + re.sub(r"[^A-Za-z0-9_-]", "", state or "")[:16]


def _login_key() -> bytes:
    return hmac.new(CLIENT_SECRET.encode(), _LOGIN_STATE_LABEL,
                    hashlib.sha256).digest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign_login_state(payload: dict) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    mac = hmac.new(_login_key(), body.encode(), hashlib.sha256).digest()
    return f"{body}.{_b64(mac)}"


def _login_cookie_attrs(max_age: int) -> list[str]:
    # The provider returns by a cross-site top-level redirect, which a Strict
    # cookie would not accompany; Lax carries it.
    samesite = "None" if COOKIE_SAMESITE.lower() == "none" else "Lax"
    parts = ["Path=" + _login_cookie_path(), "HttpOnly",
             f"SameSite={samesite}", f"Max-Age={max_age}"]
    if COOKIE_SECURE or samesite == "None":
        parts.append("Secure")
    return parts


def login_state_cookie_header(state: str, value: str) -> str:
    return "; ".join([f"{_login_cookie_name(state)}={value}"]
                     + _login_cookie_attrs(LOGIN_STATE_TTL_S))


def clear_login_cookie_header(state: str) -> str:
    return "; ".join([f"{_login_cookie_name(state)}="]
                     + _login_cookie_attrs(0))


def _read_cookie(cookie_header_value: str | None, name: str) -> str | None:
    for part in (cookie_header_value or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v or None
    return None


def _sweep_consumed() -> None:
    now = _clock()
    with _consumed_lock:
        for k in [k for k, exp in _consumed.items() if exp < now]:
            _consumed.pop(k, None)


def safe_next(raw: str | None) -> str:
    """Validate a `?next=` value, returning it unchanged when it is safe to
    redirect to and POST_LOGIN_PATH otherwise.

    THE CALLBACK FOLLOWS THIS WITHOUT ASKING THE BROWSER AGAIN, so a value
    that slips through sends the signed-in browser's own cookie wherever
    the value points. Safe means: a same-origin, relative path, and
    nothing that a browser or an intermediary could read as something
    else — a scheme, a host, a backslash (which some upstream proxies and
    older IE builds treat as a path separator, turning a leading backslash
    after the first "/" into a second "/"), or a control character that
    would not survive sitting in a
    query string and a `Location` header unchanged.

    Anything that fails any check, including missing or empty, returns
    POST_LOGIN_PATH rather than raising — an unsafe `next` is not this
    login's problem to report, only to not act on."""
    if not raw or len(raw) > 2048:
        return POST_LOGIN_PATH
    if not raw.startswith("/") or raw.startswith("//"):
        return POST_LOGIN_PATH
    if "\\" in raw:
        return POST_LOGIN_PATH
    if any(ord(c) < 0x20 or c.isspace() for c in raw):
        return POST_LOGIN_PATH
    # Belt-and-braces: a leading single "/" already rules out a scheme (one
    # reads as "word:" before the first "/"), but urlsplit is a second,
    # independent reader of the same string rather than trusting the hand
    # -rolled checks above to have covered every way to spell one.
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme or parsed.netloc:
        return POST_LOGIN_PATH
    return raw


def begin_login(next_path: str = POST_LOGIN_PATH, *,
                force_login: bool = False) -> tuple[str, str]:
    """Return (authorize URL, Set-Cookie value) for the browser, with the
    login's state sealed into that cookie (see LOGIN_STATE_TTL_S).

    PKCE IS USED EVEN THOUGH THIS IS A CONFIDENTIAL CLIENT. It is not
    required for one, and it costs a hash — but it closes the
    code-interception window completely rather than relying on the secret
    alone, and it means the same flow is correct if this client were ever
    made public.

    `next_path` is the already-validated (see safe_next) return path, kept
    with the rest of this login attempt's state so the callback can send
    the browser back where it asked to go instead of always to
    POST_LOGIN_PATH.

    `force_login` adds the OIDC `prompt=login` parameter. Ending the PEP
    session does not end the identity provider's own session, so without it
    a sign-in after expiry can return through that live session without
    asking for credentials."""
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(16)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    cookie = login_state_cookie_header(state, _sign_login_state({
        "state": state, "verifier": verifier, "nonce": nonce,
        "next": next_path, "expires": _clock() + LOGIN_STATE_TTL_S}))
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": "openid profile email",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if force_login:
        params["prompt"] = "login"
    q = urllib.parse.urlencode(params)
    # NOT internalized: this URL is handed to the BROWSER, which can only
    # reach the external address. Internalizing it here would produce a
    # redirect to a hostname that resolves only inside the cluster.
    return f"{metadata()['authorization_endpoint']}?{q}", cookie


@dataclass(frozen=True)
class LoginResult:
    """What a successful code exchange yields.

    `refresh_token`/`refresh_expires_in` were added alongside the ID token
    because Keycloak's ID token is deliberately short-lived (minutes, not
    the session's chart-configured TTL) and discarding the refresh token
    meant every session died with it. A dataclass rather than a growing
    tuple, so the new fields are named at the call site instead of
    positional.

    `next_path` is the return-to path recorded by begin_login — carried
    through complete_login rather than re-derived, since the only record
    of what the browser asked for is the pending-state entry the code
    exchange just consumed."""
    claims: dict
    id_token: str
    refresh_token: str
    refresh_expires_in: int
    next_path: str = POST_LOGIN_PATH


def _open_login_state(state: str, cookie_header_value: str | None) -> dict:
    """Find, verify and consume this state's cookie. Raises LoginStateError."""
    if not state or not _STATE_SHAPE.fullmatch(state):
        raise LoginStateError("missing")
    raw = _read_cookie(cookie_header_value, _login_cookie_name(state))
    if not raw:
        raise LoginStateError("missing")
    body, _, mac = raw.partition(".")
    try:
        want = hmac.new(_login_key(), body.encode(), hashlib.sha256).digest()
        ok = secrets.compare_digest(want, _unb64(mac))
        entry = json.loads(_unb64(body)) if ok else None
    except (ValueError, TypeError):
        ok, entry = False, None
    if not ok or not isinstance(entry, dict):
        raise LoginStateError("bad_signature")
    nxt = entry.get("next") if isinstance(entry.get("next"), str) else None
    if not secrets.compare_digest(str(entry.get("state", "")), state):
        raise LoginStateError("state_mismatch", nxt)
    if (not isinstance(entry.get("expires"), (int, float))
            or entry["expires"] < _clock()):
        raise LoginStateError("expired", nxt)
    _sweep_consumed()
    with _consumed_lock:
        if state in _consumed:
            raise LoginStateError("replayed", nxt)
        _consumed[state] = entry["expires"]
    return entry


def complete_login(code: str, state: str,
                   cookie_header: str | None = None) -> LoginResult:
    """Exchange the code for tokens. Return the verified claims, the raw ID
    token (which sign-out hands back to the provider as `id_token_hint`),
    and the refresh token/lifetime so the session can outlive the ID token
    — see `LoginResult`.

    The state is marked consumed WHETHER OR NOT the exchange succeeds, so a
    replayed callback cannot retry against the same verifier on this pod."""
    entry = _open_login_state(state, cookie_header)

    basic = base64.b64encode(
        f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "code_verifier": entry["verifier"],
    }).encode()
    tokens = _http_json(
        _internalize(metadata()["token_endpoint"]), data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Authorization": f"Basic {basic}"})
    id_token = tokens.get("id_token")
    if not id_token:
        raise AuthError("token endpoint returned no id_token")
    claims = verify_id_token(id_token, nonce=entry["nonce"])
    return LoginResult(
        claims=claims,
        id_token=id_token,
        refresh_token=tokens.get("refresh_token") or "",
        refresh_expires_in=int(tokens.get("refresh_expires_in") or 0),
        next_path=entry.get("next") or POST_LOGIN_PATH,
    )


def is_stale_login_form(error: str | None) -> bool:
    """The provider is saying "this login form was already used or has
    expired; start again", not refusing anyone.

    Keycloak sends `temporarily_unavailable` (description
    `authentication_expired`) when a login form is submitted whose
    authentication session already completed: the back button after signing
    in, a double-clicked Sign in, a browser restoring the login tab. Measured
    on a deployment: the first submit signs the user in, the second lands
    here. Rendering it as a deny shows a signed-in user a refusal.

    No loop is possible: the provider only sends this in answer to a form
    POST, and the restart ("/") never posts one. Every other error stays a
    deny."""
    return error == "temporarily_unavailable"


def logout_url(id_token: str | None) -> str | None:
    """Where to send the browser to end the PROVIDER'S session, or None.

    CLEARING OUR COOKIE IS NOT A SIGN-OUT. The provider keeps its own session
    cookie, and the session gate sends a browser with no session to
    /auth/login, so the provider signs the user straight back in without
    showing a form. RP-initiated logout ends that session too.

    `id_token_hint` is what lets the provider skip its "do you want to log
    out?" page and come straight back. Without one (the gateway session had
    already expired) the provider asks first, which is still a sign-out.

    None when the provider publishes no end_session_endpoint or cannot be
    reached; the caller then clears what it holds and sends the browser to
    "/". A severed tier cannot end the provider's session either way."""
    try:
        endpoint = metadata().get("end_session_endpoint")
    except AuthError as exc:
        log.warning("sign-out without the provider: %s", exc)
        return None
    if not endpoint:
        return None
    params = {"client_id": CLIENT_ID,
              "post_logout_redirect_uri": POST_LOGOUT_REDIRECT_URI}
    if id_token:
        params["id_token_hint"] = id_token
    # NOT internalized, for the same reason as the authorization endpoint:
    # the browser follows this URL, not this process.
    return f"{endpoint}?{urllib.parse.urlencode(params)}"


# --- sessions ----------------------------------------------------------------
# In-memory, per-process, exactly like the shape-handle table this sits
# beside — and with the same honest limit: one replica. A restart forgets
# every session and users log in again, which fails CLOSED. Sharing sessions
# across replicas needs shared storage and is the same piece of work as
# sharing handle bindings; they should be done together or not at all.
_sessions: dict[str, dict] = {}
_sessions_lock = threading.Lock()

# How long a DEFERRED renewal (provider unreachable, or an HTTP error other
# than a rejection) waits before the next get_session call tries again. A
# module constant rather than a magic number so an unreachable provider is
# retried at a steady, named rate instead of hammered on every request.
RENEW_RETRY_S = 30


def create_session(claims: dict, id_token: str = "", refresh_token: str = "",
                   refresh_expires_in: int = 0) -> tuple[str, dict]:
    """Mint a session from verified claims.

    THE SUBJECT IS `sub`, NEVER `email` OR `preferred_username`. Both of the
    others are mutable and re-assignable in an identity provider: an address
    freed and later handed to a different person would silently inherit that
    person's entitlements, and nothing in the corpus would look wrong. `sub`
    is opaque and stable, which is exactly why the entitlements corpus keys
    on it and carries the username only as a comment for human reviewers.

    `expires` is the RENEWAL-DUE time (today: min(SESSION_TTL, ID token
    exp)) — reaching it makes get_session try to extend the session rather
    than ending it. `hard_expires` is the absolute ceiling, set once here
    and never pushed forward by a renewal: however often the session
    renews, it still ends at created + SESSION_CEILING, which is what bounds a
    stolen refresh token's useful life."""
    _sweep_sessions()
    sid = secrets.token_urlsafe(32)
    now = time.time()
    session = {
        "subject": claims["sub"],
        # DISPLAY AND AUDIT ONLY. Never a join key, never a policy input.
        "username": claims.get("preferred_username") or "",
        "email": claims.get("email") or "",
        "name": claims.get("name") or "",
        # The realm that authenticated this session; the verifiers have
        # already refused any other, so this is the configured issuer.
        "issuer": claims.get("iss", ""),
        # Kept for sign-out's `id_token_hint` and nothing else. Never sent to
        # the browser: /auth/me builds its body field by field.
        "id_token": id_token,
        # SERVER-SIDE ONLY, exactly like `id_token` above — never a cookie, a
        # response body, or a log line. The one value that lets a session
        # outlive the short-lived ID token; see get_session.
        "refresh_token": refresh_token,
        # Absolute time. 0 (also covers a missing/zero refresh_expires_in)
        # means "no refresh is possible" — get_session reads that as "cannot
        # renew", not "never expires".
        "refresh_expires": (now + refresh_expires_in) if refresh_expires_in
                           else 0,
        "expires": min(now + SESSION_CEILING, float(claims.get("exp", 0))
                       or now + SESSION_CEILING),
        "hard_expires": now + SESSION_CEILING,
        # Sliding mode only: the last request that counted as activity.
        "last_active": now,
    }
    with _sessions_lock:
        _sessions[sid] = session
    return sid, session


class _RefreshRejected(AuthError):
    """The provider refused the refresh grant (HTTP 400/401 — e.g.
    invalid_grant: the user logged out or was disabled, or revoked the
    session at the provider). This ends the session; see get_session."""


def _refresh_tokens(refresh_token: str) -> dict:
    """Call the token endpoint with grant_type=refresh_token.

    Same confidential-client Basic auth and internalized endpoint as
    complete_login. Raises `_RefreshRejected` for a provider-issued refusal
    and plain `AuthError` (via `_http_json`) for everything else — a
    network failure, a timeout, or a non-401/400 HTTP status — which
    get_session treats as the provider being unreachable rather than as a
    revocation, because those two outcomes mean opposite things for a
    session still inside the lifetime the provider already granted."""
    basic = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }).encode()
    try:
        return _http_json(
            _internalize(metadata()["token_endpoint"]), data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Authorization": f"Basic {basic}"})
    except AuthError as exc:
        if getattr(exc, "http_status", None) in (400, 401):
            raise _RefreshRejected(str(exc)) from exc
        raise


def _end_session(sid: str, reason: str) -> None:
    """Drop a session and say why. The reason is a fixed word; never the
    sid, a token or a claim."""
    with _sessions_lock:
        _sessions.pop(sid, None)
    log.info("SESSION_ENDED reason=%s mode=%s", reason, SESSION_MODE)


def _sweep_sessions() -> None:
    """Drop the sessions get_session would drop without calling the provider.

    Mirrors get_session's no-provider endings, in the same order, so a session
    gets the same reason either way. `expires` alone is NOT an ending: it is
    the renewal-due time, and a session past it with a usable refresh token
    renews on its next lookup, so sweeping on it would silently sign out
    renewable sessions."""
    now = time.time()
    ended = []
    with _sessions_lock:
        for sid, s in list(_sessions.items()):
            if (SESSION_MODE == "sliding"
                    and now - s.get("last_active", 0) > SESSION_IDLE):
                reason = "idle"
            elif s.get("hard_expires", 0) < now:
                reason = "ceiling"
            elif s["expires"] < now and (
                    not s.get("refresh_token")
                    or s.get("refresh_expires", 0) < now):
                reason = "no_refresh"
            else:
                continue
            _sessions.pop(sid, None)
            ended.append(reason)
    for reason in ended:
        log.info("SESSION_ENDED reason=%s mode=%s swept=true",
                 reason, SESSION_MODE)


def session_expires_at(session: dict) -> float:
    """When this session will end if the viewer does nothing more."""
    if SESSION_MODE == "sliding":
        return min(session.get("last_active", 0) + SESSION_IDLE,
                   session["hard_expires"])
    return session["hard_expires"]


def get_session(sid: str | None, touch: bool = True) -> dict | None:
    """Look up a session, renewing it against the provider when `expires`
    is within REFRESH_LEAD_S (or already past it) but the session has not
    reached `hard_expires` — see create_session for what each bound means.

    THE LEAD WINDOW CHANGES *WHEN RENEWAL IS ATTEMPTED*, NOT WHAT FAIL-CLOSED
    MEANS. Entering the lead window early is not the same fact as the
    session having actually expired, so a session that reaches the window
    with nothing to renew with (no refresh token, or one past its own
    `refresh_expires`) simply keeps serving the snapshot it already has
    until `expires` — the bound it was granted — rather than being dropped
    on the first request inside the window. Only once `expires` has itself
    passed does "cannot renew" become "gone": see the `actually_expired`
    branch below.

    FAIL CLOSED, as before, once that line is crossed: no refresh token, a
    refresh token past `refresh_expires`, or `hard_expires` already
    reached. When the provider REJECTS the refresh (expired/revoked grant)
    or answers with a different `sub`, the session is dropped the same
    way. When the provider is merely UNREACHABLE (or answers with a
    non-rejection HTTP error), the session is kept until `refresh_expires`
    — the lifetime it already granted — and `expires` is pushed forward by
    RENEW_RETRY_S so this is not retried on every single request while the
    provider is down.

    SLIDING MODE adds an idle bound: a session whose last activity is older
    than SESSION_IDLE is dropped before any renewal is considered. `touch`
    says whether this lookup counts as activity (the session check and the
    login/logout lookups pass False). Fixed mode ignores both."""
    if not sid:
        return None
    with _sessions_lock:
        s = _sessions.get(sid)
        if s is None:
            return None
        snapshot = dict(s)

    now = time.time()
    if SESSION_MODE == "sliding":
        if now - snapshot.get("last_active", 0) > SESSION_IDLE:
            _end_session(sid, "idle")
            return None
        if touch:
            with _sessions_lock:
                cur = _sessions.get(sid)
                if cur is not None:
                    cur["last_active"] = now
            snapshot["last_active"] = now
    actually_expired = snapshot["expires"] < now
    renewal_due = now >= snapshot["expires"] - REFRESH_LEAD_S
    if not renewal_due:
        return snapshot

    if (not snapshot.get("refresh_token")
            or snapshot.get("refresh_expires", 0) < now
            or snapshot.get("hard_expires", 0) < now):
        if not actually_expired:
            # Inside the lead window, nothing to renew with, but the bound
            # this session was granted has not been reached — still valid.
            # See the docstring: due-for-renewal is not the same claim as
            # expired, and must not be dropped early.
            return snapshot
        _end_session(sid, "ceiling" if snapshot.get("hard_expires", 0) < now
                     else "no_refresh")
        return None

    # RENEWAL. RACE NOTE: the HTTP call below runs with _sessions_lock
    # released, so two requests that both find renewal due can both call
    # the provider concurrently ("accept-the-race", chosen over a
    # per-session in-flight flag because the race is harmless: both calls
    # renew the SAME session, both succeed or fail together in practice,
    # and whichever write lands last under the lock below simply wins —
    # there is no cross-session effect to guard against).
    try:
        tokens = _refresh_tokens(snapshot["refresh_token"])
    except _RefreshRejected:
        _end_session(sid, "refresh_rejected")
        return None
    except AuthError as exc:
        with _sessions_lock:
            cur = _sessions.get(sid)
            if cur is None:
                return None
            cur["expires"] = time.time() + RENEW_RETRY_S
            result = dict(cur)
        log.info("SESSION_RENEW_DEFERRED reason=%s", type(exc).__name__)
        return result

    new_id_token = tokens.get("id_token") or ""
    try:
        if not new_id_token:
            raise AuthError("refresh response carried no id_token")
        claims = verify_id_token(new_id_token)
        if claims.get("sub") != snapshot["subject"]:
            raise AuthError("refreshed token's subject differs from the "
                            "session's")
    except AuthError:
        _end_session(sid, "subject_mismatch")
        return None

    new_refresh_token = tokens.get("refresh_token") or snapshot["refresh_token"]
    refresh_expires_in = int(tokens.get("refresh_expires_in") or 0)
    new_refresh_expires = (now + refresh_expires_in) if refresh_expires_in \
        else snapshot.get("refresh_expires", 0)

    with _sessions_lock:
        cur = _sessions.get(sid)
        if cur is None:
            return None
        cur["id_token"] = new_id_token
        cur["refresh_token"] = new_refresh_token
        cur["refresh_expires"] = new_refresh_expires
        # Never past hard_expires — that bound is never extended, including
        # here.
        cur["expires"] = min(now + SESSION_CEILING,
                             float(claims.get("exp", 0)) or now + SESSION_CEILING,
                             cur["hard_expires"])
        result = dict(cur)
    log.info("SESSION_RENEWED")
    return result


def destroy_session(sid: str | None) -> None:
    if sid:
        with _sessions_lock:
            _sessions.pop(sid, None)


def cookie_header(sid: str) -> str:
    parts = [f"{COOKIE_NAME}={sid}", "Path=/", "HttpOnly",
             f"SameSite={COOKIE_SAMESITE}", f"Max-Age={SESSION_CEILING}"]
    if COOKIE_SECURE:
        parts.append("Secure")
    return "; ".join(parts)


def clear_cookie_header() -> str:
    parts = [f"{COOKIE_NAME}=", "Path=/", "HttpOnly",
             f"SameSite={COOKIE_SAMESITE}", "Max-Age=0"]
    if COOKIE_SECURE:
        parts.append("Secure")
    return "; ".join(parts)


def session_id_from_cookies(cookie_header_value: str | None) -> str | None:
    if not cookie_header_value:
        return None
    for part in cookie_header_value.split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE_NAME:
            return v or None
    return None
