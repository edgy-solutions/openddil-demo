"""forwarder.py — carries an admitted record from its sink topic to its
destination over HTTP.

The gate (routes.py) decides a record and produces it, byte for byte, to the
route's sink topic. This module is the next and last hop: it consumes one or
more sink topics and POSTs each record to the destination that sink topic's
route names, wrapped in that destination's envelope.

ONE CONSUMER, MANY DESTINATIONS, THE SAME SHAPE ROUTES.PY ALREADY USES
`run_once` polls once, decodes once, and hands the decoded record to every
configured entry whose sink topic matches — the same fan-out and the same
"decode once, undecodable is per matching entry, commit once at the end"
shape `routes.run_once` uses for the gate's own fan-out. No `confluent_kafka`
import at module level: `consumer` is used only through `.poll`, `.error`,
`.topic`, `.key`, `.value`, `.commit`, `.assignment`, `.pause`, `.resume`
and `.seek` — the exact seam a fake object can stand in for in tests.

RETRY IS A BLOCKING LOOP INSIDE ONE MESSAGE, NOT A SECOND POLL
A retryable outcome (a 408/429/5xx/connection error, a credential that has
not arrived yet, or the delivered-events store being unreachable) is
retried in place, backing off between attempts, until it reaches a terminal
outcome. Nothing is committed until every entry a message matched has
reached one. This keeps the whole thing synchronous and keeps "retry the
same record" literally true — there is no second message to redeliver,
because this process never let go of the first one.

THE BACKOFF IS NOT A SLEEP, IT KEEPS THE MEMBERSHIP ALIVE
Every backoff wait goes through `_make_wait`'s function, which pauses the
consumer's whole current assignment and then `poll`s in slices of at most
one second until the delay has elapsed — `poll` is what services
max.poll.interval.ms (the background thread already heartbeats). A
partition paused this way yields nothing, so head-of-line order is the
existing guarantee: one record in flight, every assigned partition paused
while it retries. A message a poll returns anyway (a partition newly
assigned after a rebalance is not paused) is never dropped or processed: it
is seeked back to its own offset and its partition paused too. If the
in-flight partition is revoked during a wait, the record is abandoned
without a commit — whoever owns the partition next replays it from the
committed offset, and the delivered-events table turns a replay of an
already-delivered record into `duplicate`. A commit refused because the
member was evicted or is mid-rebalance is logged and counted, not fatal,
for the same reason. A record retrying longer than
OPENDDIL_FORWARD_RETRY_MAX_S is given up on (`exhausted`): recorded `held`
on a dedupe route (the existing resend path), then committed. If that
`held` write itself fails, the record is recorded `failed` instead (counter
`failed_recorded`) and committed; only if that write also fails is it
declared undelivered -- an ERROR line starting `declared-undelivered` and
the counter `undelivered_declared` -- and committed. A `failed` row never
blocks a later send: only `delivered` short-circuits as `duplicate`.

DEDUPE AND THE ONE ACCEPTED WINDOW
Every Restate wipe and every scenario reset re-emits CM revisions, and a
revision of an episode may reuse its event_id, so the same event can reach this process more
than once across restarts even though the destination already has it. A
route with `dedupe_field` set consults `egress_delivered_events` before
every send and never sends an event_id already recorded there as
delivered, so this side does not depend on the destination's own
idempotency to avoid a double send. The one window this does not close: a
crash after the destination returns 2xx and before the row recording it is
written can still re-send that one event after a restart — the POST and
the row write are not one transaction.

THE OPERATOR RE-SEND IS A LOGGED ACTION, NOT A HAND EDIT
A `delivered` row short-circuits as `duplicate` forever, which is right for
a replay and wrong when the destination itself lost an event and an operator
needs that one event sent again. That is `forwarder.py resend`: one named
event to one named route, carried by this module's own code so it is
recorded, never a hand edit of `egress_delivered_events`. The ledger holds
no bodies and the sink topic is not retained, so the operator supplies the
record. It re-sends only what the ledger already holds a row for (a new
event goes through the topic), makes exactly one attempt (the operator
re-runs it if it fails), writes its audit line BEFORE it sends (the action
is logged first or it does not happen), and on a 2xx updates the existing
row in place.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import time
import urllib.error
import urllib.request

from tls_context import tls_context
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping

import pointer
from client_credentials import ClientCredentials, parse_auth
from startup import require_tables, require_topics, store_dsn_from_env

log = logging.getLogger("egress.forwarder")

CONFIG_PATH = os.getenv("OPENDDIL_FORWARD_CONFIG")
BROKERS = os.getenv("OPENDDIL_EGRESS_BROKERS", "redpanda-hq:19092")
GROUP = os.getenv("OPENDDIL_FORWARD_GROUP", "egress-forwarder")
POLL_TIMEOUT = float(os.getenv("OPENDDIL_EGRESS_POLL_TIMEOUT", "1.0"))
HTTP_TIMEOUT_S = float(os.getenv("OPENDDIL_FORWARD_HTTP_TIMEOUT_S", "5.0"))
INITIAL_BACKOFF_S = float(os.getenv("OPENDDIL_FORWARD_INITIAL_BACKOFF_S", "1.0"))
MAX_BACKOFF_S = float(os.getenv("OPENDDIL_FORWARD_MAX_BACKOFF_S", "30.0"))
RETRY_MAX_S = float(os.getenv("OPENDDIL_FORWARD_RETRY_MAX_S", "86400"))
# Left unset (librdkafka's own defaults) unless the env names a value.
MAX_POLL_INTERVAL_MS = os.getenv("OPENDDIL_FORWARD_MAX_POLL_INTERVAL_MS")
SESSION_TIMEOUT_MS = os.getenv("OPENDDIL_FORWARD_SESSION_TIMEOUT_MS")
WAIT_SLICE_S = 1.0
COUNTER_LOG_INTERVAL_S = 60.0
REJECTED_BODY_LOG_BYTES = 300

# No case_id was found on the delivered/duplicate outcome this log line
# reports — distinct from `None`, which means a case_id was looked for and
# is genuinely absent (logged as `"case_id": null`). Every other outcome
# never passes `case_id` at all, so its log line carries no such key.
_NO_CASE_ID = object()


class ForwardConfigError(ValueError):
    """The forward config failed to load. The message names the entry, the
    same convention `routes.RouteError` and `assembler.AssemblerConfigError`
    use."""


@dataclass(frozen=True)
class Envelope:
    """The field names an entry's envelope writes at, plus any `static`
    fields written at fixed values on every record this route forwards
    (`envelope.static` in config — e.g. a destination-specific constant
    tag). The default reproduces `{"kind": <kind>, "id": <kafka key>,
    "payload": <the record JSON, parsed>}` — a destination with its own
    field names configures them here instead of this module growing a
    second envelope shape.

    `from_record` maps an envelope field name to an RFC 6901 JSON pointer
    into the parsed record (`envelope.from_record` in config — e.g. the
    filer's identity). A non-empty string at the pointer is written at that
    field; otherwise the `static` value of the same name is the fallback,
    else `""`."""

    kind_field: str = "kind"
    id_field: str = "id"
    body_field: str = "payload"
    static: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    from_record: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class ForwardRoute:
    """One row of `OPENDDIL_FORWARD_CONFIG`: a sink topic to consume, the
    destination URL to POST to, the kind the envelope declares, and
    optionally where to read a bearer token from before each request --
    either a static `token_file`, or an `auth` client_credentials grant.
    The two are exclusive (`load_forward_config` enforces it): a route
    carries one bearer-token source or the other, never both.

    `held`: a held route never POSTs — every record it matches ends in
    outcome `held` instead. `dedupe_field`: the top-level key of the
    decoded record carrying that record's event identity (the lab and
    chart docs use "event_id"); when set, every record is checked against
    `egress_delivered_events` before a send, and the route's own deliveries
    are recorded there. When unset, behaviour is exactly what it was before
    either field existed — the store is never consulted or written.

    `case_field`: the top-level key of the decoded record carrying the id
    the destination should return as its case id (one case per episode,
    shared by every event of it). When unset the expected case id is the
    record's event id (`dedupe_field`).

    `declarations_kind`: the kind-schema name whose `x-openddil`
    declarations stamp this route's ledger rows; unset means `kind`."""

    name: str
    sink_topic: str
    url: str
    kind: str
    envelope: Envelope = field(default_factory=Envelope)
    token_file: str | None = None
    auth: ClientCredentials | None = None
    held: bool = False
    dedupe_field: str | None = None
    case_field: str | None = None
    declarations_kind: str | None = None


