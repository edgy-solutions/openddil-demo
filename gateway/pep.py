#!/usr/bin/env python3
"""Read-path policy enforcement point — ADR-0029 Phase 4.

PLACEMENT: a per-tier reverse proxy in front of Electric's shape endpoint,
co-located with the tier's Electric and its Topaz. The PEP goes at the one
read surface users actually touch, on the tier that serves them, and nothing
else may reach that surface.

Why not the alternatives, recorded so they are not re-litigated:

  * Frontend filtering — bypassed by anyone with a dev-tools tab. Not
    enforcement.
  * Postgres row-level security — strongest in principle, but Electric reads
    via replication as its OWN database role, not as the end user, so RLS
    never sees who is asking. Dead on arrival for this read path.
  * Per-nation stores — ADR-0029 already rejected it. One store, filtered
    reads, or the coalition liaison case breaks.
  * Inside Electric — no policy hook exists, and modifying it forks a
    dependency.

LOCALITY. The decision is taken from the tier's own Topaz against the tier's
own bundle. Under severance the tier keeps deciding with no reachback, which
is ADR-0029 §6's capstone property and the sentence no cloud-side system can
say.

THIS COMPONENT CONTAINS NO AUTHORIZATION LOGIC (ADR-0029 §1). It gathers
attributes, asks Topaz, and applies the answer verbatim. The WHERE clause it
composes is a TRANSPORT for the decision, not a second decision — which is
why the PDP returns a set of nations rather than a predicate. A transport
cannot disagree with what it carries; a second rule engine can.

STDLIB ONLY, ON PURPOSE. No new image, no wheels to resolve at start-up, no
network at boot. The source is delivered from the runtime bundle into a
stock python image. A component that will refuse requests should not have a
dependency that can fail to install.

THE WAN CONTROL ROUTE (GET /proxies/, GET/POST /proxies/uplink and
/proxies/<child id>) is not a read-path decision -- it is an operator
action with a blast radius (severing or restoring a tier's uplink). A link
is a child tier's uplink to its parent, one toxiproxy proxy each. A PEP
addresses only its own uplink and the uplinks of its direct children; any
other path is a 404. No session is a 401; a subject the PDP does not know
is a 403; any known subject is forwarded to the DDIL sever mechanism. Both
GET and POST are gated -- a read of a link's state is no less a capability
than flipping it. The same route also sets a link's latency, jitter and
bandwidth, and the listing shows them.

THE EXERCISE CONTROL ROUTE (GET /exercise/status, POST /exercise/op/<op>)
is demo apparatus gated exactly like the WAN control route: no session is
a 401; a subject the PDP does not know is a 403; any known subject is
forwarded. This gateway forwards ONLY to exercise/control.py's own HTTP
surface; no route here ever reaches the adapter endpoint or the
simulator -- control.py is the only thing that calls the adapter, and
this file never learns its address. The subject header sent upstream is always this session's own
subject, never a client-supplied one.
"""
from __future__ import annotations

import codecs
import contextlib
import datetime
import html
import json
import logging
import math
import os
import re
import hashlib
import secrets
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple

import egress_view
import manual_qa
import oidc
import region_combine
import reports_view

# The contracts label library, vendored as byte copies (see vendor/SOURCE.md).
# `gateway/vendor` goes on the path here so the import works whether pytest
# runs from the repo root or the gateway runs as `python gateway/pep.py`.
_VENDOR_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
if _VENDOR_DIR not in sys.path:
    sys.path.insert(0, _VENDOR_DIR)
from openddil_labels import pdp as _label_pdp  # noqa: E402
from openddil_labels import rollup as _label_rollup  # noqa: E402
from openddil_labels.door import (  # noqa: E402
    ROLE_NOT_NAMED_FOR_DIMENSION, DoorAccepted, DoorRefused, _declaring, check_dims,
    check_site_dims, check_site_withdrawal)
from dis_assign.assign import _parse_match as _sidecar_parse_match  # noqa: E402
from openddil_labels.admission import DIMENSION_UNDECLARED, VALUE_OUT_OF_VOCABULARY  # noqa: E402
from openddil_labels.lk1 import compile_lk1  # noqa: E402
from openddil_labels.policy import Policy, PolicyError, policy_from_data  # noqa: E402
from openddil_labels.stamp import Stamped, declared_from_row, stamp  # noqa: E402

# --- configuration ----------------------------------------------------------
ELECTRIC = os.environ["OPENDDIL_ELECTRIC_URL"].rstrip("/")
# Electric's shared secret (secure mode). Unset or empty means Electric is not
# in secure mode and no secret is sent. Only the PEP holds it: it is appended
# to upstream /v1/shape requests and never reaches a browser, a log or a body.
ELECTRIC_SECRET = os.environ.get("OPENDDIL_ELECTRIC_SECRET", "").strip()


def _electric_url(path: str, params=()) -> str:
    """Upstream Electric URL for `path` with `params` (dict or pairs).

    Any client-supplied `secret`/`api_secret` is dropped; the configured
    secret, when there is one, is appended. The returned string carries the
    secret: never log it, put it in an exception message or send it onward.
    Log the path and the table instead.
    """
    items = params.items() if hasattr(params, "items") else params
    pairs = [(k, v) for k, v in items if k not in ("secret", "api_secret")]
    if ELECTRIC_SECRET:
        pairs.append(("secret", ELECTRIC_SECRET))
    return f"{ELECTRIC}{path}?" + urllib.parse.urlencode(pairs)


def _scrub(text) -> str:
    """str(text) with the Electric secret (raw or url-encoded) removed."""
    out = str(text)
    if ELECTRIC_SECRET:
        for v in (ELECTRIC_SECRET, urllib.parse.quote(ELECTRIC_SECRET),
                  urllib.parse.quote_plus(ELECTRIC_SECRET)):
            out = out.replace(v, "***")
    return out

# Every shape the PEP opens upstream is created with compaction. Electric
# (1.6.2) keeps a shape's change log forever unless the shape was created
# with the request parameter experimental_compaction=true; it is per shape,
# runs about every 10 minutes, keeps the last 2 complete chunks and merges
# older entries by key. Without it a fleet shape's log grows with uptime and
# every cold offset=-1 client replays all of it (lab: 3.1 GB, ~4 min before
# HQ showed the fleet). Subquery shapes reject the flag; the policy clauses
# here are plain predicates and no frontend `where` uses a subquery. Off
# ("false"/"0") restores the unbounded log. A client-sent value is dropped.
ELECTRIC_COMPACTION = os.environ.get(
    "OPENDDIL_ELECTRIC_COMPACTION", "true").strip().lower() not in ("false", "0")
TOPAZ = os.environ["OPENDDIL_TOPAZ_URL"].rstrip("/")
LISTEN_PORT = int(os.getenv("OPENDDIL_PEP_PORT", "8080"))
SUBJECT_HEADER = os.getenv("OPENDDIL_SUBJECT_HEADER", "X-OpenDDIL-Subject")
TOPAZ_TIMEOUT = float(os.getenv("OPENDDIL_TOPAZ_TIMEOUT", "2.0"))

# THE EGRESS PANE, REACHED THROUGH THIS PEP RATHER THAN DIRECTLY. The
# pane (egress/pane_api.py) answers once, for every nation on the wire; this
# PEP is the only place a viewer's own nations are known, so it is the only
# place that answer can be narrowed before it reaches a browser. Empty means
# "no pane at this tier", same meaning as ELECTRIC/TOPAZ being required: a
# deployment that has not wired a pane gets a clean 404, not a guess.
EGRESS_PANE = os.getenv("OPENDDIL_EGRESS_PANE_URL", "").rstrip("/")

# --- the service-client picture route ------------------------------------------
# GET /picture?event_id=<id>, authenticated by an OAuth2 Bearer access token
# (client_credentials) from this realm. The PEP maps the token's client to a
# release destination itself; the consumer never names one. Empty URL means
# "not wired at this tier": a clean 404, same convention as EGRESS_PANE.
PICTURE_URL = os.getenv("OPENDDIL_PICTURE_URL", "").rstrip("/")
PICTURE_AUDIENCE = os.getenv("OPENDDIL_PICTURE_AUDIENCE", "openddil-picture")


def _parse_picture_clients(raw: str) -> dict:
    """JSON object of client id -> destination. Anything malformed yields an
    EMPTY map (so every client is refused), never a partial one."""
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        logging.getLogger("pep").error("OPENDDIL_PICTURE_CLIENTS is not valid "
                                       "JSON; no clients are entitled")
        return {}
    if (not isinstance(parsed, dict)
            or not all(isinstance(k, str) and isinstance(v, str) and v
                       for k, v in parsed.items())):
        logging.getLogger("pep").error("OPENDDIL_PICTURE_CLIENTS must map "
                                       "strings to non-empty strings; no "
                                       "clients are entitled")
        return {}
    return parsed


PICTURE_CLIENTS = _parse_picture_clients(os.getenv("OPENDDIL_PICTURE_CLIENTS", ""))

# --- the CM write path --------------------------------------------------------
# ONE route, one write, one topic. A filing for an asset owned by another tier
# is refused with 409. Empty means "not wired at this tier", the
# same meaning ELECTRIC/TOPAZ/EGRESS_PANE being unset already carries: a
# deployment that has not configured a write path gets a clean 404, not a
# half-working route.
CM_INTAKE_URL = os.getenv("OPENDDIL_CM_INTAKE_URL", "").rstrip("/")
REPORT_SOURCE = os.getenv("OPENDDIL_REPORT_SOURCE", "operator_report")
MAX_CM_BODY_BYTES = int(os.getenv("OPENDDIL_MAX_CM_BODY_BYTES", str(8 * 1024)))

# --- the manual question service ---------------------------------------------
# A maintainer's question about the asset in view, delegated through this
# gateway to the manual question service and scoped to the data modules
# (DMCs) the maintainer is actually looking at. Empty means "not wired at
# this tier", the same meaning CM_INTAKE_URL/EGRESS_PANE being unset already
# carry: a deployment with no answering service gets a clean 404, not a
# half-working route.
MANUAL_QA_URL = os.getenv("OPENDDIL_MANUAL_QA_URL", "").rstrip("/")
MANUAL_QA_TOKEN_FILE = os.getenv("OPENDDIL_MANUAL_QA_TOKEN_FILE", "")
MANUAL_QA_TIMEOUT = float(os.getenv("OPENDDIL_MANUAL_QA_TIMEOUT", "10.0"))
MAX_MANUAL_ASK_BODY_BYTES = int(os.getenv("OPENDDIL_MAX_MANUAL_ASK_BODY_BYTES", str(16 * 1024)))


def _manual_qa_token() -> str | None:
    """RFC 8693 token exchange (ADR-0046, noted for later) replaces this
    bearer-token forward once the manual question service's own OIDC client
    is issued. Until then: a configured token file's contents, verbatim, or
    no Authorization header at all -- the stub's own posture."""
    if not MANUAL_QA_TOKEN_FILE:
        return None
    try:
        with open(MANUAL_QA_TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip() or None
    except Exception as exc:  # noqa: BLE001 -- a config read, not a request
        log.error("could not read OPENDDIL_MANUAL_QA_TOKEN_FILE=%s: %s",
                  MANUAL_QA_TOKEN_FILE, exc)
        return None

# --- how much of a shape this process is willing to hold at once -------------
#
# THE OUTAGE THIS EXISTS FOR (2026-09-18). Every tier PEP was OOMKilled (exit
# 137) in a loop and the browser showed FEED UNAVAILABLE on every panel. Not a
# leak -- idle they sat flat at 17-19 MiB for minutes. Two things multiplied:
#
#   * the proxy did `payload = resp.read()` -- the WHOLE shape body resident
#     before a byte was forwarded; and
#   * ThreadingHTTPServer spawns one unbounded thread per connection, so the
#     resident total was (bytes per shape) x (however many requests arrived).
#
# One client load was measured at 10.05 MiB, of which `tactical_events` alone
# was 10.00 MiB. Nine shapes, a reconnecting browser, a 256 MiB cap.
#
# RAISING THE LIMIT WOULD NOT HAVE FIXED IT. It would have changed how many
# concurrent shapes the process survives before dying -- the same mistake as
# sizing a Restate by its memory limit while its RocksDB budget was a fraction
# OF that limit. A cap is only a sizing if something bounds what runs beneath
# it. Streaming removes the per-request body; the semaphore bounds the
# multiplier. Both, or neither is a bound.
MAX_INFLIGHT_SHAPES = int(os.getenv("OPENDDIL_MAX_INFLIGHT_SHAPES", "8"))
STREAM_CHUNK = int(os.getenv("OPENDDIL_STREAM_CHUNK", "65536"))
MAX_REFETCH_BODY = 64 * 1024  # a 409 must-refetch body is small; cap the read

# A live=true request does not hold a body -- it holds at most one
# STREAM_CHUNK, the same as any other delta -- it holds a THREAD, idle,
# waiting up to ~20s for Electric's next change. Sharing _inflight between
# the two meant eight quiet long-polls on tables nothing was writing to
# occupied every slot the body bound exists for, and a ninth shape -- even a
# live poll on a table changing every 2s -- queued behind them. Measured: a
# row written every 2s arrived at the browser in batches of 7, 18-30s after
# it was written, while polling Electric directly delivered each write in
# 0.1s. The fix is a second, separately-sized bound for the idle wait, not a
# bigger MAX_INFLIGHT_SHAPES -- that number is still what one snapshot body
# measured, and raising it to cover idle long-polls would be sizing the body
# bound by a cost that has nothing to do with bodies.
MAX_INFLIGHT_LIVE = int(os.getenv("OPENDDIL_MAX_INFLIGHT_LIVE", "64"))

# A SHAPE THIS LARGE IS A FINDING, NOT A REQUEST. Logged per response so the
# read path has the dimension it lacked: nothing measured shape bytes, so a
# table that had quietly grown to 10 MiB looked exactly like one that had not
# until the process died. Warned, never refused -- a PEP that drops a shape
# because it is big turns a capacity problem into an availability one, and the
# operator needs the number, not a blank panel.
SHAPE_WARN_BYTES = int(os.getenv("OPENDDIL_SHAPE_WARN_BYTES", str(2 * 1024 * 1024)))

# Bounds CONCURRENCY, not queueing: a request that cannot get a slot waits. The
# alternative -- refusing -- makes a busy gateway indistinguishable from a
# broken one at the panel, which is the confusion this whole corpus exists to
# remove.
_inflight = threading.BoundedSemaphore(MAX_INFLIGHT_SHAPES)

# The live long-poll's own bound. Separate from _inflight on purpose -- see
# the comment above MAX_INFLIGHT_LIVE. Both bounds exist; this does not raise
# the body bound, it stops idle waits from borrowing its slots.
_inflight_live = threading.BoundedSemaphore(MAX_INFLIGHT_LIVE)

# --- how the subject is established ------------------------------------------
# TWO MODES, CHOSEN AT BOOT, MUTUALLY EXCLUSIVE. This is deliberately NOT a
# fallback inside one path, and the distinction is the whole point:
#
#   oidc    the browser completes an authorization-code flow against Keycloak
#           and holds an httpOnly session cookie. Tokens never reach
#           JavaScript. This is the mode a deployment runs.
#   header  the subject arrives in a trusted header. For the scripted suite
#           and for a PEP that is reachable only in-cluster.
#
# WHY THIS IS NOT `ALLOW_MOCK_AUTH` WEARING A HAT. That defect — inherited as
# a design constraint from dag-tools, where it was found and retired — was a
# branch INSIDE the real path that converted an authorizer exception into
# allow-by-default. A request could take the bypass at runtime without anyone
# choosing it.
#
# Here the mode is fixed before the first request. In `oidc` mode the header
# is NEVER READ: there is no input a caller can supply that selects the other
# mode, and no failure that falls back to it. A misconfigured OIDC refuses to
# start rather than degrading (see oidc.enabled()). Every decision record
# carries the mode that produced its subject, so the audit trail can never be
# ambiguous about which one was live.
try:
    AUTH_MODE = "oidc" if oidc.enabled() else "header"
except oidc.AuthError as _exc:
    print(f"FATAL: {_exc}", file=sys.stderr)
    raise SystemExit(2)

# The single searchable marker. An operator facing a sudden 403 storm gets ONE
# string to grep, and "authz is broken" cannot be confused with "authz denied
# you" — which is precisely the distinction a fail-open erases. Inherited
# verbatim in shape from dag-tools/central_gateway, whose ALLOW_MOCK_AUTH
# fail-open was found, fixed and retired with its interim; the constraint is
# stronger for coming from a demonstrated pattern with a demonstrated remedy.
DENY_MARKER = "TOPAZ AUTHZ DENIED"

# The egress pane's `kind` query param, forwarded verbatim when present and
# nowhere else validated before it reaches the pane. Short, opaque, no
# spaces or path-breaking characters -- the same shape as the kind registry
# itself uses (kinds.py), not a schema this gateway has any business
# knowing.
KIND_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s [pep] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("pep")

# Plain-words causes for the sign-in-could-not-continue page, keyed by
# oidc.LoginStateError.cause. An unknown cause is shown raw (escaped).
_LOGIN_STATE_WHY = {
    "missing": "the sign-in cookie was missing (cookies blocked, or a "
               "different browser or tab)",
    "expired": "the sign-in took too long and its cookie aged out",
    "bad_signature": "the sign-in cookie was altered",
    "state_mismatch": "this sign-in was started in another tab",
    "replayed": "this sign-in link was already used (Back or reload "
                "after signing in)",
}

def _load_fault_catalog(path: str) -> dict | None:
    """The per-platform-variant catalog built by
    tools/fault_catalog/build_fault_catalog.py, or None when the route is
    simply not configured at this tier (path unset) or the file could not
    be read/parsed (fail closed, logged, same as an unset path -- a broken
    config must not silently look like "zero variants").

    `{"variants": {}}` is a valid, successfully-parsed catalog (zero
    variants) and is NOT None: the write route stays served even then,
    because reports without a fault code are always allowed."""
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            catalog = json.load(f)
    except Exception as exc:  # noqa: BLE001 -- a config read, not a request
        log.error("could not read OPENDDIL_FAULT_CATALOG_PATH=%s: %s", path, exc)
        return None
    if not isinstance(catalog, dict) or not isinstance(catalog.get("variants"), dict):
        log.error("OPENDDIL_FAULT_CATALOG_PATH=%s is not a fault-catalog object", path)
        return None
    return catalog


# OPENDDIL_FAULT_CODES_PATH served one global flat code list and let an
# MRAD be offered (and the gateway accept) another variant's codes, such as
# a transmission fault that does not exist on it. Retired in favour of
# OPENDDIL_FAULT_CATALOG_PATH, below. If the old env is still set, say so
# once at import and do not read it -- a silent ignore here would leave an
# operator who set the old var believing it still worked.
_legacy_fault_codes_path = os.getenv("OPENDDIL_FAULT_CODES_PATH", "")
if _legacy_fault_codes_path:
    log.error(
        "OPENDDIL_FAULT_CODES_PATH=%s is set but no longer read; it served one "
        "global fault-code list. Set OPENDDIL_FAULT_CATALOG_PATH instead, to a "
        "catalog generated per platform variant by "
        "openddil-demo/tools/fault_catalog/build_fault_catalog.py.",
        _legacy_fault_codes_path,
    )

# Read once at import, like every other upstream config in this file. Tests
# reach past this by setting the module attribute directly (see
# test_pep_cm_write.py) rather than by re-importing, because this module's
# fakes are started once per test module.
FAULT_CATALOG = _load_fault_catalog(os.getenv("OPENDDIL_FAULT_CATALOG_PATH", ""))

def _load_source_bands(path: str) -> dict | None:
    """The per-variant band file (ADR-0053): for each platform variant, and
    for each of the three sources, a field name mapped to {value: band}.
    None when the path is unset, the file is missing, or it does not parse
    (logged, never a crash): /cm/sources then serves with every band null.
    A band is a per-source fact; nothing here combines two sources."""
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            bands = json.load(f)
    except FileNotFoundError:
        log.warning("OPENDDIL_SOURCE_BANDS_PATH=%s not found; bands will be null", path)
        return None
    except Exception as exc:  # noqa: BLE001 -- a config read, not a request
        log.error("could not read OPENDDIL_SOURCE_BANDS_PATH=%s: %s", path, exc)
        return None
    if not isinstance(bands, dict) or not isinstance(bands.get("variants"), dict):
        log.error("OPENDDIL_SOURCE_BANDS_PATH=%s is not a source-bands object", path)
        return None
    return bands


SOURCE_BANDS = _load_source_bands(os.getenv("OPENDDIL_SOURCE_BANDS_PATH", ""))

# The one field each source's band is read from.
_BAND_FIELD = {"observed": "operational_status", "declared": "overall_status",
               "derived": "overall_severity"}
_BANDS = ("ready", "limited", "not-ready")

# The decision log — ADR-0029 Phase 5's mechanism.
#
# Topaz's own decision_logger is NOT configurable on this build (both
# `plugins` and `decision_logger` are rejected with "'config.Config' has
# invalid keys", and the co-located reasoning plane running the same
# generation carries no such block either). So there is no second, independent
# record and this one is the audit trail rather than defence in depth.
#
# It records EVERY decision, allow and deny alike. Loud on failure and silent
# on success is exactly the shape that leaves an authorization system with no
# positive audit trail — the asymmetry ADR-0029 explicitly says not to repeat.
decisions = logging.getLogger("pep.decision")


def new_decision_id() -> str:
    """A short, unique id minted per request and used in two places at once.

    IT IS THE SAME STRING THE USER SEES AND THE OPERATOR GREPS. A refusal
    screen that says "not authorized" and nothing else forces the person who
    was refused and the person who can explain it to correlate by timestamp,
    which fails the moment two people are refused in the same second. A
    reference id makes "why was I denied?" answerable in one query, and it is
    safe to show because it identifies a decision RECORD, not the data."""
    return secrets.token_hex(4).upper()


# Set by the chart (openddil-helm `openddil.realmVersion`) to a digest of the
# realm's inputs whenever per-tier identity replicas exist; it lets an
# accreditor ask which realm a decision's subject was authenticated against.
REALM_VERSION = os.getenv("OPENDDIL_REALM_VERSION", "unversioned")


def record_decision(**fields) -> None:
    """One JSON line per decision: user, attributes, policy version, outcome,
    timestamp. Structured because the demo reads it back and an operator
    greps it, and those want the same record rather than two."""
    fields.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    fields.setdefault("auth_mode", AUTH_MODE)
    # The verifiers refuse any token whose iss is not ISSUER, so for an
    # authenticated decision the configured issuer IS the token's issuer;
    # stamping it in one place covers every decision path.
    fields.setdefault("issuer", oidc.ISSUER if oidc.enabled() else "")
    fields.setdefault("realm_version", REALM_VERSION)
    fields.setdefault("filter", "key" if LABEL_KEY_FILTER else "predicate")
    decisions.info("DECISION %s", json.dumps(fields, sort_keys=True))


# --- shape-handle binding ---------------------------------------------------
# THE BYPASS THAT LOOKS LIKE A CACHING DETAIL, AND IS AN AUTHORIZATION HOLE.
#
# A handle is Electric's id for a shape DEFINITION — table + where + columns
# — not a grant issued to one session. Electric mints the SAME handle for
# two requests that happen to carry the same table/where/columns, because
# from Electric's side those ARE the same shape; it has no idea a policy was
# ever involved. So a handle cannot be owned by a single session, and two
# sessions legitimately sharing one view (the same
# person open in two tabs, or two people with identical entitlements) are
# both entitled to resume it. Each session instead holds its OWN binding per
# view it was itself served.
#
# A binding is only ever created from that session's own ALLOWED request,
# stored under this session's principal paired with the view — (table,
# where, columns) — that request's forwarded predicate actually was: the
# composed client+policy predicate, not just the client's half of it. So
# presenting a handle back is accepted only where this exact session was
# itself served it for this exact view. A different session never matches.
# Neither does this same session asking about a different view: a different
# table, or the same table once its entitlements (and so its composed
# `where`) have changed.
#
# In-memory and per-process, which is honest about its limits: a gateway
# restart forgets every binding, and clients then re-request from offset -1.
# That fails CLOSED (an unknown handle is refused, not trusted), which is the
# correct direction for the failure. A multi-replica deployment needs shared
# storage here; Slice 1 runs one replica and says so rather than pretending.
_FeedKey = tuple[str, tuple[str, str, str]]
_feeds: dict[_FeedKey, list[str]] = {}
_feeds_lock = threading.Lock()

# Newest last; oldest dropped past this. Electric rotates the handle on a
# must-refetch, so a session that has been resuming the same view for a
# while accumulates more than one live handle for it, and all of them must
# keep working until the client itself moves off them.
MAX_HANDLES_PER_FEED = 8


# The binding key is PRINCIPAL (the session id in oidc mode, the subject in
# header mode), paired with the view, not the subject alone. Stricter, and
# for a reason worth stating: two concurrent sessions for one person are two
# separate grants, and a handle bound under one is not resumable under the
# other just because the person is the same. A session that has been logged
# out or has expired holds no bindings at all and so cannot resume a shape
# it opened, which is the behaviour a revoked session ought to have. An
# entitlement change does not need its own check here — it changes the
# composed `where`, which changes the view, which means the old bindings
# are simply for a view that no longer exists for this principal.
def bind_handle(principal: str, view: tuple[str, str, str], handle: str) -> None:
    if not handle:
        return
    key = (principal, view)
    with _feeds_lock:
        handles = _feeds.setdefault(key, [])
        if handle in handles:
            handles.remove(handle)
        handles.append(handle)
        del handles[:-MAX_HANDLES_PER_FEED]


def handle_belongs_to(principal: str, view: tuple[str, str, str], handle: str) -> bool:
    with _feeds_lock:
        handles = _feeds.get((principal, view), [])
    return handle in handles


# --- element-state shapes: grammar, holders, grace, metrics -------------------
# `asset_element_state` holds one row per node of a sample tree, so an
# unbounded shape on it is the whole tree. The client may therefore only ask
# for a bounded slice: one asset, optionally under one prefix, to a depth no
# more than two below the prefix. Anything else is refused, never rewritten.
ELEMENT_TABLE = "asset_element_state"
ELEMENT_DELETE_UPSTREAM = os.getenv(
    "OPENDDIL_PEP_ELEMENT_DELETE_UPSTREAM", "false").strip().lower() == "true"
VIEWER_SHAPE_MAX = int(os.getenv("OPENDDIL_PEP_VIEWER_SHAPE_MAX", "8"))
GRACE_S = float(os.getenv("OPENDDIL_PEP_ELEMENT_GRACE_S", "30"))
HOLDER_IDLE_S = float(os.getenv("OPENDDIL_PEP_HOLDER_IDLE_S", "120"))

# --- shape handle age ---
# Ceiling on how old a served handle may be, in seconds. 0 is off: ages are
# still measured, nothing is counted as over. A check, not an enforcement.
SHAPE_CEILING_S = float(os.getenv("OPENDDIL_PEP_SHAPE_CEILING_S", "0"))
if SHAPE_CEILING_S < 0:
    raise ValueError("OPENDDIL_PEP_SHAPE_CEILING_S must be >= 0, got "
                     f"{SHAPE_CEILING_S}")
# Period after which a handle is deleted upstream once; Electric then answers
# the next read with 409 and a new handle. 0 is off. Needs the ceiling declared.
SHAPE_ROTATE_S = float(os.getenv("OPENDDIL_PEP_SHAPE_ROTATE_S", "0"))
_ROT_NAMES = "OPENDDIL_PEP_SHAPE_ROTATE_S / OPENDDIL_PEP_SHAPE_CEILING_S"
if SHAPE_ROTATE_S < 0:
    raise ValueError(f"{_ROT_NAMES}: rotate must be >= 0, got {SHAPE_ROTATE_S}")
if SHAPE_ROTATE_S > 0 and SHAPE_CEILING_S == 0:
    raise ValueError(f"{_ROT_NAMES}: rotate > 0 needs the ceiling declared (> 0)")
if SHAPE_ROTATE_S > 0 and SHAPE_ROTATE_S >= SHAPE_CEILING_S:
    raise ValueError(f"{_ROT_NAMES}: rotate ({SHAPE_ROTATE_S}) must be below the "
                     f"ceiling ({SHAPE_CEILING_S})")
# Idle sweep: a shape nobody reads any more is never presented, so rotation never
# touches it and it grows in Electric's store for good. The sweeper deletes
# upstream any handle this PEP bound that has not been read for longer than this
# many seconds. 0 is off. Rotation bounds the shapes still in use; the sweeper
# removes the ones no longer in use.
# Scope: handles THIS process has seen, whether bound for a client through the
# proxy or by one of the PEP's own bounded reads (_follow_shape), which are
# tracked, rotated and swept like the rest, plus the handles an earlier process
# saved to OPENDDIL_PEP_HANDLE_STATE_FILE when that is set (see
# adopt_handle_state). Without the file, a handle bound by an earlier PEP
# process and never presented since is not swept. A shape created by any
# client other than the PEP never is. The state is per process, so it is correct only
# because each PEP runs one replica: with two, one would sweep a handle the
# other is serving.
# It must exceed the time after which a session with no requests has ended (the
# session TTL in fixed mode, the inactivity period in sliding mode): a handle
# unread for longer than that can only be presented again by a session that
# stayed active on other reads, or a new one. Electric answers such a request
# 409 and the client refetches the shape: a refetch, never lost data.
SHAPE_IDLE_S = float(os.getenv("OPENDDIL_PEP_SHAPE_IDLE_S", "0"))
if SHAPE_IDLE_S < 0:
    raise ValueError(f"OPENDDIL_PEP_SHAPE_IDLE_S must be >= 0, got {SHAPE_IDLE_S}")
if oidc.SESSION_MODE == "sliding":
    _SESSION_INACTIVE_S, _SESSION_INACTIVE_VAR = (
        oidc.SESSION_IDLE, "OPENDDIL_SESSION_IDLE_SECONDS")
else:
    _SESSION_INACTIVE_S, _SESSION_INACTIVE_VAR = (
        oidc.SESSION_TTL, "OPENDDIL_SESSION_TTL_SECONDS")
if SHAPE_IDLE_S > 0 and SHAPE_IDLE_S <= _SESSION_INACTIVE_S:
    raise ValueError(
        f"OPENDDIL_PEP_SHAPE_IDLE_S ({SHAPE_IDLE_S}) must be above the session's "
        f"inactivity end ({_SESSION_INACTIVE_S}s, from {_SESSION_INACTIVE_VAR})")
SHAPE_SWEEP_EVERY_S = 60.0  # how often the sweeper runs
_now = time.monotonic  # the only clock the handle-age code reads; tests replace it
_wall = time.time      # wall clock, used only to carry ages across a restart
# Handle state file: the per-tier record of the handles this process tracks, so
# the next process adopts them with their true age. "" is off.
HANDLE_STATE_FILE = os.getenv("OPENDDIL_PEP_HANDLE_STATE_FILE", "")
HANDLE_STATE_EVERY_S = float(os.getenv("OPENDDIL_PEP_HANDLE_STATE_EVERY_S", "30"))
if HANDLE_STATE_EVERY_S < 1:
    raise ValueError(
        f"OPENDDIL_PEP_HANDLE_STATE_EVERY_S must be >= 1, got {HANDLE_STATE_EVERY_S}")
HANDLE_STATE_MAX = 10000
_born_lock = threading.Lock()
_handle_born: dict[str, list] = {}   # handle -> [table, born, last_seen, source]
# source is "proxy" (bound for a client) or "bounded" (a _follow_shape read); first wins
_over_ceiling: dict[str, int] = {}   # table -> reads on a handle past the ceiling
_over_logged: set[str] = set()       # handles already logged once
_rotated: set[str] = set()           # handles already deleted upstream once
_ROT_OUTCOMES = ("deleted", "not_found", "refused", "upstream_error")
_rotations: dict[str, int] = {o: 0 for o in _ROT_OUTCOMES}
_idle_deletes: dict[str, int] = {o: 0 for o in _ROT_OUTCOMES}


def _shape_delete_url(handle: str) -> str:
    # The one place the DELETE URL is built; it carries the secret, so never log it.
    return _electric_url("/v1/shape", [("handle", handle)])


def _log_handle_bound(table: str, handle: str, source: str = "proxy") -> None:
    # Table and handle only: the URL and the where clause carry the secret.
    if source == "bounded":
        log.info("SHAPE HANDLE BOUND table=%s handle=%s source=bounded", table, handle)
    else:
        log.info("SHAPE HANDLE BOUND table=%s handle=%s", table, handle)


def _src_suffix(source: str) -> str:
    return " source=bounded" if source == "bounded" else ""


def note_handle_born(table: str, handle: str,
                     source: str = "proxy") -> tuple[bool, bool, float]:
    """Record a handle the upstream just answered with. Born never moves, and
    the first source to see a handle keeps it.

    Returns (new, rotate, age). rotate is True only for a bounded read of a
    bounded handle past SHAPE_ROTATE_S that was not rotated before; the handle
    is then already in _rotated and the caller deletes it once its rows are
    complete. Proxy callers ignore the result."""
    if not handle:
        return False, False, 0.0
    now = _now()
    rotate = False
    age = 0.0
    with _born_lock:
        ent = _handle_born.get(handle)
        new = ent is None
        if new:
            _handle_born[handle] = [table, now, now, source]
        else:
            ent[2] = now
            age = now - ent[1]
            if (source == "bounded" and ent[3] == "bounded" and SHAPE_ROTATE_S > 0
                    and age > SHAPE_ROTATE_S and handle not in _rotated):
                rotate = True
                _rotated.add(handle)
    if new:
        _log_handle_bound(table, handle, source)
    return new, rotate, age


def shape_age_check(table: str, handle: str) -> float:
    """Age in seconds of a handle a client presents; counts it if over the ceiling.

    A handle never seen is entered with born = now and reads 0: a PEP restart
    forgets births, so it ages old handles from the restart. The request is
    still forwarded either way; the ceiling is a check, not an enforcement.
    """
    now = _now()
    with _born_lock:
        ent = _handle_born.get(handle)
        bound = ent is None
        if bound:
            _handle_born[handle] = [table, now, now, "proxy"]
            age = 0.0
            rotate = first = False
        else:
            ent[2] = now
            age = now - ent[1]
            rotate = (SHAPE_ROTATE_S > 0 and age > SHAPE_ROTATE_S
                      and handle not in _rotated)
            if rotate:
                _rotated.add(handle)
            if SHAPE_CEILING_S > 0 and age > SHAPE_CEILING_S:
                _over_ceiling[table] = _over_ceiling.get(table, 0) + 1
                first = handle not in _over_logged
                _over_logged.add(handle)
            else:
                first = False
    if bound:
        _log_handle_bound(table, handle)
        return 0.0
    if first:
        log.warning("SHAPE OVER CEILING table=%s age_s=%d ceiling_s=%d handle=%s",
                    table, age, SHAPE_CEILING_S, handle)
    if rotate:
        _rotate_handle(table, handle, age)
    return age


def _delete_handle_upstream(handle: str) -> str:
    """DELETE the handle upstream; the outcome, one of _ROT_OUTCOMES. Rotation
    and the idle sweep both use it, so their outcome mapping cannot drift."""
    req = urllib.request.Request(_shape_delete_url(handle), method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=10):
            return "deleted"
    except urllib.error.HTTPError as exc:
        return {404: "not_found", 405: "refused"}.get(exc.code, "upstream_error")
    except Exception:  # noqa: BLE001
        return "upstream_error"


def _rotate_handle(table: str, handle: str, age: float, source: str = "proxy") -> None:
    """Delete the handle upstream, once. The request that follows is forwarded
    after this returns; Electric answers it 409 and the 409 path binds the new one.

    No retry: the handle is already in _rotated. The over-ceiling count is what
    catches a handle that keeps living.
    """
    outcome = _delete_handle_upstream(handle)
    with _born_lock:
        _rotations[outcome] += 1
        if source == "bounded":
            # A bounded read always starts at offset=-1 and never presents a
            # handle again, so nothing is left to track.
            _forget_handle_locked(handle)
    # Never the URL: _shape_delete_url may carry a secret later.
    (log.info if outcome in ("deleted", "not_found") else log.warning)(
        "SHAPE ROTATED table=%s handle=%s age_s=%d outcome=%s" + _src_suffix(source),
        table, handle, age, outcome)


def _forget_handle_locked(handle: str) -> None:
    _handle_born.pop(handle, None)
    _over_logged.discard(handle)
    _rotated.discard(handle)


_idle_warned: set[str] = set()  # handles whose failed idle delete was logged once


def shape_idle_sweep() -> int:
    """Delete upstream every handle unread for longer than SHAPE_IDLE_S.

    Returns the number of DELETEs sent. A handle whose DELETE is refused or
    fails stays tracked with last_seen unmoved, so the next pass retries it.
    """
    if SHAPE_IDLE_S <= 0:
        return 0
    now = _now()
    todo: list[tuple[str, str, str]] = []
    with _born_lock:
        for h, ent in list(_handle_born.items()):
            if now - ent[2] <= SHAPE_IDLE_S:
                continue
            if h in _rotated:
                _forget_handle_locked(h)  # rotation already deleted it upstream
                _idle_warned.discard(h)
            else:
                todo.append((h, ent[0], ent[3]))
    sent = 0
    for handle, table, source in todo:
        with _born_lock:
            ent = _handle_born.get(handle)
            if ent is None or handle in _rotated:
                continue
            idle = _now() - ent[2]
            if idle <= SHAPE_IDLE_S:
                continue  # read meanwhile
        outcome = _delete_handle_upstream(handle)
        sent += 1
        ok = outcome in ("deleted", "not_found")
        with _born_lock:
            _idle_deletes[outcome] += 1
            if ok:
                _forget_handle_locked(handle)
                _idle_warned.discard(handle)
                warn = False
            else:
                warn = handle not in _idle_warned
                _idle_warned.add(handle)
        # Never the URL: it carries the secret.
        if ok:
            log.info("SHAPE IDLE DELETED table=%s handle=%s idle_s=%d outcome=%s"
                     + _src_suffix(source), table, handle, idle, outcome)
        elif warn:
            log.warning("SHAPE IDLE DELETED table=%s handle=%s idle_s=%d outcome=%s"
                        + _src_suffix(source), table, handle, idle, outcome)
    return sent


def _shape_sweeper() -> None:
    while True:
        time.sleep(SHAPE_SWEEP_EVERY_S)
        try:
            shape_idle_sweep()
        except Exception:  # noqa: BLE001
            log.exception("shape idle sweep failed")


_state_writes: dict[str, int] = {"ok": 0, "error": 0}
_state_adopted: dict[str, int] = {"proxy": 0, "bounded": 0}
_state_last: bytes | None = None    # the bytes last written
_state_warned: set[str] = set()     # error kinds already logged


def _electric_id() -> str:
    # A hash, so the file never holds the URL or its secret.
    base = ELECTRIC.split("?", 1)[0]
    return hashlib.sha256(base.encode()).hexdigest()[:16]


def save_handle_state() -> str:
    """Write the tracked handles to HANDLE_STATE_FILE: "ok", "unchanged" or
    "error". The file is replaced whole, so a reader sees the old or the new."""
    global _state_last
    path = HANDLE_STATE_FILE
    if not path:
        return "unchanged"
    mono, wall = _now(), _wall()
    with _born_lock:
        snap = [(h, e[0], e[3], e[1], e[2], h in _rotated)
                for h, e in _handle_born.items()]
    snap.sort(key=lambda r: r[4], reverse=True)     # most recently seen first
    snap = sorted(snap[:HANDLE_STATE_MAX], key=lambda r: r[0])
    doc = {
        "version": 1, "tier": PEP_TIER, "electric_id": _electric_id(),
        "written_at": int(wall),
        "handles": [{"handle": h, "table": t, "source": src,
                     "born_wall": int(wall - (mono - born)),
                     "last_seen_wall": int(wall - (mono - seen)),
                     "rotated": rot} for h, t, src, born, seen, rot in snap],
    }
    data = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if data == _state_last:
        return "unchanged"
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        kind = type(exc).__name__
        with _born_lock:
            _state_writes["error"] += 1
            first = kind not in _state_warned
            _state_warned.add(kind)
        if first:
            log.warning("SHAPE HANDLE STATE WRITE FAILED error=%s", kind)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return "error"
    _state_last = data
    with _born_lock:
        _state_writes["ok"] += 1
    return "ok"


def adopt_handle_state() -> int:
    """Load the handles an earlier process saved; the number adopted. Called
    once, before any thread starts. A file that does not fit this process is
    left alone (the first save replaces it) and nothing is adopted."""
    path = HANDLE_STATE_FILE
    if not path:
        return 0
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        log.info("SHAPE HANDLES ADOPTED count=0 reason=no_file")
        return 0
    except OSError:
        log.warning("SHAPE HANDLES NOT ADOPTED reason=unreadable")
        return 0
    try:
        doc = json.loads(raw.decode("utf-8"))
        if not isinstance(doc, dict) or not isinstance(doc.get("handles"), list):
            raise ValueError("shape")
    except (ValueError, UnicodeDecodeError):
        log.warning("SHAPE HANDLES NOT ADOPTED reason=unreadable")
        return 0
    if doc.get("version") != 1:
        log.warning("SHAPE HANDLES NOT ADOPTED reason=version")
        return 0
    if doc.get("tier") != PEP_TIER:
        log.warning("SHAPE HANDLES NOT ADOPTED reason=tier_changed")
        return 0
    if doc.get("electric_id") != _electric_id():
        log.warning("SHAPE HANDLES NOT ADOPTED reason=electric_changed")
        return 0
    mono, wall = _now(), _wall()
    counts = {"proxy": 0, "bounded": 0}
    n_rot = 0
    lines = []
    with _born_lock:
        for ent in doc["handles"]:
            try:
                h, tbl, src = ent["handle"], ent["table"], ent["source"]
                born = mono - max(0.0, wall - float(ent["born_wall"]))
                seen = mono - max(0.0, wall - float(ent["last_seen_wall"]))
                if (not isinstance(h, str) or not h or not isinstance(tbl, str)
                        or src not in counts or h in _handle_born):
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            _handle_born[h] = [tbl, born, seen, src]
            counts[src] += 1
            if ent.get("rotated") is True:
                _rotated.add(h)
                n_rot += 1
            lines.append((tbl, h, src, mono - born, mono - seen))
        _state_adopted.update(counts)
    for tbl, h, src, age, idle in lines:
        log.info("SHAPE HANDLE ADOPTED table=%s handle=%s source=%s age_s=%d idle_s=%d",
                 tbl, h, src, age, idle)
    try:
        file_age = wall - float(doc.get("written_at", wall))
    except (TypeError, ValueError):
        file_age = 0.0
    log.info("SHAPE HANDLES ADOPTED count=%d proxy=%d bounded=%d rotated=%d "
             "file_age_s=%d", len(lines), counts["proxy"], counts["bounded"],
             n_rot, file_age)
    return len(lines)


def _handle_state_writer() -> None:
    while True:
        time.sleep(HANDLE_STATE_EVERY_S)
        try:
            save_handle_state()
        except Exception:  # noqa: BLE001
            log.exception("handle state save failed")


def _born_prune_locked(now: float) -> None:
    if SHAPE_IDLE_S > 0:
        return  # the sweeper is then the only thing that removes an entry
    cutoff = max(3600.0, 2 * SHAPE_CEILING_S)
    for h in [h for h, e in _handle_born.items() if now - e[2] > cutoff]:
        del _handle_born[h]
    _over_logged.intersection_update(_handle_born)
    _rotated.intersection_update(_handle_born)
PEP_TIER = os.getenv("OPENDDIL_PEP_TIER", "unknown").strip() or "unknown"
METRICS_PORT = int(os.getenv("OPENDDIL_PEP_METRICS_PORT", "9464"))

_EL_ASSET = r"[A-Za-z0-9:._-]+"
_EL_PREFIX = r"[A-Za-z0-9-]+(?:/[A-Za-z0-9-]+)*"
_EL_PLAIN = re.compile(
    r"\s*asset_id\s*=\s*'(" + _EL_ASSET + r")'\s+AND\s+depth\s*<=\s*([0-9]+)\s*",
    re.IGNORECASE)
_EL_UNDER = re.compile(
    r"\s*asset_id\s*=\s*'(" + _EL_ASSET + r")'\s+AND\s+element_path\s+LIKE\s+'("
    + _EL_PREFIX + r")/%'\s+AND\s+depth\s*<=\s*([0-9]+)\s*", re.IGNORECASE)


def element_where_refusal(params: dict[str, list[str]]) -> str | None:
    """None when the element-state request is inside the grammar, else the
    cause to refuse with. Strict on purpose: it matches whole strings."""
    cause = "element shape: where outside the prefix-and-depth grammar"
    for name in params:
        if name == "log" or name.startswith(("subset__", "params")):
            return "element shape: narrowing parameters are not accepted on this table"
    if not (params.get("columns") or [""])[0].strip():
        return "element shape: columns are required"
    wheres = params.get("where") or []
    if len(wheres) != 1:
        return cause
    m = _EL_PLAIN.fullmatch(wheres[0])
    if m:
        return None if int(m.group(2)) <= 1 else "element shape: depth over the bound"
    m = _EL_UNDER.fullmatch(wheres[0])
    if m:
        bound = m.group(2).count("/") + 2
        return None if int(m.group(3)) <= bound else "element shape: depth over the bound"
    return cause


# One lock for all of it. ONE PEP REPLICA IS ASSUMED: these counts live in
# process memory, so scaling the PEP out needs a shared store first.
_el_lock = threading.Lock()
_el_views: dict[tuple, dict] = {}   # view -> {holders, grace, handle}
_el_counts = {"refusals": 0, "deleted": 0, "upstream_error": 0,
              "skipped_flag_off": 0, "reacquired": 0}


def _el_sweep_locked(now: float) -> None:
    for view, st in list(_el_views.items()):
        for who, seen in list(st["holders"].items()):
            if now - seen >= HOLDER_IDLE_S:
                del st["holders"][who]
        if not st["holders"] and st["grace"] is None:
            _el_start_grace_locked(view, st)


def _el_start_grace_locked(view: tuple, st: dict) -> None:
    timer = threading.Timer(GRACE_S, _el_grace_expired, args=(view, ))
    timer.daemon = True
    st["grace"] = timer
    timer.start()


def _el_held_by(principal: str) -> int:
    return sum(1 for st in _el_views.values() if principal in st["holders"])


def element_acquire(principal: str, view: tuple) -> str:
    """'refused' past the per-viewer bound, else 'new' or 'held' (whether this
    principal already held the view). Check and add are one step under the
    lock, so concurrent reads cannot both slip past the bound."""
    now = time.monotonic()
    with _el_lock:
        _el_sweep_locked(now)
        st = _el_views.get(view)
        held = st is not None and principal in st["holders"]
        if not held and _el_held_by(principal) >= VIEWER_SHAPE_MAX:
            _el_counts["refusals"] += 1
            return "refused"
        if st is None:
            st = _el_views[view] = {"holders": {}, "grace": None, "handle": ""}
        if st["grace"] is not None:
            st["grace"].cancel()
            st["grace"] = None
            _el_counts["reacquired"] += 1
        st["holders"][principal] = now
        return "held" if held else "new"


def element_release(principal: str, view: tuple) -> None:
    with _el_lock:
        _el_sweep_locked(time.monotonic())
        st = _el_views.get(view)
        if st is None or principal not in st["holders"]:
            return
        del st["holders"][principal]
        if not st["holders"] and st["grace"] is None:
            _el_start_grace_locked(view, st)


def element_note_handle(view: tuple, handle: str) -> None:
    if not handle:
        return
    with _el_lock:
        st = _el_views.get(view)
        if st is not None:
            st["handle"] = handle


def _el_grace_expired(view: tuple) -> None:
    with _el_lock:
        st = _el_views.get(view)
        if st is None or st["holders"] or st["grace"] is None:
            return
        del _el_views[view]
        handle = st["handle"]
        for k in [k for k in _screen_last if k[1] == view]:
            del _screen_last[k]
    if not ELEMENT_DELETE_UPSTREAM:
        outcome = "skipped_flag_off"
    else:
        outcome = "upstream_error"
        if handle:
            # Handle alone: with a table, Electric matches the whole-table definition, not this view's.
            req = urllib.request.Request(_shape_delete_url(handle), method="DELETE")
            try:
                with urllib.request.urlopen(req, timeout=10):
                    outcome = "deleted"
            except Exception as exc:  # noqa: BLE001
                log.error("element view delete failed: %s", _scrub(exc))
    with _el_lock:
        _el_counts[outcome] += 1
    log.info("element view released outcome=%s", outcome)


def element_metrics_text() -> str:
    now = _now()
    with _born_lock:
        _born_prune_locked(now)
        ages: dict[str, int] = {}
        live: dict[str, int] = {}
        b_ages: dict[str, int] = {}
        b_live: dict[str, int] = {}
        for tbl, born, _seen, source in _handle_born.values():
            if source == "bounded":
                b_ages[tbl] = max(b_ages.get(tbl, 0), int(now - born))
                b_live[tbl] = b_live.get(tbl, 0) + 1
            else:
                ages[tbl] = max(ages.get(tbl, 0), int(now - born))
                live[tbl] = live.get(tbl, 0) + 1
        over = dict(_over_ceiling)
        rots = dict(_rotations)
        idles = dict(_idle_deletes)
        adopted = dict(_state_adopted)
        writes = dict(_state_writes)
        overdue = 0
        if SHAPE_IDLE_S > 0:
            limit = SHAPE_IDLE_S + 2 * SHAPE_SWEEP_EVERY_S
            # Both sources: an overdue handle is overdue whoever bound it.
            overdue = sum(1 for h, e in _handle_born.items()
                          if h not in _rotated and now - e[2] > limit)
    with _client_lock:
        drops = dict(_client_disconnects)
    with _el_lock:
        _el_sweep_locked(time.monotonic())
        counts = dict(_el_counts)
        screen = dict(_screen_counts)
        views = len(_el_views)
        per: dict[str, int] = {}
        for st in _el_views.values():
            for who in st["holders"]:
                per[who] = per.get(who, 0) + 1
    t = f'tier="{PEP_TIER}"'
    with _hold_drop_lock:
        dropped = dict(_hold_dropped)
    out = [
        "# TYPE openddil_pep_label_hold_dropped_total counter",
    ]
    for dim_name in sorted(dropped):
        out.append(f'openddil_pep_label_hold_dropped_total{{{t},dimension="{dim_name}"}} '
                   f'{dropped[dim_name]}')
    out += [
        "# TYPE openddil_pep_viewer_shape_refusals_total counter",
        f"openddil_pep_viewer_shape_refusals_total{{{t}}} {counts['refusals']}",
        "# TYPE openddil_pep_element_view_deletes_total counter",
    ]
    for o in ("deleted", "upstream_error", "skipped_flag_off", "reacquired"):
        out.append(f'openddil_pep_element_view_deletes_total{{{t},outcome="{o}"}} {counts[o]}')
    out += [
        "# TYPE openddil_pep_element_views gauge",
        f"openddil_pep_element_views{{{t}}} {views}",
        "# TYPE openddil_pep_viewer_shapes_max gauge",
        f"openddil_pep_viewer_shapes_max{{{t}}} {max(per.values(), default=0)}",
        "# TYPE openddil_delivery_messages_total counter",
    ]
    for c in ("transition", "value"):
        out.append('openddil_delivery_messages_total{%s,destination_kind="screen",'
                   'destination="pep",class="%s"} %d' % (t, c, screen[c]))
    out += [
        "# TYPE openddil_delivery_merged_total counter",
        f"openddil_delivery_merged_total{{{t}}} {screen['merged']}",
    ]
    # --- shape handle age ---
    out += [
        "# TYPE openddil_pep_shape_ceiling_seconds gauge",
        f"openddil_pep_shape_ceiling_seconds{{{t}}} {int(SHAPE_CEILING_S)}",
        "# TYPE openddil_pep_shape_handle_age_seconds gauge",
    ]
    for tbl, v in sorted(ages.items()):
        out.append(f'openddil_pep_shape_handle_age_seconds{{{t},table="{tbl}"}} {v}')
    out.append("# TYPE openddil_pep_shape_handles gauge")
    for tbl, v in sorted(live.items()):
        out.append(f'openddil_pep_shape_handles{{{t},table="{tbl}"}} {v}')
    # The two series above count proxy handles only; bounded reads have their own.
    out.append("# TYPE openddil_pep_bounded_shape_handle_age_seconds gauge")
    for tbl, v in sorted(b_ages.items()):
        out.append(f'openddil_pep_bounded_shape_handle_age_seconds{{{t},table="{tbl}"}} {v}')
    out.append("# TYPE openddil_pep_bounded_shape_handles gauge")
    for tbl, v in sorted(b_live.items()):
        out.append(f'openddil_pep_bounded_shape_handles{{{t},table="{tbl}"}} {v}')
    out.append("# TYPE openddil_pep_shape_over_ceiling_total counter")
    for tbl, v in sorted(over.items()) or [("", 0)]:
        out.append(f'openddil_pep_shape_over_ceiling_total{{{t},table="{tbl}"}} {v}')
    out += [
        "# TYPE openddil_pep_shape_rotate_seconds gauge",
        f"openddil_pep_shape_rotate_seconds{{{t}}} {int(SHAPE_ROTATE_S)}",
        "# TYPE openddil_pep_shape_rotations_total counter",
    ]
    for o in _ROT_OUTCOMES:
        out.append(f'openddil_pep_shape_rotations_total{{{t},outcome="{o}"}} {rots[o]}')
    out += [
        "# TYPE openddil_pep_shape_idle_seconds gauge",
        f"openddil_pep_shape_idle_seconds{{{t}}} {int(SHAPE_IDLE_S)}",
        "# TYPE openddil_pep_shape_idle_deletes_total counter",
    ]
    for o in _ROT_OUTCOMES:
        out.append(
            f'openddil_pep_shape_idle_deletes_total{{{t},outcome="{o}"}} {idles[o]}')
    out += [
        "# TYPE openddil_pep_shape_idle_overdue gauge",
        f"openddil_pep_shape_idle_overdue{{{t}}} {overdue}",
        "# TYPE openddil_pep_shape_handles_adopted gauge",
    ]
    for src in ("proxy", "bounded"):
        out.append(f'openddil_pep_shape_handles_adopted{{{t},source="{src}"}} {adopted[src]}')
    out.append("# TYPE openddil_pep_handle_state_writes_total counter")
    for o in ("ok", "error"):
        out.append(f'openddil_pep_handle_state_writes_total{{{t},outcome="{o}"}} {writes[o]}')
    out.append("# TYPE openddil_pep_client_disconnects_total counter")
    for srv in ("pep", "metrics"):
        out.append(
            f'openddil_pep_client_disconnects_total{{{t},server="{srv}"}} {drops[srv]}')
    return "\n".join(out) + "\n"


_client_lock = threading.Lock()
_client_disconnects: dict[str, int] = {"pep": 0, "metrics": 0}
_DROPPED = (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)


class _PepHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that counts a dropped client instead of printing the
    socketserver traceback for it. Any other error keeps the full traceback."""

    server_label = "pep"

    def handle_error(self, request, client_address):  # noqa: D401
        exc = sys.exc_info()[1]
        if isinstance(exc, _DROPPED):
            with _client_lock:
                _client_disconnects[self.server_label] = (
                    _client_disconnects.get(self.server_label, 0) + 1)
            # No client address: it identifies a person's machine.
            log.debug("client disconnected server=%s error=%s",
                      self.server_label, type(exc).__name__)
            return
        super().handle_error(request, client_address)


class _MetricsHTTPServer(_PepHTTPServer):
    server_label = "metrics"


class MetricsHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] != "/metrics":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = element_metrics_text().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _el_sweeper() -> None:
    while True:
        time.sleep(max(0.5, min(HOLDER_IDLE_S / 2, 10.0)))
        with _el_lock:
            _el_sweep_locked(time.monotonic())


def start_metrics_server(port: int = METRICS_PORT) -> ThreadingHTTPServer:
    srv = _MetricsHTTPServer(("0.0.0.0", port), MetricsHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# --- the screen window on live element reads -----------------------------------
# A live read on an element view is held here and answered once: value updates
# for one element are folded into one message and released when the window has
# run, but a state transition (an insert, a delete, or an update touching one
# of the transition columns) and any control other than up-to-date release the
# held messages at once. No window delays, merges or drops a transition.
# Upstream is always asked for replica=default, so an update carries only the
# changed columns plus the key, and a transition shows in the keys of its value.
SCREEN_WINDOW_S = float(os.getenv("OPENDDIL_PEP_SCREEN_WINDOW_S", "1.0"))
SCREEN_POLL_TIMEOUT_S = 30.0
SCREEN_MIN_POLL_S = 0.05
TRANSITION_COLUMNS = frozenset(("tx_active", "rx_active", "moved_by", "health_band"))
_screen_counts = {"transition": 0, "value": 0, "merged": 0}
_screen_last: dict[tuple, float] = {}   # (principal, view) -> last delivery, monotonic


def _screen_control(msg) -> str | None:
    hdr = msg.get("headers") if isinstance(msg, dict) else None
    ctl = hdr.get("control") if isinstance(hdr, dict) else None
    return ctl if isinstance(ctl, str) else None


def _screen_is_transition(msg: dict) -> bool:
    hdr = msg.get("headers") if isinstance(msg.get("headers"), dict) else {}
    op = hdr.get("operation")
    if op != "update":
        return True   # insert, delete, and anything unrecognised: never held
    value = msg.get("value")
    return not isinstance(value, dict) or any(c in value for c in TRANSITION_COLUMNS)


def _screen_fold(held: list, latest: dict, msg: dict) -> bool:
    """Append `msg` to `held`, or fold a value update into the latest earlier
    message for its key. True when it was folded."""
    key = msg.get("key")
    prior = latest.get(key)
    if prior is not None and not _screen_is_transition(msg):
        prior["value"].update(msg["value"])
        return True
    held.append(msg)
    op = (msg.get("headers") or {}).get("operation")
    if op not in ("insert", "update") or not isinstance(msg.get("value"), dict):
        latest.pop(key, None)
    else:
        latest[key] = msg
    return False


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    return isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)


def _screen_collect(path: str, base_params: list, principal: str, view: tuple):
    """Poll upstream from the client's offset and gather one answer.

    Returns ("flush", electric_headers, body, handle) or ("refetch", herr, body).
    Any other upstream failure is raised, and held data is dropped with it: the
    client re-reads from its own offset, so nothing is lost."""
    with _el_lock:
        last = _screen_last.get((principal, view))
    now = time.monotonic()
    deadline = (last if last is not None else now) + SCREEN_WINDOW_S
    fixed = [(k, v) for k, v in base_params if k not in ("offset", "cursor", "handle")]
    cur = {k: v for k, v in base_params if k in ("offset", "cursor", "handle")}
    held: list = []
    latest: dict = {}
    merged = 0
    hdrs: list = []
    up_to_date = False
    while True:
        timeout = (SCREEN_POLL_TIMEOUT_S if not held
                   else max(SCREEN_MIN_POLL_S, deadline - time.monotonic()))
        url = _electric_url(path, fixed + list(cur.items()))
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                raw = resp.read()
                got = [(k, v) for k, v in resp.headers.items()
                       if k.lower().startswith("electric-")]
                handle = (resp.headers.get("electric-handle")
                          or resp.headers.get("electric-shape-id") or "")
        except urllib.error.HTTPError as herr:
            if herr.code != 409:
                raise
            try:
                body = herr.read(MAX_REFETCH_BODY + 1)[:MAX_REFETCH_BODY]
            finally:
                herr.close()
            return ("refetch", herr, body)
        except Exception as exc:  # noqa: BLE001
            if held and _is_timeout(exc):
                break
            raise
        batch = json.loads(raw)
        if not isinstance(batch, list):
            raise ValueError("electric answered a shape read with a non-array body")
        hdrs = got
        if handle:
            cur["handle"] = handle
        for name in ("offset", "cursor"):
            v = resp.headers.get(f"electric-{name}")
            if v:
                cur[name] = v
        up_to_date = False
        flush_now = False
        for msg in batch:
            ctl = _screen_control(msg)
            if ctl == "up-to-date":
                up_to_date = True
            elif ctl is not None or not isinstance(msg, dict):
                held.append(msg)
                flush_now = True
            else:
                if _screen_is_transition(msg):
                    flush_now = True
                if _screen_fold(held, latest, msg):
                    merged += 1
        if flush_now or not held or time.monotonic() >= deadline:
            break
    body_msgs = list(held)
    if up_to_date:
        body_msgs.append({"headers": {"control": "up-to-date"}})
    counts = {"transition": 0, "value": 0}
    for msg in held:
        if isinstance(msg, dict) and _screen_control(msg) is None:
            counts["transition" if _screen_is_transition(msg) else "value"] += 1
    with _el_lock:
        for c, n in counts.items():
            _screen_counts[c] += n
        _screen_counts["merged"] += merged
        if held:
            _screen_last[(principal, view)] = time.monotonic()
    body = json.dumps(body_msgs, separators=(",", ":")).encode()
    return ("flush", hdrs, body, cur.get("handle", ""))


# --- the PDP call -----------------------------------------------------------
class AuthzUnavailable(Exception):
    """Topaz could not be reached or did not answer usably.

    A SEPARATE TYPE FROM A DENY, on purpose. Both produce a 403 — the PEP
    fails closed — but they are different events and the decision log must
    keep them apart. Conflating them is how an outage gets read as a policy
    change, and how a policy change gets dismissed as an outage."""


def ask_topaz(subject: str) -> dict:
    """Ask the local Topaz what nations this subject may see.

    ONE call, ONE answer, ONE logged decision. A gateway that assembled a
    decision from several queries could log a combination that no single PDP
    evaluation ever produced."""
    body = json.dumps({
        "query": "x = data.openddil.releasability.decision",
        # `input` is a JSON *string*, not an object — Topaz's query API takes
        # it that way. Established by calling the running authorizer, not by
        # reading docs.
        "input": json.dumps({"subject": subject}),
        # REQUIRED, even though this policy authenticates nobody. Omitting it
        # returns `E30008 invalid argument: identity type UNKNOWN` — a 400,
        # which this gateway would correctly treat as PDP-unavailable and
        # refuse every request. IDENTITY_TYPE_NONE says "the caller has
        # already established who this is", which is exactly true here: the
        # gateway authenticates, the PDP decides.
        "identity_context": {"type": "IDENTITY_TYPE_NONE"},
    }).encode()
    req = urllib.request.Request(
        f"{TOPAZ}/api/v2/authz/query",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TOPAZ_TIMEOUT) as resp:
            if resp.status != 200:
                raise AuthzUnavailable(f"topaz returned HTTP {resp.status}")
            payload = json.load(resp)
    except AuthzUnavailable:
        raise
    except urllib.error.HTTPError as exc:
        raise AuthzUnavailable(f"topaz HTTP {exc.code}: {exc.reason}") from exc
    except Exception as exc:  # noqa: BLE001 — EVERY exception is a deny
        raise AuthzUnavailable(f"topaz unreachable: {exc}") from exc

    # Topaz wraps an OPA query result. Anything unexpected in the shape is
    # UNAVAILABLE rather than an empty decision: a malformed answer read as
    # "no nations" would silently become a deny-all outage that looks exactly
    # like correct enforcement of a revoked account.
    try:
        bindings = payload["response"]["result"][0]["bindings"]["x"]
        nations = sorted(set(bindings["allowed_nations"]))
        holds = _parse_holds(bindings.get("holds", {}))
        return {
            "allow": bool(bindings["allow"]),
            "allowed_nations": nations,
            # THE HOLDS: {dimension: [values]} the subject asserts, beyond
            # nation. Absent in an older bundle, which reads as none, so a
            # policy upgrade cannot look like an outage. A present value of
            # the wrong shape IS an unparseable answer. Never logged.
            "holds": holds,
            "policy_version": bindings["policy_version"],
            # WHICH ENTITLEMENTS CORPUS DECIDED. `policy_version` versions the
            # RULES; this versions the DATA, and they move independently — a
            # promotion changes one list in one file and touches no rule. A
            # record carrying only the rule version cannot answer "which
            # entitlements were in force when this person was allowed?", which
            # is the question an accreditor asks.
            #
            # `.get` with a default rather than a required key: an older
            # policy bundle that predates this field must not turn every
            # decision into an unparseable answer, which the PEP would
            # correctly report as a PDP outage — a policy upgrade should not
            # be able to look like an outage.
            "corpus_version": bindings.get("corpus_version", "unknown"),
            # THE SECOND AXIS — affordances within a tier, never rows. It is
            # carried here so the UI and the decision log agree about it, and
            # it is NOT consulted anywhere in this file: `allowed_nations` is
            # the whole of the filter. If that ever stops being true, it must
            # stop being true in the POLICY, not here.
            #
            # Defaulted like the rest, so an older bundle cannot turn every
            # decision into an unparseable answer the PEP reports as an
            # outage.
            "role": bindings.get("role", "observer"),
            "subject_known": bool(bindings["subject_known"]),
        }
    except AuthzUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AuthzUnavailable(f"unparseable topaz answer: {exc}") from exc


def _parse_holds(raw) -> dict:
    """A subject's holds from the PDP's answer: {dimension: [values]}, keys
    sorted, values sorted and de-duplicated. Nation is never a hold. A value
    of any other shape raises, and the message never carries the value."""
    if not isinstance(raw, dict):
        raise AuthzUnavailable("unparseable topaz answer: holds")
    out = {}
    for k, v in raw.items():
        if (not isinstance(k, str) or not k or k == "nation"
                or not isinstance(v, list) or not all(isinstance(m, str) for m in v)):
            raise AuthzUnavailable("unparseable topaz answer: holds")
        out[k] = sorted(set(v))
    return {k: out[k] for k in sorted(out)}


# Hierarchical holds dropped by _viewer, by dimension name.
_hold_dropped: dict[str, int] = {}
_hold_drop_lock = threading.Lock()


def _viewer(decision: dict) -> dict:
    """The admission viewer of a decision: its nations and its holds, each a
    list. Two held policies may type one dimension name differently, so a
    hierarchical hold is turned into its one level per policy, by
    _policy_viewer, and not here.

    A hold under a name some held policy types hierarchical that names any
    number of levels but one is ambiguous. It admits nothing under that
    policy, and it is counted and logged here, once per dimension, with the
    dimension and the number of levels, never a level value."""
    viewer = {"nation": list(decision["allowed_nations"]), **decision.get("holds", {})}
    hier = {d.name for p in (_held_policies() or {}).values()
            for d in p.declaration.dimensions if d.type == "hierarchical"}
    for name in sorted(hier & set(viewer)):
        if len(viewer[name]) != 1:
            with _hold_drop_lock:
                _hold_dropped[name] = _hold_dropped.get(name, 0) + 1
            log.warning("label hold dropped: dimension=%s names %d levels; "
                        "a hierarchical hold names one", name, len(viewer[name]))
    return viewer


def _policy_viewer(viewer: dict, policy: Policy) -> dict:
    """`viewer` as `policy` types it: a hierarchical hold is its one level,
    and is left out when it names any other number of levels."""
    out = dict(viewer)
    for dim in policy.declaration.dimensions:
        if dim.type == "hierarchical" and dim.name in out:
            held = out.pop(dim.name)
            if isinstance(held, list) and len(held) == 1:
                out[dim.name] = held[0]
    return out


# --- predicate composition --------------------------------------------------
def _sql_str(value: str) -> str:
    """Single-quoted SQL literal. Nations come from the PDP's answer, which
    comes from a PR-reviewed corpus, so this is defence in depth rather than
    the primary control — but a predicate builder that cannot quote is a
    predicate builder waiting for the day its input source changes."""
    return "'" + value.replace("'", "''") + "'"


# ---------------------------------------------------------------------------
# WHICH TABLES CAN BE PARTITIONED AT ALL (ADR-0029, table granularity)
# ---------------------------------------------------------------------------
# `policy_predicate` names `originator_nation` and `releasable_to`. A table
# without those columns cannot be filtered by it — and until 2026-09-06 the
# PEP forwarded the predicate anyway, Electric rejected the query, and the
# browser got a 502 that its panels rendered as "awaiting first emission".
#
# The behaviour was right by accident and wrong in how it said so: a rollup
# carrying no releasability labels CANNOT BE PARTITIONED, so it must not be
# served to anyone — the fully-entitled liaison included. That is
# deny-unlabeled operating at table granularity, and it deserves to be a
# stated decision with a cause rather than a SQL error three components
# away.
#
# The cause is `unlabelable`, and it is deliberately NOT phrased as a
# decision against the viewer. Nothing was decided about them: the data
# cannot be scoped, so there is no question to decide.
#
# EMPTY MEANS THE CHECK IS OFF, and that is announced at boot rather than
# assumed. A deployment that sets nothing keeps the pre-2026-09-06
# behaviour; the completeness gate is what verifies this list against the
# database, because a list in a chart and columns in a schema are two
# copies of one fact.
LABELED_TABLES = {
    t.strip() for t in os.getenv("OPENDDIL_LABELED_TABLES", "").split(",")
    if t.strip()
}

# ---------------------------------------------------------------------------
# THREE CLASSES, NOT TWO — because "unlabelable" was conflating four things
# ---------------------------------------------------------------------------
# The first cut of this refused every table without nation labels, which was
# correct for rollups and WRONG for infrastructure state: `edge_buffer_status`
# holds bridge lag and a severance flag, no asset data at all, and refusing it
# removed HQ's severance indicator — the very thing a severance recording
# exists to show. A single bucket called "cannot be partitioned" was hiding
# the fact that the tables in it could not be partitioned FOR DIFFERENT
# REASONS, and only one of those reasons implies "serve to nobody".
#
#   nation-filtered  carries originator_nation / releasable_to. The ADR-0029
#                    predicate applies. (LABELED_TABLES above.)
#
#   role-served      carries no asset data, so there is nothing to partition
#                    BY. Served to an authenticated subject with no nation
#                    filter. This is a DECLARED POSITION, not an oversight:
#                    infrastructure topology is visible to authenticated
#                    operators. Widening it to anything asset-bearing would
#                    be a bypass wearing this class's name.
#
#   subject-scoped   partitioned by WHO, not by nation. A subject sees their
#                    own rows; a subject whose role grants oversight sees all.
#                    `audit_log` is the case: your decisions are yours, an
#                    auditor's remit is everyone's.
#
# Anything in none of the three is refused, and that refusal is now a
# statement about one specific class of data rather than about everything the
# read path had not got to yet.
ROLE_SERVED_TABLES = {
    t.strip() for t in os.getenv("OPENDDIL_ROLE_SERVED_TABLES", "").split(",")
    if t.strip()
}

# "table:column" pairs — the column holding the subject a row belongs to.
SUBJECT_SCOPED_TABLES = {
    t.split(":", 1)[0].strip(): t.split(":", 1)[1].strip()
    for t in os.getenv("OPENDDIL_SUBJECT_SCOPED_TABLES", "").split(",")
    if t.strip() and ":" in t
}

# Roles that see every row of a subject-scoped table rather than their own.
OVERSIGHT_ROLES = {
    r.strip() for r in os.getenv("OPENDDIL_OVERSIGHT_ROLES", "auditor").split(",")
    if r.strip()
}

# --- the WAN control route ---------------------------------------------------
# The frontend's WAN-link toggle used to reach the DDIL sever mechanism's
# HTTP API directly (frontend/nginx.conf's old /proxies/ location) with no
# session and no check -- anyone who could reach the frontend could cut or
# restore a link. This route puts that control behind the same
# subject-then-Topaz sequence every other write in this file goes through.
# Empty URL means "not wired at this tier", the same meaning
# CM_INTAKE_URL/EGRESS_PANE/MANUAL_QA_URL being unset already carry.
WAN_CONTROL_URL = os.getenv("OPENDDIL_WAN_CONTROL_URL", "").strip().rstrip("/")


def _parse_csv_ordered(value: str) -> tuple[str, ...]:
    """Comma-separated values -> a tuple in the given order, stripped,
    empties dropped (the listing keeps the chart's child order)."""
    return tuple(r.strip() for r in value.split(",") if r.strip())


# A link is a child tier's uplink to its parent: one toxiproxy proxy named
# "uplink-<child id>". This PEP may address its own uplink and the uplinks
# of its DIRECT children, and nothing else. Any subject the PDP knows may
# read and flip them; there is no role gate.
#
# OPENDDIL_WAN_UPLINK: this tier's own proxy name, e.g. "uplink-region-east".
# `/proxies/uplink` resolves to it, so the frontend never needs to learn
# which tier it's served from. Unset means this tier has no uplink (HQ).
WAN_UPLINK = os.getenv("OPENDDIL_WAN_UPLINK", "").strip()

# OPENDDIL_WAN_UPLINK_PARENT: the parent tier's id, for display only.
WAN_UPLINK_PARENT = os.getenv("OPENDDIL_WAN_UPLINK_PARENT", "").strip()

# OPENDDIL_WAN_CHILDREN: direct child tier ids (comma-separated, order kept).
# `/proxies/<id>` forwards to "uplink-<id>" only for an id listed here.
WAN_CHILDREN = _parse_csv_ordered(os.getenv("OPENDDIL_WAN_CHILDREN", ""))


def _resolve_wan_route(path: str, method: str) -> tuple[str, str | None] | None:
    """Map a request path to a WAN-control route, or None for a 404.

    ("list", None)  GET /proxies/ -- the listing (never POST).
    ("link", name)  /proxies/uplink -> WAN_UPLINK (None if unset), or
                    /proxies/<id> -> "uplink-<id>" for an id in WAN_CHILDREN.

    Paths are exact: any sub-path (`/proxies/edge-01/toxics`) is None, and
    so is the bare proxy-name form (`/proxies/uplink-edge-01`).
    """
    prefix = "/proxies/"
    if not path.startswith(prefix):
        return None
    remainder = path[len(prefix):]
    if not remainder:
        return ("list", None) if method == "GET" else None
    if "/" in remainder:
        return None
    if remainder == "uplink":
        return ("link", WAN_UPLINK) if WAN_UPLINK else None
    if remainder in WAN_CHILDREN:
        return ("link", "uplink-" + remainder)
    return None


# --- the exercise control route ----------------------------------------------
# GET /exercise/status and POST /exercise/op/<op>, forwarded to
# exercise/control.py -- never to the adapter or the simulator directly (see
# _handle_exercise_control). Empty URL means "not wired at this tier", same
# meaning WAN_CONTROL_URL/CM_INTAKE_URL/EGRESS_PANE being unset already
# carry: the routes do not exist, 404, exactly like today.
EXERCISE_CONTROL_URL = os.getenv("OPENDDIL_EXERCISE_CONTROL_URL", "").strip().rstrip("/")
# A POSTed op waits longer than the status read: the reset press chains the
# running-check, the simulator pause and the Job create, and an adapter op
# may be a list of calls (each up to 5 s at control). A shorter wait here
# would answer "unavailable" for a press control goes on to carry out.
EXERCISE_STATUS_TIMEOUT_S = 5.0
EXERCISE_OP_TIMEOUT_S = 30.0


def _parse_roles_csv(raw: str) -> frozenset:
    return frozenset(r.strip() for r in raw.split(",") if r.strip())


# The five adapter ops stay open to any known subject. Every other POST op
# (the reset, any named sequence, any unknown word) is gated: fail closed.
EXERCISE_OPEN_OPS = frozenset({"pause", "resume", "stop", "restart", "run"})
# Roles that may press a gated exercise action (name kept for the env var).
EXERCISE_RESET_ROLES = _parse_roles_csv(os.getenv("OPENDDIL_EXERCISE_RESET_ROLES", "supervisor"))
# Roles that may close an open manual-discrepancy episode (POST
# /cm/discrepancy/resolve). Same shape as the reset gate above.
CM_RESOLVE_ROLES = _parse_roles_csv(os.getenv(
    "OPENDDIL_CM_RESOLVE_ROLES", "edge-operator,regional-operator,supervisor"))
# The reset's optional JSON body (the operator's confirmation to cancel open
# Restate work). Same rules as exercise/control.py, which validates again.
EXERCISE_RESET_BODY_MAX = 1024
EXERCISE_RESET_BODY_KEYS = frozenset({"confirm_cancel_open", "seen_open"})
EXERCISE_PREFLIGHT_PATH = "/exercise/reset/preflight"
EXERCISE_PREFLIGHT_TIMEOUT_S = 20.0


def _valid_reset_body(raw: bytes) -> bool:
    if not raw.strip():
        return True
    try:
        body = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(body, dict) or set(body) - EXERCISE_RESET_BODY_KEYS:
        return False
    flag = body.get("confirm_cancel_open", False)
    seen = body.get("seen_open", 0)
    return (isinstance(flag, bool)
            and isinstance(seen, int) and not isinstance(seen, bool) and seen >= 0)


EXERCISE_RESET_REFUSAL = ("Restart exercise needs the supervisor login: it destroys "
                          "exercise state and takes about 13 minutes.")


# --- asset arrivals: the declare panel's read and write (ADR-0050 s2) ---------
# Both routes are absent (404) unless the intake URL AND the edges this PEP
# owns are configured, the same "not wired at this tier" convention as
# CM_INTAKE_URL. Every authorization decision for a declaration is made here;
# the intake only carries the record.
ARRIVALS_INTAKE_URL = os.getenv("OPENDDIL_DECLARATION_INTAKE_URL", "").strip().rstrip("/")
ARRIVALS_EDGES = _parse_roles_csv(os.getenv("OPENDDIL_ARRIVALS_EDGES", ""))
ARRIVALS_DECLARE_ROLES = _parse_roles_csv(os.getenv(
    "OPENDDIL_ARRIVALS_DECLARE_ROLES", "edge-operator,regional-operator,supervisor"))
ARRIVALS_OWNING_TIER = os.getenv("OPENDDIL_ARRIVALS_OWNING_TIER", "root").strip() or "root"
RELEASABILITY_FILE = os.getenv("OPENDDIL_RELEASABILITY_FILE", "/ontology/releasability.yaml")
BASELINES_DIRS = os.getenv("OPENDDIL_BASELINES_DIRS", "/baselines")
MAX_ARRIVALS_BODY_BYTES = 8 * 1024
# The declaration door for dimensions (ADR-0055). Off by default: with it off
# `dims` in a declare body is an unknown field and POST /arrivals/amend-dims is
# an unknown route. On, it needs the held policy set (see DOOR_POLICIES).
ARRIVALS_DIMS = os.getenv("OPENDDIL_ARRIVALS_DIMS", "false").strip().lower() == "true"


def _env_hidden(value: str | None) -> bool:
    """Only the literal `false` (any case, surrounding space ignored) turns
    hiding off. Unset, empty, `true` or any other text keeps it on."""
    return (value or "").strip().lower() != "false"


# Whether an asset's existence is hidden from an account that may not read
# part of it. Only the literal `false` turns hiding off; the default is the
# strict one on purpose: a deployment that sets nothing discloses nothing.
ASSET_EXISTENCE_HIDDEN = _env_hidden(os.getenv("OPENDDIL_ASSET_EXISTENCE_HIDDEN"))
# The table whose rows are asset declarations.
DECLARATION_TABLE = "asset_declaration"
# How long an accepted declare or amend is remembered. Until the store shows it
# a later amend is refused; past this a record the projector refused no longer
# blocks the asset.
AMEND_PENDING_MAX_S = 300
# The site declaration door (ADR-0055 section 1a): POST and GET
# /declarations/site. Absent (404) unless its own intake URL AND the edges this
# PEP owns are configured. Judged with the same switch (ARRIVALS_DIMS) and
# the same held policies as the arrivals door.
SITE_DECLARATION_INTAKE_URL = os.getenv("OPENDDIL_SITE_DECLARATION_INTAKE_URL",
                                        "").strip().rstrip("/")
SITE_DECLARE_ROLES = _parse_roles_csv(os.getenv("OPENDDIL_SITE_DECLARE_ROLES", "supervisor"))
MAX_SITE_REASON_BYTES = 512
MAX_SITE_ID_CHARS = 200


def _parse_arrivals_units(raw: str) -> list:
    """JSON list of {"id","name"}. Malformed yields an EMPTY list (nothing
    is declarable), logged, as _parse_picture_clients does for its map."""
    if not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if (not isinstance(parsed, list)
            or not all(isinstance(u, dict) and isinstance(u.get("id"), str) and u["id"]
                       and isinstance(u.get("name"), str) for u in parsed)):
        logging.getLogger("pep").error("OPENDDIL_ARRIVALS_UNITS must be a JSON list of "
                                       '{"id","name"}; no units are declarable')
        return []
    return [{"id": u["id"], "name": u["name"]} for u in parsed]


ARRIVALS_UNITS = _parse_arrivals_units(os.getenv("OPENDDIL_ARRIVALS_UNITS", ""))


def _strip_yaml_comment(line: str) -> str:
    """`line` without a trailing `# comment`, leaving a `#` inside quotes
    alone (a colour is the quoted "#rrggbb", which a bare split would cut)."""
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_NATION_FIELD = re.compile(r"^[\"']?(name|color)[\"']?\s*:\s*(.*)$")
_FLOW_COMMA = re.compile(r",(?=(?:[^\"']|\"[^\"]*\"|'[^']*')*$)")


def _set_nation_field(entry: dict, field: str, raw: str) -> None:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        val = val[1:-1]
    if field == "name":
        if val:
            entry["name"] = val
    elif _HEX_COLOR.match(val):
        entry["color"] = val.lower()
    else:
        log.warning("nations.%s.color %r is not #rrggbb; ignored", entry["code"], val)


_ASSET_KEY = re.compile(r"""^(?:"([^"]+)"|'([^']+)'|(.+?))\s*:(?:\s|$)""")
_FIELD_KEY = re.compile(r"""^(?:"([^"]+)"|'([^']+)'|([^\s:"']+))\s*:(?:\s+(.*))?$""")
_rows_unreadable_logged = False
_rows_undated_logged = False


def _split_flow(inner: str) -> list[str]:
    """`inner` of a one-line flow mapping split on top-level commas: commas
    inside quotes or a [...] list stay with their item."""
    parts: list[str] = []
    cur: list[str] = []
    quote = None
    depth = 0
    for ch in inner:
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    parts.append("".join(cur))
    return parts


def _yaml_scalar_present(raw: str | None) -> bool:
    """True iff a scalar value is non-empty: not absent, not a bare null or
    `~`, not an empty string (bare or quoted)."""
    val = (raw or "").strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        return val[1:-1].strip() != ""
    return val not in ("", "~", "null", "Null", "NULL")


def _row_field_values(text: str) -> dict[str, str]:
    """{field: raw value} from one `key: value` item (a flow-form entry or a
    block-form line); {} when the item is not one."""
    m = _FIELD_KEY.match(text.strip())
    if not m:
        return {}
    return {m.group(1) or m.group(2) or m.group(3): m.group(4) or ""}


def _file_asset_ids() -> set[str]:
    """The ids keyed under `assets:` in the releasability file that DECLARE
    an asset, re-read on every call. A row declares only when it carries both
    `declared_by` and `declared_at` with a non-empty value (present, not null,
    not `~`, not an empty string); the date is not parsed. A row missing
    either is a default, not a declaration: its asset stays undeclared,
    listed and declarable, as one labelled by `default_originator_nation`
    does (ADR-0050 amendment of 2026-11-06; ADR-0055 s1a). Same test as the
    contracts' scripts/migrate_site_declarations.py. Same minimal indentation read as
    _deployment_nation_registry(); keys may be quoted, a row may be flow
    style on one line (a [...] list inside the braces is fine) or block
    style on deeper-indented lines, and `assets: {}` is none. An unreadable
    file yields no rows and is logged once; rows without the two fields are
    logged once per process, as a count only."""
    global _rows_unreadable_logged, _rows_undated_logged
    try:
        with open(RELEASABILITY_FILE, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError as exc:
        if not _rows_unreadable_logged:
            _rows_unreadable_logged = True
            log.warning("releasability file unreadable, treating as no asset rows: %s", exc)
        return set()
    rows: dict[str, dict[str, str]] = {}
    in_block = False
    key_indent = None
    current: dict[str, str] | None = None
    for line in lines:
        body = _strip_yaml_comment(line)
        if not body.strip():
            continue
        indent = len(body) - len(body.lstrip(" "))
        if not in_block:
            in_block = indent == 0 and body.strip() == "assets:"
            continue
        if indent == 0:
            break
        if key_indent is None:
            key_indent = indent
        if indent == key_indent:
            current = None
            m = _ASSET_KEY.match(body.strip())
            if not m:
                continue
            current = rows.setdefault(m.group(1) or m.group(2) or m.group(3), {})
            rest = body.strip()[m.end():].strip()
            if rest.startswith("{") and rest.endswith("}"):
                for item in _split_flow(rest[1:-1]):
                    current.update(_row_field_values(item))
        elif indent > key_indent and current is not None:
            current.update(_row_field_values(body))
    out = {k for k, v in rows.items()
           if _yaml_scalar_present(v.get("declared_by"))
           and _yaml_scalar_present(v.get("declared_at"))}
    undated = len(rows) - len(out)
    if undated and not _rows_undated_logged:
        _rows_undated_logged = True
        log.warning("%d releasability file asset rows have no declared_by/declared_at: "
                    "defaults, not declarations (ADR-0055 1a)", undated)
    return out


def _undeclared_row_visible(row: dict, allowed) -> bool:
    """Whether a telemetry row that is not yet declared may be listed,
    counted or declared by a viewer holding `allowed`. An UNLABELLED row
    (no originator_nation and no releasable_to) is visible to every viewer:
    the exception covers unlabelled rows only, so whoever may declare at this
    edge can declare them (ADR-0050 s3, s5). A labelled row follows the
    same rule as every other read (egress_view.is_visible), so a default- or
    row-labelled asset the viewer may not see is neither listed nor counted
    (ADR-0050 amendment of 2026-11-06)."""
    originator = row.get("originator_nation")
    releasable = _pg_array(row.get("releasable_to"))
    if not originator and not releasable:
        return True
    return egress_view.is_visible(
        {"originator_nation": originator, "releasable_to": releasable}, allowed)


def _deployment_nation_registry() -> list[dict]:
    """The entries under `nations:` in the releasability file, in file order,
    as {code, name, color}, re-read on every call. A minimal indentation-based
    read of that one mapping (the PEP stays stdlib-only and no YAML parser is
    available): the first indented key line sets the key indent, deeper lines
    are that entry's fields, a column-0 line ends the block. Both the flow
    form (`ATL: {name: X, color: "#rrggbb"}`) and the block form are read.
    `color` is presentation only and must be a quoted #rrggbb; anything else
    is logged and dropped (null), which the UI renders as an unknown nation.
    An unreadable file yields no nations, so nothing is declarable."""
    try:
        with open(RELEASABILITY_FILE, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    out: list[dict] = []
    in_block = False
    key_indent = None
    for line in lines:
        body = _strip_yaml_comment(line)
        if not body.strip():
            continue
        indent = len(body) - len(body.lstrip(" "))
        if not in_block:
            in_block = indent == 0 and body.strip() == "nations:"
            continue
        if indent == 0:
            break
        if key_indent is None:
            key_indent = indent
        if indent == key_indent:
            m = re.match(r"^\s*[\"']?([A-Za-z0-9_.-]+)[\"']?\s*:\s*(.*)$", body)
            if not m:
                continue
            entry = {"code": m.group(1), "name": m.group(1), "color": None}
            out.append(entry)
            rest = m.group(2).strip()
            if rest.startswith("{") and rest.endswith("}"):
                for part in _FLOW_COMMA.split(rest[1:-1]):
                    fm = _NATION_FIELD.match(part.strip())
                    if fm:
                        _set_nation_field(entry, fm.group(1), fm.group(2))
        elif out:
            fm = _NATION_FIELD.match(body.strip())
            if fm:
                _set_nation_field(out[-1], fm.group(1), fm.group(2))
    return out


def _deployment_nations() -> list[str]:
    """Just the codes from `_deployment_nation_registry()`."""
    return [e["code"] for e in _deployment_nation_registry()]


_BASELINE_FIELD = re.compile(r"^(platform_variant|baseline_id):[ \t]*[\"']?([^\"'#\s]+)",
                             re.M)


def _split_dirs(spec: str) -> list[str]:
    """Split a baselines directory list on every ":", as the cm-service
    loader does, so "/baselines:/baselines-overlay" yields both (the chart
    lists a deployment's baselines layer after /baselines). One exception for
    local runs on Windows: a colon directly after a single ASCII letter that
    starts an entry and directly before a backslash or "/" is a drive letter
    and stays in the entry. Entries are stripped; empty ones are dropped."""
    out: list[str] = []
    start = 0
    for i, ch in enumerate(spec):
        if ch != ":":
            continue
        is_drive = (i - start == 1 and spec[start].isascii() and spec[start].isalpha()
                    and spec[i + 1:i + 2] in ("\\", "/"))
        if is_drive:
            continue
        out.append(spec[start:i])
        start = i + 1
    out.append(spec[start:])
    return [e.strip() for e in out if e.strip()]


def _load_baselines() -> dict[str, list[str]]:
    """{platform_variant: [baseline_id, ...]} from every *.yaml in
    BASELINES_DIRS (colon list, see _split_dirs). Keyed as the cm-service loader keys them:
    by the file's top-level `platform_variant`, naming the file's top-level
    `baseline_id`. Only those two column-0 scalars are read, with a regex
    (no YAML parser; the PEP stays stdlib-only)."""
    import glob  # noqa: PLC0415
    out: dict[str, list[str]] = {}
    for directory in _split_dirs(BASELINES_DIRS):
        for path in sorted(glob.glob(os.path.join(directory, "*.yaml"))):
            try:
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
            except OSError:
                continue
            found = {k: v for k, v in _BASELINE_FIELD.findall(text)}
            variant, bid = found.get("platform_variant"), found.get("baseline_id")
            if variant and bid and bid not in out.setdefault(variant, []):
                out[variant].append(bid)
    return out


def _pg_array(value) -> list[str]:
    """A text[] column as Electric delivers it: a list, or a Postgres array
    literal string such as {ATL,BDR}."""
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str) and value.startswith("{") and value.endswith("}"):
        inner = value[1:-1]
        return [p.strip().strip('"') for p in inner.split(",") if p.strip()]
    return []


def _parse_dt(value) -> datetime.datetime | None:
    """An aware datetime from an ISO-ish timestamp (postgres text included), or None."""
    if not isinstance(value, str):
        return None
    text = value.strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if re.search(r"[+-]\d\d$", text):
        text += ":00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _parse_ts(value) -> float | None:
    """Epoch seconds from an ISO-ish timestamp, or None."""
    dt = _parse_dt(value)
    return dt.timestamp() if dt is not None else None


def _iso_ts(value):
    """ISO 8601 for a timestamp Electric serves as postgres text
    ("2026-10-26 04:34:15.187917+00"); anything unparseable passes through."""
    dt = _parse_dt(value)
    return dt.isoformat() if dt is not None else value


def _position(kinematics) -> dict | None:
    if isinstance(kinematics, str):
        try:
            kinematics = json.loads(kinematics)
        except ValueError:
            return None
    if not isinstance(kinematics, dict):
        return None
    pos = kinematics.get("position")
    return pos if isinstance(pos, dict) else None


def _json_field(value, want):
    """A jsonb column may arrive as a JSON string; parse it like _position."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, want) else None


def _source_band(source: str, variant, record: dict | None) -> str | None:
    """The band of ONE source's record, from the band file, by the row's
    platform variant. Takes one source only, by design: there is no
    function in this file that takes two bands."""
    if record is None or SOURCE_BANDS is None or not variant:
        return None
    entry = SOURCE_BANDS.get("variants", {}).get(variant)
    fields = entry.get(source) if isinstance(entry, dict) else None
    mapping = fields.get(_BAND_FIELD[source]) if isinstance(fields, dict) else None
    if not isinstance(mapping, dict):
        return None
    value = record.get(_BAND_FIELD[source])
    band = mapping.get(value) if isinstance(value, str) else None
    return band if band in _BANDS else None


def _source_silent(telemetry: dict) -> bool:
    """A fact about the observed cell; it never changes the band."""
    if telemetry.get("reporting_status") != "reporting":
        return True
    last = telemetry.get("last_sample_at")
    if not last:
        return True
    try:
        window = float((SOURCE_BANDS or {}).get("window_seconds", 300))
    except (TypeError, ValueError):
        window = 300.0
    ts = _parse_ts(last)
    if ts is None:
        return True
    age = time.time() - ts
    return age > window


def table_class(table: str) -> str:
    """'nation' | 'role' | 'subject' | 'refused'.

    Checked before any subject is resolved: which class a table belongs to is
    a property of the DATA and is the same for everyone. What the class then
    DOES with a subject differs, which is why this returns a class rather
    than a decision.
    """
    if not LABELED_TABLES and not ROLE_SERVED_TABLES and not SUBJECT_SCOPED_TABLES:
        return "nation"          # not configured — pre-2026-09-06 behaviour
    if table in LABELED_TABLES:
        return "nation"
    if table in ROLE_SERVED_TABLES:
        return "role"
    if table in SUBJECT_SCOPED_TABLES:
        return "subject"
    return "refused"


def may_serve_table(table: str, labeled: set[str] | None = None) -> bool:
    """False when the table cannot be partitioned, and so must not be served.

    A function rather than an inline test so the rule can be exercised
    directly — this is the only place the PEP refuses data on a property of
    the DATA rather than of the subject, and that asymmetry is worth being
    able to assert.
    """
    if labeled is not None:
        # Explicit set — used by the tests to pin the rule without touching
        # module state.
        return (not labeled) or table in labeled
    return table_class(table) != "refused"


def policy_predicate(nations: list[str]) -> str:
    """The Topaz decision, rendered as a shape filter. Nothing else.

    Two clauses, matching ADR-0029 Phase 4:
        originator_nation = ANY(user_nations)
        OR user_nation    = ANY(releasable_to)

    DENY-UNLABELED IS ASSERTED, NOT INHERITED. A NULL originator_nation does
    not equal anything and a NULL array overlaps nothing, so SQL would drop
    unlabelled rows on its own — but relying on that leaves the property
    undeclared, resting on array-overlap semantics someone could later change
    without realising what they were changing. The IS NOT NULL terms make the
    intent explicit and testable, and they cost nothing.
    """
    if not nations:
        # An entitled-to-nothing subject gets a predicate that matches
        # nothing — deliberately, rather than an omitted filter. "No
        # entitlements" and "no filter" are one keystroke apart and opposite
        # in meaning.
        return "false"
    lst = ", ".join(_sql_str(n) for n in nations)
    arr = "ARRAY[" + ", ".join(_sql_str(n) for n in nations) + "]::text[]"
    return (
        "(originator_nation IS NOT NULL AND originator_nation IN (" + lst + "))"
        " OR "
        "(releasable_to IS NOT NULL AND releasable_to && " + arr + ")"
    )


def compose(client_where: str | None, policy_where: str) -> str:
    """(client) AND (policy) — never the client's alone, never replaced.

    A client-supplied `where` may only NARROW the set. Both sides are
    parenthesised because a client clause containing a top-level OR would
    otherwise bind loosely and widen past the policy — the single most
    likely way this composition goes wrong, and invisible in a URL."""
    if not client_where or not client_where.strip():
        return policy_where
    return "(" + client_where + ") AND (" + policy_where + ")"


# --- the label-key row filter (ADR-0055 compatibility slice, design s2) -------
# Off (the default): every labelled read is filtered by `policy_predicate`,
# exactly as before. On: rows are filtered by `label_key IN (...)`, the keys
# of the registry labels the viewer's nations admit.
LABEL_KEY_FILTER = os.getenv("OPENDDIL_LABEL_KEY_FILTER", "false").strip().lower() == "true"
# Refresh interval: the registry copy is fresh below this age, and a refresh is
# tried from this age on. Maximum staleness: the last good copy may be served
# below this age and never at or past it.
LABEL_REGISTRY_REFRESH_S = float(os.getenv("OPENDDIL_LABEL_REGISTRY_REFRESH_S", "2.5"))
LABEL_REGISTRY_MAX_STALE_S = float(os.getenv("OPENDDIL_LABEL_REGISTRY_MAX_STALE_S", "5"))
_LABEL_REG_NAMES = ("OPENDDIL_LABEL_REGISTRY_REFRESH_S / "
                    "OPENDDIL_LABEL_REGISTRY_MAX_STALE_S")
if not LABEL_REGISTRY_REFRESH_S > 0:
    raise ValueError(f"{_LABEL_REG_NAMES}: refresh must be > 0, got "
                     f"{LABEL_REGISTRY_REFRESH_S} (max staleness {LABEL_REGISTRY_MAX_STALE_S})")
if not LABEL_REGISTRY_MAX_STALE_S > LABEL_REGISTRY_REFRESH_S:
    raise ValueError(f"{_LABEL_REG_NAMES}: max staleness ({LABEL_REGISTRY_MAX_STALE_S}) "
                     f"must be above refresh ({LABEL_REGISTRY_REFRESH_S})")
_LABEL_REGISTRY_COLUMNS = ["label_key", "label"]
_label_registry_lock = threading.Lock()
# (monotonic time of the last SUCCESSFUL read, [(key, body dict)]),
# or None until a read has succeeded once. A failed read never moves the
# stamp, so the last good copy is never served past LABEL_REGISTRY_MAX_STALE_S.
_label_registry_cache: tuple[float, list[tuple]] | None = None
# Consecutive failed reads, and the monotonic time before which no read is
# tried again (exponential backoff, BASE * 2 ** (failures - 1), capped at MAX).
_LABEL_REGISTRY_BACKOFF_BASE_S = 0.5
_LABEL_REGISTRY_BACKOFF_MAX_S = 30.0
_label_registry_failures: int = 0
_label_registry_next_try: float = 0.0

# The declared label policy (every dimension this gateway judges), loaded once
# by main() when the key filter is on and OPENDDIL_LABEL_POLICY_FILE is set.
# None means the nation-only rule of the first slice.
LABEL_POLICY_FILE = os.environ.get("OPENDDIL_LABEL_POLICY_FILE", "").strip()
LABEL_POLICY: Policy | None = None
# Several held policies: OPENDDIL_LABEL_POLICY_SET names one JSON index and its
# policy files sit beside it. One file is `active` (the ingest stamp uses only
# that one) and one is `no_body` (the nation-only policy a row with no body is
# decided under). Each label body is judged under the policy it names, so rows
# keyed before an activation stay decidable after it. Setting both variables
# is a start refusal.
LABEL_POLICY_SET = os.environ.get("OPENDDIL_LABEL_POLICY_SET", "").strip()


class PolicySet(NamedTuple):
    policies: dict  # policy id -> Policy
    active: str     # the active policy's id
    no_body: str    # the nation-only policy's id


LABEL_POLICIES: PolicySet | None = None
# The policies the declaration door judges dims by. Set at start when
# ARRIVALS_DIMS is on, from OPENDDIL_LABEL_POLICY_SET, whether or not the key
# filter is on. Kept apart from LABEL_POLICIES so the read path is untouched by
# the door switch: _held_policies() never looks at it.
DOOR_POLICIES: PolicySet | None = None


def _door_dimensions() -> tuple[str, ...]:
    """Every dimension a held policy declares, `nation` excepted. Empty with
    the door off."""
    if DOOR_POLICIES is None:
        return ()
    names = {d.name for p in DOOR_POLICIES.policies.values()
             for d in p.declaration.dimensions}
    return tuple(sorted(names - {"nation"}))


def _central_dimensions(role) -> tuple[str, ...]:
    """The dimensions for which `role` is central, as the declaration door
    means it: in `widen_roles` of every judge of the dimension. The judges are
    the newest held policy that declares it and the active policy when that
    declares it too (door.py `_check`: the door judges by the policy it chose
    and by the active one, and calls the authority central only when the role
    is in all of their widen_roles). With the door off nobody is central.
    `nation` is never included."""
    if DOOR_POLICIES is None or not role:
        return ()
    held = DOOR_POLICIES.policies
    active = held[DOOR_POLICIES.active]
    out = []
    for k in _door_dimensions():
        judges = [p for p in (_declaring(held, k), active)
                  if p is not None and p.declaration.get(k) is not None]
        if judges and all(role in p.widen_roles.get(k, ()) for p in judges):
            out.append(k)
    return tuple(out)


def _declaration_central(role) -> bool:
    """Whether `role` reads every declaration its labels admit: only when it
    is central for EVERY dimension the held policies declare, `nation`
    excepted. A role central for one dimension and not another is not central
    here, so it cannot read a declaration through a dimension it does not
    hold. This is not judged per row. With no such dimension, or with the
    door off, nobody is central."""
    names = _door_dimensions()
    return bool(names) and _central_dimensions(role) == names


def _declared_by_clause(subject, role) -> str | None:
    """The clause that narrows a raw read of declarations to the reader's own:
    None for a central role, and a clause that matches nothing for an empty
    subject (never `declared_by = ''`, which a row with an empty declarer
    would match)."""
    if _declaration_central(role):
        return None
    if not subject:
        return "false"
    return f"declared_by = {_sql_str(subject)}"


def _held_policies() -> dict | None:
    """{policy id: Policy} of every policy this gateway judges by, or None for
    the nation-only rule of the first slice."""
    if LABEL_POLICIES is not None:
        return LABEL_POLICIES.policies
    if LABEL_POLICY is not None:
        return {LABEL_POLICY.policy_id: LABEL_POLICY}
    return None


class LabelPolicyError(Exception):
    """The label policy file could not be loaded. The message carries reason
    codes only, never a value from the file."""


def _no_duplicate_keys(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate_key")
        out[k] = v
    return out


def _read_json_file(path: str):
    """The parsed JSON document at `path`, duplicate keys refused, or
    LabelPolicyError with a fixed reason code."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        raise LabelPolicyError("file_unreadable") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise LabelPolicyError("file_not_utf8") from None
    try:
        return json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except ValueError as exc:
        code = "duplicate_key" if str(exc) == "duplicate_key" else "json_malformed"
        raise LabelPolicyError(code) from None


def _load_label_policy(path: str) -> Policy:
    """Read, parse and validate the policy file. Any failure raises
    LabelPolicyError carrying reason codes: a fixed code, or for a
    PolicyError each problem's member and reason (never its message)."""
    data = _read_json_file(path)
    try:
        return policy_from_data(data)
    except PolicyError as exc:
        raise LabelPolicyError("; ".join(f"{p.member}: {p.reason}" for p in exc.problems)) from None


def _plain_name(x) -> bool:
    return (isinstance(x, str) and x not in ("", ".", "..")
            and not any(c in x for c in "/\\:\0"))


def _load_label_policy_set(path: str) -> PolicySet:
    """The held policies the index at `path` names, or LabelPolicyError.

    The index is {"policy_set": {"active": f, "no_body": f, "files": [f, ...]}},
    each f a plain file name beside the index. All of it loads or none of it
    does: a gateway never starts with a shorter list than it was given."""
    data = _read_json_file(path)
    idx = data.get("policy_set") if isinstance(data, dict) and len(data) == 1 else None
    if not isinstance(idx, dict) or set(idx) != {"active", "no_body", "files"}:
        raise LabelPolicyError("policy_set_malformed")
    files = idx["files"]
    if (not isinstance(files, list) or not files or not all(_plain_name(f) for f in files)
            or len(set(files)) != len(files)):
        raise LabelPolicyError("policy_set_files_malformed")
    for role in ("active", "no_body"):
        if not isinstance(idx[role], str) or idx[role] not in files:
            raise LabelPolicyError(f"policy_set_{role}_not_in_files")
    by_file: dict = {}
    for i, name in enumerate(files):
        try:
            by_file[name] = _load_label_policy(os.path.join(os.path.dirname(path), name))
        except LabelPolicyError as exc:
            raise LabelPolicyError(f"policy_set.files[{i}]: {exc}") from None
    policies = {p.policy_id: p for p in by_file.values()}
    if len(policies) != len(files):
        raise LabelPolicyError("policy_set_duplicate_policy_id")
    no_body = by_file[idx["no_body"]]
    if [d.name for d in no_body.declaration.dimensions] != ["nation"]:
        raise LabelPolicyError("policy_set_no_body_not_nation_only")
    return PolicySet(policies, by_file[idx["active"]].policy_id, no_body.policy_id)


def _registry_row(row: dict) -> tuple | None:
    """(key, body) of one registry row, or None when the row's key is not a
    non-empty string or its label does not decode to a dict. Such a row is
    not admitted for anybody."""
    key = row.get("label_key")
    if not isinstance(key, str) or not key:
        return None
    body = _json_field(row.get("label"), dict)
    if not isinstance(body, dict):
        return None
    return key, body


def _label_entry(body: dict) -> tuple | None:
    """(author, release set | None) of a body for the nation-only rule, or
    None when the body is not of the shape dims.nation = {author: str|null,
    release: [str]|null}, or carries a dimension this gateway was not
    configured to judge: such a body is admitted for nobody."""
    dims = body.get("dims")
    if not isinstance(dims, dict) or any(k != "nation" for k in dims):
        return None
    nation = dims.get("nation")
    if not isinstance(nation, dict):
        return None
    if "rollup" in nation:
        # A class row's rollup form, not a per-asset label: judged by
        # _admitted_class_keys, admitted here for nobody.
        return None
    author, release = nation.get("author"), nation.get("release")
    if author is not None and not isinstance(author, str):
        return None
    if release is not None and not (
            isinstance(release, list) and all(isinstance(r, str) for r in release)):
        return None
    return author, (None if release is None else set(release))


def _label_registry() -> list[tuple] | None:
    """The registry rows, from one cached unfiltered read of `label_registry`
    through the same bounded shape read as the reports routes: single-flight
    under a lock.

    The copy is fresh for LABEL_REGISTRY_REFRESH_S; from that age on a
    refresh is tried. A failed refresh retries with exponential backoff
    (0.5 s doubling to 30 s) and, meanwhile, the last good copy may be served
    until it is LABEL_REGISTRY_MAX_STALE_S old. It is never served past that: the
    function then returns None and the filter denies (`false`) until a read
    succeeds. A key that arrives in the meantime stays invisible until a read
    succeeds, which is the declared behaviour (invisible until decided).

    FAIL CLOSED. Before the first successful read this returns None and the
    filter is `false`; retries are backed off rather than made on every
    request."""
    global _label_registry_cache, _label_registry_failures, _label_registry_next_try
    with _label_registry_lock:
        now = time.monotonic()
        hit = _label_registry_cache
        age = float("inf") if hit is None else now - hit[0]
        expiry = LABEL_REGISTRY_MAX_STALE_S
        if age < LABEL_REGISTRY_REFRESH_S:
            return hit[1]
        if now < _label_registry_next_try:
            return hit[1] if age < expiry else None
        try:
            rows = _follow_shape("label_registry", "true", _LABEL_REGISTRY_COLUMNS, "")
        except Exception as exc:  # noqa: BLE001 -- any failure is "not up to date"
            _label_registry_failures += 1
            delay = min(_LABEL_REGISTRY_BACKOFF_BASE_S * 2 ** (_label_registry_failures - 1),
                        _LABEL_REGISTRY_BACKOFF_MAX_S)
            _label_registry_next_try = now + delay
            if age < expiry:
                log.warning("label registry refresh failed (attempt %d), serving the last "
                            "copy until it expires in %.1f s; next try in %.1f s: %s",
                            _label_registry_failures, expiry - age, delay, _scrub(exc))
                return hit[1]
            log.error("label registry read failed (attempt %d), denying labelled reads "
                      "until a read succeeds; next try in %.1f s: %s",
                      _label_registry_failures, delay, _scrub(exc))
            return None
        entries = [e for e in (_registry_row(r) for r in rows) if e is not None]
        if _label_registry_failures > 0:
            log.info("label registry read succeeded after %d failed attempts",
                     _label_registry_failures)
        _label_registry_cache = (now, entries)
        _label_registry_failures = 0
        _label_registry_next_try = 0.0
        return entries


def _need_viewer(viewer) -> dict:
    """A viewer mapping ({dimension: [values]}, with "nation"), never a bare
    nation list: a call site that still passes one fails loudly."""
    if isinstance(viewer, (list, tuple)) or not isinstance(viewer, dict):
        raise TypeError("a viewer mapping is required, not a nation list")
    return viewer


def _admitted_keys(viewer: dict) -> list[str]:
    """The distinct label keys this viewer is admitted to, in code-point order
    (the same as "C" order for UTF-8). With no policy loaded, the nation test
    of `policy_predicate`, per label; with any, the vendored admission, each
    label under the policy its body names."""
    return _judged_keys(_need_viewer(viewer), _label_registry())


def _judged_keys(viewer: dict, entries: list[tuple] | None) -> list[str]:
    """The keys of `entries` ((key, body) pairs) this viewer is admitted to."""
    if not entries:
        return []
    held = _held_policies()
    if held is None:
        n = set(viewer.get("nation", ()))
        if not n:
            return []
        out = set()
        for k, body in entries:
            rule = _label_entry(body)
            if rule is None:
                continue
            author, release = rule
            if (author and author in n) or (release is not None and release & n):
                out.add(k)
        return sorted(out)
    # One viewer and one call per held policy. admitted_keys skips every entry
    # whose body names a policy other than the one it is given, so each entry
    # is judged under its own policy and under no other, and an entry naming a
    # policy that is not held is admitted for nobody.
    out = set()
    for pid, policy in held.items():
        out.update(_label_pdp.admitted_keys(_policy_viewer(viewer, policy), entries,
                                            {pid: policy}))
    return sorted(out)


def admitted_key_count(viewer: dict) -> int:
    """How many keys this viewer is admitted to; for the decision line."""
    return len(_admitted_keys(viewer))


# Region tables that hold one row per label class, not per asset. With the key
# filter on they are read by class admission (_admitted_class_keys), not by the
# per-asset key filter. A row with no key was written in nation mode and keeps
# the nation rule.
REGION_CLASS_TABLES = frozenset({
    "region_fleet_summary", "region_top_factors", "region_wear_trends",
})


# The three region rollup reads that return one combined entry per region
# (GET /region/fleet-summary, /region/top-factors, /region/wear-trends).
# Columns: what the combine function reads, and `releasability_class`, which
# is the second half of each table's primary key (a shape read that names its
# columns must name the whole key).
_REGION_COMMON_COLUMNS = ["region_id", "releasability_class", "observed_at"]
REGION_COMBINED_COLUMNS = {
    "region_fleet_summary": _REGION_COMMON_COLUMNS + list(region_combine.FLEET_COUNTS),
    "region_top_factors": _REGION_COMMON_COLUMNS + ["factors"],
    "region_wear_trends": _REGION_COMMON_COLUMNS + ["components"],
}


def _region_combined_columns(table: str) -> list[str]:
    """The columns one combined region read asks the store for.

    `label_key` is asked for only with the key filter on. The column exists
    only in a store that has the label columns, and the key filter already
    needs it there; with the filter off, naming it would fail the read on a
    store that has no such column. Without it every row counts as keyless, so
    a region combined from more than one row is marked `merged_lossy`. The
    key is read to decide that mark and is never returned."""
    columns = list(REGION_COMBINED_COLUMNS[table])
    if LABEL_KEY_FILTER:
        columns.append("label_key")
    return columns


def _class_entry_admitted(viewer: dict, key, body, held: dict | None) -> bool:
    """One registry entry, judged as a class row. Never raises."""
    try:
        if not isinstance(body, dict):
            return False
        dims = body.get("dims")
        if held is None:
            if not isinstance(dims, dict) or set(dims) != {"nation"}:
                return False
            nation = dims["nation"]
            if not isinstance(nation, dict) or set(nation) != {"rollup", "release"}:
                return False
            release = nation["release"]
            if nation["rollup"] is not True or not isinstance(release, list) \
                    or not all(isinstance(r, str) for r in release):
                return False
            return bool(set(release) & set(viewer.get("nation", ())))
        policy = held.get(body.get("policy"))
        if policy is None or not isinstance(dims, dict):
            return False
        made = _label_rollup.class_key(dims, policy.declaration)
        if not isinstance(made, tuple) or made[0] != key:
            return False
        return _label_rollup.admits_class(_policy_viewer(viewer, policy), dims,
                                          policy.declaration) is True
    except Exception:  # noqa: BLE001 -- a bad entry is skipped
        return False


def _admitted_class_keys(viewer: dict) -> list[str]:
    """The distinct class-row keys this viewer is admitted to, in code-point
    order. Never raises; an unavailable registry gives []."""
    try:
        viewer = _need_viewer(viewer)
        entries = _label_registry()
        if not entries:
            return []
        held = _held_policies()
        return sorted({k for k, body in entries
                       if _class_entry_admitted(viewer, k, body, held)})
    except TypeError:
        raise
    except Exception:  # noqa: BLE001
        return []


def _in_list(keys: list[str]) -> str:
    return "label_key IN (" + ", ".join(_sql_str(k) for k in keys) + ")"


def row_filter(viewer: dict, table: str | None = None) -> str:
    """The one place a labelled read's row filter is built. `table` is given
    by a caller that serves any labelled table by name. A table in
    REGION_CLASS_TABLES is read by class key, or by the nation rule for a row
    with no key."""
    viewer = _need_viewer(viewer)
    nation_rule = policy_predicate(viewer["nation"])
    if not LABEL_KEY_FILTER:
        return nation_rule
    if table in REGION_CLASS_TABLES:
        nation = "(label_key IS NULL AND (" + nation_rule + "))"
        keys = _admitted_class_keys(viewer)
        if not keys:
            return nation
        return "((" + _in_list(keys) + ") OR " + nation + ")"
    keys = _admitted_keys(viewer)
    if not keys:
        return "false"
    return _in_list(keys)


def _class_where_logged(policy_clause: str) -> str:
    """The clause row_filter built for a region class table, with the keys
    named and not printed: the nation fallback part is kept as built. With no
    class key admitted the clause carries no key and is logged as built. The
    logged form is one parenthesised group, like the clause."""
    if not policy_clause.startswith("((label_key IN ("):
        return policy_clause
    return ("((label_key IN (<admitted class keys>)) OR "
            + policy_clause[policy_clause.index("(label_key IS NULL AND ("):])


def _key_fields(viewer: dict) -> dict:
    """The decision line's extra field for a filtered read: how many keys the
    viewer was admitted, never which."""
    viewer = _need_viewer(viewer)
    return {"admitted_keys": admitted_key_count(viewer)} if LABEL_KEY_FILTER else {}


def _shape_filter_fields(table: str, viewer: dict) -> dict:
    """The same, for the shape route, which serves any labelled table. A
    region class table is recorded with the class-key count, never the keys;
    with the switch off it is recorded as filtered by predicate."""
    viewer = _need_viewer(viewer)
    if table in REGION_CLASS_TABLES:
        if not LABEL_KEY_FILTER:
            return {"filter": "predicate"}
        return {"filter": "class_key_or_predicate",
                "admitted_class_keys": len(_admitted_class_keys(viewer))}
    return _key_fields(viewer)


# --- the CM write path's own visibility check --------------------------------
class ElectricUnavailable(Exception):
    """The one bounded Electric shape read behind the CM visibility check
    failed. A separate type from "zero rows", for the same reason
    AuthzUnavailable is separate from a deny: one is an outage, the other is
    a correctly scoped answer that this asset is not visible here."""


def read_visible_row(table: str, asset_id: str, viewer: dict) -> dict | None:
    """One bounded, non-streaming read of `table`, filtered through the SAME
    machinery the read path uses -- `compose`, `row_filter`,
    `_sql_str` -- not a second decision about who may see what. Zero rows
    means "not visible here", and the caller must read it that way rather
    than as "does not exist": this write path never confirms or denies that
    an asset id is real to someone it has not been shown to.

    Kept behind one small function on purpose, so another write path
    can stub this one read in its own tests without re-deriving it.

    Electric answers an `offset=-1` GET with the snapshot taken when the
    shape was FIRST CREATED, not with the table's live state -- a shape is
    cached, so a later request for the same table+where gets that same
    original snapshot back. Anything written since then lives only in the
    shape's log, reached by following `electric-handle`/`electric-offset`.
    This function keeps following that log, with no `live=true`, until a
    message carries `headers.control == "up-to-date"`, applying each insert,
    update (a merge -- an update may carry only the changed columns) and
    delete in order, so the row returned reflects what Electric has actually
    replicated rather than a point-in-time snapshot that may be hours stale.
    """
    where = compose(f"asset_id = {_sql_str(asset_id)}", row_filter(viewer, table))
    rows = _follow_shape(table, where, None, asset_id)
    return rows[0] if rows else None


_JSON_WS = " \t\r\n"


def _iter_shape_messages(resp):
    """Yield each top-level element of a shape response's JSON array, parsing
    as the body arrives. The old read took the whole body, then the whole
    parsed list, then the result rows, all at once, in a thread of a
    ThreadingHTTPServer; glibc keeps each thread arena's high-water mark, so
    one screen load left tens of MiB resident that never came back (see the
    MAX_INFLIGHT_SHAPES comment, the same fix made earlier on the proxy
    path). Here a thread peaks at one chunk plus one message plus the rows.

    An element is accepted only once a non-whitespace character follows it or
    the stream has ended, so `[12` + `3]` is never read as 12. Anything but a
    well-formed array raises ElectricUnavailable."""
    bad = ElectricUnavailable("unexpected shape response shape")
    dec = codecs.getincrementaldecoder("utf-8")()
    parser = json.JSONDecoder()
    buf = ""
    idx = 0
    ended = False
    state = "start"   # start -> first (after [) -> sep (after element) -> done

    def fill() -> bool:
        nonlocal buf, idx, ended
        chunk = resp.read(STREAM_CHUNK)
        if chunk:
            try:
                text = dec.decode(chunk)
            except UnicodeDecodeError as exc:
                raise bad from exc
        else:
            try:
                text = dec.decode(b"", final=True)
            except UnicodeDecodeError as exc:
                raise bad from exc
            ended = True
        buf = buf[idx:] + text
        idx = 0
        return not ended

    def skip_ws() -> bool:
        """Advance idx past whitespace; True when a character is available."""
        nonlocal idx
        while True:
            while idx < len(buf) and buf[idx] in _JSON_WS:
                idx += 1
            if idx < len(buf):
                return True
            if ended or not fill():
                return False

    while True:
        if not skip_ws():
            if state == "done":
                return
            raise bad
        ch = buf[idx]
        if state == "start":
            if ch != "[":
                raise bad
            idx += 1
            state = "first"
        elif state == "done":
            raise bad
        elif state == "first" and ch == "]":
            idx += 1
            state = "done"
        elif state == "sep":
            if ch == "]":
                idx += 1
                state = "done"
            elif ch == ",":
                idx += 1
                state = "elem"
            else:
                raise bad
        else:   # first or elem: one element
            while True:
                try:
                    value, end = parser.raw_decode(buf, idx)
                except ValueError as exc:
                    if ended:
                        raise bad from exc
                    fill()
                    continue
                # Truncation guard: a number may continue in the next chunk.
                if end >= len(buf) and not ended:
                    fill()
                    continue
                break
            idx = end
            state = "sep"
            yield value


def _follow_shape(table: str, where: str, columns: list[str] | None,
                  default_key: str) -> list[dict]:
    """The shape-following loop described in read_visible_row's docstring,
    shared by every bounded read in this file: GET the shape, follow
    handle/offset until up-to-date, apply insert/update/delete, return the
    surviving rows. `where` is used as given (callers compose their own
    predicate); `columns` limits what Electric sends."""
    base_params = {"table": table, "where": where}
    if columns:
        base_params["columns"] = ",".join(columns)
    if ELECTRIC_COMPACTION:
        base_params["experimental_compaction"] = "true"
    deadline = time.monotonic() + 10
    handle: str | None = None
    offset: str | None = None
    restarted = False
    rows: dict[str, dict] = {}
    last: tuple[str, bool, float] | None = None  # (handle, rotate, age) last seen

    for _attempt in range(20):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ElectricUnavailable("electric visibility read exceeded its time budget")
        params = dict(base_params)
        if handle is None:
            params["offset"] = "-1"
        else:
            params["handle"] = handle
            params["offset"] = offset
        url = _electric_url("/v1/shape", params)
        up_to_date = False
        must_refetch = False
        status = 0
        resp_headers = None
        try:
            with urllib.request.urlopen(url, timeout=min(10, remaining)) as resp:
                status = resp.status
                resp_headers = resp.headers
                if status == 200:
                    # Parsed as it arrives, not held whole: see
                    # _iter_shape_messages.
                    for msg in _iter_shape_messages(resp):
                        if not isinstance(msg, dict):
                            continue
                        msg_headers = msg.get("headers")
                        control = (msg_headers.get("control")
                                   if isinstance(msg_headers, dict) else None)
                        if control == "up-to-date":
                            up_to_date = True
                            continue
                        if control == "must-refetch":
                            must_refetch = True
                            break
                        key = msg.get("key") or default_key
                        operation = (msg_headers.get("operation")
                                     if isinstance(msg_headers, dict) else None)
                        # A delete is honoured whether or not it carries a
                        # value: skipping it would leave a row visible that
                        # the shape has dropped.
                        if operation == "delete":
                            rows.pop(key, None)
                            continue
                        value = msg.get("value")
                        if not isinstance(value, dict):
                            continue
                        if operation == "update" and key in rows:
                            rows[key] = {**rows[key], **value}
                        else:
                            rows[key] = dict(value)
        except ElectricUnavailable:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                status, resp_headers = 409, exc.headers
            else:
                raise ElectricUnavailable(f"electric returned HTTP {exc.code}") from exc
        except Exception as exc:  # noqa: BLE001 -- a transport fault, not a deny
            raise ElectricUnavailable(f"electric unreachable: {_scrub(exc)}") from None

        if status == 409:
            if restarted:
                raise ElectricUnavailable("electric returned HTTP 409 twice")
            restarted = True
            handle, offset, rows = None, None, {}
            continue
        if status != 200:
            raise ElectricUnavailable(f"electric returned HTTP {status}")

        if must_refetch:
            if restarted:
                raise ElectricUnavailable("electric sent must-refetch twice")
            restarted = True
            handle, offset, rows = None, None, {}
            continue

        new_handle = resp_headers.get("electric-handle") or resp_headers.get("electric-shape-id")
        if new_handle:
            _new, rot, age = note_handle_born(table, new_handle, source="bounded")
            if last is not None and last[0] == new_handle and last[1]:
                rot, age = True, last[2]  # flagged on an earlier response
            last = (new_handle, rot, age)

        if up_to_date:
            if last is not None and last[1]:
                # The rows are complete; the delete does not touch the read.
                _rotate_handle(table, last[0], last[2], source="bounded")
            return list(rows.values())

        new_offset = resp_headers.get("electric-offset")
        if not new_handle or new_offset is None:
            raise ElectricUnavailable("electric response missing handle/offset header")
        handle, offset = new_handle, new_offset

    raise ElectricUnavailable("electric shape did not reach up-to-date within 20 requests")


# ---------------------------------------------------------------------------
# REPORTS (ADR-0058 slice 3a): /reports/mine and /reports/tier
# ---------------------------------------------------------------------------
# READ ONLY. Two shapes per PEP process feed both routes: one on
# `failure_episodes` (closed episodes) and one on `asset_cm_state` (open ones
# are its `manual_discrepancies`). The rows are cached in the process and the
# routes filter them in memory, so the number of shapes opened does not grow
# with viewers. Nothing here writes to Electric, the store or the pane.
#
# THE TIER. The hub's PEP_TIER is "hub" (the chart gives the hub PEP that tier
# id). A tier lists its own episodes and those of the tiers below it: a
# region lists its own and its edges'; an edge lists its own; the hub lists
# the whole system. The row rule: at any other tier a row is in scope when its
# edge_id or region_id is this tier's id. The projector writes an edge's row
# with its edge_id and its region_id, a region's row with an empty edge_id and
# its region_id, a hub row with neither. So a region does not see another
# region's edges, and an edge does not see its region. An episode of a
# sibling tier, or of a tier above, is never listed. The shape's where clause
# is the first filter; `_reports_in_scope` is the second, in memory, so a
# shape that returns more than its clause never widens the list. Each episode
# names its owning tier (`_owning_tier`), from its row.
# The chart today has hub, regions and edges, so "their children" adds nothing
# below an edge. If a deeper tier ever exists, its rows must carry the
# region_id of the region above it for this rule to hold.
HUB_TIER = "hub"
REPORTS_CACHE_S = float(os.environ.get("OPENDDIL_REPORTS_CACHE_S", "5"))
REPORTS_LIMIT = 200   # distinct episode ids per request (the pane's cap)
# The keys of a /egress/cases case that may reach a viewer (egress/pane_api.py
# builds them, and attach_dispositions adds the disposition keys). Nested:
# `disposition` and `decision` keep only the keys below.
CASE_KEYS = ("route", "case_id", "episode_id", "event_id", "asset_id",
             "component", "fault_code", "delivered_at",
             "disposition", "decided_at", "decision", "disposition_state")
_CASE_DISPOSITION_KEYS = ("option", "stage", "kind", "key")
_CASE_DECISION_KEYS = ("allowed", "reason")


def _case_view(case: dict) -> dict:
    """A new dict holding only the CASE_KEYS the pane sent; a key it did not
    send stays absent."""
    out = {}
    for k in CASE_KEYS:
        if k not in case:
            continue
        v = case[k]
        if k == "disposition":
            v = ({n: v.get(n) for n in _CASE_DISPOSITION_KEYS if n in v}
                 if isinstance(v, dict) else None)
        elif k == "decision":
            v = ({n: v.get(n) for n in _CASE_DECISION_KEYS if n in v}
                 if isinstance(v, dict) else None)
        out[k] = v
    return out


REPORTS_SUPERVISOR_ROLE = "supervisor"
REPORTS_NOT_SUPERVISOR_STATE = "reports at this tier are for a supervisor"
_REPORT_COLUMNS = {
    "failure_episodes": [
        "episode_id", "detected_at", "asset_id", "component", "fault_code",
        "cleared_at", "cleared_by", "resolution", "sources",
        "originator_nation", "releasable_to", "edge_id", "region_id"],
    "asset_cm_state": [
        "asset_id", "edge_id", "region_id", "originator_nation", "releasable_to",
        "manual_discrepancies"],
}


def _report_columns(table: str) -> list[str]:
    """`_REPORT_COLUMNS` as is; with the key filter on, plus `label_key`,
    which the tier route's admitted-set test reads."""
    cols = _REPORT_COLUMNS[table]
    return cols + ["label_key"] if LABEL_KEY_FILTER else cols


_reports_lock = threading.Lock()
_reports_cache: dict[str, tuple[float, list[dict]]] = {}

# The failure_episodes table carries the ADR-0029 labels, so it is
# nation-filtered like every other labelled table. Added only when the check
# is configured: an empty set means the check is off (see above), and adding
# one entry would switch it on for every other table.
if LABELED_TABLES:
    LABELED_TABLES.add("failure_episodes")


def _reports_tier_where() -> str:
    if PEP_TIER == HUB_TIER:
        return "true"
    t = _sql_str(PEP_TIER)
    return f"(edge_id = {t} OR region_id = {t})"


def _reports_in_scope(edge_id, region_id) -> bool:
    """True at the hub; elsewhere when the row's edge_id or region_id is this
    tier's id. An empty string or None counts as unset."""
    if PEP_TIER == HUB_TIER:
        return True
    return (edge_id or None) == PEP_TIER or (region_id or None) == PEP_TIER


def _owning_tier(edge_id, region_id) -> str:
    """The tier that owns a row: its edge_id if set, else its region_id if
    set, else the hub."""
    return edge_id or region_id or HUB_TIER


# A CM filing is accepted only by the tier that owns the asset: this PEP posts
# to its own tier's intake, and no tier consumes another tier's topic. A PEP
# that cannot route a filing to the owner refuses it with a reason; it never
# answers 202 and drops it (2026-11-27 ruling). The owner comes from the
# visible row, by the same `_owning_tier` rule /reports uses.
# Returns None when this PEP may file, else the refusal reason.
def _cm_filing_refusal(row: dict) -> str | None:
    owning = _owning_tier(row.get("edge_id"), row.get("region_id"))
    if PEP_TIER == "unknown":
        return "this PEP has no tier id (OPENDDIL_PEP_TIER unset); filing refused"
    if owning != PEP_TIER:
        return f"asset is owned by tier {owning}; file it at that tier"
    return None


def _reports_rows(table: str) -> list[dict]:
    """The cached rows of one report table, refreshed at most once per
    REPORTS_CACHE_S through the same bounded shape read the rest of the PEP
    uses. The lock makes a refresh single-flight: twenty requests arriving
    together wait for one read and share it."""
    with _reports_lock:
        hit = _reports_cache.get(table)
        if hit is not None and time.monotonic() - hit[0] < REPORTS_CACHE_S:
            return hit[1]
        rows = _follow_shape(table, _reports_tier_where(), _report_columns(table), "")
        _reports_cache[table] = (time.monotonic(), rows)
        return rows


def _ns_to_dt(value) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromtimestamp(int(value) / 1e9, datetime.timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _report_sources(raw) -> list[dict]:
    out = []
    for s in _json_field(raw, list) or []:
        if not isinstance(s, dict):
            continue
        at = _ns_to_dt(s.get("reported_at_ns")) if s.get("reported_at_ns") else _parse_dt(
            s.get("reported_at") if isinstance(s.get("reported_at"), str) else None)
        out.append({"reported_by": s.get("reported_by") or None,
                    "source": s.get("source"), "reported_at": at.isoformat() if at else None})
    return out


def report_episodes() -> list[dict]:
    """Every episode at this tier and below, open and closed, as one list.
    A row outside the tier's scope (`_reports_in_scope`) is skipped, whatever
    the shape returned. Each episode names its owning tier, from its row. An open
    episode is an element of `asset_cm_state.manual_discrepancies`; a closed
    one is a `failure_episodes` row. Keyed on (episode_id, detected_at), a
    closed row wins over an open element of the same key. Each carries its
    row's labels for the supervisor's label rule."""
    out: dict[tuple, dict] = {}
    for row in _reports_rows("asset_cm_state"):
        if not _reports_in_scope(row.get("edge_id"), row.get("region_id")):
            continue
        owning = _owning_tier(row.get("edge_id"), row.get("region_id"))
        labels = {"originator_nation": row.get("originator_nation"),
                  "releasable_to": _pg_array(row.get("releasable_to"))}
        if LABEL_KEY_FILTER:
            labels["label_key"] = row.get("label_key")
        for d in _json_field(row.get("manual_discrepancies"), list) or []:
            if not isinstance(d, dict) or not d.get("discrepancy_id"):
                continue
            detected = (_ns_to_dt(d.get("detected_at_ns")) if d.get("detected_at_ns")
                        else _parse_dt(d.get("detected_at")))
            if detected is None:
                log.warning("open episode %s has no readable detected_at; not listed",
                            d.get("discrepancy_id"))
                continue
            out[(d["discrepancy_id"], detected)] = {
                "episode_id": d["discrepancy_id"], "detected_at": detected,
                "asset_id": row.get("asset_id"), "component": d.get("component") or "",
                "fault_code": d.get("fault_code") or "", "open": True,
                "cleared_at": None, "cleared_by": None, "resolution": None,
                "sources": _report_sources(d.get("sources")), "labels": labels,
                "owning_tier": owning}
    for row in _reports_rows("failure_episodes"):
        detected, cleared = _parse_dt(row.get("detected_at")), _parse_dt(row.get("cleared_at"))
        if not row.get("episode_id") or detected is None:
            continue
        if not _reports_in_scope(row.get("edge_id"), row.get("region_id")):
            continue
        out[(row["episode_id"], detected)] = {
            "episode_id": row["episode_id"], "detected_at": detected,
            "asset_id": row.get("asset_id"), "component": row.get("component") or "",
            "fault_code": row.get("fault_code") or "", "open": False,
            "cleared_at": cleared, "cleared_by": row.get("cleared_by") or "",
            "resolution": row.get("resolution") or "",
            "sources": _report_sources(row.get("sources")),
            "labels": {"originator_nation": row.get("originator_nation"),
                       "releasable_to": _pg_array(row.get("releasable_to")),
                       **({"label_key": row.get("label_key")} if LABEL_KEY_FILTER else {})},
            "owning_tier": _owning_tier(row.get("edge_id"), row.get("region_id"))}
    return list(out.values())


def _reports_pane(asset_ids: list[str]) -> tuple[str, dict | None]:
    """One call to the hub's pane for all asset ids; the pane answers per
    fault (asset_id, component, fault_code). The door is
    `unreachable` for a connection error, a timeout, a non-200 or a body
    that is not the shape; `not_configured` when no pane URL is set."""
    if not EGRESS_PANE:
        return reports_view.DOOR_NOT_CONFIGURED, None
    url = f"{EGRESS_PANE}/reports/states?" + urllib.parse.urlencode(
        [("asset_id", i) for i in asset_ids])
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            if resp.status != 200:
                return reports_view.DOOR_UNREACHABLE, None
            payload = json.loads(resp.read())
        if not isinstance(payload, dict) or not isinstance(payload.get("faults"), list):
            return reports_view.DOOR_UNREACHABLE, None
        return reports_view.DOOR_OK, payload
    except Exception as exc:  # noqa: BLE001 -- a transport fault, said as such
        log.warning("egress pane reports upstream error: %s", _scrub(exc))
        return reports_view.DOOR_UNREACHABLE, None


def read_cm_visibility_row(asset_id: str, viewer: dict) -> dict | None:
    """Thin wrapper kept for existing tests/stubs: the asset_cm_state read,
    exactly as before `read_visible_row` grew a `table` argument so the
    fault-code route could read `platform_variant` from telemetry_latest_state through the same
    machinery."""
    return read_visible_row("asset_cm_state", asset_id, viewer)


def _component_installed(row: dict, component: str) -> bool:
    """True when `component` names a slot_id in the row's `installed` list.
    Electric may hand back a jsonb column already decoded or still as a JSON
    string, depending on how the shape serialised it; both are accepted."""
    installed = row.get("installed") if isinstance(row, dict) else None
    if isinstance(installed, str):
        try:
            installed = json.loads(installed)
        except ValueError:
            installed = []
    if not isinstance(installed, list):
        return False
    return any(isinstance(item, dict) and item.get("slot_id") == component
               for item in installed)


# asset_id has no existing pattern elsewhere in this file; component and
# fault_code share one, since both are short opaque identifiers rather than
# free text.
_ASSET_ID_RE = re.compile(r"^[A-Za-z0-9:._-]{1,64}$")
_COMPONENT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _parse_discrepancy_body(payload) -> dict:
    """The four validated fields, or raise ValueError(reason).

    Unknown keys are ignored. `reported_by`, `recorded_by` and `source` are
    never read here -- not validated, not ignored-with-a-warning, simply
    never looked up -- because the only source this route trusts for who
    reported something is the authenticated subject, and the only source for
    where a report came from is OPENDDIL_REPORT_SOURCE.
    """
    if not isinstance(payload, dict):
        raise ValueError("body must be a JSON object")
    asset_id = payload.get("asset_id")
    component = payload.get("component")
    # Optional: absent or "" means "not listed" -- the reporter could not
    # find a matching code in the fault-isolation manual (or there is none
    # for this variant). Only a non-empty value is validated against the
    # shared identifier pattern; a present-but-wrong-shaped value is still
    # a 400, not silently treated as "not listed".
    fault_code = payload.get("fault_code", "")
    description = payload.get("description")
    if not isinstance(asset_id, str) or not _ASSET_ID_RE.match(asset_id):
        raise ValueError("invalid asset_id")
    if not isinstance(component, str) or not _COMPONENT_RE.match(component):
        raise ValueError("invalid component")
    if not isinstance(fault_code, str):
        raise ValueError("invalid fault_code")
    if fault_code and not _COMPONENT_RE.match(fault_code):
        raise ValueError("invalid fault_code")
    if not isinstance(description, str) or not (1 <= len(description) <= 500):
        raise ValueError("invalid description")
    return {"asset_id": asset_id, "component": component,
            "fault_code": fault_code, "description": description}


def _parse_resolve_body(payload) -> dict:
    """asset_id, component, fault_code, resolution -- all required -- or raise
    ValueError(reason). The identifier fields use the raise route's patterns;
    resolution is free text under the same length rule as description.
    reported_by / recorded_by are never read."""
    if not isinstance(payload, dict):
        raise ValueError("body must be a JSON object")
    asset_id = payload.get("asset_id")
    component = payload.get("component")
    fault_code = payload.get("fault_code")
    resolution = payload.get("resolution")
    if not isinstance(asset_id, str) or not _ASSET_ID_RE.match(asset_id):
        raise ValueError("invalid asset_id")
    if not isinstance(component, str) or not _COMPONENT_RE.match(component):
        raise ValueError("invalid component")
    if not isinstance(fault_code, str) or not _COMPONENT_RE.match(fault_code):
        raise ValueError("invalid fault_code")
    if not isinstance(resolution, str) or not (1 <= len(resolution) <= 500):
        raise ValueError("invalid resolution")
    return {"asset_id": asset_id, "component": component,
            "fault_code": fault_code, "resolution": resolution}


def _parse_manual_ask_body(payload) -> dict:
    """asset_id, question, dmcs -- or raise ValueError(reason).

    asset_id is validated against THIS FILE's own _ASSET_ID_RE, the one
    asset-id pattern it has (asset_id is opaque and never parsed beyond
    matching that one pattern). The question's length and the DMCs' shape
    are manual_qa's own concern. Citation enforcement is a separate step
    entirely, applied to the upstream's reply, not to this request -- see
    manual_qa.enforce_citations.
    """
    if not isinstance(payload, dict):
        raise ValueError("body must be a JSON object")
    asset_id = payload.get("asset_id")
    question = payload.get("question")
    dmcs = payload.get("dmcs")
    if not isinstance(asset_id, str) or not _ASSET_ID_RE.match(asset_id):
        raise ValueError("invalid asset_id")
    try:
        manual_qa.validate_question(question)
        manual_qa.validate_dmcs(dmcs)
    except manual_qa.ManualQaError as exc:
        raise ValueError(str(exc)) from exc
    return {"asset_id": asset_id, "question": question, "dmcs": dmcs}


def _cm_record(*, allowed: bool, subject: str, asset_id: str | None,
               fault_code: str | None, event_id: str | None, reason: str) -> str:
    """The one decision line for every /cm/discrepancy outcome from the PDP
    call on, in the field names this write path's audit trail commits to."""
    decision_id = new_decision_id()
    record_decision(decision_id=decision_id, allowed=allowed,
                    subject=subject or None, asset_id=asset_id,
                    fault_code=fault_code, event_id=event_id, reason=reason,
                    resource="cm:discrepancy")
    return decision_id


_DECLARE_KEYS = {"asset_id", "edge_id", "serial", "unit", "originator_nation",
                 "releasable_to", "baseline_id", "source", "confirm_serial"}


def _parse_declare_body(payload) -> dict:
    """Strict shape check for POST /arrivals/declare, or raise ValueError(reason).
    Unknown keys are refused; declared_by and the other server-set fields are
    never read from the body."""
    if not isinstance(payload, dict):
        raise ValueError("body must be a JSON object")
    extra = set(payload) - (_DECLARE_KEYS | {"dims"} if ARRIVALS_DIMS else _DECLARE_KEYS)
    if extra:
        raise ValueError("unknown field: " + ", ".join(sorted(extra)))

    def text(key, optional=False):
        v = payload.get(key)
        if v is None and optional:
            return None
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"{key} must be a non-empty string")
        return v

    out = {k: text(k) for k in ("asset_id", "edge_id", "unit", "originator_nation")}
    out["serial"] = text("serial", optional=True)
    out["baseline_id"] = text("baseline_id", optional=True)
    rel = payload.get("releasable_to")
    if (not isinstance(rel, list)
            or not all(isinstance(n, str) and n for n in rel) or len(set(rel)) != len(rel)):
        raise ValueError("releasable_to must be a list of distinct strings")
    out["releasable_to"] = rel
    source = payload.get("source")
    if source not in ("declare", "expect-confirm"):
        raise ValueError("source must be declare or expect-confirm")
    out["source"] = source
    confirm = payload.get("confirm_serial")
    if source == "expect-confirm":
        out["confirm_serial"] = text("confirm_serial")
    elif confirm is not None:
        raise ValueError("confirm_serial is only for source expect-confirm")
    else:
        out["confirm_serial"] = None
    if "dims" in payload:  # only with the switch on; its shape is check_dims's to judge
        out["dims"] = payload["dims"]
    return out


_AMEND_KEYS = {"asset_id", "edge_id", "dims", "reason"}
MAX_AMEND_REASON_CHARS = 500


def _parse_amend_body(payload) -> dict:
    """Strict shape check for POST /arrivals/amend-dims, or raise ValueError(reason).
    The body is exactly asset_id, edge_id, dims and reason. The text of a
    refusal names a member, never a value."""
    if not isinstance(payload, dict):
        raise ValueError("body must be a JSON object")
    extra = set(payload) - _AMEND_KEYS
    if extra:
        raise ValueError("unknown field: " + ", ".join(sorted(extra)))
    out = {}
    for key in ("asset_id", "edge_id", "reason"):
        v = payload.get(key)
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"{key} must be a non-empty string")
        out[key] = v
    if len(out["reason"]) > MAX_AMEND_REASON_CHARS:
        raise ValueError(f"reason must be at most {MAX_AMEND_REASON_CHARS} characters")
    if not isinstance(payload.get("dims"), dict):
        raise ValueError("dims must be an object")
    out["dims"] = payload["dims"]
    return out


def _door_status(refused) -> int:
    return 403 if refused.reason == ROLE_NOT_NAMED_FOR_DIMENSION else 400


def _door_cause(refused, policies) -> str:
    """The refusal's cause: its reason, and its dimension when some held
    policy declares that name. A key out of the body that no policy declares
    is never echoed."""
    name = refused.dimension
    if name is None or not any(p.declaration.get(name) is not None for p in policies.values()):
        return refused.reason
    return f"{refused.reason}: {name}"


def _door_note(accepted) -> str:
    return (f"; declared_under={accepted.declared_under} dims={','.join(sorted(accepted.dims))} "
            f"widened={','.join(sorted(accepted.widened)) or '-'}")


def _norm_dims(dims) -> dict:
    return {k: (sorted(v) if isinstance(v, list) else v)
            for k, v in (dims or {}).items() if k != "nation"}


def _stored_declaration(row: dict) -> dict | None:
    """The members of a stored asset_declaration row that an amend carries over,
    decoded from the strings Electric sends (a text[] as a Postgres literal, a
    jsonb as JSON text), or None when any is not what the intake would accept."""
    out = {}
    for key in ("originator_nation", "unit", "owning_tier"):
        v = row.get(key)
        if not isinstance(v, str) or not v:
            return None
        out[key] = v
    for key in ("serial", "baseline_id", "region_id"):
        v = row.get(key)
        if v is not None and not isinstance(v, str):
            return None
        out[key] = v or None if key == "region_id" else v
    rel = row.get("releasable_to")
    if rel is None:
        rel = []
    elif isinstance(rel, str):
        if not (rel.startswith("{") and rel.endswith("}")):
            return None
        rel = _pg_array(rel)
    elif not (isinstance(rel, list) and all(isinstance(n, str) for n in rel)):
        return None
    out["releasable_to"] = list(rel)
    raw = row.get("dims")
    if raw is None:
        out["dims"] = None
    else:
        out["dims"] = _json_field(raw, dict)
        if out["dims"] is None:
            return None
    out["declared_at"] = _parse_dt(row.get("declared_at"))
    if out["declared_at"] is None:
        return None
    return out


# --- the site declaration door (ADR-0055 section 1a) ---------------------------
_SITE_KINDS = ("site", "rule", "exemption")
_SITE_SCOPE_KINDS = ("edge", "tier", "logistics-site")
_SITE_RECORDS = ("entity", "logistics", "spares")
_SITE_CREATE_KEYS = frozenset({"kind", "scope", "match", "asset_id", "labels", "reason",
                               "supersedes"})
_SITE_WITHDRAW_KEYS = frozenset({"declaration_id", "status", "reason"})
_SITE_SCOPE_KEYS = frozenset({"kind", "id", "records"})
_SITE_LABEL_KEYS = frozenset({"originator_nation", "releasable_to"})
_SITE_NOT_ACTIVE = "declaration is not active at this tier"
_SITE_UNREADABLE = "stored declaration could not be read"
_SITE_DIMS_NOT_JUDGED = "the stored declaration has dims and this gateway does not judge them"


def _has_nonfinite(obj) -> bool:
    """Whether a parsed JSON value holds NaN or an infinity (json.loads accepts
    both). Iterative: a body of nested lists must not reach the recursion limit."""
    todo = [obj]
    while todo:
        v = todo.pop()
        if isinstance(v, float) and not math.isfinite(v):
            return True
        if isinstance(v, dict):
            todo.extend(v.values())
        elif isinstance(v, list):
            todo.extend(v)
    return False


def _site_reason(body: dict) -> str:
    v = body.get("reason")
    if not isinstance(v, str) or not v.strip():
        raise ValueError("reason must be a non-empty string")
    try:
        size = len(v.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValueError("reason must be valid text") from None
    if size > MAX_SITE_REASON_BYTES:
        raise ValueError(f"reason must be at most {MAX_SITE_REASON_BYTES} bytes")
    return v


def _site_text(v) -> bool:
    return isinstance(v, str) and bool(v)


def _parse_site_body(payload) -> tuple[str, dict]:
    """Strict shape of a body for POST /declarations/site: ("create", fields) or
    ("withdraw", fields), or raise ValueError(reason). The text of a refusal names
    a member, never a value; inside scope and labels it names none."""
    if not isinstance(payload, dict):
        raise ValueError("body must be a JSON object")
    if "declaration_id" in payload and "status" in payload:
        extra = set(payload) - _SITE_WITHDRAW_KEYS
        if extra:
            raise ValueError("unknown field: " + ", ".join(sorted(extra)))
        decl_id = payload["declaration_id"]
        if not _site_text(decl_id) or len(decl_id) > MAX_SITE_ID_CHARS:
            raise ValueError("declaration_id must be a non-empty string of at most "
                             f"{MAX_SITE_ID_CHARS} characters")
        if payload["status"] != "withdrawn":
            raise ValueError("status must be withdrawn")
        return "withdraw", {"declaration_id": decl_id, "reason": _site_reason(payload)}

    extra = set(payload) - _SITE_CREATE_KEYS
    if extra:
        raise ValueError("unknown field: " + ", ".join(sorted(extra)))
    kind = payload.get("kind")
    if kind not in _SITE_KINDS:
        raise ValueError("kind must be site, rule or exemption")
    out: dict = {"kind": kind, "reason": _site_reason(payload)}
    sup = payload.get("supersedes")
    if sup is not None:
        if not _site_text(sup) or len(sup) > MAX_SITE_ID_CHARS:
            raise ValueError("supersedes must be a non-empty string of at most "
                             f"{MAX_SITE_ID_CHARS} characters")
        out["supersedes"] = sup

    if kind == "exemption":
        for name in ("scope", "labels", "match"):
            if name in payload:
                raise ValueError(f"{name} is not for an exemption")
        if not _site_text(payload.get("asset_id")):
            raise ValueError("asset_id must be a non-empty string")
        out["asset_id"] = payload["asset_id"]
        return "create", out

    if "asset_id" in payload:
        raise ValueError("asset_id is only for an exemption")
    if kind == "site" and "match" in payload:
        raise ValueError("match is not for a site declaration")
    if kind == "rule" and not isinstance(payload.get("match"), dict):
        raise ValueError("match must be an object")
    if kind == "rule":
        out["match"] = payload["match"]

    scope = payload.get("scope")
    if not isinstance(scope, dict):
        raise ValueError("scope must be an object")
    if set(scope) - _SITE_SCOPE_KEYS:
        raise ValueError("unknown field in scope")
    if scope.get("kind") not in (_SITE_SCOPE_KINDS if kind == "site" else ("edge", "tier")):
        raise ValueError("scope.kind is not one this declaration may use")
    if not _site_text(scope.get("id")):
        raise ValueError("scope.id must be a non-empty string")
    recs = scope.get("records")
    if (not isinstance(recs, list) or not recs
            or not all(isinstance(r, str) and r in _SITE_RECORDS for r in recs)
            or len(set(recs)) != len(recs)):
        raise ValueError("scope.records must be a non-empty list of distinct known records")
    if kind == "rule" and recs != ["entity"]:
        raise ValueError("scope.records of a rule must be [entity]")
    out["scope"] = {"kind": scope["kind"], "id": scope["id"], "records": list(recs)}

    labels = payload.get("labels")
    if not isinstance(labels, dict):
        raise ValueError("labels must be an object")
    if set(labels) - (_SITE_LABEL_KEYS | {"dims"} if ARRIVALS_DIMS else _SITE_LABEL_KEYS):
        raise ValueError("unknown field in labels")
    nation = labels.get("originator_nation")
    if not _site_text(nation):
        raise ValueError("labels.originator_nation must be a non-empty string")
    rel = labels.get("releasable_to")
    if (not isinstance(rel, list) or not all(_site_text(n) for n in rel)
            or len(set(rel)) != len(rel)):
        raise ValueError("labels.releasable_to must be a list of distinct strings")
    if nation in rel:
        raise ValueError("labels.releasable_to must not include the originator nation")
    out["labels"] = {"originator_nation": nation, "releasable_to": list(rel)}
    if "dims" in labels:
        out["labels"]["dims"] = labels["dims"]
    return "create", out


def _pg_text_array(v) -> list[str] | None:
    """A text[] as Electric delivers it (a list or a Postgres literal), or None
    when it is neither, or NULL."""
    if isinstance(v, list):
        return list(v) if all(isinstance(x, str) for x in v) else None
    if isinstance(v, str) and v.startswith("{") and v.endswith("}"):
        return _pg_array(v)
    return None


def _site_decode(row) -> tuple[dict, datetime.datetime] | None:
    """A stored site_declaration row in the wire shape (keys a kind does not use
    absent, labels.dims only when stored, declared_at as the store gave it) and
    its declared_at as a datetime, or None when the row is not what the intake
    would accept."""
    if not isinstance(row, dict):
        return None
    out: dict = {}
    for k in ("declaration_id", "declared_by", "declared_at", "declared_role", "reason",
              "edge_id", "owning_tier"):
        if not _site_text(row.get(k)):
            return None
        out[k] = row[k]
    at = _parse_dt(out["declared_at"])
    kind, status = row.get("kind"), row.get("status")
    if at is None or kind not in _SITE_KINDS or status not in ("active", "withdrawn"):
        return None
    out["kind"], out["status"] = kind, status
    for k in ("supersedes", "region_id"):
        v = row.get(k)
        if v is not None and not isinstance(v, str):
            return None
        out[k] = v or None
    unused = ("scope_kind", "scope_id", "records", "match", "originator_nation",
              "releasable_to", "dims", "declared_under")
    if kind == "exemption":
        if not _site_text(row.get("asset_id")) or any(row.get(k) is not None for k in unused):
            return None
        out["asset_id"] = row["asset_id"]
        return out, at
    if row.get("asset_id") is not None:
        return None
    recs = _pg_text_array(row.get("records"))
    rel = _pg_text_array(row.get("releasable_to"))
    if (row.get("scope_kind") not in _SITE_SCOPE_KINDS or not _site_text(row.get("scope_id"))
            or not recs or any(r not in _SITE_RECORDS for r in recs)
            or rel is None or not _site_text(row.get("originator_nation"))):
        return None
    out["scope"] = {"kind": row["scope_kind"], "id": row["scope_id"], "records": recs}
    out["labels"] = {"originator_nation": row["originator_nation"], "releasable_to": rel}
    raw_match = row.get("match")
    if kind == "rule":
        match = _json_field(raw_match, dict)
        if not match:
            return None
        out["match"] = match
    elif raw_match is not None:
        return None
    if row.get("dims") is not None:
        dims = _json_field(row["dims"], dict)
        if dims is None:
            return None
        out["labels"]["dims"] = dims
    under = row.get("declared_under")
    if under is not None and not _site_text(under):
        return None
    if under is not None:
        out["declared_under"] = under
    elif "dims" in out["labels"]:
        return None
    return out, at


def _site_nations(wire: dict) -> list[str]:
    labels = wire.get("labels")
    return [] if labels is None else [labels["originator_nation"], *labels["releasable_to"]]


def _site_visibility(decision: dict) -> str:
    """The rows this subject may see: an exemption (it carries no label), or one
    the nation predicate admits. The table has no label_key column, so the
    viewer's label-key row filter is not used. With the key filter on this only
    narrows the read, and _site_admitted decides each row."""
    return "kind IN ('exemption') OR (" + policy_predicate(decision["allowed_nations"]) + ")"


def _site_entry(labels: dict, under: str | None) -> tuple | None:
    """The (key, body) a record labelled as this declaration would be stored
    with, or None when it would get no key. With no dims that is the store's
    rule for a row with no body: the nation-only policy's lk1 body. With dims it
    is the stamp under `declared_under`; a policy this gateway does not hold, or
    values that policy does not accept, give None."""
    held = _held_policies()
    nation, rel = labels["originator_nation"], labels["releasable_to"]
    if "dims" not in labels:
        if LABEL_POLICIES is not None:
            pid = LABEL_POLICIES.no_body
        else:
            # With no policy loaded the nation test reads no policy id.
            pid = LABEL_POLICY.policy_id if LABEL_POLICY is not None else "nation-only"
        return compile_lk1(pid, nation, rel)
    policy = (held or {}).get(under)
    if policy is None:
        return None
    got = stamp(declared_from_row(nation, rel, labels["dims"]), policy, life=None)
    return (got.label_key, got.body) if isinstance(got, Stamped) else None


def _site_admitted(decision: dict, wires: list[dict]) -> list[dict]:
    """Of these decoded declarations, the ones this subject may see. With the
    key filter off: all of them, since _site_visibility has decided. With it on:
    each on its own labels, by the same judgment as a stored row's label key. An
    exemption carries no label and is shown."""
    if not LABEL_KEY_FILTER:
        return wires
    viewer = _viewer(decision)
    out = []
    for wire in wires:
        if wire["kind"] != "exemption":
            entry = _site_entry(wire["labels"], wire.get("declared_under"))
            if entry is None or not _judged_keys(viewer, [entry]):
                continue
        out.append(wire)
    return out


def _site_stamp(wire: dict, *, subject: str, role, at: datetime.datetime, reason: str) -> dict:
    """The withdrawn record of a stored declaration: all of it again, with this
    request's own declared_by, declared_at, declared_role, reason and the status."""
    return {**wire, "declared_by": subject,
            "declared_at": at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "declared_role": role, "status": "withdrawn", "reason": reason}


def _site_coverage(wire: dict) -> tuple:
    scope = wire.get("scope") or {}
    return (wire["kind"], scope.get("kind"), scope.get("id"), sorted(scope.get("records", [])),
            wire.get("match"), wire.get("asset_id"))


# The last declaration or amend this process sent per asset: asset_id ->
# (declared_at sent, time.monotonic() when it was accepted). Guarded by
# _amend_lock, which is held across the check, the intake post and the set, so
# two concurrent writes cannot both pass. This holds for ONE gateway replica;
# with several, each replica sees only its own.
_amend_pending: dict = {}
_amend_lock = threading.Lock()


def _sent_lately(asset_id: str):
    """The declared_at this process last sent for the asset, or None when it
    sent none in the last AMEND_PENDING_MAX_S. Call with _amend_lock held."""
    mono = time.monotonic()
    for k in [k for k, (_at, since) in _amend_pending.items()
              if mono - since >= AMEND_PENDING_MAX_S]:
        del _amend_pending[k]
    entry = _amend_pending.get(asset_id)
    return None if entry is None else entry[0]


_ANSWERED = object()


def _post_json(url, obj) -> None:
    req = urllib.request.Request(url, data=json.dumps(obj).encode(),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=15):
        pass


# 1024 bytes, fixed rather than configurable -- the body is one key (a bool,
# or three small ints), and a route that only ever sends that does not need
# a sizing knob.
MAX_WAN_CONTROL_BODY_BYTES = 1024

# The per-link toxics a body may set, and each one's inclusive upper bound.
WAN_TOXIC_BOUNDS = {"latency_ms": 60000, "jitter_ms": 60000, "bandwidth_kb_s": 1000000}


def _parse_wan_control_body(payload) -> tuple[str, object]:
    """("enabled", bool) or ("toxics", {latency_ms, jitter_ms, bandwidth_kb_s}),
    or raise ValueError(reason).

    EXACTLY one key: `enabled`, a bool -- not "truthy", not coercible from a
    string -- or `toxics`, an object whose keys are a subset of
    WAN_TOXIC_BOUNDS. Each toxic is null or an int within its bound (a bool,
    float or string is refused). The toxics object is the COMPLETE desired
    state for the link: a missing key or null is 0, and 0 means no such
    toxic. A stray extra key or a string "false" is refused rather than
    guessed at, the same discipline _parse_discrepancy_body applies to the
    CM write path."""
    if not isinstance(payload, dict) or len(payload) != 1 or set(payload) - {"enabled", "toxics"}:
        raise ValueError("body must be a JSON object with exactly one key: enabled or toxics")
    if "enabled" in payload:
        enabled = payload["enabled"]
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a bool")
        return ("enabled", enabled)
    toxics = payload["toxics"]
    if not isinstance(toxics, dict):
        raise ValueError("toxics must be an object")
    unknown = set(toxics) - set(WAN_TOXIC_BOUNDS)
    if unknown:
        raise ValueError("unknown toxic: " + ", ".join(sorted(unknown)))
    out = {}
    for key, bound in WAN_TOXIC_BOUNDS.items():
        value = toxics.get(key)
        if value is None:
            value = 0
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer or null")
        if not 0 <= value <= bound:
            raise ValueError(f"{key} must be between 0 and {bound}")
        out[key] = value
    return ("toxics", out)


def _wan_upstream(method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
    """One request to the sever mechanism. A non-2xx answer is returned like
    a 2xx; only a connection-level failure raises."""
    headers = {"User-Agent": "openddil-pep"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(WAN_CONTROL_URL + path, data=data,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _apply_link_toxics(proxy_name: str, toxics: dict, subject: str = "") -> tuple[int, bytes]:
    """Make the proxy's two fixed toxics match `toxics` (the complete desired
    state): read the proxy, then create, update or delete each toxic. The
    first non-2xx answer stops the sequence and is relayed verbatim; a
    transport failure is a 502."""
    # Upstream is the client-to-server direction: the child's bridge is the
    # client and produces to the parent, so that is the data direction.
    desired = (
        ("link_latency", "latency",
         {"latency": toxics["latency_ms"], "jitter": toxics["jitter_ms"]},
         toxics["latency_ms"] > 0 or toxics["jitter_ms"] > 0),
        ("link_bandwidth", "bandwidth",
         {"rate": toxics["bandwidth_kb_s"]},
         toxics["bandwidth_kb_s"] > 0),
    )
    base = "/proxies/" + proxy_name
    try:
        status, body = _wan_upstream("GET", base)
        if not 200 <= status < 300:
            return status, body
        present = {t.get("name") for t in (json.loads(body).get("toxics") or [])
                   if isinstance(t, dict)}
        for name, kind, attributes, want in desired:
            if name in present and want:
                call = ("POST", f"{base}/toxics/{name}", {"attributes": attributes})
            elif want:
                call = ("POST", f"{base}/toxics",
                        {"name": name, "type": kind, "stream": "upstream",
                         "toxicity": 1.0, "attributes": attributes})
            elif name in present:
                call = ("DELETE", f"{base}/toxics/{name}", None)
            else:
                continue
            status, body = _wan_upstream(*call)
            if not 200 <= status < 300:
                return status, body
    except Exception as exc:  # noqa: BLE001 -- a transport fault, not a deny
        log.error("wan control upstream error subject=%s: %s", subject, exc)
        return 502, json.dumps({"error": "wan control upstream unavailable"}).encode()
    return 200, json.dumps({"toxics": toxics}).encode()


# --- the proxy --------------------------------------------------------------
PASSTHROUGH_PARAMS = {"table", "offset", "handle", "live", "cursor", "columns", "replica"}

# --- Electric's narrowing parameters: a validated allowlist -------------------
# `log` and `subset__*` only NARROW what a shape returns (fewer messages, a
# page of the snapshot) and never widen it, PROVIDED each is validated by name
# and type here and anything else is refused. Dropping them silently (as the
# plain passthrough above does) made every shape run log=full upstream and gave
# a client requestSnapshot no subset at all; passing them blind would let a
# structured expression or an unbounded value reach Electric unexamined.
#
# Refused with 400, not dropped: a client that sent `subset__limit=1e3` and
# got the full snapshot back would believe it had been honoured. Other unknown
# parameters (expired_handle, cache busters) ARE still dropped, because the
# Electric client sends them unprompted.
#
# `subset__where` is validated only for length here (it is SQL, like `where`);
# the handler COMPOSES it with the policy clause exactly as it does `where`.
# Electric ANDs the shape's where with the subset's, but the subset must not
# depend on that alone, so the policy travels inside the subset too.
_IDENT = r"[a-z_][a-z0-9_]{0,62}"
_ORDER_TERM_RE = re.compile(
    rf'(?:{_IDENT}|"{_IDENT}")(?:\s+(?i:asc|desc))?(?:\s+(?i:nulls)\s+(?i:first|last))?')
_PARAM_KEY_RE = re.compile(r"[1-9][0-9]{0,2}")
_SUBSET_NAMES = ("subset__limit", "subset__offset", "subset__order_by",
                 "subset__where", "subset__params")


def _int_in(value: str, lo: int, hi: int) -> bool:
    # [0-9] and not \d: \d admits non-ASCII digits that int() also accepts.
    return re.fullmatch(r"[0-9]{1,8}", value) is not None and lo <= int(value) <= hi


def _order_by_ok(value: str) -> bool:
    # Unquoted or quoted identifiers are lowercase-only: an uppercase name is
    # refused rather than guessed at (Postgres would fold it, a quoted one not).
    if len(value) > 512:
        return False
    terms = value.split(",")
    return len(terms) <= 8 and all(_ORDER_TERM_RE.fullmatch(t.strip()) for t in terms)


def _subset_params_ok(value: str) -> bool:
    if len(value) > 4096:
        return False

    def _no_constant(_c):  # NaN / Infinity are not JSON
        raise ValueError

    try:
        doc = json.loads(value, parse_constant=_no_constant)
    except ValueError:
        return False

    def scalar(v) -> bool:
        return v is None or isinstance(v, (str, int, float, bool))

    if isinstance(doc, dict):
        return all(_PARAM_KEY_RE.fullmatch(k) and scalar(v) for k, v in doc.items())
    return isinstance(doc, list) and all(scalar(v) for v in doc)


_SUBSET_CHECKS = {
    "subset__limit": lambda v: _int_in(v, 1, 10000),
    "subset__offset": lambda v: _int_in(v, 0, 1000000),
    "subset__order_by": _order_by_ok,
    "subset__where": lambda v: len(v) <= 4096,
    "subset__params": _subset_params_ok,
}


def narrowing_params(params: dict[str, list[str]]) -> "list[tuple[str, str]] | str":
    """The (name, value) pairs to send upstream for `log` and `subset__*`, or
    the NAME of the first parameter refused. Never returns a value, so a caller
    cannot echo a hostile one. `subset__where` is returned raw; the caller
    composes it with the policy clause."""
    out: list[tuple[str, str]] = []
    for name, values in params.items():
        if name == "log":
            check = lambda v: v in ("full", "changes_only")  # noqa: E731
        elif name.startswith("subset__"):
            check = _SUBSET_CHECKS.get(name)
            if check is None:
                return name
        else:
            continue
        if len(values) != 1 or not check(values[0]):
            return name
        out.append((name, values[0]))
    return out



def _shape_slot(params: dict[str, list[str]]) -> threading.BoundedSemaphore:
    """Which bound a transfer counts against -- see MAX_INFLIGHT_LIVE. A
    request is a live long-poll only when it says so explicitly; anything
    else (absent, blank, misspelled) is a snapshot as far as this is
    concerned, which is the side to be wrong on since that bound is sized
    for a resident body."""
    live = (params.get("live") or [""])[0]
    return _inflight_live if live.strip().lower() == "true" else _inflight


class Pep(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quieter access log; decisions are logged
        log.debug(fmt, *args)

    def _send(self, status: int, body: bytes, headers: list | None = None) -> None:
        self.send_response(status)
        for k, v in (headers or []):
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _deny(self, cause: str, *, subject: str, resource: str, status: int = 403,
              upstream: str = "", headers: list | None = None,
              marker: str = DENY_MARKER) -> None:
        """Every non-200 and every exception lands here. There is no other
        exit from an authorization failure, and no branch that converts one
        into an allow.

        `marker` exists because the default one NAMES TOPAZ, and not every
        refusal came from Topaz. An `unlabelable` table is refused before the
        PDP is consulted at all — logging that as "TOPAZ AUTHZ DENIED" would
        attribute a decision to an authority that never saw the request, and
        an operator grepping the decision log would go and read Topaz's
        policy looking for a rule that does not exist.
        """
        ref = new_decision_id()
        log.warning("%s ref=%s cause=%s user=%s resource=%s upstream=%s",
                    marker, ref, cause, subject or "<none>", resource,
                    upstream or "-")
        record_decision(decision_id=ref, outcome="deny", cause=cause,
                        subject=subject or None, resource=resource,
                        upstream_status=upstream or None)
        # `reference` is the string the refusal screen shows, and it is the
        # SAME string the operator greps. A refusal that says only "not
        # authorized" forces the person refused and the person who can
        # explain it to correlate by timestamp, which fails the moment two
        # people are refused in the same second. Safe to show, because it
        # identifies a decision RECORD and carries nothing about the data.
        body = json.dumps({"error": DENY_MARKER, "cause": cause,
                           "reference": ref}).encode()
        self._send(status, body,
                   [("Content-Type", "application/json")] + (headers or []))

    # --- CM write path ----------------------------------------------------------
    def _content_length(self) -> int:
        try:
            return int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            return 0

    def _drain_body(self) -> None:
        length = self._content_length()
        if length:
            try:
                self.rfile.read(length)
            except Exception:  # noqa: BLE001 -- best-effort; a deny follows regardless
                pass

    def _content_type_is_json(self) -> bool:
        # Parameters such as charset are allowed; only the media type is
        # checked, exactly as a browser's own `fetch` would set it for a
        # same-origin JSON POST.
        ctype = self.headers.get("Content-Type", "")
        return ctype.split(";", 1)[0].strip().lower() == "application/json"

    def _origin_is_cross_site(self) -> bool:
        # A MISSING Origin is allowed: a same-origin `fetch` may omit it, and
        # a server-side caller has no browser origin to send. Defence in
        # depth, not the only control -- the session cookie's own SameSite
        # (OPENDDIL_COOKIE_SAMESITE) is the first line.
        origin = self.headers.get("Origin")
        if not origin:
            return False
        # Hostnames only: the edge proxy forwards `Host: $host`, which drops
        # the port, while a browser's Origin keeps a non-default one.
        host = urllib.parse.urlsplit("//" + self.headers.get("Host", "")).hostname or ""
        origin_host = urllib.parse.urlsplit(origin).hostname or ""
        return origin_host != host

    def _cm_deny(self, status: int, reason: str, *, subject: str,
                 asset_id: str | None = None, fault_code: str | None = None,
                 event_id: str | None = None, headers: list | None = None,
                 message: str | None = None) -> None:
        decision_id = _cm_record(allowed=False, subject=subject, asset_id=asset_id,
                                 fault_code=fault_code, event_id=event_id, reason=reason)
        log.warning("CM WRITE REFUSED ref=%s reason=%s subject=%s asset_id=%s",
                    decision_id, reason, subject or "<none>", asset_id or "-")
        payload = {"error": "cm discrepancy refused", "cause": reason,
                   "reference": decision_id}
        if message is not None:
            payload["message"] = message  # the frontend shows message before error
        body = json.dumps(payload).encode()
        self._send(status, body, [("Content-Type", "application/json")] + (headers or []))

    def _cm_allow(self, *, subject: str, asset_id: str, fault_code: str,
                  event_id: str) -> None:
        _cm_record(allowed=True, subject=subject, asset_id=asset_id,
                  fault_code=fault_code, event_id=event_id, reason="recorded")
        self._send(202, json.dumps({"event_id": event_id}).encode(),
                   [("Content-Type", "application/json")])

    def _handle_cm_fault_codes(self, parsed) -> None:
        # Not configured at this tier -> the route is absent. Checked before
        # anything else, same as the write path: whether the route exists is
        # a fact about the deployment, not the request.
        if FAULT_CATALOG is None:
            self._deny("fault catalog not configured at this tier", subject="",
                       resource=parsed.path, status=404,
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return
        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError:
            self._send(401, json.dumps({"error": "no authenticated subject"}).encode(),
                       [("Content-Type", "application/json")])
            return

        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        asset_id = (params.get("asset_id") or [""])[0]
        if not asset_id:
            self._send(400, json.dumps({"error": "asset_id is required"}).encode(),
                       [("Content-Type", "application/json")])
            return

        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._deny(f"PDP unavailable: {exc}", subject=subject,
                       resource=parsed.path, status=503)
            return
        if not decision["allow"]:
            cause = ("subject not in the entitlements corpus"
                     if not decision["subject_known"]
                     else "subject holds no nation entitlements")
            self._deny(cause, subject=subject, resource=parsed.path, status=403)
            return

        try:
            row = read_visible_row("telemetry_latest_state", asset_id,
                                   _viewer(decision))
        except ElectricUnavailable as exc:
            self._deny(f"electric unavailable: {exc}", subject=subject,
                       resource=parsed.path, status=502)
            return
        if row is None:
            self._deny("asset not visible at this tier", subject=subject,
                       resource=parsed.path, status=404,
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return

        platform_variant = row.get("platform_variant")
        variant_entry = FAULT_CATALOG.get("variants", {}).get(platform_variant) if platform_variant else None
        manual = variant_entry.get("manual") if variant_entry else None
        codes = variant_entry.get("codes", []) if variant_entry else []

        # No global list is ever returned -- an unmapped/unknown variant
        # gets zero codes here, not the codes of some OTHER variant.
        body = {
            "asset_id": asset_id,
            "platform_variant": platform_variant,
            "manual": manual,
            "codes": codes,
        }
        self._send(200, json.dumps(body).encode(),
                   [("Content-Type", "application/json"), ("Cache-Control", "no-store")])

    def _handle_cm_sources(self, parsed) -> None:
        # ADR-0053 first slice: the three sources for one asset, side by
        # side. Same PDP, same labels, same read_visible_row as every other
        # read here. No field combines the sources.
        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError:
            self._send(401, json.dumps({"error": "no authenticated subject"}).encode(),
                       [("Content-Type", "application/json")])
            return

        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        asset_id = (params.get("asset_id") or [""])[0]
        if not asset_id:
            self._send(400, json.dumps({"error": "asset_id is required"}).encode(),
                       [("Content-Type", "application/json")])
            return

        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._deny(f"PDP unavailable: {exc}", subject=subject,
                       resource=parsed.path, status=503)
            return
        if not decision["allow"]:
            cause = ("subject not in the entitlements corpus"
                     if not decision["subject_known"]
                     else "subject holds no nation entitlements")
            self._deny(cause, subject=subject, resource=parsed.path, status=403)
            return

        viewer = _viewer(decision)
        try:
            tel = read_visible_row("telemetry_latest_state", asset_id, viewer)
            if tel is None:
                self._deny("asset not visible at this tier", subject=subject,
                           resource=parsed.path, status=404,
                           marker="GATEWAY REFUSED (PRE-PDP)")
                return
            cm = read_visible_row("asset_cm_state", asset_id, viewer)
            logi = read_visible_row("asset_logistics_status", asset_id, viewer)
            decl = read_visible_row("asset_declaration", asset_id, viewer)
        except ElectricUnavailable as exc:
            self._deny(f"electric unavailable: {exc}", subject=subject,
                       resource=parsed.path, status=502)
            return

        variant = tel.get("platform_variant")

        # An asset declaration is read by the account that declared it and by
        # a central role, and by nobody else: this narrows the label filter,
        # never widens it (the row was read through read_visible_row).
        may_read_decl = decl is not None and (
            (bool(subject) and decl.get("declared_by") == subject)
            or _declaration_central(decision["role"]))
        withheld_ref = None
        if decl is not None and cm is not None and not may_read_decl:
            withheld_ref = new_decision_id()
            log.warning("GATEWAY REFUSED (DECLARATION READ) ref=%s user=%s asset_id=%s",
                        withheld_ref, subject or "<none>", asset_id)
            record_decision(decision_id=withheld_ref, outcome="deny",
                            cause="declaration is read by the declaring account and central only",
                            subject=subject or None, resource="declaration:read",
                            asset_id=asset_id)

        prov = _json_field(tel.get("provenance"), dict) or {}
        obs_record = {
            "operational_status": tel.get("operational_status"),
            "health_state": tel.get("health_state"),
            "reporting_status": tel.get("reporting_status"),
            "last_sample_at": _iso_ts(tel.get("last_sample_at")),
        }
        observed = {
            "record": obs_record,
            "band": _source_band("observed", variant, obs_record),
            "tier": prov.get("edge_id") or tel.get("edge_id"),
            "source": prov.get("producer_id"),
            "time": obs_record["last_sample_at"],
            "silent": _source_silent(tel),
        }

        declared = {"record": None, "band": None, "tier": None,
                    "source": "cm-service", "time": None}
        if cm is not None:
            raw = _json_field(cm.get("manual_discrepancies"), list) or []
            discrepancies = [
                {"fault_code": d.get("fault_code"), "component": d.get("component"),
                 "description": d.get("description"), "severity": d.get("severity")}
                for d in raw if isinstance(d, dict)
            ]
            if may_read_decl:
                declaration = {"declared_by": decl.get("declared_by"),
                               "declared_at": _iso_ts(decl.get("declared_at"))}
            elif withheld_ref is not None and not ASSET_EXISTENCE_HIDDEN:
                declaration = {"withheld": True, "reference": withheld_ref}
            else:
                declaration = None
            record = {
                "overall_status": cm.get("overall_status"),
                "lifecycle": cm.get("lifecycle"),
                "baseline_id": cm.get("baseline_id"),
                "as_of": _iso_ts(cm.get("as_of")),
                "manual_discrepancies": discrepancies,
                "declaration": declaration,
            }
            declared = {
                "record": record,
                "band": _source_band("declared", variant, record),
                "tier": cm.get("edge_id"),
                "source": ("cm-service; declared by %s" % decl.get("declared_by")
                           if may_read_decl else "cm-service"),
                "time": record["as_of"],
            }

        derived = {"record": None, "band": None, "tier": None,
                   "source": "fusion", "time": None}
        if logi is not None:
            record = {
                "overall_severity": logi.get("overall_severity"),
                "constraining_factors": _json_field(logi.get("constraining_factors"), list) or [],
            }
            derived = {
                "record": record,
                "band": _source_band("derived", variant, record),
                "tier": logi.get("edge_id"),
                "source": "fusion",
                "time": _iso_ts(logi.get("computed_at")),
            }

        body = {
            "asset_id": asset_id,
            "platform_variant": variant,
            "served_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "sources": {"observed": observed, "declared": declared, "derived": derived},
        }
        self._send(200, json.dumps(body).encode(),
                   [("Content-Type", "application/json"), ("Cache-Control", "no-store")])

    def _handle_cm_discrepancy(self, parsed) -> None:
        path = parsed.path

        # Not configured at this tier -> the route is absent, exactly as an
        # unset EGRESS_PANE gives 404. Checked before anything else: whether
        # the route exists is a fact about the deployment, not the request.
        if FAULT_CATALOG is None or not CM_INTAKE_URL:
            self._drain_body()
            self._deny("cm write route not configured at this tier", subject="",
                       resource=path, status=404, marker="GATEWAY REFUSED (PRE-PDP)")
            return

        # --- CSRF defence in depth, checked before the body and before Topaz.
        if not self._content_type_is_json():
            self._drain_body()
            self._deny("Content-Type must be application/json", subject="",
                       resource=path, status=415, marker="GATEWAY REFUSED (PRE-PDP)")
            return
        if self._origin_is_cross_site():
            self._drain_body()
            self._deny("cross-site origin", subject="", resource=path, status=403,
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return

        length = self._content_length()
        if length > MAX_CM_BODY_BYTES:
            # NOT drained -- a body this size is refused, not absorbed. The
            # connection closes rather than desyncing a kept-alive socket on
            # whatever bytes were never read.
            self._deny("body too large", subject="", resource=path, status=413,
                       headers=[("Connection", "close")],
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return
        raw = self.rfile.read(length) if length else b""

        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            self._send(400, json.dumps({"error": "malformed JSON body"}).encode(),
                       [("Content-Type", "application/json")])
            return

        # Step 1: the principal. No session -> 401, nothing sent upstream --
        # and, deliberately, no decision recorded: there is no subject yet
        # for a decision to be about. See step 2 onward for where recording
        # starts.
        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError:
            self._send(401, json.dumps({"error": "no authenticated subject"}).encode(),
                       [("Content-Type", "application/json")])
            return

        asset_id_hint = payload.get("asset_id") if isinstance(payload, dict) else None
        fault_code_hint = payload.get("fault_code") if isinstance(payload, dict) else None

        # Step 2: Topaz, applied verbatim -- this file contains no
        # authorization logic.
        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._cm_deny(503, f"PDP unavailable: {exc}", subject=subject,
                          asset_id=asset_id_hint, fault_code=fault_code_hint)
            return
        if not decision["allow"]:
            cause = ("subject not in the entitlements corpus"
                     if not decision["subject_known"]
                     else "subject holds no nation entitlements")
            self._cm_deny(403, cause, subject=subject, asset_id=asset_id_hint,
                          fault_code=fault_code_hint)
            return

        # Step 3: validate the body.
        try:
            fields = _parse_discrepancy_body(payload)
        except ValueError as exc:
            self._cm_deny(400, str(exc), subject=subject, asset_id=asset_id_hint,
                          fault_code=fault_code_hint)
            return
        asset_id = fields["asset_id"]
        component = fields["component"]
        fault_code = fields["fault_code"]
        description = fields["description"]

        # Step 4: visibility, then owning tier, then slot check. Visibility
        # goes through the read path's own predicate -- never a second
        # decision about who may see the asset -- and comes first, so an
        # invisible id is never confirmed by an owning-tier answer. A visible
        # asset owned by another tier is refused 409 (see _cm_filing_refusal).
        try:
            row = read_cm_visibility_row(asset_id, _viewer(decision))
        except ElectricUnavailable as exc:
            self._cm_deny(502, f"electric unavailable: {exc}", subject=subject,
                          asset_id=asset_id, fault_code=fault_code)
            return
        if row is None:
            self._cm_deny(404, "asset not visible at this tier", subject=subject,
                          asset_id=asset_id, fault_code=fault_code)
            return
        refusal = _cm_filing_refusal(row)
        if refusal is not None:
            self._cm_deny(409, refusal, subject=subject, asset_id=asset_id,
                          fault_code=fault_code, message=refusal)
            return
        if not _component_installed(row, component):
            self._cm_deny(400, "component is not an installed slot on this asset",
                          subject=subject, asset_id=asset_id, fault_code=fault_code)
            return

        # Step 5: a fault code is optional -- "" or absent means "not
        # listed" (the reporter could not find a matching code, or there is
        # none for this variant). When one IS given, it must belong to this
        # asset's own variant's manual, and to the submitted component.
        # Severity then comes from that catalog entry; with no code, the
        # existing default for a report (empty -- cm-service applies its
        # own default when severity is not supplied).
        severity = ""
        if fault_code:
            try:
                variant_row = read_visible_row("telemetry_latest_state", asset_id,
                                               _viewer(decision))
            except ElectricUnavailable as exc:
                self._cm_deny(502, f"electric unavailable: {exc}", subject=subject,
                              asset_id=asset_id, fault_code=fault_code)
                return
            platform_variant = variant_row.get("platform_variant") if variant_row else None
            variant_entry = (FAULT_CATALOG.get("variants", {}).get(platform_variant)
                             if platform_variant else None)
            codes = variant_entry.get("codes", []) if variant_entry else []
            entry = next((c for c in codes if c.get("code") == fault_code), None)
            if entry is None:
                self._cm_deny(
                    400,
                    f"fault code not in the fault-isolation manual for variant {platform_variant}",
                    subject=subject, asset_id=asset_id, fault_code=fault_code,
                )
                return
            if entry.get("component") != component:
                self._cm_deny(
                    400, f"fault code belongs to component {entry.get('component')}",
                    subject=subject, asset_id=asset_id, fault_code=fault_code,
                )
                return
            severity = entry.get("severity", "")

        # Step 6: build the CmEvent -- proto3 JSON field names, exactly as
        # json_format.Parse expects them on the other end.
        event_id = str(uuid.uuid4())
        event = {
            "eventId": event_id,
            "assetId": asset_id,
            "recordedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "recordedBy": subject,
            "manualDiscrepancy": {
                "description": description,
                "severity": severity,
                "source": REPORT_SOURCE,
                "component": component,
                "faultCode": fault_code,
            },
        }
        event_body = json.dumps(event).encode()

        # Step 7: hand it to cm-intake. A non-2xx or an exception is an
        # upstream fault, never a deny -- authorization was never in
        # question here, only whether the write landed.
        req = urllib.request.Request(
            CM_INTAKE_URL, data=event_body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15):
                pass  # 2xx -- urlopen raises HTTPError for anything else
        except urllib.error.HTTPError as exc:
            self._cm_deny(502, f"cm-intake returned HTTP {exc.code}", subject=subject,
                          asset_id=asset_id, fault_code=fault_code, event_id=event_id)
            return
        except Exception as exc:  # noqa: BLE001 -- a transport fault, not a deny
            self._cm_deny(502, f"cm-intake unreachable: {exc}", subject=subject,
                          asset_id=asset_id, fault_code=fault_code, event_id=event_id)
            return

        # Step 9: recorded.
        self._cm_allow(subject=subject, asset_id=asset_id, fault_code=fault_code,
                       event_id=event_id)

    def _handle_cm_discrepancy_resolve(self, parsed) -> None:
        """Close the open keyed episode on (asset, component, fault_code).
        Same gates as the raise route plus a role gate; the event it posts is
        a CmEvent whose recordedBy is the authenticated subject."""
        path = parsed.path
        if FAULT_CATALOG is None or not CM_INTAKE_URL:
            self._drain_body()
            self._deny("cm write route not configured at this tier", subject="",
                       resource=path, status=404, marker="GATEWAY REFUSED (PRE-PDP)")
            return
        if not self._content_type_is_json():
            self._drain_body()
            self._deny("Content-Type must be application/json", subject="",
                       resource=path, status=415, marker="GATEWAY REFUSED (PRE-PDP)")
            return
        if self._origin_is_cross_site():
            self._drain_body()
            self._deny("cross-site origin", subject="", resource=path, status=403,
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return
        length = self._content_length()
        if length > MAX_CM_BODY_BYTES:
            self._deny("body too large", subject="", resource=path, status=413,
                       headers=[("Connection", "close")],
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            self._send(400, json.dumps({"error": "malformed JSON body"}).encode(),
                       [("Content-Type", "application/json")])
            return
        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError:
            self._send(401, json.dumps({"error": "no authenticated subject"}).encode(),
                       [("Content-Type", "application/json")])
            return

        asset_id_hint = payload.get("asset_id") if isinstance(payload, dict) else None
        fault_code_hint = payload.get("fault_code") if isinstance(payload, dict) else None

        # 1. subject known, Topaz allow with a nation entitlement.
        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._cm_deny(503, f"PDP unavailable: {exc}", subject=subject,
                          asset_id=asset_id_hint, fault_code=fault_code_hint)
            return
        if not decision["allow"]:
            cause = ("subject not in the entitlements corpus"
                     if not decision["subject_known"]
                     else "subject holds no nation entitlements")
            self._cm_deny(403, cause, subject=subject, asset_id=asset_id_hint,
                          fault_code=fault_code_hint)
            return

        # 2. role gate, fail closed.
        role = decision.get("role")
        if role not in CM_RESOLVE_ROLES:
            self._cm_deny(403, f"role {role} may not resolve a discrepancy",
                          subject=subject, asset_id=asset_id_hint,
                          fault_code=fault_code_hint)
            return

        try:
            fields = _parse_resolve_body(payload)
        except ValueError as exc:
            self._cm_deny(400, str(exc), subject=subject, asset_id=asset_id_hint,
                          fault_code=fault_code_hint)
            return
        asset_id = fields["asset_id"]
        component = fields["component"]
        fault_code = fields["fault_code"]
        resolution = fields["resolution"]

        # 3. visibility row, owning tier, then installed slot.
        try:
            row = read_cm_visibility_row(asset_id, _viewer(decision))
        except ElectricUnavailable as exc:
            self._cm_deny(502, f"electric unavailable: {exc}", subject=subject,
                          asset_id=asset_id, fault_code=fault_code)
            return
        if row is None:
            self._cm_deny(404, "asset not visible at this tier", subject=subject,
                          asset_id=asset_id, fault_code=fault_code)
            return
        refusal = _cm_filing_refusal(row)
        if refusal is not None:
            self._cm_deny(409, refusal, subject=subject, asset_id=asset_id,
                          fault_code=fault_code, message=refusal)
            return
        if not _component_installed(row, component):
            self._cm_deny(400, "component is not an installed slot on this asset",
                          subject=subject, asset_id=asset_id, fault_code=fault_code)
            return

        # 4. fault code in the variant's catalog and bound to the component.
        try:
            variant_row = read_visible_row("telemetry_latest_state", asset_id,
                                           _viewer(decision))
        except ElectricUnavailable as exc:
            self._cm_deny(502, f"electric unavailable: {exc}", subject=subject,
                          asset_id=asset_id, fault_code=fault_code)
            return
        platform_variant = variant_row.get("platform_variant") if variant_row else None
        variant_entry = (FAULT_CATALOG.get("variants", {}).get(platform_variant)
                         if platform_variant else None)
        codes = variant_entry.get("codes", []) if variant_entry else []
        entry = next((c for c in codes if c.get("code") == fault_code), None)
        if entry is None:
            self._cm_deny(
                400,
                f"fault code not in the fault-isolation manual for variant {platform_variant}",
                subject=subject, asset_id=asset_id, fault_code=fault_code,
            )
            return
        if entry.get("component") != component:
            self._cm_deny(
                400, f"fault code belongs to component {entry.get('component')}",
                subject=subject, asset_id=asset_id, fault_code=fault_code,
            )
            return

        event_id = str(uuid.uuid4())
        event = {
            "eventId": event_id,
            "assetId": asset_id,
            "recordedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "recordedBy": subject,
            "manualDiscrepancyResolved": {
                "component": component,
                "faultCode": fault_code,
                "resolution": resolution,
            },
        }
        req = urllib.request.Request(
            CM_INTAKE_URL, data=json.dumps(event).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15):
                pass
        except urllib.error.HTTPError as exc:
            self._cm_deny(502, f"cm-intake returned HTTP {exc.code}", subject=subject,
                          asset_id=asset_id, fault_code=fault_code, event_id=event_id)
            return
        except Exception as exc:  # noqa: BLE001 -- a transport fault, not a deny
            self._cm_deny(502, f"cm-intake unreachable: {exc}", subject=subject,
                          asset_id=asset_id, fault_code=fault_code, event_id=event_id)
            return
        self._cm_allow(subject=subject, asset_id=asset_id, fault_code=fault_code,
                       event_id=event_id)

    # --- asset arrivals (ADR-0050 s2) ----------------------------------------
    def _arrivals_enabled(self) -> bool:
        return bool(ARRIVALS_INTAKE_URL) and bool(ARRIVALS_EDGES)

    def _known_subject(self, path: str) -> tuple | None:
        """Session -> Topaz -> known subject. Returns (subject, decision), or
        None after answering."""
        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError:
            self._send(401, json.dumps({"error": "no authenticated subject"}).encode(),
                       [("Content-Type", "application/json")])
            return None
        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._deny(f"PDP unavailable: {exc}", subject=subject, resource=path, status=503)
            return None
        if not decision.get("subject_known"):
            self._deny("subject unknown to the PDP", subject=subject, resource=path,
                       status=403)
            return None
        return subject, decision

    def _arrivals_gate(self, path: str, edge_id: str, record) -> tuple | None:
        """Session -> Topaz -> known subject -> role -> owned edge, in that
        order. Returns (subject, decision) or None after answering.
        `record(status, reason, subject)` answers a post-subject refusal."""
        known = self._known_subject(path)
        if known is None:
            return None
        subject, decision = known
        if decision.get("role") not in ARRIVALS_DECLARE_ROLES:
            log.warning("ARRIVALS REFUSED subject=%s role=%s", subject, decision.get("role"))
            record(403, "role may not work the arrivals panel", subject)
            return None
        if edge_id not in ARRIVALS_EDGES:
            record(404, "edge not owned by this gateway", subject)
            return None
        return subject, decision

    def _handle_arrivals_get(self, parsed) -> None:
        """The arrivals listing. With ASSET_EXISTENCE_HIDDEN on it is served only
        to a central role and to an account with its own asset_declaration at
        the edge; rows the releasability file declares do not count. That
        account's listing still leaves out assets others declared, so it tells
        the account other declarations exist."""
        path = parsed.path
        if not self._arrivals_enabled():
            self._deny("arrivals route not configured at this tier", subject="",
                       resource=path, status=404, marker="GATEWAY REFUSED (PRE-PDP)")
            return
        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        edge_id = (params.get("edge_id") or [""])[0]

        def record(status, reason, subject):
            self._deny(reason, subject=subject, resource=path, status=status,
                       marker="ARRIVALS REFUSED")

        gate = self._arrivals_gate(path, edge_id, record)
        if gate is None:
            return
        subject, decision = gate
        allowed = decision["allowed_nations"]
        viewer = _viewer(decision)
        e = _sql_str(edge_id)
        # With hiding on, the listing is served only to a central role and to
        # an account that itself declared an asset at this edge. Only the
        # asset_declaration read counts: rows the releasability file declares
        # do not. The listing for an account with its own declaration still
        # leaves out assets others declared, so it tells that account other
        # declarations exist (a known gap, not closed here).
        if ASSET_EXISTENCE_HIDDEN and not _declaration_central(decision["role"]):
            try:
                own = _follow_shape(
                    "asset_declaration",
                    compose(f"edge_id = {e}", _declared_by_clause(subject, decision["role"])),
                    ["asset_id"], "")
            except ElectricUnavailable as exc:
                self._deny(f"electric unavailable: {exc}", subject=subject, resource=path,
                           status=502)
                return
            if not own:
                reason = "no declaration by this account at this edge"
                log.warning("ARRIVALS REFUSED subject=%s reason=%s", subject, reason)
                record(403, reason, subject)
                return
        try:
            tel = _follow_shape(
                "telemetry_latest_state", f"edge_id = {e}",
                ["asset_id", "edge_id", "platform_variant", "kinematics", "last_sample_at",
                 "originator_nation", "releasable_to"], "")
            reg = _follow_shape("asset_registry", f"edge_id = {e}",
                                ["asset_id", "assigned_at"], "")
            decl = _follow_shape("asset_declaration", f"edge_id = {e}", ["asset_id"], "")
            fielding = _follow_shape(
                "asset_fielding",
                compose(f"fielded_to = {e}", row_filter(viewer)),
                ["serial", "platform_variant", "unit", "originator_nation",
                 "releasable_to", "due_by"], "")
            corr = _follow_shape("asset_correlation", f"edge_id = {e}", ["serial"], "")
        except ElectricUnavailable as exc:
            self._deny(f"electric unavailable: {exc}", subject=subject, resource=path,
                       status=502)
            return
        declared_ids = {r.get("asset_id") for r in decl}
        first_seen = {r.get("asset_id"): r.get("assigned_at") for r in reg}
        correlated = {r.get("serial") for r in corr}
        open_expected = [r for r in fielding if r.get("serial") not in correlated]
        now = time.time()
        expected = []
        for r in sorted(open_expected, key=lambda r: str(r.get("serial"))):
            due = _parse_ts(r.get("due_by"))
            expected.append({
                "serial": r.get("serial"), "platform_variant": r.get("platform_variant"),
                "unit": r.get("unit"), "owning_nation": r.get("originator_nation"),
                "releasable_to": _pg_array(r.get("releasable_to")),
                "due_by": r.get("due_by"), "overdue": due is not None and due < now,
            })
        undeclared = []
        file_rows = _file_asset_ids()
        for r in sorted(tel, key=lambda r: str(r.get("asset_id"))):
            if r.get("asset_id") in declared_ids or r.get("asset_id") in file_rows:
                continue
            # Unlabelled rows are listed for every declarer; a labelled row
            # only to a viewer whose nations may see it.
            if not _undeclared_row_visible(r, allowed):
                continue
            variant = r.get("platform_variant")
            undeclared.append({
                "asset_id": r.get("asset_id"),
                "first_seen": first_seen.get(r.get("asset_id")),
                "last_seen": r.get("last_sample_at"),
                "platform_variant": variant or "UNKNOWN",
                "position": _position(r.get("kinematics")),
                "candidates": [x["serial"] for x in expected
                               if variant and x["platform_variant"] == variant],
            })
        nations = _deployment_nations()
        body = {
            "edge_id": edge_id, "undeclared": undeclared, "expected": expected,
            "units": ARRIVALS_UNITS, "nations": nations,
            "declarable_nations": [n for n in nations if n in allowed],
            "baselines": _load_baselines(),
        }
        self._send(200, json.dumps(body).encode(), [("Content-Type", "application/json")])

    def _handle_arrivals_summary(self, parsed) -> None:
        """Per-edge counts for HQ: undeclared, expected, overdue. Counts only,
        never an id. Open to every signed-in, known subject at any tier: no
        role check and no arrivals-ownership check. Query parameters are
        ignored. Definitions match _handle_arrivals_get: a labelled undeclared
        row is counted only for a viewer whose nations may see it, an
        unlabelled one for every viewer (ADR-0050 s5).

        With ASSET_EXISTENCE_HIDDEN on, the summary follows the listing's rule
        edge by edge: a central role sees every edge, an account with its own
        asset_declaration at an edge sees that edge and no other, and an
        account with none is refused and the refusal recorded. Without this,
        any known account could watch an edge's undeclared count fall as
        others declare. At an edge it sees, an account's count still leaves
        out assets others declared there: the listing's known gap, not
        closed here."""
        path = parsed.path
        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError:
            self._send(401, json.dumps({"error": "no authenticated subject"}).encode(),
                       [("Content-Type", "application/json")])
            return
        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._deny(f"PDP unavailable: {exc}", subject=subject, resource=path, status=503)
            return
        if not decision.get("subject_known"):
            self._deny("subject unknown to the PDP", subject=subject, resource=path,
                       status=403)
            return
        allowed = decision["allowed_nations"]
        viewer = _viewer(decision)
        own_edges = None  # None: every edge
        if ASSET_EXISTENCE_HIDDEN and not _declaration_central(decision["role"]):
            try:
                own = _follow_shape(
                    "asset_declaration", _declared_by_clause(subject, decision["role"]),
                    ["edge_id"], "")
            except ElectricUnavailable as exc:
                self._deny(f"electric unavailable: {exc}", subject=subject, resource=path,
                           status=502)
                return
            own_edges = {r.get("edge_id") for r in own if r.get("edge_id") is not None}
            if not own_edges:
                reason = "no declaration by this account at any edge"
                log.warning("ARRIVALS REFUSED subject=%s reason=%s", subject, reason)
                self._deny(reason, subject=subject, resource=path, status=403,
                           marker="ARRIVALS REFUSED")
                return
        try:
            tel = _follow_shape("telemetry_latest_state", "true",
                                ["asset_id", "edge_id", "originator_nation",
                                 "releasable_to"], "")
            decl = _follow_shape("asset_declaration", "true", ["asset_id", "edge_id"], "")
            fielding = _follow_shape(
                "asset_fielding", compose(None, row_filter(viewer)),
                ["serial", "fielded_to", "due_by"], "")
            corr = _follow_shape("asset_correlation", "true", ["serial"], "")
        except ElectricUnavailable as exc:
            self._deny(f"electric unavailable: {exc}", subject=subject, resource=path,
                       status=502)
            return
        declared_ids = {r.get("asset_id") for r in decl}
        correlated = {r.get("serial") for r in corr}
        now = time.time()
        counts: dict[str, dict] = {}

        def edge(e):
            return counts.setdefault(
                e, {"edge_id": e, "undeclared": 0, "expected": 0, "overdue": 0})

        file_rows = _file_asset_ids()
        for r in tel:
            e = r.get("edge_id")
            if e is None:
                continue
            row = edge(e)
            if (r.get("asset_id") not in declared_ids
                    and r.get("asset_id") not in file_rows
                    and _undeclared_row_visible(r, allowed)):
                row["undeclared"] += 1
        for r in fielding:
            e = r.get("fielded_to")
            if e is None:
                continue
            row = edge(e)
            if r.get("serial") in correlated:
                continue
            row["expected"] += 1
            due = _parse_ts(r.get("due_by"))
            if due is not None and due < now:
                row["overdue"] += 1
        body = {"edges": [counts[k] for k in sorted(counts)
                          if own_edges is None or k in own_edges]}
        self._send(200, json.dumps(body).encode(), [("Content-Type", "application/json")])

    def _handle_region_combined(self, parsed, table: str, combine) -> None:
        """One combined entry per region, from the rollup rows this viewer is
        admitted to: the shape route's checks in the shape route's order, the
        same row filter, then region_combine. A row that cannot be read whole
        is left out and counted, in the body and on its region's entry. With
        the key filter on, the class key of a row is read from the store to
        decide `merged_lossy` and never leaves this method. Query parameters
        are ignored."""
        path = parsed.path
        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError as exc:
            self._deny(str(exc), subject="", resource=path, status=401)
            return
        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._deny(f"PDP unavailable: {exc}", subject=subject, resource=path,
                       status=503)
            return
        if not decision["allow"]:
            cause = ("subject not in the entitlements corpus"
                     if not decision["subject_known"]
                     else "subject holds no nation entitlements")
            self._deny(cause, subject=subject, resource=path)
            return
        viewer = _viewer(decision)
        policy_clause = row_filter(viewer, table)
        where = compose(None, policy_clause)
        logged_where = (compose(None, _class_where_logged(policy_clause))
                        if LABEL_KEY_FILTER else where)
        try:
            rows = _follow_shape(table, where, _region_combined_columns(table), "")
        except ElectricUnavailable as exc:
            self._deny(f"electric unavailable: {exc}", subject=subject, resource=path,
                       status=502)
            return
        regions, left_out = combine(rows)
        record_decision(decision_id=new_decision_id(), outcome="allow",
                        subject=subject, resource=path,
                        policy_version=decision["policy_version"],
                        corpus_version=decision["corpus_version"],
                        allowed_nations=decision["allowed_nations"],
                        table=table, predicate=logged_where,
                        rows_read=len(rows), regions=len(regions),
                        rows_left_out=len(left_out),
                        **_shape_filter_fields(table, viewer))
        if left_out:
            log.warning("region read left rows out route=%s rows_left_out=%d shapes=%s",
                        path, len(left_out), ",".join(sorted(set(left_out))))
        body = {"regions": regions, "rows_left_out": len(left_out)}
        if table == "region_top_factors":
            # A row's factor list may have been cut to its top N where it was
            # written, and a row does not say whether it was. A count summed
            # over cut lists can be short, so the answer says so every time,
            # until a row carries its own mark.
            body["factors_may_be_cut"] = True
        self._send(200, json.dumps(body).encode(), [("Content-Type", "application/json")])

    def _arrivals_read_json(self, path: str, enabled: bool | None = None):
        """The pre-checks the two arrivals writes share, before any subject is
        known: route configured, JSON content type, same-site origin, the size
        bound, and a body that parses. Returns the parsed body, or the _ANSWERED
        sentinel after answering (a body of JSON null is a body, not an answer).
        `enabled` is the answer to "is the route configured" when the caller is
        not an arrivals route (the site declaration door)."""
        if not (self._arrivals_enabled() if enabled is None else enabled):
            self._drain_body()
            self._deny("arrivals route not configured at this tier", subject="",
                       resource=path, status=404, marker="GATEWAY REFUSED (PRE-PDP)")
            return _ANSWERED
        if not self._content_type_is_json():
            self._drain_body()
            self._deny("Content-Type must be application/json", subject="",
                       resource=path, status=415, marker="GATEWAY REFUSED (PRE-PDP)")
            return _ANSWERED
        if self._origin_is_cross_site():
            self._drain_body()
            self._deny("cross-site origin", subject="", resource=path, status=403,
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return _ANSWERED
        length = self._content_length()
        if length > MAX_ARRIVALS_BODY_BYTES:
            self._deny("body too large", subject="", resource=path, status=413,
                       headers=[("Connection", "close")],
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return _ANSWERED
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw or b"{}")
        except (ValueError, RecursionError):
            self._send(400, json.dumps({"error": "malformed JSON body"}).encode(),
                       [("Content-Type", "application/json")])
            return _ANSWERED

    def _handle_arrivals_declare(self, parsed) -> None:
        path = parsed.path
        payload = self._arrivals_read_json(path)
        if payload is _ANSWERED:
            return
        body = payload if isinstance(payload, dict) else {}
        asset_hint = body.get("asset_id") if isinstance(body.get("asset_id"), str) else None
        edge_hint = body.get("edge_id") if isinstance(body.get("edge_id"), str) else ""

        def record(status, reason, subject):
            ref = new_decision_id()
            record_decision(decision_id=ref, allowed=False, subject=subject or None,
                            asset_id=asset_hint, resource="arrival:declare",
                            reason=(f"{reason}; nation={body.get('originator_nation')} "
                                    f"source={body.get('source')} "
                                    f"serial={body.get('serial')}"))
            log.warning("ARRIVAL DECLARE REFUSED ref=%s reason=%s subject=%s asset_id=%s",
                        ref, reason, subject or "<none>", asset_hint or "-")
            out = {"error": "arrival declaration refused", "cause": reason,
                   "reference": ref}
            self._send(status, json.dumps(out).encode(),
                       [("Content-Type", "application/json")])

        gate = self._arrivals_gate(path, edge_hint, record)
        if gate is None:
            return
        subject, decision = gate
        allowed = decision["allowed_nations"]
        viewer = _viewer(decision)

        try:
            f = _parse_declare_body(payload)
        except ValueError as exc:
            record(400, str(exc), subject)
            return
        asset_id, edge_id = f["asset_id"], f["edge_id"]
        nation, releasable = f["originator_nation"], f["releasable_to"]

        if nation not in allowed:
            record(403, "originator_nation is not one this subject may declare", subject)
            return
        deployment = _deployment_nations()
        if nation not in deployment or any(n not in deployment for n in releasable):
            record(400, "nation is not a deployment nation", subject)
            return
        if nation in releasable:
            record(400, "releasable_to must not include originator_nation", subject)
            return
        if f["unit"] not in {u["id"] for u in ARRIVALS_UNITS}:
            record(400, "unit is not a known unit", subject)
            return

        e, a = _sql_str(edge_id), _sql_str(asset_id)
        try:
            observed = _follow_shape(
                "telemetry_latest_state",
                f"edge_id = {e} AND asset_id = {a}",
                ["asset_id", "edge_id", "platform_variant", "region_id",
                 "originator_nation", "releasable_to"], asset_id)
            declared = _follow_shape("asset_declaration", f"asset_id = {a}",
                                     ["asset_id"], asset_id)
        except ElectricUnavailable as exc:
            record(502, f"electric unavailable: {exc}", subject)
            return
        # One answer for unknown, already declared, or labelled and not visible
        # to this subject: this route never confirms that an id exists. Only
        # an unlabelled row is open to every declarer (ADR-0050 s3).
        if (not observed or declared or asset_id in _file_asset_ids()
                or not _undeclared_row_visible(observed[0], allowed)):
            record(404, "asset is not awaiting declaration at this edge", subject)
            return
        row = observed[0]
        variant = row.get("platform_variant")

        if f["baseline_id"] is not None and f["baseline_id"] not in _load_baselines().get(
                variant or "", []):
            record(400, "baseline_id is not a baseline of this asset's variant", subject)
            return

        serial = f["serial"]
        if f["source"] == "expect-confirm":
            serial = f["confirm_serial"]
            if f["serial"] is not None and f["serial"] != serial:
                record(400, "serial must be null or equal confirm_serial", subject)
                return
            try:
                fielding = _follow_shape(
                    "asset_fielding",
                    compose(f"serial = {_sql_str(serial)} AND fielded_to = {e}",
                            row_filter(viewer)),
                    ["serial", "platform_variant", "unit", "originator_nation",
                     "releasable_to"], serial)
            except ElectricUnavailable as exc:
                record(502, f"electric unavailable: {exc}", subject)
                return
            if not fielding:
                record(404, "confirm_serial is not an open expected arrival at this edge",
                       subject)
                return
            exp = fielding[0]
            if exp.get("platform_variant") != variant:
                record(400, "platform_variant differs from the expected arrival", subject)
                return
            if (exp.get("unit") != f["unit"] or exp.get("originator_nation") != nation
                    or sorted(_pg_array(exp.get("releasable_to"))) != sorted(releasable)):
                record(400, "unit, originator_nation or releasable_to differ from the "
                            "expected arrival", subject)
                return
        if serial is not None:
            try:
                taken = _follow_shape("asset_correlation", f"serial = {_sql_str(serial)}",
                                      ["serial"], serial)
            except ElectricUnavailable as exc:
                record(502, f"electric unavailable: {exc}", subject)
                return
            if taken:
                record(409, "serial is already correlated to an asset", subject)
                return

        # With the switch on every declare is judged: a new declaration states
        # every dimension the active policy declares, so one with no dims is
        # refused there and still accepted under a nation-only active policy.
        door = None
        if ARRIVALS_DIMS:
            if DOOR_POLICIES is None:
                record(503, "dimension policies are not loaded", subject)
                return
            door = check_dims(f.get("dims"), DOOR_POLICIES.policies, DOOR_POLICIES.active,
                              stored=None, role=decision.get("role"),
                              stewards=decision.get("stewards", {}))
            if isinstance(door, DoorRefused):
                record(_door_status(door), _door_cause(door, DOOR_POLICIES.policies), subject)
                return

        declared_rec = {
            "asset_id": asset_id, "serial": serial, "unit": f["unit"],
            "originator_nation": nation, "releasable_to": releasable,
            "baseline_id": f["baseline_id"], "declared_by": subject,
            "declared_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": f["source"], "edge_id": edge_id,
            "region_id": row.get("region_id") or None,
            "owning_tier": ARRIVALS_OWNING_TIER,
        }
        door_note = ""
        if isinstance(door, DoorAccepted) and "dims" in f:
            declared_rec["dims"] = door.dims
            declared_rec["declared_under"] = door.declared_under
            door_note = _door_note(door)

        def allow_line(note):
            ref = new_decision_id()
            record_decision(decision_id=ref, allowed=True, subject=subject,
                            asset_id=asset_id, resource="arrival:declare",
                            reason=f"{note}; nation={nation} source={f['source']} "
                                   f"serial={serial}{door_note}")
            return ref

        def post(url, obj):
            req = urllib.request.Request(url, data=json.dumps(obj).encode(),
                                         headers={"Content-Type": "application/json"},
                                         method="POST")
            with urllib.request.urlopen(req, timeout=15):
                pass

        # A second declare before the store shows the first would replace it, and
        # with dims that could drop a holder without the role that needs. So with
        # the switch on an asset this process has just sent is not awaiting one.
        refusal = None
        with (_amend_lock if ARRIVALS_DIMS else contextlib.nullcontext()):
            if ARRIVALS_DIMS and _sent_lately(asset_id) is not None:
                refusal = (404, "asset is not awaiting declaration at this edge")
            else:
                try:
                    post(ARRIVALS_INTAKE_URL, declared_rec)
                except urllib.error.HTTPError as exc:
                    refusal = (502, f"declaration intake returned HTTP {exc.code}")
                except Exception as exc:  # noqa: BLE001 -- a transport fault, not a deny
                    refusal = (502, f"declaration intake unreachable: {exc}")
                else:
                    if ARRIVALS_DIMS:
                        _amend_pending[asset_id] = (_parse_dt(declared_rec["declared_at"]),
                                                    time.monotonic())
        if refusal is not None:
            record(refusal[0], refusal[1], subject)
            return

        baseline_assigned = False
        if f["baseline_id"] is not None:
            event = {
                "eventId": str(uuid.uuid4()), "assetId": asset_id,
                "recordedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "recordedBy": subject,
                "baselineAssigned": {"baselineId": f["baseline_id"],
                                     "reason": "assigned at arrival declaration"},
            }
            try:
                if not CM_INTAKE_URL:
                    raise RuntimeError("cm intake not configured")
                post(CM_INTAKE_URL, event)
                baseline_assigned = True
            except Exception as exc:  # noqa: BLE001
                ref = allow_line("declared; baseline assignment failed: "
                                 f"{type(exc).__name__}")
                self._send(502, json.dumps({
                    "declared": True, "baseline_assigned": False,
                    "cause": "declaration recorded; baseline assignment failed",
                    "reference": ref}).encode(), [("Content-Type", "application/json")])
                return
        allow_line("declared" + ("; baseline assigned" if baseline_assigned else ""))
        self._send(201, json.dumps({"declared": declared_rec,
                                    "baseline_assigned": baseline_assigned}).encode(),
                   [("Content-Type", "application/json")])

    def _handle_arrivals_amend_dims(self, parsed) -> None:
        """POST /arrivals/amend-dims: change the dims of an asset's stored
        declaration at this edge (ADR-0055). The body is exactly asset_id,
        edge_id, dims and reason. The stored declaration is read through the
        viewer's own row filter, so a declaration the subject cannot see is
        the same 404 as one that is not there. The whole record is sent again
        to the declaration intake with source "amend-dims"; the store, not this
        process, holds the result.

        Projection lag: an accepted amend is kept in _amend_pending for
        AMEND_PENDING_MAX_S, and an amend that read a stored row older than it
        is refused 409, so two amends cannot both be judged against the same
        stale row. That memory is per process: it holds for one
        gateway replica. No dims value, reason or nation is logged or echoed."""
        path = parsed.path
        payload = self._arrivals_read_json(path)
        if payload is _ANSWERED:
            return
        body = payload if isinstance(payload, dict) else {}
        asset_hint = body.get("asset_id") if isinstance(body.get("asset_id"), str) else None
        edge_hint = body.get("edge_id") if isinstance(body.get("edge_id"), str) else ""

        def record(status, reason, subject):
            ref = new_decision_id()
            record_decision(decision_id=ref, allowed=False, subject=subject or None,
                            asset_id=asset_hint, resource="arrival:amend-dims", reason=reason)
            log.warning("ARRIVAL AMEND-DIMS REFUSED ref=%s reason=%s subject=%s asset_id=%s",
                        ref, reason, subject or "<none>", asset_hint or "-")
            out = {"error": "arrival amendment refused", "cause": reason, "reference": ref}
            self._send(status, json.dumps(out).encode(),
                       [("Content-Type", "application/json")])

        gate = self._arrivals_gate(path, edge_hint, record)
        if gate is None:
            return
        subject, decision = gate
        try:
            f = _parse_amend_body(payload)
        except ValueError as exc:
            record(400, str(exc), subject)
            return
        if DOOR_POLICIES is None:
            record(503, "dimension policies are not loaded", subject)
            return
        asset_id, edge_id = f["asset_id"], f["edge_id"]
        e, a = _sql_str(edge_id), _sql_str(asset_id)
        try:
            rows = _follow_shape(
                "asset_declaration",
                compose(f"asset_id = {a} AND edge_id = {e}", row_filter(_viewer(decision))),
                None, asset_id)
        except ElectricUnavailable as exc:
            record(502, f"electric unavailable: {exc}", subject)
            return
        if not rows:
            record(404, "asset has no declaration at this edge", subject)
            return
        stored = _stored_declaration(rows[0])
        if stored is None:
            record(409, "stored declaration could not be read", subject)
            return
        if stored["originator_nation"] not in decision["allowed_nations"]:
            record(403, "originator_nation is not one this subject may declare", subject)
            return
        door = check_dims(f["dims"], DOOR_POLICIES.policies, DOOR_POLICIES.active,
                          stored=stored["dims"], role=decision.get("role"),
                          stewards=decision.get("stewards", {}))
        if isinstance(door, DoorRefused):
            record(_door_status(door), _door_cause(door, DOOR_POLICIES.policies), subject)
            return
        now = datetime.datetime.now(datetime.timezone.utc)
        if now <= stored["declared_at"]:
            record(409, "declaration is newer than this gateway's clock", subject)
            return
        declared_rec = {
            "asset_id": asset_id, "serial": stored["serial"], "unit": stored["unit"],
            "originator_nation": stored["originator_nation"],
            "releasable_to": stored["releasable_to"], "baseline_id": stored["baseline_id"],
            "declared_by": subject, "declared_at": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "source": "amend-dims", "edge_id": edge_id,
            "region_id": stored["region_id"] or None,
            "owning_tier": stored["owning_tier"],
            "dims": door.dims, "declared_under": door.declared_under, "reason": f["reason"],
        }
        refusal = None
        with _amend_lock:
            # Judged against the row THIS request read. The entry is kept once the
            # store has caught up, so a slower request that read the older row is
            # still refused; only its age removes it.
            sent = _sent_lately(asset_id)
            if sent is not None and stored["declared_at"] < sent:
                refusal = (409, "an earlier amend is not yet stored; try again")
            elif _norm_dims(door.dims) == _norm_dims(stored["dims"]):
                refusal = (409, "dims are unchanged")
            else:
                try:
                    _post_json(ARRIVALS_INTAKE_URL, declared_rec)
                except urllib.error.HTTPError as exc:
                    refusal = (502, f"declaration intake returned HTTP {exc.code}")
                except Exception as exc:  # noqa: BLE001 -- a transport fault, not a deny
                    refusal = (502, f"declaration intake unreachable: {type(exc).__name__}")
                else:
                    _amend_pending[asset_id] = (now, time.monotonic())
        if refusal is not None:
            record(refusal[0], refusal[1], subject)
            return
        ref = new_decision_id()
        record_decision(decision_id=ref, allowed=True, subject=subject, asset_id=asset_id,
                        resource="arrival:amend-dims", reason="amended" + _door_note(door))
        self._send(201, json.dumps({"amended": {
            "asset_id": asset_id, "declared_at": declared_rec["declared_at"],
            "declared_under": door.declared_under, "dimensions": sorted(door.dims)},
            "reference": ref}).encode(), [("Content-Type", "application/json")])

    # --- site declarations (ADR-0055 section 1a) -----------------------------
    def _site_enabled(self) -> bool:
        return bool(SITE_DECLARATION_INTAKE_URL) and bool(ARRIVALS_EDGES)

    def _site_load_active(self, decision: dict, decl_id: str, record, subject: str):
        """The stored declaration this subject may see at this tier, as
        (wire, declared_at), or None after answering: not there, not visible,
        not active, or one of whose nations the subject may not declare for is
        all the same 404."""
        where = compose(
            f"declaration_id = {_sql_str(decl_id)} AND "
            f"owning_tier = {_sql_str(ARRIVALS_OWNING_TIER)}", _site_visibility(decision))
        try:
            rows = _follow_shape("site_declaration", where, None, "")
        except ElectricUnavailable:
            record(502, "electric unavailable", subject)
            return None
        if not rows:
            record(404, _SITE_NOT_ACTIVE, subject)
            return None
        got = _site_decode(rows[0])
        if got is None:
            record(409, _SITE_UNREADABLE, subject)
            return None
        wire, _at = got
        if not _site_admitted(decision, [wire]) or wire["status"] != "active" or any(
                n not in decision["allowed_nations"] for n in _site_nations(wire)):
            record(404, _SITE_NOT_ACTIVE, subject)
            return None
        return got

    def _site_post_record(self, rec: dict):
        """Send one record to the site intake: None, or (status, reason).

        Every intake fault is a 502, a 4xx from the intake too. The site
        migration script reads a 4xx from this door as "nothing was posted" and
        a 5xx as "not known", so a 4xx must never come from a record already
        sent."""
        try:
            _post_json(SITE_DECLARATION_INTAKE_URL, rec)
        except urllib.error.HTTPError as exc:
            return 502, f"declaration intake returned HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001 -- a transport fault, not a deny
            return 502, f"declaration intake unreachable: {type(exc).__name__}"
        return None

    def _handle_site_post(self, parsed) -> None:
        """POST /declarations/site: declare (kind site, rule or exemption, with
        an optional supersedes) or withdraw one declaration at this tier. The
        store, not this process, holds the result: the record goes to the
        site-declarations intake. No nation, dims value, holder, match value or
        reason text is logged, recorded or echoed."""
        path = parsed.path
        payload = self._arrivals_read_json(path, enabled=self._site_enabled())
        if payload is _ANSWERED:
            return

        def record(status, reason, subject):
            ref = new_decision_id()
            record_decision(decision_id=ref, allowed=False, subject=subject or None,
                            resource="declaration:site", reason=reason)
            log.warning("SITE DECLARATION REFUSED ref=%s reason=%s subject=%s",
                        ref, reason, subject or "<none>")
            out = {"error": "site declaration refused", "cause": reason, "reference": ref}
            self._send(status, json.dumps(out).encode(),
                       [("Content-Type", "application/json")])

        known = self._known_subject(path)
        if known is None:
            return
        subject, decision = known
        if decision.get("role") not in SITE_DECLARE_ROLES:
            log.warning("SITE DECLARATION REFUSED subject=%s role=%s", subject,
                        decision.get("role"))
            record(403, "role may not declare for a site", subject)
            return
        try:
            mode, f = _parse_site_body(payload)
        except ValueError as exc:
            record(400, str(exc), subject)
            return
        if mode == "withdraw":
            self._site_withdraw(subject, decision, f, record)
        else:
            self._site_create(subject, decision, f, record)

    def _site_create(self, subject: str, decision: dict, f: dict, record) -> None:
        role, allowed = decision.get("role"), decision["allowed_nations"]
        kind, scope, labels = f["kind"], f.get("scope"), f.get("labels")
        if scope is not None:
            sid = scope["id"]
            owned = (sid in ARRIVALS_EDGES if scope["kind"] == "edge"
                     else sid == ARRIVALS_OWNING_TIER if scope["kind"] == "tier"
                     else ARRIVALS_OWNING_TIER == "root")
            if not owned:
                record(404, "scope not owned by this gateway", subject)
                return
        if labels is not None:
            nations = [labels["originator_nation"], *labels["releasable_to"]]
            deployment = _deployment_nations()
            if any(n not in deployment for n in nations):
                record(422, "nation is not a deployment nation", subject)
                return
            if any(n not in allowed for n in nations):
                record(403, "a nation is not one this subject may declare", subject)
                return
        if kind == "rule":
            try:
                if _has_nonfinite(f["match"]):
                    raise ValueError("not finite")
                _sidecar_parse_match(f["match"], "match", False, set())
            except Exception:  # noqa: BLE001 -- the parser's text is never echoed
                record(400, "match is not one the sidecar accepts", subject)
                return

        old = None
        if f.get("supersedes"):
            old = self._site_load_active(decision, f["supersedes"], record, subject)
            if old is None:
                return
        old_wire = old[0] if old else None
        old_dims = old_wire.get("labels", {}).get("dims") if old_wire else None
        if not ARRIVALS_DIMS and old_dims is not None:
            record(409, _SITE_DIMS_NOT_JUDGED, subject)
            return

        door = None
        if ARRIVALS_DIMS:
            if DOOR_POLICIES is None:
                record(503, "dimension policies are not loaded", subject)
                return
            replaced = None
            if old_wire is not None:
                replaced = (old_dims, old_wire.get("declared_under"),
                            _site_coverage(old_wire) == _site_coverage(f))
            door = check_site_dims(
                labels.get("dims") if labels else None, DOOR_POLICIES.policies,
                DOOR_POLICIES.active, kind=kind,
                records=scope["records"] if scope else [], replaced=replaced, role=role)
            if isinstance(door, DoorRefused):
                if door.reason == ROLE_NOT_NAMED_FOR_DIMENSION:
                    status = 403
                elif door.reason == VALUE_OUT_OF_VOCABULARY:
                    status = 422
                else:
                    status = 400
                record(status, _door_cause(door, DOOR_POLICIES.policies), subject)
                return

        if kind == "exemption":
            # An exemption takes the asset out of every rule at this tier, so each
            # rule that holds dims counts, whether or not this subject may see it.
            try:
                rows = _follow_shape(
                    "site_declaration",
                    f"owning_tier = {_sql_str(ARRIVALS_OWNING_TIER)} AND kind = 'rule' "
                    "AND status = 'active'", None, "")
            except ElectricUnavailable:
                record(502, "electric unavailable", subject)
                return
            held = []
            for row in rows:
                got = _site_decode(row)
                if got is None:
                    record(409, _SITE_UNREADABLE, subject)
                    return
                if got[0]["labels"].get("dims") is not None:
                    held.append(got[0])
            if held and not ARRIVALS_DIMS:
                record(409, _SITE_DIMS_NOT_JUDGED, subject)
                return
            for rule in held:
                if check_site_withdrawal(
                        rule["labels"]["dims"], DOOR_POLICIES.policies, DOOR_POLICIES.active,
                        declared_under=rule.get("declared_under"), role=role) is not None:
                    record(403, ROLE_NOT_NAMED_FOR_DIMENSION, subject)
                    return

        now = datetime.datetime.now(datetime.timezone.utc)
        if old is not None and now <= old[1]:
            record(409, "declaration is newer than this gateway's clock", subject)
            return
        edges = sorted(ARRIVALS_EDGES)
        rec: dict = {"declaration_id": f"sd:{ARRIVALS_OWNING_TIER}:{uuid.uuid4()}",
                     "kind": kind}
        if scope is not None:
            rec["scope"] = scope
        if kind == "rule":
            rec["match"] = f["match"]
        if kind == "exemption":
            rec["asset_id"] = f["asset_id"]
        has_dims = labels is not None and "dims" in labels
        if labels is not None:
            rec["labels"] = {"originator_nation": labels["originator_nation"],
                             "releasable_to": labels["releasable_to"]}
            if has_dims:
                rec["labels"]["dims"] = door.dims
                rec["declared_under"] = door.declared_under
        rec.update({
            "declared_by": subject,
            "declared_at": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "declared_role": role, "reason": f["reason"], "status": "active",
            "supersedes": f.get("supersedes"),
            "edge_id": (scope["id"] if scope is not None and scope["kind"] == "edge"
                        else edges[0] if len(edges) == 1 else ARRIVALS_OWNING_TIER),
            "region_id": None, "owning_tier": ARRIVALS_OWNING_TIER})

        # The new record first: sent the other way round, a failure between the
        # two could leave neither in force and let a wider declaration apply.
        # Two that disagree give no stamp.
        refusal = self._site_post_record(rec)
        if refusal is not None:
            record(refusal[0], refusal[1], subject)
            return
        note = f"id={rec['declaration_id']} kind={kind} supersedes={f.get('supersedes') or '-'}"
        door_note = _door_note(door) if has_dims else ""
        if old is not None:
            withdrawn = _site_stamp(
                old_wire, subject=subject, role=role, reason=f"superseded by {rec['declaration_id']}",
                at=datetime.datetime.now(datetime.timezone.utc))
            if self._site_post_record(withdrawn) is not None:
                ref = new_decision_id()
                record_decision(decision_id=ref, allowed=True, subject=subject,
                                resource="declaration:site",
                                reason=f"declared; {note}; the superseded one is still active"
                                       + door_note)
                self._send(502, json.dumps({
                    "declared": True, "withdrawn": False,
                    "cause": "declaration recorded; the superseded one is still active",
                    "declaration_id": rec["declaration_id"], "reference": ref}).encode(),
                    [("Content-Type", "application/json")])
                return
        ref = new_decision_id()
        record_decision(decision_id=ref, allowed=True, subject=subject,
                        resource="declaration:site", reason=f"declared; {note}" + door_note)
        self._send(201, json.dumps({"declared": rec, "superseded": f.get("supersedes"),
                                    "reference": ref}).encode(),
                   [("Content-Type", "application/json")])

    def _site_withdraw(self, subject: str, decision: dict, f: dict, record) -> None:
        role = decision.get("role")
        old = self._site_load_active(decision, f["declaration_id"], record, subject)
        if old is None:
            return
        wire, stored_at = old
        dims = wire.get("labels", {}).get("dims")
        if dims is not None:
            if not ARRIVALS_DIMS:
                record(409, _SITE_DIMS_NOT_JUDGED, subject)
                return
            if DOOR_POLICIES is None:
                record(503, "dimension policies are not loaded", subject)
                return
            refused = check_site_withdrawal(
                dims, DOOR_POLICIES.policies, DOOR_POLICIES.active,
                declared_under=wire.get("declared_under"), role=role)
            if refused is not None:
                record(_door_status(refused), refused.reason, subject)
                return
        now = datetime.datetime.now(datetime.timezone.utc)
        if now <= stored_at:
            record(409, "declaration is newer than this gateway's clock", subject)
            return
        refusal = self._site_post_record(
            _site_stamp(wire, subject=subject, role=role, reason=f["reason"], at=now))
        if refusal is not None:
            record(refusal[0], refusal[1], subject)
            return
        ref = new_decision_id()
        record_decision(decision_id=ref, allowed=True, subject=subject,
                        resource="declaration:site",
                        reason=f"withdrawn; id={wire['declaration_id']} kind={wire['kind']}")
        self._send(200, json.dumps({"withdrawn": wire["declaration_id"],
                                    "reference": ref}).encode(),
                   [("Content-Type", "application/json")])

    def _handle_site_get(self, parsed) -> None:
        """GET /declarations/site: this tier's declarations, active and withdrawn,
        that the subject may see, with what the tier is (for the migration
        script's routing). A row that does not decode is a 502, never skipped."""
        path = parsed.path
        if not self._site_enabled():
            self._deny("site declaration route not configured at this tier", subject="",
                       resource=path, status=404, marker="GATEWAY REFUSED (PRE-PDP)")
            return
        known = self._known_subject(path)
        if known is None:
            return
        subject, decision = known
        if decision.get("role") not in SITE_DECLARE_ROLES:
            self._deny("role may not declare for a site", subject=subject, resource=path,
                       status=403, marker="SITE DECLARATION REFUSED")
            return
        try:
            rows = _follow_shape(
                "site_declaration",
                compose(f"owning_tier = {_sql_str(ARRIVALS_OWNING_TIER)}",
                        _site_visibility(decision)), None, "")
        except ElectricUnavailable:
            self._deny("electric unavailable", subject=subject, resource=path, status=502)
            return
        decoded = [_site_decode(r) for r in rows]
        if any(d is None for d in decoded):
            self._deny(_SITE_UNREADABLE, subject=subject, resource=path, status=502)
            return
        body = {"owning_tier": ARRIVALS_OWNING_TIER, "root": ARRIVALS_OWNING_TIER == "root",
                "edges": sorted(ARRIVALS_EDGES),
                "declarations": sorted(_site_admitted(decision, [d[0] for d in decoded]),
                                       key=lambda w: w["declaration_id"])}
        self._send(200, json.dumps(body).encode(), [("Content-Type", "application/json")])

    def _handle_manual_ask(self, parsed) -> None:
        """Serve POST /manual/ask: a maintainer's question, scoped to the
        DMCs in view, delegated to the manual question service and answered
        only when the reply's citations stay inside that scope (see
        manual_qa.enforce_citations).

        Topaz is asked the SAME single question every other route asks --
        which nations this subject may see -- through ask_topaz, with no
        second rule for this resource. `resource="manual-ask"` below is a
        label for the decision log, exactly as `resource=table` and
        `resource=f"egress:{dest}"` already are for the read path and the
        egress route; it is never an input Topaz is asked about, because
        this policy makes one decision and does not vary it by resource
        (see policy/releasability.rego's own header on why role does not
        gate rows -- a resource-specific rule here would be the same kind
        of second, unreviewed authorization decision that file rules out).
        """
        path = parsed.path

        # Not configured at this tier -> the route is absent, exactly as an
        # unset CM_INTAKE_URL/EGRESS_PANE gives 404. Checked before anything
        # else: whether the upstream exists is a fact about the deployment,
        # not the request.
        if not MANUAL_QA_URL:
            self._drain_body()
            self._deny("manual question service not configured at this tier",
                       subject="", resource="manual-ask", status=404,
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return

        length = self._content_length()
        if length > MAX_MANUAL_ASK_BODY_BYTES:
            self._deny("body too large", subject="", resource="manual-ask",
                       status=413, headers=[("Connection", "close")],
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return
        raw = self.rfile.read(length) if length else b""

        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            self._send(400, json.dumps({"error": "malformed JSON body"}).encode(),
                       [("Content-Type", "application/json")])
            return

        # Step 1: the principal. No session -> 401, nothing sent upstream,
        # and no decision recorded -- there is no subject yet for a
        # decision to be about, same as the CM write path.
        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError:
            self._send(401, json.dumps({"error": "no authenticated subject"}).encode(),
                       [("Content-Type", "application/json")])
            return

        # Step 2: Topaz, applied verbatim -- this file contains no
        # authorization logic.
        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._deny(f"PDP unavailable: {exc}", subject=subject,
                       resource="manual-ask", status=503)
            return
        if not decision["allow"]:
            cause = ("subject not in the entitlements corpus"
                     if not decision["subject_known"]
                     else "subject holds no nation entitlements")
            self._deny(cause, subject=subject, resource="manual-ask", status=403)
            return

        # Step 3: validate the body shape -- asset_id against this file's
        # own _ASSET_ID_RE, question length and DMC shape against
        # manual_qa's.
        try:
            fields = _parse_manual_ask_body(payload)
        except ValueError as exc:
            self._deny(str(exc), subject=subject, resource="manual-ask", status=400)
            return
        asset_id = fields["asset_id"]
        question = fields["question"]
        dmcs = fields["dmcs"]

        # Step 4: the asset must be visible to this subject -- the CM write
        # path's own visibility read, never a second decision about who may
        # see it.
        try:
            row = read_cm_visibility_row(asset_id, _viewer(decision))
        except ElectricUnavailable as exc:
            self._deny(f"electric unavailable: {exc}", subject=subject,
                       resource="manual-ask", status=502)
            return
        if row is None:
            self._deny("asset not visible at this tier", subject=subject,
                       resource="manual-ask", status=404)
            return

        # Step 5: delegate. on_behalf_of is ALWAYS the session subject --
        # this gateway reads no field named on_behalf_of (or anything like
        # it) from the request body, so there is nothing for a
        # client-supplied value to override.
        try:
            reply = manual_qa.ask_upstream(
                MANUAL_QA_URL, question=question, dmcs=dmcs, on_behalf_of=subject,
                token=_manual_qa_token(), timeout=MANUAL_QA_TIMEOUT,
            )
        except manual_qa.UpstreamError as exc:
            log.error("manual question service upstream error user=%s asset_id=%s: %s",
                      subject, asset_id, exc)
            # AN UPSTREAM FAULT, NOT A POLICY DENY -- mirrors how the egress
            # route and the read path record an upstream failure:
            # outcome="allow", never a deny, because authorization was
            # never in question past this point. The question text is
            # still never logged.
            record_decision(decision_id=new_decision_id(), outcome="allow",
                            subject=subject, resource="manual-ask",
                            asset_id=asset_id, dmcs=dmcs, upstream_error=str(exc))
            self._send(502, json.dumps({"status": "unavailable"}).encode(),
                       [("Content-Type", "application/json")])
            return

        # Step 6: citation enforcement, always applied, server side -- the
        # one check this route exists for.
        result = manual_qa.enforce_citations(reply, dmcs)
        record_decision(decision_id=new_decision_id(), outcome="allow",
                        subject=subject, resource="manual-ask", asset_id=asset_id,
                        dmcs=dmcs, reply_status=result["status"],
                        reason=result.get("reason"))
        self._send(200, json.dumps(result).encode(),
                   [("Content-Type", "application/json"), ("Cache-Control", "no-store")])

    # --- the WAN control route ------------------------------------------------
    def _handle_wan_control(self, parsed, method: str) -> None:
        """Serve GET /proxies/ (the listing of this tier's own uplink and
        its direct children's), and GET/POST /proxies/uplink or
        /proxies/<child id> (one link's commanded and observed state),
        reached through this gateway instead of the DDIL sever mechanism
        directly. Every route runs the same gate -- reading a link's
        current state is a capability too, not just flipping it.

        Order mirrors _handle_cm_discrepancy: route existence, then (POST
        only) the request-shape checks, THEN the subject, THEN Topaz, THEN
        the known-subject check. Nothing is forwarded until the PDP
        confirms the subject.
        """
        path = parsed.path
        route = _resolve_wan_route(path, method)
        if route is None:
            if method == "POST":
                self._drain_body()
            self._deny("unknown path", subject="", resource=path, status=404,
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return

        if not WAN_CONTROL_URL:
            if method == "POST":
                self._drain_body()
            self._deny("wan control not configured at this tier", subject="",
                       resource=path, status=404, marker="GATEWAY REFUSED (PRE-PDP)")
            return

        kind, proxy_name = route
        enabled: bool | None = None
        toxics: dict | None = None
        if method == "POST":
            # --- request-shape checks, pre-PDP, same discipline as the CM
            # write path's own CSRF defence in depth.
            if not self._content_type_is_json():
                self._drain_body()
                self._deny("Content-Type must be application/json", subject="",
                           resource=path, status=415, marker="GATEWAY REFUSED (PRE-PDP)")
                return
            if self._origin_is_cross_site():
                self._drain_body()
                self._deny("cross-site origin", subject="", resource=path, status=403,
                           marker="GATEWAY REFUSED (PRE-PDP)")
                return

            length = self._content_length()
            if length > MAX_WAN_CONTROL_BODY_BYTES:
                # NOT drained -- a body this size is refused, not absorbed.
                self._deny("body too large", subject="", resource=path, status=413,
                           headers=[("Connection", "close")],
                           marker="GATEWAY REFUSED (PRE-PDP)")
                return
            raw = self.rfile.read(length) if length else b""

            try:
                payload = json.loads(raw or b"{}")
            except ValueError:
                self._send(400, json.dumps({"error": "malformed JSON body"}).encode(),
                           [("Content-Type", "application/json")])
                return
            try:
                body_kind, body_value = _parse_wan_control_body(payload)
                if body_kind == "enabled":
                    enabled = body_value
                else:
                    toxics = body_value
            except ValueError as exc:
                self._send(400, json.dumps({"error": str(exc)}).encode(),
                           [("Content-Type", "application/json")])
                return

        # Step: the principal. No session -> 401, nothing forwarded.
        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError:
            self._send(401, json.dumps({"error": "no authenticated subject"}).encode(),
                       [("Content-Type", "application/json")])
            return

        # Step: Topaz, applied verbatim -- this file contains no
        # authorization logic. Only subject_known is read here.
        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._deny(f"PDP unavailable: {exc}", subject=subject, resource=path,
                       status=503)
            return

        if not decision.get("subject_known"):
            self._deny("subject unknown to the PDP", subject=subject,
                       resource=path, status=403)
            return

        if kind == "list":
            self._send_wan_listing(subject)
            return

        if toxics is not None:
            status, body_bytes = _apply_link_toxics(proxy_name, toxics, subject)
            log.info("WAN TOXICS subject=%s proxy=%s latency_ms=%s jitter_ms=%s "
                     "bandwidth_kb_s=%s upstream_status=%s", subject, proxy_name,
                     toxics["latency_ms"], toxics["jitter_ms"], toxics["bandwidth_kb_s"],
                     status)
            self._send(status, body_bytes, [("Content-Type", "application/json")])
            return

        # Step: forward. `User-Agent: openddil-pep` because the sever
        # mechanism refuses browser user agents -- nginx used to set
        # "Toxiproxy-UI" for exactly that reason; this gateway carries the
        # same defence under its own name.
        data = None
        req_headers = {"User-Agent": "openddil-pep"}
        if method == "POST":
            data = json.dumps({"enabled": enabled}).encode()
            req_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            WAN_CONTROL_URL + "/proxies/" + proxy_name, data=data,
            headers=req_headers, method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                upstream_status = resp.status
                upstream_body = resp.read()
        except urllib.error.HTTPError as exc:
            # A real answer from the sever mechanism, just not a 2xx --
            # relayed verbatim, same as a 2xx. Only a connection-level
            # failure below is an upstream-unavailable 502.
            upstream_status = exc.code
            upstream_body = exc.read()
        except Exception as exc:  # noqa: BLE001 -- a transport fault, not a deny
            log.error("wan control upstream error subject=%s: %s", subject, exc)
            self._send(502, json.dumps({"error": "wan control upstream unavailable"}).encode(),
                       [("Content-Type", "application/json")])
            return

        if method == "POST":
            log.info("WAN CONTROL subject=%s proxy=%s enabled=%s upstream_status=%s",
                     subject, proxy_name, enabled, upstream_status)
        self._send(upstream_status, upstream_body, [("Content-Type", "application/json")])

    def _send_wan_listing(self, subject: str) -> None:
        """GET /proxies/: one upstream GET /proxies, shaped into this tier's
        own uplink plus its direct children. `enabled` is null for a proxy
        the sever mechanism does not know. Any transport failure or non-2xx
        answer is a 502 -- a listing has no partial verdict to relay."""
        req = urllib.request.Request(
            WAN_CONTROL_URL + "/proxies",
            headers={"User-Agent": "openddil-pep"}, method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                proxies = json.loads(resp.read())
            if not isinstance(proxies, dict):
                raise ValueError("upstream listing is not an object")
        except Exception as exc:  # noqa: BLE001 -- transport fault or bad answer
            log.error("wan control listing error subject=%s: %s", subject, exc)
            self._send(502, json.dumps({"error": "wan control upstream unavailable"}).encode(),
                       [("Content-Type", "application/json")])
            return

        def enabled_of(name: str):
            entry = proxies.get(name)
            return entry.get("enabled") if isinstance(entry, dict) else None

        def toxics_of(name: str):
            entry = proxies.get(name)
            if not isinstance(entry, dict):
                return None
            by_name = {t.get("name"): t.get("attributes") for t in (entry.get("toxics") or [])
                       if isinstance(t, dict)}

            def attr(toxic: str, key: str) -> int:
                attrs = by_name.get(toxic)
                value = attrs.get(key) if isinstance(attrs, dict) else None
                return value if isinstance(value, int) and not isinstance(value, bool) else 0

            return {"latency_ms": attr("link_latency", "latency"),
                    "jitter_ms": attr("link_latency", "jitter"),
                    "bandwidth_kb_s": attr("link_bandwidth", "rate")}

        body = {
            "uplink": ({"proxy": WAN_UPLINK, "parent": WAN_UPLINK_PARENT or None,
                        "enabled": enabled_of(WAN_UPLINK),
                        "toxics": toxics_of(WAN_UPLINK)} if WAN_UPLINK else None),
            "children": [{"id": c, "proxy": "uplink-" + c,
                          "enabled": enabled_of("uplink-" + c),
                          "toxics": toxics_of("uplink-" + c)} for c in WAN_CHILDREN],
        }
        self._send(200, json.dumps(body).encode(), [("Content-Type", "application/json")])

    def _handle_exercise(self, parsed, method: str) -> None:
        """Serve GET /exercise/status and POST /exercise/op/<op>, forwarded
        to exercise/control.py ONLY -- this route never reaches the
        adapter endpoint or the simulator; exercise/control.py is itself
        the only thing that calls the adapter. Any other path under
        /exercise/ (either method) is 404.

        Order mirrors _handle_wan_control: route existence, then the
        subject (401), then Topaz, then subject known (403; nothing is
        forwarded for an unknown subject).
        """
        path = parsed.path
        op: str | None = None
        if method == "GET":
            if path not in ("/exercise/status", EXERCISE_PREFLIGHT_PATH):
                self._deny("unknown path", subject="", resource=path, status=404,
                           marker="GATEWAY REFUSED (PRE-PDP)")
                return
        else:
            prefix = "/exercise/op/"
            remainder = path[len(prefix):] if path.startswith(prefix) else ""
            # A plain lower-case word or nothing: control.py checks the op
            # against its adapter map, but nothing else is ever sent upstream.
            if not re.fullmatch(r"[a-z]{1,32}", remainder):
                self._drain_body()
                self._deny("unknown path", subject="", resource=path, status=404,
                           marker="GATEWAY REFUSED (PRE-PDP)")
                return
            op = remainder

        if not EXERCISE_CONTROL_URL:
            if method == "POST":
                self._drain_body()
            self._deny("exercise control not configured at this tier", subject="",
                       resource=path, status=404, marker="GATEWAY REFUSED (PRE-PDP)")
            return

        reset_body = b""
        reset_body_ok = True
        if method == "POST" and op == "reset":
            # The reset alone forwards the client's body (the confirmation to
            # cancel open Restate work), validated below once the caller is
            # known. Over the cap: not read, the connection is closed.
            length = self._content_length()
            if length > EXERCISE_RESET_BODY_MAX or length < 0:
                reset_body_ok = False
                self.close_connection = True
            elif length:
                try:
                    reset_body = self.rfile.read(length)
                except Exception:  # noqa: BLE001 -- treated as an invalid body
                    reset_body_ok = False
        elif method == "POST":
            # The client's own body is never forwarded -- exercise/control.py
            # takes the op from the path and the body from the adapter
            # file, not from the caller. Drained so a kept-alive socket
            # isn't desynced by an unread body.
            self._drain_body()

        # Step: the principal. No session -> 401, nothing forwarded.
        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError:
            self._send(401, json.dumps({"error": "no authenticated subject"}).encode(),
                       [("Content-Type", "application/json")])
            return

        # Step: Topaz, applied verbatim -- this file contains no
        # authorization logic. Only subject_known is read here.
        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._deny(f"PDP unavailable: {exc}", subject=subject, resource=path,
                       status=503)
            return

        if not decision.get("subject_known"):
            self._deny("subject unknown to the PDP", subject=subject,
                       resource=path, status=403)
            return

        # The one role gate on this route, fail closed. The reset and every
        # named sequence need the supervisor login: the reset destroys
        # exercise state, a sequence changes the exercise for every viewer.
        # The five adapter ops, toggles and toxics stay open to any known
        # subject. Anything not in the open set is gated. Refused before any
        # upstream call.
        role = decision.get("role")
        may_reset = role in EXERCISE_RESET_ROLES
        if method == "POST" and op not in EXERCISE_OPEN_OPS and not may_reset:
            if op == "reset":
                log.warning("EXERCISE RESET REFUSED subject=%s role=%s", subject, role)
                reason = EXERCISE_RESET_REFUSAL
            else:
                log.warning("EXERCISE OP REFUSED subject=%s role=%s op=%s", subject, role, op)
                reason = (f"{op} needs the supervisor login: an exercise sequence "
                          "changes the exercise for every viewer.")
            self._send(403, json.dumps({"error": "forbidden", "reason": reason}).encode(),
                       [("Content-Type", "application/json")])
            return

        # The reset pre-flight is gated exactly like the reset itself.
        if method == "GET" and path == EXERCISE_PREFLIGHT_PATH and not may_reset:
            log.warning("EXERCISE RESET PREFLIGHT REFUSED subject=%s role=%s", subject, role)
            self._send(403, json.dumps({"error": "forbidden",
                                        "reason": EXERCISE_RESET_REFUSAL}).encode(),
                       [("Content-Type", "application/json")])
            return

        if op == "reset" and not (reset_body_ok and _valid_reset_body(reset_body)):
            self._send(400, json.dumps({"error": "invalid body"}).encode(),
                       [("Content-Type", "application/json")])
            return

        # Step: forward, to exercise/control.py's own HTTP surface alone.
        # `X-OpenDDIL-Subject` is set from THIS session, always -- any
        # client-sent value on the incoming request was never read above
        # and is overwritten here, never trusted.
        url = (EXERCISE_CONTROL_URL + path if method == "GET"
               else EXERCISE_CONTROL_URL + "/exercise/op/" + op)
        headers = {SUBJECT_HEADER: subject}
        if op == "reset" and reset_body.strip():
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            url, data=(reset_body if op == "reset" else b"" if method == "POST" else None),
            headers=headers, method=method,
        )
        if method == "POST":
            timeout = EXERCISE_OP_TIMEOUT_S
        elif path == EXERCISE_PREFLIGHT_PATH:
            timeout = EXERCISE_PREFLIGHT_TIMEOUT_S
        else:
            timeout = EXERCISE_STATUS_TIMEOUT_S
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                upstream_status = resp.status
                upstream_body = resp.read()
        except urllib.error.HTTPError as exc:
            # A real answer from exercise/control.py, just not a 2xx --
            # relayed verbatim. Only a connection-level failure below is an
            # upstream-unavailable 502.
            upstream_status = exc.code
            upstream_body = exc.read()
        except Exception as exc:  # noqa: BLE001 -- a transport fault, not a deny
            log.error("exercise control upstream error subject=%s: %s", subject, exc)
            self._send(502, json.dumps({"error": "exercise control upstream unavailable"}).encode(),
                       [("Content-Type", "application/json")])
            return

        if method == "POST":
            log.info("EXERCISE CONTROL subject=%s op=%s upstream_status=%s",
                     subject, op, upstream_status)
        if method == "GET":
            # Tell the page whether this subject may press the reset or a
            # sequence. A body that is not a JSON object with a reset_job
            # object or a sequences list is relayed untouched.
            try:
                doc = json.loads(upstream_body)
            except ValueError:
                doc = None
            if isinstance(doc, dict):
                annotated = False
                if isinstance(doc.get("reset_job"), dict):
                    doc["reset_job"]["may_press"] = may_reset
                    annotated = True
                if isinstance(doc.get("sequences"), list):
                    for entry in doc["sequences"]:
                        if isinstance(entry, dict):
                            entry["may_press"] = may_reset
                    annotated = True
                if annotated:
                    upstream_body = json.dumps(doc).encode()
        self._send(upstream_status, upstream_body, [("Content-Type", "application/json")])

    def do_DELETE(self) -> None:  # noqa: N802
        """Drop the caller's hold on one element-state view. Same session and
        policy composition as the GET, so it names the same view. Idempotent."""
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/v1/shape":
            self._deny("unknown path", subject="", resource=parsed.path, status=404)
            return
        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        table = (params.get("table") or [""])[0]
        if table != ELEMENT_TABLE:
            self._deny("shape delete is only served for element state", subject="",
                       resource=table, status=405)
            return
        if table_class(table) != "nation":
            self._deny("unlabelable: table carries no releasability labels",
                       subject="", resource=table, status=403,
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return
        try:
            subject, principal, _session = self._resolve_principal()
        except oidc.AuthError as exc:
            self._deny(str(exc), subject="", resource=table, status=401)
            return
        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._deny(f"PDP unavailable: {exc}", subject=subject, resource=table,
                       status=503)
            return
        if not decision["allow"]:
            self._deny("subject not in the entitlements corpus"
                       if not decision["subject_known"]
                       else "subject holds no nation entitlements",
                       subject=subject, resource=table)
            return
        refusal = element_where_refusal(params)
        if refusal:
            self._deny(refusal, subject=subject, resource=table, status=400,
                       marker="GATEWAY REFUSED (MALFORMED PARAMETER)")
            return
        where = compose((params.get("where") or [None])[0],
                        row_filter(_viewer(decision)))
        element_release(principal, (table, where or "", (params.get("columns") or [""])[0]))
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/cm/discrepancy":
            self._handle_cm_discrepancy(parsed)
            return
        if parsed.path == "/cm/discrepancy/resolve":
            self._handle_cm_discrepancy_resolve(parsed)
            return
        if parsed.path == "/manual/ask":
            self._handle_manual_ask(parsed)
            return
        if parsed.path == "/arrivals/declare":
            self._handle_arrivals_declare(parsed)
            return
        if parsed.path == "/arrivals/amend-dims" and ARRIVALS_DIMS:
            self._handle_arrivals_amend_dims(parsed)
            return
        if parsed.path == "/declarations/site":
            self._handle_site_post(parsed)
            return
        if parsed.path.startswith("/proxies/"):
            self._handle_wan_control(parsed, "POST")
            return
        if parsed.path.startswith("/exercise/"):
            self._handle_exercise(parsed, "POST")
            return
        if parsed.path == "/picture":
            self._drain_body()
            self._send(405, json.dumps({"detail": "method not allowed"}).encode(),
                       [("Content-Type", "application/json"), ("Allow", "GET")])
            return
        # Every other POST path is refused. The body is drained first so a
        # kept-alive HTTP/1.1 socket is not left desynced by an unread
        # request body ahead of whatever the client sends next.
        self._drain_body()
        self._deny("unknown path", subject="", resource=parsed.path, status=404)

    # --- authentication routes ------------------------------------------------
    def _sid(self):
        return oidc.session_id_from_cookies(self.headers.get("Cookie"))

    def _resolve_principal(self, touch=True):
        """(subject, principal_key, session) or raise.

        NEVER returns a partially-authenticated caller: either a subject is
        established or this raises and the caller denies. There is no third
        outcome, because a third outcome is where a fail-open lives."""
        if AUTH_MODE == "oidc":
            sid = self._sid()
            session = oidc.get_session(sid, touch=touch)
            if session is None:
                raise oidc.AuthError("no valid session")
            return session["subject"], sid or "", session
        subject = self.headers.get(SUBJECT_HEADER, "").strip()
        if not subject:
            raise oidc.AuthError("no authenticated subject")
        return subject, subject, None

    def _handle_auth(self, parsed):
        """Serve /auth/*. Returns True when the path was handled."""
        path = parsed.path
        if not path.startswith("/auth/"):
            return False
        if AUTH_MODE != "oidc":
            self._deny("auth routes are not served in header mode",
                       subject="", resource=path, status=404)
            return True

        if path == "/auth/login":
            # `?next=` is the page the browser was gated off of. Validated
            # here (oidc.safe_next) before it ever reaches begin_login,
            # which stores whatever it is handed without re-checking it —
            # see oidc.safe_next for what "safe" means and why.
            next_raw = (urllib.parse.parse_qs(parsed.query).get("next")
                       or [""])[0]
            next_path = oidc.safe_next(next_raw)
            # `?prompt=login` is the only provider parameter honoured, by
            # exact match; anything else is dropped, never forwarded.
            prompt_raw = (urllib.parse.parse_qs(parsed.query).get("prompt")
                          or [""])[0]
            force_login = (prompt_raw == "login")
            try:
                url, login_cookie = oidc.begin_login(
                    next_path, force_login=force_login)
            except oidc.AuthError as exc:
                # The IdP is unreachable. That is a failure to AUTHENTICATE,
                # not a denial of anything — but it still ends in a refusal,
                # and the record must not call it a policy decision.
                self._deny("identity provider unavailable: " + str(exc),
                           subject="", resource="login", status=503)
                return True
            self._send(302, b"", [("Location", url),
                                  ("Set-Cookie", login_cookie),
                                  ("Cache-Control", "no-store")])
            return True

        if path == "/auth/callback":
            q = urllib.parse.parse_qs(parsed.query)
            if oidc.is_stale_login_form((q.get("error") or [""])[0]):
                # A used or expired login form, not a refusal; see
                # oidc.is_stale_login_form. "/" either shows the session the
                # first submit already made or starts a fresh sign-in.
                record_decision(decision_id=new_decision_id(),
                                outcome="login_restart",
                                cause=q["error"][0], resource="callback")
                self._send(302, b"", [("Location", "/"),
                                      ("Cache-Control", "no-store")])
                return True
            if "error" in q:
                self._deny("identity provider returned " + q["error"][0],
                           subject="", resource="callback")
                return True
            code = (q.get("code") or [""])[0]
            state = (q.get("state") or [""])[0]
            if not code and not state:
                # The provider coming back from a sign-out (the callback is
                # the post-logout address; see oidc.POST_LOGOUT_REDIRECT_URI).
                # Nothing to exchange; "/" shows the sign-in.
                self._send(302, b"", [("Location", "/"),
                                      ("Cache-Control", "no-store")])
                return True
            try:
                login = oidc.complete_login(code, state,
                                            self.headers.get("Cookie"))
            except oidc.LoginStateError as exc:
                # The sign-in could not be continued (cookie missing, aged
                # out, altered or already used). Nothing was refused, so this
                # is a sign-in-again page, not the authorization refusal.
                if oidc.get_session(self._sid(), touch=False) is not None:
                    # Back or reload onto a used callback while the browser
                    # already holds a good session: there is nothing to
                    # redo. Go where the sign-in was going; no new session.
                    log.info("login state unusable (%s); session already "
                             "valid, redirecting", exc.cause)
                    self._send(302, b"", [
                        ("Location", oidc.safe_next(exc.next_path)
                         if exc.next_path else "/"),
                        ("Set-Cookie", oidc.clear_login_cookie_header(state)),
                        ("Cache-Control", "no-store")])
                    return True
                (log.warning if exc.cause == "bad_signature" else log.info)(
                    "login state unusable: %s", exc.cause)
                again = ("/auth/login?" + urllib.parse.urlencode(
                    {"next": oidc.safe_next(exc.next_path)})
                    if exc.next_path else "/")
                why = _LOGIN_STATE_WHY.get(exc.cause, exc.cause)
                page = (
                    "<!doctype html><html><head><meta charset=\"utf-8\">"
                    "<title>Sign-in could not continue</title>"
                    "<style>body{font:16px/1.5 system-ui,sans-serif;"
                    "max-width:36em;margin:3em auto;padding:0 1em}"
                    "code{background:#eee;padding:.1em .3em}</style>"
                    "</head><body><h1>Sign-in could not continue</h1>"
                    "<p><code>GET /auth/callback → 400</code></p>"
                    f"<p>Cause: {html.escape(why)}.</p>"
                    f"<p><a href=\"{html.escape(again, quote=True)}\">"
                    "Sign in</a></p></body></html>").encode()
                self._send(400, page, [
                    ("Content-Type", "text/html; charset=utf-8"),
                    ("Set-Cookie", oidc.clear_login_cookie_header(state)),
                    ("Cache-Control", "no-store")])
                return True
            except oidc.AuthError as exc:
                self._deny("login failed: " + str(exc), subject="",
                           resource="callback")
                return True
            sid, session = oidc.create_session(
                login.claims, login.id_token, login.refresh_token,
                login.refresh_expires_in)
            record_decision(decision_id=new_decision_id(), outcome="login",
                            subject=session["subject"],
                            username=session["username"] or None,
                            resource="session")
            self._send(302, b"", [("Location", login.next_path),
                                  ("Set-Cookie", oidc.cookie_header(sid)),
                                  ("Set-Cookie",
                                   oidc.clear_login_cookie_header(state)),
                                  ("Cache-Control", "no-store")])
            return True

        if path == "/auth/logout":
            sid = self._sid()
            session = oidc.get_session(sid, touch=False)
            oidc.destroy_session(sid)
            if session:
                record_decision(decision_id=new_decision_id(),
                                outcome="logout", subject=session["subject"],
                                resource="session")
            # To the provider's sign-out when it has one, so its session ends
            # with ours; see oidc.logout_url for why ours alone is not enough.
            to = oidc.logout_url(session.get("id_token") if session else None)
            self._send(302, b"", [("Location", to or "/"),
                                  ("Set-Cookie", oidc.clear_cookie_header()),
                                  ("Cache-Control", "no-store")])
            return True

        if path == "/auth/me":
            # THE HEADER BADGE-S SOURCE, and it returns the nations TOPAZ
            # grants rather than any claim from the token. What the badge
            # shows and what the filter enforces are then the same answer
            # from the same authority. A badge fed from token claims could
            # disagree with the data on screen, and the screen would be the
            # one telling the truth.
            try:
                # The frontend's 60 s session check must not count as
                # activity, or an open tab could never go idle.
                subject, _, session = self._resolve_principal(touch=False)
            except oidc.AuthError:
                self._send(401, json.dumps({"authenticated": False}).encode(),
                           [("Content-Type", "application/json"),
                            ("Cache-Control", "no-store")])
                return True
            try:
                decision = ask_topaz(subject)
            except AuthzUnavailable as exc:
                self._deny("PDP unavailable: " + str(exc), subject=subject,
                           resource="me", status=503)
                return True
            body = json.dumps({
                "authenticated": True,
                "subject": subject,
                "username": (session or {}).get("username", ""),
                "name": (session or {}).get("name", ""),
                "issuer": ((session or {}).get("issuer")
                           or (oidc.ISSUER if oidc.enabled() else "")),
                "realm_version": REALM_VERSION,
                # WHEN THIS SESSION ENDS, as a pair the browser diffs rather
                # than a bare deadline it would otherwise compare against
                # its own clock. A phone five minutes fast must not see its
                # session as already over, and a server five minutes fast
                # must not grant five extra minutes to everyone else's —
                # sending both lets the client measure the gap instead of
                # trusting either clock alone.
                "expires_at": (oidc.session_expires_at(session)
                               if session else None),
                "session_mode": oidc.SESSION_MODE,
                "server_time": time.time(),
                "nations": decision["allowed_nations"],
                # THE NATION PALETTE, in file order, for the UI to colour
                # chips and the legend from. Presentation only: a nation
                # without a valid colour carries null and renders as unknown.
                "nation_registry": _deployment_nation_registry(),
                "policy_version": decision["policy_version"],
                "corpus_version": decision["corpus_version"],
                "role": decision["role"],
                # WHICH TABLES CAN BE PARTITIONED AT ALL. Surfaced here so
                # the browser learns it from the same authority that
                # enforces it, rather than inferring "no rows" from a failed
                # request. Empty list means the check is not configured, and
                # the UI must not then claim anything about labelability.
                "labeled_tables": sorted(
                    LABELED_TABLES | ROLE_SERVED_TABLES | set(SUBJECT_SCOPED_TABLES)
                ),
                # An affordance only: the browser offers Resolve from this,
                # and POST /cm/discrepancy/resolve re-checks everything.
                "may_resolve_discrepancy": bool(
                    CM_RESOLVE_ROLES and decision["role"] in CM_RESOLVE_ROLES
                    and FAULT_CATALOG is not None and CM_INTAKE_URL),
            }).encode()
            self._send(200, body, [("Content-Type", "application/json"),
                                   ("Cache-Control", "no-store")])
            return True

        self._deny("unknown auth route", subject="", resource=path, status=404)
        return True

    # --- reports routes (ADR-0058 slice 3a) -----------------------------------
    def _handle_reports(self, parsed) -> None:
        """Serve GET /reports/mine and GET /reports/tier. Read only: the
        episodes come from the cached shapes and the hub's states from one
        pane GET. Both routes apply the PEP's label rule (the same visibility
        rule as `policy_predicate`, as `egress_view` restates it). `tier` is
        for a supervisor and drops every episode at the tier and below that
        the viewer may not see. `mine` lists the episodes whose sources hold
        a report by the viewer; one the viewer filed but may not see is
        listed as "report withheld", with nothing from the episode."""
        path = parsed.path
        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError as exc:
            self._deny(str(exc), subject="", resource=path, status=401)
            return
        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._deny(f"PDP unavailable: {exc}", subject=subject,
                       resource=path, status=503)
            return
        if not decision["allow"]:
            cause = ("subject not in the entitlements corpus"
                     if not decision["subject_known"]
                     else "subject holds no nation entitlements")
            self._deny(cause, subject=subject, resource=path)
            return

        tier_route = path == "/reports/tier"
        if tier_route and decision["role"] != REPORTS_SUPERVISOR_ROLE:
            record_decision(decision_id=new_decision_id(), outcome="deny",
                            cause="reports at this tier are for a supervisor",
                            subject=subject, resource=path,
                            policy_version=decision["policy_version"],
                            corpus_version=decision["corpus_version"])
            self._send(403, json.dumps({
                "error": "forbidden", "state": REPORTS_NOT_SUPERVISOR_STATE}).encode(),
                [("Content-Type", "application/json"), ("Cache-Control", "no-store")])
            return

        try:
            episodes = report_episodes()
        except ElectricUnavailable as exc:
            log.error("reports shape read failed user=%s resource=%s: %s",
                      subject, path, _scrub(exc))
            record_decision(decision_id=new_decision_id(), outcome="allow",
                            subject=subject, resource=path,
                            policy_version=decision["policy_version"],
                            corpus_version=decision["corpus_version"],
                            upstream_error="electric")
            self._send(502, json.dumps({"error": "reports unavailable"}).encode(),
                       [("Content-Type", "application/json")])
            return

        hidden: list = []
        # With the switch on, the admitted set is computed once per request and
        # serves the tier filter, the mine filter and the ledger rows.
        admitted = set(_admitted_keys(_viewer(decision))) if LABEL_KEY_FILTER else None
        if tier_route:
            if LABEL_KEY_FILTER:
                # The same rule as every other labelled read: listed iff the
                # row's key is admitted for the viewer. NULL is never admitted.
                listed = [e for e in episodes if e["labels"].get("label_key") in admitted]
            else:
                records = [{**e["labels"], "_i": i} for i, e in enumerate(episodes)]
                kept = egress_view.filter_decisions(
                    {"records": records}, decision["allowed_nations"])["records"]
                listed = [episodes[r["_i"]] for r in kept]
            empty_state = "no reports at this tier"
            viewer = None
        else:
            listed = [e for e in episodes
                      if any(s.get("reported_by") == subject for s in e["sources"])]
            empty_state = "no reports filed by you"
            viewer = subject

        ids = sorted({e["episode_id"] for e in listed})
        truncated = len(ids) > REPORTS_LIMIT
        if truncated:
            order = list(dict.fromkeys(
                e["episode_id"] for e in sorted(
                    listed, key=lambda e: e["detected_at"], reverse=True)))
            ids = sorted(order[:REPORTS_LIMIT])
            keep = set(ids)
            listed = [e for e in listed if e["episode_id"] in keep]
        if not tier_route:
            # The label rule, as everywhere else: an episode the viewer filed
            # but may not see goes no further than a "report withheld" entry.
            if LABEL_KEY_FILTER:
                # Switch on: the tier route's rule, a key the viewer is
                # admitted to. A missing key is hidden.
                is_hidden = lambda e: e["labels"].get("label_key") not in admitted  # noqa: E731
            else:
                nations_ = decision["allowed_nations"]
                is_hidden = lambda e: reports_view.episode_hidden(e, nations_)  # noqa: E731
            hidden = [e for e in listed if is_hidden(e)]
            listed = [e for e in listed if not is_hidden(e)]
        asset_ids = sorted({e["asset_id"] for e in listed if e.get("asset_id")})
        door, pane = _reports_pane(asset_ids) if asset_ids else (reports_view.DOOR_OK, None)
        body = reports_view.build_reports(
            listed, episodes, door=door, pane=pane, viewer=viewer,
            nations=decision["allowed_nations"], admitted=admitted)
        withheld = body.pop("withheld")
        if hidden:
            body["reports"] += reports_view.withheld_reports(hidden, viewer)
            withheld += len(hidden)
        unkeyed = body.get("unkeyed_ledger")
        if unkeyed:
            log.warning("reports: %d ledger row(s) carry no component or fault_code "
                        "and cannot be joined", unkeyed)
        if truncated:
            body["truncated"] = True
        if not body["reports"]:
            body["state"] = empty_state
        record_decision(decision_id=new_decision_id(), outcome="allow",
                        subject=subject, resource=path,
                        policy_version=decision["policy_version"],
                        corpus_version=decision["corpus_version"],
                        allowed_nations=decision["allowed_nations"],
                        **(_key_fields(_viewer(decision)) if tier_route else {}),
                        shown=len(body["reports"]) - len(hidden), withheld=withheld,
                        unkeyed_ledger=unkeyed,
                        unmatched_ledger=len(body["unmatched_ledger"]))
        self._send(200, json.dumps(body).encode(),
                   [("Content-Type", "application/json"), ("Cache-Control", "no-store")])

    # --- egress pane route ---------------------------------------------------
    def _handle_egress(self, parsed) -> None:
        """Serve /egress/decisions: the pane's answer, narrowed to what this
        viewer may see. Reached directly, the pane gave every signed-in
        profile the same records, whichever nations they held.

        THE PANE HAS NO PER-VIEWER CONCEPT -- it answers once, for every
        nation on the wire (see egress/pane_api.py). This is therefore the
        only place a viewer's own nations can be applied, and it applies
        them with `egress_view.filter_decisions`, the SAME visibility rule
        as `policy_predicate` above, restated over JSON records instead of a
        SQL predicate. There is no branch below that returns the pane's
        answer unfiltered.
        """
        path = parsed.path
        if not EGRESS_PANE:
            self._deny("no egress pane at this tier", subject="", resource=path,
                       status=404, marker="GATEWAY REFUSED (PRE-PDP)")
            return
        if path == "/egress/cases":
            self._handle_egress_cases(parsed)
            return
        if path != "/egress/decisions":
            self._deny("unknown path", subject="", resource=path, status=404)
            return

        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        dest = (params.get("destination") or [""])[0]
        if not dest:
            self._deny("missing destination", subject="", resource=path,
                       status=400, marker="GATEWAY REFUSED (PRE-PDP)")
            return

        kind = (params.get("kind") or [""])[0]
        if kind and not KIND_RE.match(kind):
            self._deny("invalid kind", subject="", resource=path,
                       status=400, marker="GATEWAY REFUSED (PRE-PDP)")
            return

        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError as exc:
            self._deny(str(exc), subject="", resource=f"egress:{dest}", status=401)
            return

        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._deny(f"PDP unavailable: {exc}", subject=subject,
                       resource=f"egress:{dest}", status=503)
            return

        if not decision["allow"]:
            # Same causes as the read path -- copied verbatim, not
            # paraphrased, so the two surfaces never drift apart in wording.
            cause = ("subject not in the entitlements corpus"
                     if not decision["subject_known"]
                     else "subject holds no nation entitlements")
            self._deny(cause, subject=subject, resource=f"egress:{dest}")
            return

        # ONLY destination and (when present and validated) kind are
        # forwarded -- nothing else from the client query reaches the pane.
        # See /v1/shape's PASSTHROUGH_PARAMS for the equivalent discipline on
        # the read path.
        forward = {"destination": dest}
        if kind:
            forward["kind"] = kind
        url = f"{EGRESS_PANE}/decisions?" + urllib.parse.urlencode(forward)

        def _upstream_unavailable(detail: str) -> None:
            # AN UPSTREAM FAULT, NOT A POLICY DENY -- mirrors how the read
            # path records an Electric upstream failure: outcome="allow",
            # never a deny, because authorization was never in question here.
            log.error("egress pane upstream error user=%s resource=%s: %s",
                      subject, dest, detail)
            record_decision(decision_id=new_decision_id(), outcome="allow",
                            subject=subject, resource=f"egress:{dest}",
                            policy_version=decision["policy_version"],
                            corpus_version=decision["corpus_version"],
                            allowed_nations=decision["allowed_nations"],
                            upstream_error=detail)
            self._send(502, json.dumps({"error": "egress pane unavailable"}).encode(),
                       [("Content-Type", "application/json")])

        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                status = resp.status
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 503:
                # THE PANE'S OWN "PDP unavailable" ANSWER -- relayed
                # verbatim, body and all, because the UI renders this
                # specific shape (see useEgressAdmission.ts's 503 branch).
                self._send(503, exc.read(), [("Content-Type", "application/json")])
                return
            _upstream_unavailable(f"HTTP {exc.code}")
            return
        except Exception as exc:  # noqa: BLE001 -- a transport fault, not a deny
            _upstream_unavailable(str(exc))
            return

        if status != 200:
            _upstream_unavailable(f"HTTP {status}")
            return

        try:
            payload = json.loads(raw)
            if LABEL_KEY_FILTER:
                view = egress_view.filter_decisions_by_key(
                    payload, set(_admitted_keys(_viewer(decision))))
            else:
                # The pane sends each record's label_key; it must not reach the
                # client. filter_decisions shares the record dicts, so it is
                # dropped from the parsed payload's own records first.
                if isinstance(payload, dict) and isinstance(payload.get("records"), list):
                    for rec in payload["records"]:
                        if isinstance(rec, dict):
                            rec.pop("label_key", None)
                view = egress_view.filter_decisions(payload, decision["allowed_nations"])
        except (ValueError, TypeError) as exc:
            _upstream_unavailable(str(exc))
            return

        record_decision(decision_id=new_decision_id(), outcome="allow",
                        subject=subject, resource=f"egress:{dest}",
                        policy_version=decision["policy_version"],
                        corpus_version=decision["corpus_version"],
                        allowed_nations=decision["allowed_nations"],
                        shown=len(view["records"]), withheld=view["withheld"],
                        **(_key_fields(_viewer(decision)) if LABEL_KEY_FILTER else {}))
        self._send(200, json.dumps(view).encode(),
                   [("Content-Type", "application/json"), ("Cache-Control", "no-store")])

    def _handle_egress_cases(self, parsed) -> None:
        """Serve /egress/cases?asset_id=: the cortex cases our forwarder
        opened for one asset. Same gate as /egress/decisions: a resolved
        principal, a Topaz answer, and an entitled subject; then the label
        rule, in two places:

        - the case list is scoped by the asset's labels, read from
          asset_cm_state at this tier (the cached shape `/reports` reads);
        - each disposition is scoped by its action record's labels.

        A hidden asset reads as no cases: 200 `{"cases": []}`, the same
        body as an asset that has none, and the pane is not asked. A hidden
        action reads "withheld": the disposition is nulled and its state
        says so. Unlabelled is hidden from everyone. Labels are stripped:
        no label field leaves this route, and the withheld count goes in
        the decision log only. Only a validated asset_id is forwarded."""
        path = parsed.path
        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        asset_id = (params.get("asset_id") or [""])[0]
        if not asset_id or not _ASSET_ID_RE.match(asset_id):
            self._deny("missing or invalid asset_id", subject="", resource=path,
                       status=400, marker="GATEWAY REFUSED (PRE-PDP)")
            return

        try:
            subject, _principal, _session = self._resolve_principal()
        except oidc.AuthError as exc:
            self._deny(str(exc), subject="", resource=f"egress:cases:{asset_id}", status=401)
            return

        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            self._deny(f"PDP unavailable: {exc}", subject=subject,
                       resource=f"egress:cases:{asset_id}", status=503)
            return

        if not decision["allow"]:
            cause = ("subject not in the entitlements corpus"
                     if not decision["subject_known"]
                     else "subject holds no nation entitlements")
            self._deny(cause, subject=subject, resource=f"egress:cases:{asset_id}")
            return

        resource = f"egress:cases:{asset_id}"
        nations = decision["allowed_nations"]
        try:
            asset_rows = _reports_rows("asset_cm_state")
        except ElectricUnavailable as exc:
            log.error("egress cases shape read failed user=%s asset=%s: %s",
                      subject, asset_id, _scrub(exc))
            record_decision(decision_id=new_decision_id(), outcome="allow",
                            subject=subject, resource=resource,
                            policy_version=decision["policy_version"],
                            corpus_version=decision["corpus_version"],
                            upstream_error="electric")
            self._send(502, json.dumps({"error": "cases unavailable"}).encode(),
                       [("Content-Type", "application/json")])
            return
        # With the switch on, the admitted set is computed once per request:
        # the asset is visible iff an in-scope row of it carries an admitted
        # key (NULL is never admitted), the same rule as /reports.
        admitted = set(_admitted_keys(_viewer(decision))) if LABEL_KEY_FILTER else None
        key_log = _key_fields(_viewer(decision)) if LABEL_KEY_FILTER else {}
        asset_visible = any(
            row.get("asset_id") == asset_id
            and _reports_in_scope(row.get("edge_id"), row.get("region_id"))
            and (row.get("label_key") in admitted if LABEL_KEY_FILTER
                 else egress_view.is_visible(
                     {"originator_nation": row.get("originator_nation"),
                      "releasable_to": _pg_array(row.get("releasable_to"))}, nations))
            for row in asset_rows)
        headers = [("Content-Type", "application/json"), ("Cache-Control", "no-store")]
        if not asset_visible:
            record_decision(decision_id=new_decision_id(), outcome="allow",
                            subject=subject, resource=resource,
                            policy_version=decision["policy_version"],
                            corpus_version=decision["corpus_version"],
                            allowed_nations=nations, shown=0, **key_log)
            self._send(200, json.dumps({"cases": []}).encode(), headers)
            return

        url = f"{EGRESS_PANE}/cases?" + urllib.parse.urlencode({"asset_id": asset_id})
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                status = resp.status
                raw = resp.read()
            cases_payload = json.loads(raw)
        except Exception as exc:  # noqa: BLE001 -- a transport or shape fault, not a deny
            log.error("egress pane cases upstream error user=%s asset=%s: %s",
                      subject, asset_id, exc)
            self._send(502, json.dumps({"error": "egress pane unavailable"}).encode(),
                       [("Content-Type", "application/json")])
            return
        cases = cases_payload.get("cases") if isinstance(cases_payload, dict) else None
        if (status != 200 or not isinstance(cases, list)
                or not all(isinstance(c, dict) for c in cases)):
            self._send(502, json.dumps({"error": "egress pane unavailable"}).encode(),
                       [("Content-Type", "application/json")])
            return
        withheld = 0
        out_cases = []
        for case in cases:
            labels = case.pop("action_labels", None)
            if LABEL_KEY_FILTER:
                action_hidden = labels is not None and not (
                    isinstance(labels, dict) and labels.get("label_key") in admitted)
            else:
                action_hidden = labels is not None and not (
                    isinstance(labels, dict) and egress_view.is_visible(labels, nations))
            if action_hidden:
                case["disposition"] = None
                case["decided_at"] = None
                case["decision"] = {"allowed": None, "reason": None}
                case["disposition_state"] = "withheld"
                withheld += 1
            if PEP_TIER != HUB_TIER:
                # The action is admitted at the hub only until the route change
                # (3c): a tier that is not the hub says where the disposition is,
                # and does not draw the pane's reading of it.
                case["disposition"] = None
                case["decided_at"] = None
                case["decision"] = {"allowed": None, "reason": None}
                case["disposition_state"] = "held at the hub"
            out_cases.append(_case_view(case))
        record_decision(decision_id=new_decision_id(), outcome="allow",
                        subject=subject, resource=resource,
                        policy_version=decision["policy_version"],
                        corpus_version=decision["corpus_version"],
                        allowed_nations=nations, shown=len(out_cases), withheld=withheld,
                        **key_log)
        # Each case is a new dict built from CASE_KEYS (and, inside
        # `disposition` and `decision`, their own nested keys): no other key of
        # the pane's body leaves this route. A new pane key must be added to
        # CASE_KEYS before it can reach a viewer.
        self._send(200, json.dumps({"cases": out_cases}).encode(), headers)

    def _picture_reply(self, status: int, detail: str,
                       headers: list | None = None) -> None:
        self._send(status, json.dumps({"detail": detail}).encode(),
                   [("Content-Type", "application/json")] + (headers or []))

    def _handle_picture(self, parsed) -> None:
        """GET /picture -- a service client's Bearer token in, the assembler's
        picture answer out, for the destination THIS PEP maps the client to.
        A `destination` the caller supplies is ignored."""
        if not PICTURE_URL or not oidc.ISSUER:
            self._deny("no picture route at this tier", subject="",
                       resource="/picture", status=404)
            return
        auth = self.headers.get("Authorization", "")
        challenge = 'Bearer realm="openddil"'
        invalid = [("WWW-Authenticate", challenge + ', error="invalid_token"')]
        if not auth.startswith("Bearer ") or not auth[7:].strip():
            log.warning("PICTURE refused cause=no bearer token")
            self._picture_reply(401, "bearer token required",
                                [("WWW-Authenticate", challenge)])
            return
        try:
            claims = oidc.verify_service_token(auth[7:].strip(),
                                               audience=PICTURE_AUDIENCE)
        except oidc.AuthError as exc:
            log.warning("PICTURE refused cause=invalid token (%s)", exc)
            self._picture_reply(401, "invalid token", invalid)
            return
        azp = claims["azp"]
        dest = PICTURE_CLIENTS.get(azp)
        if not dest:
            log.warning("PICTURE refused azp=%s cause=client not entitled", azp)
            self._picture_reply(403, "client not entitled to pictures")
            return
        raw_id = (urllib.parse.parse_qs(parsed.query).get("event_id") or [""])[0]
        try:
            event_id = str(uuid.UUID(raw_id)) if raw_id else ""
        except ValueError:
            event_id = ""
        if not event_id:
            log.warning("PICTURE refused azp=%s cause=bad event_id", azp)
            self._picture_reply(400, "event_id must be a UUID")
            return
        url = f"{PICTURE_URL}/picture?" + urllib.parse.urlencode(
            {"event_id": event_id, "destination": dest})
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                status, body = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read()
        except Exception as exc:  # noqa: BLE001 -- transport fault
            log.error("PICTURE upstream unreachable azp=%s event_id=%s: %s",
                      azp, event_id, exc)
            self._picture_reply(502, "picture service unreachable")
            return
        log.info("PICTURE azp=%s event_id=%s destination=%s status=%s",
                 azp, event_id, dest, status)
        self._send(status, body, [("Content-Type", "application/json"),
                                  ("Cache-Control", "no-store")])

    def _handle_electric_health(self) -> None:
        """Pass Electric's /v1/health through. No session, no client query and
        no secret: Electric does not check it there and it carries no data."""
        try:
            try:
                resp = urllib.request.urlopen(ELECTRIC + "/v1/health", timeout=10)
            except urllib.error.HTTPError as herr:
                resp = herr
            with resp:
                status = resp.status if hasattr(resp, "status") else resp.code
                body = resp.read(65536)
                ctype = resp.headers.get("content-type")
        except Exception:  # noqa: BLE001
            log.error("electric health upstream error path=/v1/health")
            body = b"electric unreachable"
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(status)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if parsed.path == "/v1/health":
            self._handle_electric_health()
            return
        # Machine-to-machine: never consults the session cookie or the
        # header-mode subject, so it is dispatched before either is read.
        if parsed.path == "/picture":
            self._handle_picture(parsed)
            return
        if self._handle_auth(parsed):
            return
        if parsed.path in ("/reports/mine", "/reports/tier"):
            self._handle_reports(parsed)
            return
        if parsed.path.startswith("/egress/"):
            self._handle_egress(parsed)
            return
        if parsed.path == "/cm/fault-codes":
            self._handle_cm_fault_codes(parsed)
            return
        if parsed.path == "/cm/sources":
            self._handle_cm_sources(parsed)
            return
        if parsed.path == "/arrivals":
            self._handle_arrivals_get(parsed)
            return
        if parsed.path == "/arrivals/summary":
            self._handle_arrivals_summary(parsed)
            return
        if parsed.path == "/region/fleet-summary":
            self._handle_region_combined(parsed, "region_fleet_summary",
                                         region_combine.combine_fleet)
            return
        if parsed.path == "/region/top-factors":
            self._handle_region_combined(parsed, "region_top_factors",
                                         region_combine.combine_top_factors)
            return
        if parsed.path == "/region/wear-trends":
            self._handle_region_combined(parsed, "region_wear_trends",
                                         region_combine.combine_wear_trends)
            return
        if parsed.path == "/declarations/site":
            self._handle_site_get(parsed)
            return
        if parsed.path.startswith("/proxies/"):
            self._handle_wan_control(parsed, "GET")
            return
        if parsed.path.startswith("/exercise/"):
            self._handle_exercise(parsed, "GET")
            return
        if not parsed.path.startswith("/v1/shape"):
            self._deny("unknown path", subject="", resource=parsed.path, status=404)
            return

        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        table = (params.get("table") or [""])[0]

        # BEFORE the session and before the PDP: whether this table can be
        # partitioned is a fact about the data, not about who is asking, so
        # asking Topaz first would record a decision about a subject when
        # the answer is the same for every subject.
        if table and table_class(table) == "refused":
            # NOT a Topaz decision — the PDP is never consulted for this, so
            # the log must not say it was. See _deny's `marker`.
            self._deny("unlabelable: table carries no releasability labels",
                       subject="", resource=table, status=403,
                       marker="GATEWAY REFUSED (PRE-PDP)")
            return

        try:
            subject, principal, _session = self._resolve_principal()
        except oidc.AuthError as exc:
            # An unauthenticated read is refused BEFORE the PDP is consulted.
            # Asking Topaz about an empty subject would produce a deny too,
            # but it would be recorded as a policy decision about nobody
            # rather than as a missing session, and those are different
            # events with different remedies.
            self._deny(str(exc), subject="", resource=table, status=401)
            return

        try:
            decision = ask_topaz(subject)
        except AuthzUnavailable as exc:
            # THE FAIL-CLOSED PATH. The request is never forwarded unfiltered.
            self._deny(f"PDP unavailable: {exc}", subject=subject, resource=table,
                       status=503)
            return

        if not decision["allow"]:
            cause = ("subject not in the entitlements corpus"
                     if not decision["subject_known"]
                     else "subject holds no nation entitlements")
            self._deny(cause, subject=subject, resource=table)
            return

        if table == ELEMENT_TABLE:
            refusal = element_where_refusal(params)
            if refusal:
                self._deny(refusal, subject=subject, resource=table, status=400,
                           marker="GATEWAY REFUSED (MALFORMED PARAMETER)")
                return

        # THE FILTER THIS TABLE'S CLASS CALLS FOR. One place, so a class
        # cannot acquire a second meaning somewhere else in the handler.
        cls = table_class(table)
        # An asset declaration is read by the account that declared it and by
        # a central role. For any other account the clause below is ANDed in,
        # whatever class the table is configured as.
        declared_by_clause = (_declared_by_clause(subject, decision["role"])
                              if table == DECLARATION_TABLE else None)
        if cls == "role":
            # Nothing to partition by. The client's own `where` still
            # applies; the POLICY contributes no clause, which is a
            # declared position and not an omission — see the class
            # comment. Recorded in the decision log as such, so a reader
            # of that log can tell "no filter was applied" from "a filter
            # was applied and matched everything".
            policy_clause = declared_by_clause
        elif cls == "subject":
            col = SUBJECT_SCOPED_TABLES[table]
            if decision["role"] in OVERSIGHT_ROLES:
                policy_clause = declared_by_clause
            else:
                policy_clause = f"{col} = {_sql_str(subject)}"
                if declared_by_clause:
                    policy_clause = compose(policy_clause, declared_by_clause)
        else:
            policy_clause = row_filter(_viewer(decision), table)
            if declared_by_clause:
                policy_clause = compose(policy_clause, declared_by_clause)

        client_where = (params.get("where") or [None])[0]
        where = compose(client_where, policy_clause) if policy_clause else client_where
        # The decision line records the predicate. With the key filter on, the
        # policy clause is a list of label keys, and the line never carries
        # keys, so the clause is named, not printed.
        logged_where = where
        if LABEL_KEY_FILTER and cls == "nation" and policy_clause:
            if table in REGION_CLASS_TABLES:
                logged_where = compose(client_where,
                                       _class_where_logged(policy_clause))
            else:
                logged_where = compose(client_where, "label_key IN (<admitted keys>)")
            if declared_by_clause:
                # the label part is named, the declared_by part is printed
                # (the subject is already in the record)
                logged_where = compose(client_where, compose(
                    "label_key IN (<admitted keys>)", declared_by_clause))

        # Handle binding, checked BEFORE the request is forwarded, and only
        # now that `where` -- and so the view -- is known.
        columns = (params.get("columns") or [""])[0]
        view = (table, where or "", columns)
        handle = (params.get("handle") or [""])[0]
        if handle and not handle_belongs_to(principal, view, handle):
            self._deny("shape handle was not minted for this session and view",
                       subject=subject, resource=table)
            return
        if handle:
            shape_age_check(table, handle)

        # Electric's narrowing parameters, validated by name and type. See
        # narrowing_params. Refused BEFORE anything is forwarded.
        narrowing = narrowing_params(params)
        if isinstance(narrowing, str):
            self._deny(f"shape parameter refused: {narrowing}", subject=subject,
                       resource=table, status=400,
                       marker="GATEWAY REFUSED (MALFORMED PARAMETER)")
            return

        upstream_params = [(k, v) for k, vs in params.items()
                           if k in PASSTHROUGH_PARAMS for v in vs]
        # ONLY WHEN THERE IS ONE. Appending the parameter unconditionally
        # sent `where=None` upstream for a role-served table — urlencode
        # stringifies None, Electric got the literal word as a predicate,
        # and the browser saw a 502 for a table the gateway had just decided
        # to serve. A refusal and a malformed allow are opposite outcomes
        # that looked identical from the panel.
        if where:
            upstream_params.append(("where", where))
        subset_where_sent = False
        for name, value in narrowing:
            if name == "subset__where" and policy_clause:
                value = compose(value, policy_clause)
            subset_where_sent = subset_where_sent or name == "subset__where"
            upstream_params.append((name, value))
        if (policy_clause and not subset_where_sent
                and any(n.startswith("subset__") for n, _ in narrowing)):
            upstream_params.append(("subset__where", policy_clause))
        if ELECTRIC_COMPACTION:
            upstream_params.append(("experimental_compaction", "true"))
        screen = False
        if table == ELEMENT_TABLE:
            upstream_params = [(k, v) for k, v in upstream_params if k != "replica"]
            upstream_params.append(("replica", "default"))
            screen = (params.get("live") or [""])[0].strip().lower() == "true"
        url = _electric_url(parsed.path, upstream_params)

        # The body is STREAMED, not buffered: `resp` stays open across the
        # write below and bytes leave as they arrive. The semaphore is held
        # for the whole transfer, because what must be bounded is the number
        # of transfers in flight, not the number that have started.
        #
        # WHICH semaphore depends on `live` -- bound once, to a local, so the
        # acquire and every release below (there is more than one) agree on
        # the same object for this request. See MAX_INFLIGHT_LIVE.
        acquired = None
        if table == ELEMENT_TABLE:
            acquired = element_acquire(principal, view)
            if acquired == "refused":
                self._deny(f"element shape: per-viewer bound {VIEWER_SHAPE_MAX} reached",
                           subject=subject, resource=table)
                return
        slot = _shape_slot(params)
        try:
            slot.acquire()
            refetch = None
            screen_out = None
            if screen:
                try:
                    got = _screen_collect(parsed.path, upstream_params, principal, view)
                finally:
                    slot.release()
                if got[0] == "refetch":
                    refetch, refetch_body = got[1], got[2]
                else:
                    screen_out = got
            if not screen:
                try:
                    resp = urllib.request.urlopen(url, timeout=30)
                except urllib.error.HTTPError as herr:
                    # A 409 is Electric's PROTOCOL answer, not a failure: the
                    # reset restarted Electric, the handle the page holds is
                    # dead, and the client recovers only if it SEES the 409 and
                    # the new handle. A 502 here makes it retry the dead handle
                    # forever (reload is the only cure). The body is small;
                    # read it under the slot, and release the slot exactly
                    # once in the finally -- the generic path below releases
                    # in its own except, so the two never overlap.
                    if herr.code != 409:
                        slot.release()
                        raise
                    try:
                        refetch_body = herr.read(MAX_REFETCH_BODY + 1)
                        if len(refetch_body) > MAX_REFETCH_BODY:
                            refetch_body = refetch_body[:MAX_REFETCH_BODY]
                            log.warning("electric must-refetch body over %d bytes "
                                        "resource=%s; sending what was read",
                                        MAX_REFETCH_BODY, table)
                        refetch = herr
                    finally:
                        herr.close()
                        slot.release()
                except Exception:
                    slot.release()
                    raise
            if refetch is not None:
                resp = None
                new_handle = refetch.headers.get("electric-handle") or \
                    refetch.headers.get("electric-shape-id") or ""
                headers = [(k, v) for k, v in refetch.headers.items()
                           if k.lower().startswith("electric-")]
                upstream_len = None
                status = 409
            elif screen_out is not None:
                new_handle = screen_out[3]
                headers = screen_out[1]
                status = 200
            else:
                new_handle = resp.headers.get("electric-handle") or \
                    resp.headers.get("electric-shape-id") or ""
                headers = [(k, v) for k, v in resp.headers.items()
                           if k.lower().startswith("electric-")]
                upstream_len = resp.headers.get("Content-Length")
                status = resp.status
        except Exception as exc:  # noqa: BLE001
            # An upstream failure is NOT an authorization failure and must not
            # be recorded as a deny — that would poison the audit trail with
            # events authorization never caused.
            log.error("electric upstream error user=%s resource=%s: %s",
                      subject, table, _scrub(exc))
            if acquired == "new":
                element_release(principal, view)
            record_decision(decision_id=new_decision_id(), outcome="allow",
                            subject=subject, resource=table,
                            policy_version=decision["policy_version"],
                            corpus_version=decision["corpus_version"],
                            allowed_nations=decision["allowed_nations"],
                            **(_shape_filter_fields(table, _viewer(decision))
                               if cls == "nation" else {}),
                            upstream_error=_scrub(exc))
            self.send_response(502)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if refetch is None or new_handle:
            bind_handle(principal, view, new_handle)
            note_handle_born(table, new_handle)
        if acquired is not None:
            element_note_handle(view, new_handle)
        record_decision(decision_id=new_decision_id(), outcome="allow",
                        subject=subject, resource=table,
                        policy_version=decision["policy_version"],
                        corpus_version=decision["corpus_version"],
                        role=decision["role"],
                        allowed_nations=decision["allowed_nations"],
                        **(_shape_filter_fields(table, _viewer(decision))
                           if cls == "nation" else {}),
                        predicate=logged_where, shape_handle=new_handle or None)

        if refetch is not None:
            log.info("electric must-refetch resource=%s new_handle=%s",
                     table, new_handle or "-")
            self.send_response(409)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(refetch_body)))
            self.end_headers()
            self.wfile.write(refetch_body)
            return

        if screen_out is not None:
            self.send_response(200)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(screen_out[2])))
            self.end_headers()
            try:
                self.wfile.write(screen_out[2])
            except (BrokenPipeError, ConnectionResetError):
                log.info("client disconnected mid-shape resource=%s", table)
            return

        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        # Content-Length is FORWARDED from upstream when Electric gave one, and
        # the response is chunked when it did not. The previous version could
        # always answer `len(payload)` because it had the whole body; the price
        # of not holding it is that this length is upstream's claim, not a
        # measurement. Never compute it by reading the body first -- that is
        # the buffer this change removed, wearing a header.
        #
        # protocol_version is HTTP/1.1, so the connection is kept alive and a
        # response WITHOUT Content-Length must be chunk-framed or the next
        # response on that socket is parsed as part of this one. The framing
        # is written here, by hand: BaseHTTPRequestHandler does NOT encode it
        # for you, and sending the header without doing the work would be a
        # declaration the code does not honour -- the same shape as a comment
        # that documents a fix it prevents.
        chunked = upstream_len is None
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Content-Length", upstream_len)
        self.end_headers()

        # `sent` counts PAYLOAD bytes, not framing, because it is compared
        # against a ceiling expressed in shape bytes.
        sent = 0
        try:
            while True:
                chunk = resp.read(STREAM_CHUNK)
                if not chunk:
                    break
                if chunked:
                    self.wfile.write(b"%x\r\n" % len(chunk))
                    self.wfile.write(chunk)
                    self.wfile.write(b"\r\n")
                else:
                    self.wfile.write(chunk)
                sent += len(chunk)
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            # The browser navigated away mid-shape. Not an error worth a stack
            # trace, and NOT an authorization event -- the decision above
            # already stands and must not be re-recorded as a failure.
            log.info("client disconnected mid-shape resource=%s sent=%d", table, sent)
        finally:
            try:
                resp.close()
            finally:
                slot.release()

        # PER-SHAPE BYTES, every time. This is the read-path dimension that did
        # not exist: on 2026-09-18 `tactical_events` had grown to 10 MiB of
        # residue and nothing anywhere reported a number until the process was
        # killed for it.
        if sent >= SHAPE_WARN_BYTES:
            log.warning("SHAPE OVER CEILING resource=%s bytes=%d ceiling=%d "
                        "subject=%s -- a shape this size is a retention or "
                        "predicate finding, not a client problem",
                        table, sent, SHAPE_WARN_BYTES, subject)
        else:
            log.info("shape served resource=%s bytes=%d", table, sent)


def _load_label_policy_at_start() -> None:
    """Set LABEL_POLICIES from OPENDDIL_LABEL_POLICY_SET, or LABEL_POLICY from
    OPENDDIL_LABEL_POLICY_FILE, only when the key filter is on. With ARRIVALS_DIMS
    on, also set DOOR_POLICIES from the policy set (the single file is not
    enough for the door). Both variables set with the key filter on, a missing
    set for the door, or a load failure, logs the reason codes and exits
    non-zero: the gateway does not start."""
    global LABEL_POLICY, LABEL_POLICIES, DOOR_POLICIES
    given = [n for n, v in (("OPENDDIL_LABEL_POLICY_SET", LABEL_POLICY_SET),
                            ("OPENDDIL_LABEL_POLICY_FILE", LABEL_POLICY_FILE)) if v]
    if not given and not ARRIVALS_DIMS:
        return
    if not LABEL_KEY_FILTER:
        for name in given:
            if name == "OPENDDIL_LABEL_POLICY_SET" and ARRIVALS_DIMS:
                continue
            log.info("%s is set and ignored: the label key filter is off", name)
        if not ARRIVALS_DIMS:
            return
    try:
        if ARRIVALS_DIMS and not LABEL_POLICY_SET:
            raise LabelPolicyError("arrivals_dims_needs_policy_set")
        if LABEL_KEY_FILTER:
            if len(given) > 1:
                raise LabelPolicyError("both_policy_variables_set")
            if LABEL_POLICY_SET:
                LABEL_POLICIES = _load_label_policy_set(LABEL_POLICY_SET)
            else:
                LABEL_POLICY = _load_label_policy(LABEL_POLICY_FILE)
        if ARRIVALS_DIMS:
            DOOR_POLICIES = (LABEL_POLICIES if LABEL_POLICIES is not None
                             else _load_label_policy_set(LABEL_POLICY_SET))
    except LabelPolicyError as exc:
        log.error("label policy file refused (%s); not starting", exc)
        raise SystemExit(2) from None


def main() -> None:
    _load_label_policy_at_start()
    log.info("read-path PEP listening on :%s", LISTEN_PORT)
    log.info("  electric:  %s secret=%s", ELECTRIC,
             "configured" if ELECTRIC_SECRET else "none")
    log.info("  egress pane: %s", EGRESS_PANE or "(none)")
    log.info("  picture: %s (%d mapped clients)", PICTURE_URL or "(none)",
             len(PICTURE_CLIENTS))
    log.info("  topaz:     %s", TOPAZ)
    if LABEL_POLICIES is not None:
        log.info("  label policies: held=%s active=%s no_body=%s",
                 ",".join(sorted(LABEL_POLICIES.policies)), LABEL_POLICIES.active,
                 LABEL_POLICIES.no_body)
    elif LABEL_POLICY is None:
        log.info("  label policy: not loaded (nation-only rule)")
    else:
        log.info("  label policy: loaded id=%s dimensions=%s", LABEL_POLICY.policy_id,
                 ",".join(d.name for d in LABEL_POLICY.declaration.dimensions))
    if DOOR_POLICIES is not None:
        log.info("  declaration door: dims on, active=%s held=%s", DOOR_POLICIES.active,
                 ",".join(sorted(DOOR_POLICIES.policies)))
    log.info("  asset existence: %s", "hidden" if ASSET_EXISTENCE_HIDDEN else "not hidden")
    # THE AUTH MODE IS ANNOUNCED AT BOOT, ONCE, LOUDLY. An operator asking
    # "is this thing actually authenticating?" should not have to infer the
    # answer from a request that happened to fail.
    log.info("  auth mode: %s", AUTH_MODE)
    log.info("  shapes:    max %d in flight, max %d live, %d B chunks, warn over %d B",
             MAX_INFLIGHT_SHAPES, MAX_INFLIGHT_LIVE, STREAM_CHUNK, SHAPE_WARN_BYTES)
    if LABELED_TABLES or ROLE_SERVED_TABLES or SUBJECT_SCOPED_TABLES:
        log.info("  nation-filtered: %s", ", ".join(sorted(LABELED_TABLES)) or "(none)")
        log.info("  role-served:     %s — NO nation filter, authenticated subjects",
                 ", ".join(sorted(ROLE_SERVED_TABLES)) or "(none)")
        log.info("  subject-scoped:  %s — oversight roles: %s",
                 ", ".join(f"{t}:{c}" for t, c in sorted(SUBJECT_SCOPED_TABLES.items())) or "(none)",
                 ", ".join(sorted(OVERSIGHT_ROLES)) or "(none)")
    else:
        log.warning("  labelable: NOT CONFIGURED — every table is forwarded "
                    "with a releasability predicate, so a table without the "
                    "label columns fails at Electric and reaches the browser "
                    "as a transport error. Set OPENDDIL_LABELED_TABLES.")
    if AUTH_MODE == "oidc":
        log.info("  issuer:    %s", oidc.ISSUER)
        log.info("  client:    %s", oidc.CLIENT_ID)
        log.info("  session:   %ss, mode=%s idle=%ss max=%ss, cookie=%s "
                 "SameSite=%s Secure=%s",
                 oidc.SESSION_TTL, oidc.SESSION_MODE, oidc.SESSION_IDLE,
                 oidc.SESSION_MAX, oidc.COOKIE_NAME, oidc.COOKIE_SAMESITE,
                 oidc.COOKIE_SECURE)
    else:
        log.warning("  header mode: the subject is taken from %r and is "
                    "NOT authenticated. This is correct only where the PEP "
                    "is unreachable except from inside the cluster.",
                    SUBJECT_HEADER)
    # Adopt before any thread or server starts, so nothing reads the table half-filled.
    if HANDLE_STATE_FILE:
        adopt_handle_state()
    threading.Thread(target=_el_sweeper, daemon=True).start()
    if SHAPE_IDLE_S > 0:
        threading.Thread(target=_shape_sweeper, daemon=True).start()
    log.info("  shape idle sweep: idle %ss, every %ss (0 = off)",
             SHAPE_IDLE_S, SHAPE_SWEEP_EVERY_S)
    if HANDLE_STATE_FILE:
        log.info("  handle state: %s every %gs", HANDLE_STATE_FILE, HANDLE_STATE_EVERY_S)
        threading.Thread(target=_handle_state_writer, daemon=True).start()

        def _on_sigterm(_signum, _frame) -> None:
            try:
                save_handle_state()
            except Exception:  # noqa: BLE001 -- a failed save must not block the exit
                log.exception("handle state save on SIGTERM failed")
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, _on_sigterm)
    else:
        log.info("  handle state: off")
    start_metrics_server()
    log.info("  metrics:   :%s/metrics (tier %s)", METRICS_PORT, PEP_TIER)
    _PepHTTPServer(("0.0.0.0", LISTEN_PORT), Pep).serve_forever()


if __name__ == "__main__":
    main()