def declarations_name(route: ForwardRoute) -> str:
    """The schema name this route's declarations are filed under."""
    return route.declarations_kind or route.kind


def warn_unstamped_routes(routes, declarations, logger) -> None:
    """One WARNING per dedupe route whose declarations name is absent."""
    for route in routes:
        name = declarations_name(route)
        if route.dedupe_field is not None and name not in (declarations or {}):
            logger.warning("route %s: no kind declarations for %r; episode stamps will be NULL",
                           route.name, name)


def _entry_label(entry: object, index: int) -> str:
    if isinstance(entry, Mapping) and entry.get("name") is not None:
        return repr(entry["name"])
    return f"entry #{index}"


def load_forward_config(path: str | os.PathLike) -> list[ForwardRoute]:
    """Load `OPENDDIL_FORWARD_CONFIG`: a JSON list of `{name, sink_topic,
    url, kind, envelope? (kind_field?, id_field?, body_field?, static?, from_record?),
    token_file?, held?, dedupe_field?, case_field?, declarations_kind?}`
    entries. Names must be unique and
    non-empty. `envelope.static` is a JSON object of extra fixed fields
    written on every record this route forwards; its keys must be
    non-empty strings that don't collide with kind_field/id_field/
    body_field, and its values must be JSON scalars (string/number/
    boolean), never nested objects. `envelope.from_record` is a JSON object
    of envelope field name -> RFC 6901 pointer string into the record; keys
    follow the same rules as static's (and may also appear in static, which
    is then the fallback). `held` must be a boolean; `dedupe_field`
    must be a non-empty string, as must `case_field` and
    `declarations_kind`. A bad file raises `ForwardConfigError`
    naming the entry."""
    raw = json.loads(Path(path).read_text())
    if not isinstance(raw, list):
        raise ForwardConfigError(f"{path}: must be a JSON list of entries")

    seen: set[str] = set()
    routes: list[ForwardRoute] = []
    for index, entry in enumerate(raw):
        label = _entry_label(entry, index)
        if not isinstance(entry, Mapping):
            raise ForwardConfigError(f"{label}: entry must be a JSON object")

        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ForwardConfigError(f"{label}: 'name' must be a non-empty string")
        if name in seen:
            raise ForwardConfigError(f"{label}: duplicate name")
        seen.add(name)

        missing = [f for f in ("sink_topic", "url", "kind") if f not in entry]
        if missing:
            raise ForwardConfigError(f"{label}: missing required field(s) {missing}")

        envelope_raw = entry.get("envelope") or {}
        if not isinstance(envelope_raw, Mapping):
            raise ForwardConfigError(f"{label}: 'envelope' must be a JSON object")
        kind_field = envelope_raw.get("kind_field", "kind")
        id_field = envelope_raw.get("id_field", "id")
        body_field = envelope_raw.get("body_field", "payload")

        static_raw = envelope_raw.get("static") or {}
        if not isinstance(static_raw, Mapping):
            raise ForwardConfigError(f"{label}: 'envelope.static' must be a JSON object")
        static: dict[str, Any] = {}
        for static_key, static_value in static_raw.items():
            if not isinstance(static_key, str) or not static_key:
                raise ForwardConfigError(f"{label}: 'envelope.static' keys must be non-empty strings")
            if static_key in (kind_field, id_field, body_field):
                raise ForwardConfigError(
                    f"{label}: 'envelope.static' key {static_key!r} collides with a named envelope field"
                )
            if not isinstance(static_value, (str, int, float, bool)):
                raise ForwardConfigError(
                    f"{label}: 'envelope.static' value for {static_key!r} must be a string, number or boolean"
                )
            static[static_key] = static_value

        from_record_raw = envelope_raw.get("from_record") or {}
        if not isinstance(from_record_raw, Mapping):
            raise ForwardConfigError(f"{label}: 'envelope.from_record' must be a JSON object")
        from_record: dict[str, str] = {}
        for fr_key, fr_ptr in from_record_raw.items():
            if not isinstance(fr_key, str) or not fr_key:
                raise ForwardConfigError(f"{label}: 'envelope.from_record' keys must be non-empty strings")
            if fr_key in (kind_field, id_field, body_field):
                raise ForwardConfigError(
                    f"{label}: 'envelope.from_record' key {fr_key!r} collides with a named envelope field"
                )
            if not isinstance(fr_ptr, str):
                raise ForwardConfigError(
                    f"{label}: 'envelope.from_record' value for {fr_key!r} must be a JSON pointer string"
                )
            try:
                pointer.tokens(fr_ptr)
            except pointer.PointerError as exc:
                raise ForwardConfigError(
                    f"{label}: 'envelope.from_record' value for {fr_key!r}: {exc}"
                ) from exc
            from_record[fr_key] = fr_ptr

        envelope = Envelope(
            kind_field=kind_field,
            id_field=id_field,
            body_field=body_field,
            static=MappingProxyType(static),
            from_record=MappingProxyType(from_record),
        )

        token_file = entry.get("token_file")
        try:
            auth = parse_auth(entry.get("auth"), label)
        except ValueError as exc:
            raise ForwardConfigError(str(exc)) from exc
        if token_file is not None and auth is not None:
            raise ForwardConfigError(f"{label}: token_file and auth are exclusive")

        held = entry.get("held", False)
        if not isinstance(held, bool):
            raise ForwardConfigError(f"{label}: 'held' must be a boolean")

        dedupe_field = entry.get("dedupe_field")
        if dedupe_field is not None and (not isinstance(dedupe_field, str) or not dedupe_field):
            raise ForwardConfigError(f"{label}: 'dedupe_field' must be a non-empty string")

        case_field = entry.get("case_field")
        if case_field is not None and (not isinstance(case_field, str) or not case_field):
            raise ForwardConfigError(f"{label}: 'case_field' must be a non-empty string")

        declarations_kind = entry.get("declarations_kind")
        if declarations_kind is not None and (
                not isinstance(declarations_kind, str) or not declarations_kind):
            raise ForwardConfigError(f"{label}: 'declarations_kind' must be a non-empty string")

        routes.append(ForwardRoute(
            name=name, sink_topic=entry["sink_topic"], url=entry["url"],
            kind=entry["kind"], envelope=envelope, token_file=token_file, auth=auth,
            held=held, dedupe_field=dedupe_field, case_field=case_field,
            declarations_kind=declarations_kind,
        ))
    return routes


def build_envelope(route: ForwardRoute, key: str | None, record: Mapping[str, Any]) -> dict[str, Any]:
    """The wire envelope for one record: `route.envelope.static`'s fixed
    fields written first, then any `from_record` fields (the record's value
    when a non-empty string, else the static fallback, else `""`), then `route`'s declared kind, the Kafka key, and
    the parsed record, written last at the field names `route.envelope`
    names — the default envelope when none were configured. The order
    keeps the three named fields from ever being shadowed by a static one,
    though `load_forward_config`'s collision check already makes that
    impossible by construction."""
    envelope: dict[str, Any] = dict(route.envelope.static)
    for fr_field, fr_ptr in route.envelope.from_record.items():
        try:
            value = pointer.get(record, fr_ptr, default=None)
        except pointer.PointerError:
            value = None
        if isinstance(value, str) and value:
            envelope[fr_field] = value
        else:
            envelope.setdefault(fr_field, "")
    envelope[route.envelope.kind_field] = route.kind
    envelope[route.envelope.id_field] = key
    envelope[route.envelope.body_field] = record
    return envelope


def _default_read_token(path: str) -> str | None:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _default_post(url: str, data: bytes, headers: Mapping[str, str]) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S, context=tls_context()) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except urllib.error.URLError as exc:
        # A connection error — DNS failure, refused connection, timeout.
        # Raised, not returned, so the caller's retry branch is the only
        # place that reads it, the same way a bad status code never is.
        raise OSError(str(exc.reason)) from exc


STAMP_COLUMNS = ("episode_id", "asset_id", "component", "fault_code")


def episode_stamps(declarations: Any, record: Any) -> dict[str, str | None]:
    """The four episode columns for one record, read through the kind's
    declared pointers. A kind with no declarations, no `episode` block, no
    `episode_id` pointer, or a pointer that does not resolve to a non-empty
    string gives NULL (None) for that column: never a guess, never a reason
    to refuse a delivery."""
    out: dict[str, str | None] = {c: None for c in STAMP_COLUMNS}
    if declarations is None or not isinstance(record, Mapping):
        return out

    def read(ptr: str | None) -> str | None:
        if not ptr:
            return None
        try:
            value = pointer.get(record, ptr, None)
        except pointer.PointerError:
            return None
        return value if isinstance(value, str) and value else None

    out["episode_id"] = read(getattr(declarations, "episode_id", None))
    episode = getattr(declarations, "episode", None)
    if episode is not None:
        out["asset_id"] = read(episode.asset)
        out["component"] = read(episode.component)
        out["fault_code"] = read(episode.fault_code)
    return out


class DeliveredStore:
    """Synchronous cover over `egress_delivered_events`, for a process that
    is otherwise plain blocking code (see the module docstring on why
    `_deliver`'s retry is a loop, not a second poll): one event loop and
    one connection, opened lazily and held across calls rather than
    reconnected every time, because this store sits in front of every send
    a dedupe route makes. A call that fails drops the connection so the
    next call reconnects rather than retrying over one already dead;
    `_deliver`'s own backoff loop is what makes that retry happen."""

    def __init__(self, dsn: str | None) -> None:
        self._dsn = dsn
        self._loop = asyncio.new_event_loop()
        self._conn = None

    def _call(self, body):
        async def _run():
            import asyncpg  # noqa: PLC0415
            if self._conn is None:
                self._conn = await asyncpg.connect(self._dsn)
            try:
                return await body(self._conn)
            except Exception:
                try:
                    await self._conn.close()
                except Exception:  # noqa: BLE001 — already failing; don't mask it
                    pass
                self._conn = None
                raise
        return self._loop.run_until_complete(_run())

    def lookup(self, route: str, event_id: str) -> Mapping[str, Any] | None:
        """The stored row for (route, event_id), or `None` if there isn't
        one. `_deliver` treats an exception here as `store_unavailable`."""
        async def _fetch(conn):
            return await conn.fetchrow(
                'SELECT "outcome", "case_id" FROM "egress_delivered_events"'
                ' WHERE "route" = $1 AND "event_id" = $2',
                route, event_id,
            )
        row = self._call(_fetch)
        return dict(row) if row is not None else None

    def upsert_held(
        self, *, route: str, event_id: str, topic: str | None, partition: int | None, offset: int | None,
        stamps: Mapping[str, str | None] | None = None,
    ) -> None:
        self._upsert(
            route=route, event_id=event_id, outcome="held", http_status=None, case_id=None,
            topic=topic, partition=partition, offset=offset, stamps=stamps,
        )

    def upsert_failed(
        self, *, route: str, event_id: str, topic: str | None, partition: int | None, offset: int | None,
        stamps: Mapping[str, str | None] | None = None,
    ) -> None:
        """Record that a record's retries were exhausted AND its `held`
        write failed. A `delivered` row is never downgraded to this (see
        `_upsert`)."""
        self._upsert(
            route=route, event_id=event_id, outcome="failed", http_status=None, case_id=None,
            topic=topic, partition=partition, offset=offset, stamps=stamps,
        )

    def upsert_delivered(
        self, *, route: str, event_id: str, http_status: int, case_id: str | None,
        topic: str | None, partition: int | None, offset: int | None,
        stamps: Mapping[str, str | None] | None = None,
    ) -> None:
        self._upsert(
            route=route, event_id=event_id, outcome="delivered", http_status=http_status, case_id=case_id,
            topic=topic, partition=partition, offset=offset, stamps=stamps,
        )

    def record_resend(
        self, route: str, event_id: str, http_status: int, case_id: str | None,
        stamps: Mapping[str, str | None] | None = None,
    ) -> None:
        """An operator re-send reached the destination: update the row this
        side already holds. `first_recorded_at`, topic, partition and
        offset are left as they were. Never an INSERT -- a re-send only
        re-sends what was recorded -- so no matching row raises. A stamp
        that resolves to NULL never overwrites a stored value."""
        st = stamps or {}
        async def _exec(conn):
            result = await conn.execute(
                'UPDATE "egress_delivered_events" SET "outcome" = \'delivered\','
                ' "http_status" = $3, "case_id" = $4, "recorded_at" = now(),'
                ' "episode_id" = COALESCE($5, "episode_id"), "asset_id" = COALESCE($6, "asset_id"),'
                ' "component" = COALESCE($7, "component"), "fault_code" = COALESCE($8, "fault_code")'
                ' WHERE "route" = $1 AND "event_id" = $2',
                route, event_id, http_status, case_id,
                st.get("episode_id"), st.get("asset_id"), st.get("component"), st.get("fault_code"),
            )
            if str(result).rsplit(" ", 1)[-1] == "0":
                raise RuntimeError(f"no ledger row for route={route} event_id={event_id}")
        self._call(_exec)

    def _upsert(
        self, *, route: str, event_id: str, outcome: str, http_status: int | None, case_id: str | None,
        topic: str | None, partition: int | None, offset: int | None,
        stamps: Mapping[str, str | None] | None = None,
    ) -> None:
        st = stamps or {}
        # A 'delivered' row is never downgraded to 'held' or 'failed': the caller's own
        # ordering already guarantees this (a 'delivered' row short-circuits
        # as `duplicate` before the held branch is ever reached), and the
        # WHERE guard below holds the same line durably, at the one place
        # that actually writes the row.
        async def _exec(conn):
            await conn.execute(
                """
                INSERT INTO "egress_delivered_events" (
                    "route", "event_id", "outcome", "http_status", "case_id",
                    "topic", "partition", "kafka_offset", "first_recorded_at", "recorded_at",
                    "episode_id", "asset_id", "component", "fault_code")
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, now(), now(), $9, $10, $11, $12)
                ON CONFLICT ("route", "event_id") DO UPDATE SET
                    "outcome" = excluded."outcome",
                    "http_status" = excluded."http_status",
                    "case_id" = excluded."case_id",
                    "topic" = excluded."topic",
                    "partition" = excluded."partition",
                    "kafka_offset" = excluded."kafka_offset",
                    "recorded_at" = excluded."recorded_at",
                    "episode_id" = COALESCE(excluded."episode_id", "egress_delivered_events"."episode_id"),
                    "asset_id" = COALESCE(excluded."asset_id", "egress_delivered_events"."asset_id"),
                    "component" = COALESCE(excluded."component", "egress_delivered_events"."component"),
                    "fault_code" = COALESCE(excluded."fault_code", "egress_delivered_events"."fault_code")
                WHERE "egress_delivered_events"."outcome" != 'delivered' OR excluded."outcome" = 'delivered'
                """,
                route, event_id, outcome, http_status, case_id, topic, partition, offset,
                st.get("episode_id"), st.get("asset_id"), st.get("component"), st.get("fault_code"),
            )
        self._call(_exec)


def _expected_case_id(route: ForwardRoute, record: Any, event_id: str | None) -> Any:
    """The case id the destination should return: the record's `case_field`
    when the route declares one, otherwise the event id."""
    if route.case_field is not None and isinstance(record, Mapping):
        return record.get(route.case_field)
    return event_id


def _case_id_from_body(resp_body: bytes) -> str | None:
    """The case_id a 2xx response body carries, or `None`. The door's
    documented rule: the case key is the record's `case_field` when the
    route declares one (one case per episode), otherwise its event_id,
    carried at workflow.case_id; a top-level case_id is the older shape. Nothing else
    of the body is read."""
    try:
        parsed_body = json.loads(resp_body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(parsed_body, Mapping):
        return None
    workflow = parsed_body.get("workflow")
    for candidate in (
        workflow.get("case_id") if isinstance(workflow, Mapping) else None,
        parsed_body.get("case_id"),
    ):
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


def _log_outcome(
    name: str, key: str | None, kind: str | None, status: int | None, outcome: str,
    *, case_id: Any = _NO_CASE_ID, case_id_mismatch: bool = False,
) -> None:
    payload: dict[str, Any] = {"forward": name, "key": key, "kind": kind, "status": status, "outcome": outcome}
    if case_id is not _NO_CASE_ID:
        payload["case_id"] = case_id
    if case_id_mismatch:
        payload["case_id_mismatch"] = True
    log.info(json.dumps(payload))


def _bump(counts: dict[str, int], outcome: str) -> None:
    counts[outcome] = counts.get(outcome, 0) + 1


class InFlight:
    """Which partition's record is being delivered right now, and whether it
    has been revoked since. `on_revoke` is the callback handed to
    `consumer.subscribe`; it runs inside `poll`, which is only ever called
    from a backoff wait or from `run_once`'s own poll."""

    def __init__(self) -> None:
        self.current: tuple[str, int] | None = None
        self.revoked = False

    def begin(self, topic: str, partition: int) -> None:
        self.current, self.revoked = (topic, partition), False

    def end(self) -> None:
        self.current, self.revoked = None, False

    def on_revoke(self, _consumer, partitions) -> None:
        if self.current is not None and any((p.topic, p.partition) == self.current for p in partitions):
            self.revoked = True


class _Abandoned(Exception):
    """The in-flight partition was revoked during a backoff wait."""


class _Exhausted(Exception):
    """The record has been retrying longer than the retry budget."""

    def __init__(self, after_delivery: bool) -> None:
        super().__init__("retry budget exhausted")
        self.after_delivery = after_delivery


def _make_wait(
    consumer, flight: InFlight, sleep: Callable[[float], None], clock: Callable[[], float],
) -> Callable[[float], bool]:
    """The backoff wait `_deliver` uses in place of a bare sleep. Returns
    True once `delay` seconds have been waited out, False if the in-flight
    partition was revoked meanwhile. See the module docstring."""
    from confluent_kafka import TopicPartition  # noqa: PLC0415 — kept off module import

    def wait(delay: float) -> bool:
        paused: dict[tuple[str, int], Any] = {}
        for tp in consumer.assignment():
            paused[(tp.topic, tp.partition)] = tp
        if paused:
            consumer.pause(list(paused.values()))
        try:
            remaining = delay
            while remaining > 0:
                slice_s = min(remaining, WAIT_SLICE_S)
                started = clock()
                msg = consumer.poll(slice_s)
                if msg is not None and msg.error() is None:
                    # Not ours to process while a record is in flight: hand it
                    # back and keep its partition quiet like the others.
                    tp = TopicPartition(msg.topic(), msg.partition(), msg.offset())
                    try:
                        consumer.seek(tp)
                        consumer.pause([tp])
                        paused[(msg.topic(), msg.partition())] = tp
                    except Exception as exc:  # noqa: BLE001
                        log.warning("could not hand back %s[%s]@%s during a wait: %s",
                                    msg.topic(), msg.partition(), msg.offset(), exc)
                elif msg is not None:
                    log.warning("consumer error during wait: %s", msg.error())
                if flight.revoked:
                    return False
                # A poll that returned early (a message, an error) did not
                # use up its slice; make the slice real so a hot partition
                # cannot turn the wait into a busy loop.
                idle = slice_s - (clock() - started)
                if idle > 0.001:
                    sleep(idle)
                remaining -= slice_s
            return not flight.revoked
        finally:
            _resume(consumer, paused)

    return wait


def _resume(consumer, paused: Mapping[tuple[str, int], Any]) -> None:
    """Resume what a wait paused, minus anything no longer assigned (pausing
    or resuming an unassigned partition raises)."""
    try:
        assigned = {(tp.topic, tp.partition) for tp in consumer.assignment()}
        back = [tp for k, tp in paused.items() if k in assigned]
        if back:
            consumer.resume(back)
    except Exception as exc:  # noqa: BLE001 — a failed resume must not mask the outcome
        log.warning("could not resume partitions after a wait: %s", exc)


_COMMIT_NONFATAL = ("UNKNOWN_MEMBER_ID", "ILLEGAL_GENERATION", "REBALANCE_IN_PROGRESS")


def _commit(consumer, msg, counts: dict[str, int]) -> None:
    """Commit `msg`; a commit refused because this member was evicted or the
    group is rebalancing is not fatal — the record replays after re-join and
    the delivered-events table makes that a no-op. Anything else raises."""
    from confluent_kafka import KafkaError, KafkaException  # noqa: PLC0415

    try:
        consumer.commit(msg, asynchronous=False)
    except KafkaException as exc:
        err = exc.args[0] if exc.args else None
        code = err.code() if hasattr(err, "code") else None
        if code in {getattr(KafkaError, name) for name in _COMMIT_NONFATAL}:
            _bump(counts, "commit_failed")
            log.warning("commit_failed topic=%s partition=%s offset=%s: %s",
                        msg.topic(), msg.partition(), msg.offset(), exc)
            return
        raise


def _deliver(
    route: ForwardRoute,
    key: str | None,
    record: Mapping[str, Any],
    *,
    post: Callable[[str, bytes, Mapping[str, str]], tuple[int, bytes]],
    wait: Callable[[float], bool],
    read_token: Callable[[str], str | None],
    counts: dict[str, int],
    log_outcome: Callable[..., None],
    store: DeliveredStore | None = None,
    topic: str | None = None,
    partition: int | None = None,
    offset: int | None = None,
    clock: Callable[[], float] = time.monotonic,
    retry_max_s: float = RETRY_MAX_S,
    declarations: Mapping[str, Any] | None = None,
) -> str | None:
    """Deliver one record to one route. Returns `"abandoned"` (the partition
    was revoked mid-wait: do not commit), `"exhausted"` (the retry budget
    ran out: recorded `held` -- or `failed` if that write fails -- and given
    up on, commit) or `None` (a terminal
    outcome was reached, commit). See `_deliver_inner`.
    """
    try:
        _deliver_inner(
            route, key, record, post=post, wait=wait, read_token=read_token, counts=counts,
            log_outcome=log_outcome, store=store, topic=topic, partition=partition, offset=offset,
            clock=clock, retry_max_s=retry_max_s, declarations=declarations,
        )
    except _Abandoned:
        _bump(counts, "abandoned")
        log.warning("abandoned route=%s key=%s topic=%s partition=%s offset=%s: partition revoked mid-retry",
                    route.name, key, topic, partition, offset)
        log_outcome(route.name, key, route.kind, None, "abandoned")
        return "abandoned"
    except _Exhausted as exc:
        event_id = record.get(route.dedupe_field) if route.dedupe_field is not None else None
        _bump(counts, "exhausted")
        log.error("exhausted route=%s key=%s event_id=%s topic=%s partition=%s offset=%s: gave up after %ss%s",
                  route.name, key, event_id, topic, partition, offset, retry_max_s,
                  " (the destination had already accepted it)" if exc.after_delivery else "")
        log_outcome(route.name, key, route.kind, None, "exhausted")
        if route.dedupe_field is not None and not exc.after_delivery:
            stamps = episode_stamps((declarations or {}).get(declarations_name(route)), record)
            try:
                store.upsert_held(route=route.name, event_id=event_id, topic=topic, partition=partition,
                                  offset=offset, stamps=stamps)
            except Exception as store_exc:  # noqa: BLE001
                log.error("exhausted record NOT recorded held (route=%s event_id=%s): %s",
                          route.name, event_id, store_exc)
                try:
                    store.upsert_failed(route=route.name, event_id=event_id, topic=topic,
                                        partition=partition, offset=offset, stamps=stamps)
                except Exception as failed_exc:  # noqa: BLE001
                    _bump(counts, "undelivered_declared")
                    log.error("declared-undelivered route=%s key=%s event_id=%s topic=%s partition=%s offset=%s: %s",
                              route.name, key, event_id, topic, partition, offset, failed_exc)
                else:
                    _bump(counts, "failed_recorded")
                    log.error("exhausted record recorded failed (route=%s event_id=%s)", route.name, event_id)
                    log_outcome(route.name, key, route.kind, None, "failed")
        return "exhausted"
    return None


def _deliver_inner(
    route: ForwardRoute,
    key: str | None,
    record: Mapping[str, Any],
    *,
    post: Callable[[str, bytes, Mapping[str, str]], tuple[int, bytes]],
    wait: Callable[[float], bool],
    read_token: Callable[[str], str | None],
    counts: dict[str, int],
    log_outcome: Callable[..., None],
    store: DeliveredStore | None,
    topic: str | None,
    partition: int | None,
    offset: int | None,
    clock: Callable[[], float],
    retry_max_s: float,
    declarations: Mapping[str, Any] | None = None,
) -> None:
    """Deliver one record to one route, blocking and retrying with backoff
    until a terminal outcome (held, duplicate, no_event_id, delivered or
    rejected) is reached, or raising `_Abandoned` / `_Exhausted`. See the
    module docstring on why this is a loop here rather than a second poll.

    `store` is only ever touched when `route.dedupe_field` is set — a route
    without it is unchanged from before either field existed. `topic`/
    `partition`/`offset` are the sink message's own position, carried
    through only so a dedupe route's stored row can record them.
    """
    stamps = episode_stamps((declarations or {}).get(declarations_name(route)), record)
    event_id: str | None = None
    if route.dedupe_field is not None:
        raw_event_id = record.get(route.dedupe_field)
        if not isinstance(raw_event_id, str) or not raw_event_id:
            _bump(counts, "no_event_id")
            log_outcome(route.name, key, route.kind, None, "no_event_id")
            return
        event_id = raw_event_id

    delay = INITIAL_BACKOFF_S
    first_attempt = clock()
    delivered_to_destination = False

    def backoff() -> None:
        nonlocal delay
        if clock() - first_attempt > retry_max_s:
            raise _Exhausted(after_delivery=delivered_to_destination)
        if not wait(delay):
            raise _Abandoned()
        delay = min(delay * 2, MAX_BACKOFF_S)

    while True:
        if route.dedupe_field is not None:
            try:
                existing = store.lookup(route.name, event_id)
            except Exception as exc:  # noqa: BLE001 — any store failure here
                log.warning("delivered-events store unavailable (route=%s): %s", route.name, exc)
                _bump(counts, "store_unavailable")
                log_outcome(route.name, key, route.kind, None, "store_unavailable")
                backoff()
                continue
            if existing is not None and existing.get("outcome") == "delivered":
                _bump(counts, "duplicate")
                log_outcome(route.name, key, route.kind, None, "duplicate", case_id=existing.get("case_id"))
                return

        if route.held:
            if route.dedupe_field is not None:
                try:
                    store.upsert_held(route=route.name, event_id=event_id, topic=topic, partition=partition,
                                      offset=offset, stamps=stamps)
                except Exception as exc:  # noqa: BLE001 — any store failure here
                    log.warning("delivered-events store unavailable (route=%s): %s", route.name, exc)
                    _bump(counts, "store_unavailable")
                    log_outcome(route.name, key, route.kind, None, "store_unavailable")
                    backoff()
                    continue
            _bump(counts, "held")
            log_outcome(route.name, key, route.kind, None, "held")
            return

        token: str | None = None
        if route.token_file:
            token = read_token(route.token_file)
            if token is None:
                _bump(counts, "no_credential")
                log_outcome(route.name, key, route.kind, None, "no_credential")
                backoff()
                continue
        elif route.auth is not None:
            token = route.auth.token()
            if token is None:
                # Same no_credential path a missing token_file takes --
                # an unavailable destination credential is the same
                # operational event regardless of which source it came from.
                _bump(counts, "no_credential")
                log_outcome(route.name, key, route.kind, None, "no_credential")
                backoff()
                continue

        body = json.dumps(build_envelope(route, key, record), separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            status, resp_body = post(route.url, body, headers)
        except OSError as exc:
            log.warning("connection error forwarding to %s (route=%s): %s", route.url, route.name, exc)
            _bump(counts, "retried")
            log_outcome(route.name, key, route.kind, None, "retried")
            backoff()
            continue

        if 200 <= status < 300:
            delivered_to_destination = True
            case_id = _case_id_from_body(resp_body)
            # Never log the rest of the body -- only the case_id it carried.
            expected_case_id = _expected_case_id(route, record, event_id)
            case_id_mismatch = (
                event_id is not None and case_id is not None and case_id != expected_case_id)
            if case_id_mismatch:
                _bump(counts, "case_id_mismatch")
                log.warning("case_id_mismatch route=%s key=%s event_id=%s case_id=%s expected=%s",
                            route.name, key, event_id, case_id, expected_case_id)
            elif case_id is None:
                _bump(counts, "case_id_missing")

            if route.dedupe_field is not None:
                while True:
                    try:
                        store.upsert_delivered(
                            route=route.name, event_id=event_id, http_status=status, case_id=case_id,
                            topic=topic, partition=partition, offset=offset, stamps=stamps,
                        )
                        break
                    except Exception as exc:  # noqa: BLE001 — any store failure here
                        # Retry THE WRITE, never the POST: the destination
                        # already accepted this record.
                        log.warning("delivered-events store unavailable (route=%s): %s", route.name, exc)
                        _bump(counts, "store_unavailable")
                        log_outcome(route.name, key, route.kind, None, "store_unavailable")
                        backoff()

            _bump(counts, "delivered")
            if case_id_mismatch:
                log_outcome(route.name, key, route.kind, status, "delivered",
                            case_id=case_id, case_id_mismatch=True)
            else:
                log_outcome(route.name, key, route.kind, status, "delivered", case_id=case_id)
            return

        if status in (408, 429) or status >= 500:
            _bump(counts, "retried")
            log_outcome(route.name, key, route.kind, status, "retried")
            backoff()
            continue

        # Another 4xx: a destination refusing a record is a decision, not
        # an outage. Logged and counted, never retried.
        log.warning(
            "rejected by %s (route=%s): status=%s body=%r",
            route.url, route.name, status, resp_body[:REJECTED_BODY_LOG_BYTES],
        )
        _bump(counts, "rejected")
        log_outcome(route.name, key, route.kind, status, "rejected")
        return


def run_once(
    consumer,
    *,
    routes_by_topic: Mapping[str, list[ForwardRoute]],
    decode: Callable[[bytes], Mapping[str, Any]],
    post: Callable[[str, bytes, Mapping[str, str]], tuple[int, bytes]],
    sleep: Callable[[float], None],
    poll_timeout: float,
    counts: dict[str, int],
    read_token: Callable[[str], str | None] = _default_read_token,
    log_outcome: Callable[..., None] = _log_outcome,
    store: DeliveredStore | None = None,
    flight: InFlight | None = None,
    clock: Callable[[], float] = time.monotonic,
    retry_max_s: float = RETRY_MAX_S,
    declarations: Mapping[str, Any] | None = None,
) -> bool:
    """Poll once. Decode once; hand the record to every configured entry
    whose sink topic matches, each delivered (and retried) in turn; commit
    once, after every matching entry has reached a terminal outcome.

    `store` is passed straight through to `_deliver`, which only ever
    touches it for a route that sets `dedupe_field`. `sleep`/`clock` are the
    injectable time sources of the backoff wait (see the module docstring);
    `flight` is the `InFlight` whose `on_revoke` the caller subscribed with.
    A revoked in-flight partition abandons the record and skips the commit.

    Returns `True` when a message was processed, `False` on an empty poll
    (a consumer error counts as empty), the same contract `routes.run_once`
    gives its caller.
    """
    msg = consumer.poll(poll_timeout)
    if msg is None:
        return False
    if msg.error():
        log.warning("consumer error: %s", msg.error())
        return False

    key = msg.key().decode("utf-8", "replace") if msg.key() else None
    matching = routes_by_topic.get(msg.topic(), [])

    try:
        record = decode(msg.value())
    except Exception as exc:  # noqa: BLE001
        # Per-entry, the same way routes.run_once logs an undecodable
        # record against every matching route: the record was never
        # forwarded by any of them, but each still gets its own line.
        for route in matching:
            log.warning("undecodable message for route=%s: %s", route.name, exc)
            _bump(counts, "undecodable")
            log_outcome(route.name, key, route.kind, None, "undecodable")
    else:
        if flight is None:
            flight = InFlight()
        wait = _make_wait(consumer, flight, sleep, clock)
        flight.begin(msg.topic(), msg.partition())
        try:
            for route in matching:
                outcome = _deliver(
                    route, key, record, post=post, wait=wait,
                    read_token=read_token, counts=counts, log_outcome=log_outcome,
                    store=store, topic=msg.topic(), partition=msg.partition(), offset=msg.offset(),
                    clock=clock, retry_max_s=retry_max_s, declarations=declarations,
                )
                if outcome == "abandoned":
                    return True  # not committed: the next owner replays it
        finally:
            flight.end()

    _commit(consumer, msg, counts)
    return True


def log_counters(counts: Mapping[str, int]) -> None:
    log.info("forwarder counters %s", json.dumps(dict(counts), sort_keys=True))


# --- process wiring ----------------------------------------------------------

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s [forwarder] %(message)s",
    stream=sys.stdout,
)

_running = True


def _stop(signum, _frame):
    global _running
    log.info("signal %s — draining and stopping", signum)
    _running = False


def _decode(payload: bytes) -> dict:
    return json.loads(payload.decode("utf-8"))


AUDIT_PATH = os.getenv("OPENDDIL_FORWARD_AUDIT_PATH", "/proc/1/fd/1")
_BAD_RECORD = object()  # the record file did not parse as JSON


def _default_audit(payload: Mapping[str, Any]) -> None:
    """One audit line to this process's stdout AND appended to the
    container's main log, so it shows in `kubectl logs`. Raises `OSError`
    if the container log cannot be written (the line still reaches stdout)."""
    line = json.dumps(payload)
    print(line, flush=True)
    with open(AUDIT_PATH, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def resend_once(
    routes: Mapping[str, ForwardRoute],
    *,
    route_name: str,
    event_id: str,
    reason: str,
    key: str | None,
    record: Any,
    post: Callable[[str, bytes, Mapping[str, str]], tuple[int, bytes]],
    store: DeliveredStore | None,
    read_token: Callable[[str], str | None],
    audit: Callable[[Mapping[str, Any]], None],
    declarations: Mapping[str, Any] | None = None,
) -> int:
    """Send one recorded event to one route again, on an operator's say-so.
    Returns the exit code: 0 sent and recorded, 1 the send failed, 2 refused
    before sending, 3 the destination has it but the ledger update failed.
    Exactly one POST attempt; no retry. See the module docstring."""
    route = routes.get(route_name)
    state: dict[str, Any] = {"prior_outcome": None, "prior_case_id": None}

    def line(outcome: str, status: int | None = None, **extra: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "forward": route_name, "action": "operator_resend", "event_id": event_id, "key": key,
            "kind": route.kind if route is not None else None, "status": status, "outcome": outcome,
            "reason": reason, "prior_outcome": state["prior_outcome"], "prior_case_id": state["prior_case_id"],
        }
        payload.update(extra)
        return payload

    def refuse(name: str) -> int:
        payload = line("operator_resend_refused", refusal=name)
        try:
            audit(payload)
        except OSError:
            print(json.dumps(payload), file=sys.stderr, flush=True)
        return 2

    def finish(code: int, payload: Mapping[str, Any]) -> int:
        try:
            audit(payload)
        except OSError as exc:
            print(f"ERROR: operator re-send audit line not written ({exc}): {json.dumps(payload)}",
                  file=sys.stderr, flush=True)
        return code

    if route is None:
        return refuse("route_not_in_config")
    if route.dedupe_field is None:
        return refuse("route_has_no_dedupe_field")
    if route.held:
        return refuse("route_is_held")
    if not isinstance(record, Mapping) or record.get(route.dedupe_field) != event_id:
        return refuse("record_not_an_object_or_event_id_mismatch")
    if not isinstance(reason, str) or not reason.strip():
        return refuse("reason_empty")
    if store is None:
        return refuse("ledger_unavailable")
    try:
        existing = store.lookup(route.name, event_id)
    except Exception as exc:  # noqa: BLE001 — any store failure here
        print(f"ERROR: ledger lookup failed: {exc}", file=sys.stderr, flush=True)
        return refuse("ledger_unavailable")
    if existing is None:
        return refuse("no_ledger_row")
    state["prior_outcome"] = existing.get("outcome")
    state["prior_case_id"] = existing.get("case_id")

    # Logged first or it does not happen.
    try:
        audit(line("operator_resend_requested"))
    except OSError as exc:
        print(f"ERROR: operator re-send audit line not written, nothing sent: {exc}",
              file=sys.stderr, flush=True)
        return refuse("audit_unwritable")

    token: str | None = None
    if route.token_file:
        token = read_token(route.token_file)
    elif route.auth is not None:
        token = route.auth.token()
    if (route.token_file or route.auth is not None) and token is None:
        return finish(1, line("operator_resend_failed", None, detail="no_credential"))

    body = json.dumps(build_envelope(route, key, record), separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        status, resp_body = post(route.url, body, headers)
    except OSError:
        return finish(1, line("operator_resend_failed", None))
    if not 200 <= status < 300:
        return finish(1, line("operator_resend_failed", status))

    case_id = _case_id_from_body(resp_body)
    extra: dict[str, Any] = {"case_id": case_id}
    if case_id is not None and case_id != _expected_case_id(route, record, event_id):
        extra["case_id_mismatch"] = True
    try:
        store.record_resend(route.name, event_id, status, case_id,
                           stamps=episode_stamps((declarations or {}).get(declarations_name(route)), record))
    except Exception:  # noqa: BLE001 — the destination HAS it; say so
        return finish(3, line("operator_resend_unrecorded", status, **extra))
    return finish(0, line("operator_resend", status, **extra))


KINDS_DIR = Path(os.getenv(
    "OPENDDIL_EGRESS_KINDS_DIR", str(Path(__file__).parent / "kind-schemas")))


def _load_declarations() -> dict[str, Any]:
    """The kinds' `x-openddil` declarations, for the episode stamps. A
    missing or unreadable directory gives no declarations (every stamp
    NULL): the stamps are a convenience for readers of the ledger and never
    a reason to stop delivering."""
    try:
        from kinds import load_declarations  # noqa: PLC0415
        return load_declarations(KINDS_DIR) if KINDS_DIR.is_dir() else {}
    except Exception as exc:  # noqa: BLE001
        log.warning("kind declarations not loaded; episode stamps will be NULL: %s", exc)
        return {}


def resend_main(argv: list[str]) -> int:
    import argparse  # noqa: PLC0415

    ap = argparse.ArgumentParser(
        prog="forwarder.py resend",
        description="Send one already-recorded event to one route again, as a logged action.")
    ap.add_argument("--route", required=True)
    ap.add_argument("--event-id", required=True)
    ap.add_argument("--reason", required=True)
    ap.add_argument("--key")
    ap.add_argument("--record-file", required=True, help="decoded record JSON; '-' reads stdin")
    args = ap.parse_args(argv)

    if not CONFIG_PATH:
        print("FATAL: OPENDDIL_FORWARD_CONFIG is not set", file=sys.stderr)
        return 2
    try:
        routes = {r.name: r for r in load_forward_config(CONFIG_PATH)}
    except Exception as exc:  # noqa: BLE001
        print(f"FATAL: forward config failed to load: {exc}", file=sys.stderr)
        return 2

    try:
        raw = sys.stdin.read() if args.record_file == "-" else Path(args.record_file).read_text(encoding="utf-8")
        record: Any = json.loads(raw)
    except (OSError, ValueError):
        record = _BAD_RECORD

    declarations = _load_declarations()
    warn_unstamped_routes(routes.values(), declarations, log)
    return resend_once(
        routes, route_name=args.route, event_id=args.event_id, reason=args.reason, key=args.key,
        record=record, post=_default_post, store=DeliveredStore(store_dsn_from_env()),
        read_token=_default_read_token, audit=_default_audit,
        declarations=declarations,
    )


def main() -> int:
    if sys.argv[1:2] == ["resend"]:
        return resend_main(sys.argv[2:])

    from confluent_kafka import Consumer  # noqa: PLC0415

    if not CONFIG_PATH:
        log.error("FATAL: OPENDDIL_FORWARD_CONFIG is not set")
        return 2

    if RETRY_MAX_S <= 0:
        log.error("FATAL: OPENDDIL_FORWARD_RETRY_MAX_S must be > 0 (got %s); unbounded retry is not an option",
                  RETRY_MAX_S)
        return 2

    try:
        routes = load_forward_config(CONFIG_PATH)
    except Exception as exc:  # noqa: BLE001 — a bad config must not start the forwarder
        log.error("FATAL: forward config failed to load: %s", exc)
        return 2

    routes_by_topic: dict[str, list[ForwardRoute]] = {}
    for route in routes:
        routes_by_topic.setdefault(route.sink_topic, []).append(route)

    # R6b: every sink topic this process consumes must exist first, and —
    # when any route sets dedupe_field — so must egress_delivered_events.
    if routes_by_topic:
        from confluent_kafka.admin import AdminClient  # noqa: PLC0415
        require_topics(
            AdminClient({"bootstrap.servers": BROKERS}), sorted(routes_by_topic))
        if any(route.dedupe_field is not None for route in routes):
            asyncio.run(require_tables(store_dsn_from_env(), ["egress_delivered_events"]))

    declarations = _load_declarations()
    warn_unstamped_routes(routes, declarations, log)
    store = DeliveredStore(store_dsn_from_env()) if any(route.dedupe_field is not None for route in routes) else None

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    consumer_conf: dict[str, Any] = {
        "bootstrap.servers": BROKERS,
        "group.id": GROUP,
        "auto.offset.reset": "earliest",
        "enable.auto.commit": False,
    }
    if MAX_POLL_INTERVAL_MS:
        consumer_conf["max.poll.interval.ms"] = int(MAX_POLL_INTERVAL_MS)
    if SESSION_TIMEOUT_MS:
        consumer_conf["session.timeout.ms"] = int(SESSION_TIMEOUT_MS)
    consumer = Consumer(consumer_conf)
    flight = InFlight()
    consumer.subscribe(sorted(routes_by_topic), on_revoke=flight.on_revoke)

    counts: dict[str, int] = {}
    last_counter_log = time.monotonic()
    try:
        while _running:
            run_once(
                consumer, routes_by_topic=routes_by_topic, decode=_decode,
                post=_default_post, sleep=time.sleep, poll_timeout=POLL_TIMEOUT,
                counts=counts, store=store, flight=flight, declarations=declarations,
            )
            now = time.monotonic()
            if now - last_counter_log >= COUNTER_LOG_INTERVAL_S:
                log_counters(counts)
                last_counter_log = now
    finally:
        log_counters(counts)
        consumer.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
