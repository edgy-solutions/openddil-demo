"""handoff.py -- the one-way hand-off process (ADR-0061 Decision 5; spec
pieces 2 and 3). The last hop for one-way routes, as forwarder.py is for HTTP
routes.

It consumes each one-way route's `sink_topic` (what the gate admitted) and
produces every record, byte for byte, to the route's `handoff_topic`; then it
produces the route's manifests (manifest.py). It makes no call to any
destination, reads nothing from `handoff_topic`, and has no HTTP import of its
own. `handed_off` means exactly one thing: our own broker acknowledged the
write. It says nothing about the far side.

Per message: decode once; read the record's key through the kind's
declarations; read its label through `gate.extract_label_at` (the gate's own
reader and cleaning); compile its lk1 key; assign a per-route `seq` (or reuse
the one a replay of the same source position already has); produce; on the
broker's acknowledgement write the `handed_off` ledger row and set
`handed_off_at`; commit the offset (spec correction C2.2: right after the
`handed_off` row, not after any manifest -- a restart recovers every open
batch and every unsent manifest from the tables). A write that fails before
the hand-off is retried in place with the forwarder's backoff
(`forwarder._make_wait`, which keeps the consumer's membership alive) until
`OPENDDIL_HANDOFF_RETRY_MAX_S`; the record is then recorded `held` and
committed. A `held` record has no resend path in this increment.

Manifests (piece 3): one open batch per (route, label_key); a batch closes at
`manifest_every_records` entries or `manifest_every_s` seconds after its first
entry's hand-off; an idle route gets a heartbeat. Closing is one transaction
(read the last manifest, select the rows, build and gate-decide the body,
insert it `pending` or `refused`, set `manifest_seq` on the rows), then
produce, then `sent`. On start every `pending` manifest is produced first, in
seq order, byte for byte from its stored body. Every manifest is decided by an
`EgressGate` built with kind `EgressManifest`, `one_way=True`.

DEPARTURES from the spec, kept here so the code names them:
  * The label key's policy id. Until the label chain stamps a key at ingest
    (spec C4.3, open point 8), `label_key` is
    `lk1.compile_lk1(route.declared_label["policy"], originator_nation,
    releasable_to)`: the key's policy is the ROUTE'S declared policy, not the
    record's. A record whose label gives no key (no originator, or a nation
    that is not three capitals) is never handed off; it is recorded `held`.
  * Labels are always in the gate's shape `{originator_nation, releasable_to}`
    (releasable_to sorted), for the record row, the manifest and the heartbeat.
  * The ledger upsert guard also protects `handed_off`: see `LEDGER_GUARD`.
  * `kind_version` holds the kind schema's SHA-256 (`kind_sha256`).
  * This module imports shared helpers from forwarder.py (`InFlight`,
    `_make_wait`, `_commit`, the backoff constants, `episode_stamps`).
    forwarder.py itself imports urllib; nothing here calls it.
  * A heartbeat is not made while a batch is open (the batch's own timer
    produces the next manifest).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

sys.path.insert(0, str(Path(__file__).parent))

import delivery  # noqa: E402
import eligibility  # noqa: E402
import kinds  # noqa: E402
import manifest  # noqa: E402
import pointer  # noqa: E402
from canonical import canonical_bytes, sha256_hex  # noqa: E402
from forwarder import (  # noqa: E402
    INITIAL_BACKOFF_S, MAX_BACKOFF_S, DeliveredStore, InFlight, _commit, _make_wait,
    episode_stamps,
)
from gate import EgressGate, extract_label_at  # noqa: E402
from openddil_labels import lk1  # noqa: E402
from routes import Route  # noqa: E402

log = logging.getLogger("egress.handoff")

BROKERS = os.getenv("OPENDDIL_EGRESS_BROKERS", "redpanda-hq:19092")
GROUP = os.getenv("OPENDDIL_HANDOFF_GROUP", "egress-handoff")
POLL_TIMEOUT = float(os.getenv("OPENDDIL_EGRESS_POLL_TIMEOUT", "1.0"))
RETRY_MAX_S = float(os.getenv("OPENDDIL_HANDOFF_RETRY_MAX_S", "86400"))
REGISTRY_REFRESH_S = float(os.getenv("OPENDDIL_REGISTRY_REFRESH_S", "15"))
COUNTER_LOG_INTERVAL_S = 60.0
DEFAULT_SYSTEM_KINDS_DIR = Path(os.getenv(
    "OPENDDIL_EGRESS_SYSTEM_KINDS_DIR", str(Path(__file__).parent / "system-kinds")))
MANIFEST_KIND = "EgressManifest"
HANDOFF_TABLES = ["egress_delivered_events", "egress_oneway_records", "egress_manifests"]

# The ledger upsert's WHERE guard. The forwarder's guard keeps a `delivered`
# row from being replaced; this one also keeps a `handed_off` row from being
# replaced by `held` or `failed` (a replay that exhausts its retries must not
# downgrade a record the broker already acknowledged). Equal outcomes still
# update, so a replay refreshes `recorded_at`.
LEDGER_GUARD = (
    'WHERE "egress_delivered_events"."outcome" NOT IN (\'delivered\', \'handed_off\')'
    ' OR excluded."outcome" = "egress_delivered_events"."outcome"')

_running = True


class StartRefused(Exception):
    """A named start refusal. The message names the route (and the fact)."""


# --- the manifest schema, loaded from the image ----------------------------------

@dataclass(frozen=True)
class SystemKinds:
    schema: Mapping[str, Any]
    schemas: Mapping[str, Mapping]
    validator: Callable[[Mapping], str | None]
    declarations: Mapping[str, Any]
    eligible: Callable[[str], bool]
    kind_sha256: str


def load_system_kinds(directory: str | Path) -> SystemKinds:
    """The `EgressManifest` schema and its declarations, from the image's own
    directory (never the overlay's kinds directory: the far side checks
    manifests against fixed bytes)."""
    schemas = eligibility.load_raw_schemas(directory)
    schema = schemas.get(MANIFEST_KIND)
    if schema is None:
        raise StartRefused(f"{MANIFEST_KIND}.schema.json not found in {directory}")
    declarations = kinds.load_declarations(directory)
    if MANIFEST_KIND not in declarations:
        raise StartRefused(f"{MANIFEST_KIND} declares no x-openddil block")
    return SystemKinds(
        schema=schema, schemas=schemas, validator=kinds.validator_for(schema),
        declarations=declarations, eligible=eligibility.eligibility_for(schemas),
        kind_sha256=sha256_hex(schema))


def manifest_gate_args(system: SystemKinds) -> dict[str, Any]:
    """Keyword arguments that make an `EgressGate` a manifest gate."""
    return dict(
        kind=MANIFEST_KIND, kind_validator=system.validator,
        label_pointer=system.declarations[MANIFEST_KIND].label, one_way=True,
        eligible=system.eligible, key_pointer=system.declarations[MANIFEST_KIND].key)


# --- start checks ----------------------------------------------------------------

def partition_counts(admin: Any, topics: Sequence[str]) -> dict[str, int]:
    """Partition count per topic found in the broker's metadata (confluent_kafka's
    `TopicMetadata.partitions` is a dict, one entry per partition). A topic the
    broker does not list is absent from the result."""
    metadata = admin.list_topics(timeout=10.0)
    out: dict[str, int] = {}
    for topic in topics:
        entry = metadata.topics.get(topic)
        if entry is not None:
            out[topic] = len(entry.partitions)
    return out


def _dt(t: float) -> datetime:
    return datetime.fromtimestamp(t, timezone.utc)


def _iso(t: float) -> str:
    return _dt(t).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def check_start(
    routes: Sequence[Route], gates: Mapping[str, EgressGate], partitions: Mapping[str, int],
    *, now: float,
) -> None:
    """Refuse to start, naming the route, when: a route is not one-way; its
    handoff_topic does not have exactly one partition; its manifest gate
    trusts on_behalf_of; its destination's `accepts` lacks `EgressManifest`;
    or a trial heartbeat built from its `declared_label` is refused by that
    gate. The trial is decided and logged, never produced."""
    for route in routes:
        name = route.name
        if not route.one_way:
            raise StartRefused(f"route {name}: not a one-way route; the hand-off serves one-way routes only")
        count = partitions.get(route.handoff_topic)
        if count != 1:
            raise StartRefused(
                f"route {name}: handoff_topic {route.handoff_topic} has {count} partitions; it must have exactly 1")
        gate = gates[name]
        if gate.trust_on_behalf_of:
            raise StartRefused(
                f"route {name}: destination {route.destination} has trust_on_behalf_of true; "
                "a one-way route has no on_behalf_of to trust")
        if gate.kind != MANIFEST_KIND or not gate.one_way:
            raise StartRefused(f"route {name}: its manifest gate is not a one-way {MANIFEST_KIND} gate")
        if MANIFEST_KIND not in gate.accepts:
            raise StartRefused(
                f"route {name}: destination {route.destination} does not accept kind {MANIFEST_KIND}")
        trial = manifest.build_body(
            route=name, destination=route.destination, seq=1, prev_sha256=manifest.ZERO_SHA,
            emitted_at=_iso(now), rows=[], label=manifest.label_from_declared(route.declared_label),
            heartbeat=True)
        decision = replace(gate.decide(trial, key=trial["key"]), route=name)
        EgressGate.log(decision)
        if not decision.allowed:
            raise StartRefused(
                f"route {name}: a trial heartbeat from the route's declared label is refused "
                f"({decision.reason}); the route's declared label is one its destination may not hold")


# --- the ledger store ------------------------------------------------------------

_LEDGER_UPSERT = (
    'INSERT INTO "egress_delivered_events" ('
    '"route", "event_id", "outcome", "http_status", "case_id", "topic", "partition", "kafka_offset",'
    ' "first_recorded_at", "recorded_at", "episode_id", "asset_id", "component", "fault_code")'
    ' VALUES ($1, $2, $3, NULL, NULL, $4, $5, $6, $7, $7, $8, $9, $10, $11)'
    ' ON CONFLICT ("route", "event_id") DO UPDATE SET'
    ' "outcome" = excluded."outcome", "http_status" = excluded."http_status",'
    ' "case_id" = excluded."case_id", "topic" = excluded."topic",'
    ' "partition" = excluded."partition", "kafka_offset" = excluded."kafka_offset",'
    ' "recorded_at" = excluded."recorded_at",'
    ' "episode_id" = COALESCE(excluded."episode_id", "egress_delivered_events"."episode_id"),'
    ' "asset_id" = COALESCE(excluded."asset_id", "egress_delivered_events"."asset_id"),'
    ' "component" = COALESCE(excluded."component", "egress_delivered_events"."component"),'
    ' "fault_code" = COALESCE(excluded."fault_code", "egress_delivered_events"."fault_code") '
    + LEDGER_GUARD)


async def _upsert_ledger(conn, route, event_id, outcome, topic, partition, offset, stamps, now) -> None:
    st = stamps or {}
    await conn.execute(
        _LEDGER_UPSERT, route, event_id, outcome, topic, partition, offset, now,
        st.get("episode_id"), st.get("asset_id"), st.get("component"), st.get("fault_code"))


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, (str, bytes)) else value


class HandoffStore(DeliveredStore):
    """Synchronous cover over the hand-off's three tables, on the forwarder
    store's one-loop, one-connection `_call`. Every multi-statement method is
    one transaction, and takes a per-route advisory lock so the seq and the
    manifest chain have one writer even if two processes ever overlap."""

    def assign_record(self, route, key, kind, kind_version, label_key, label, sha256,
                      src_topic, src_partition, src_offset, now) -> int:
        async def _run(conn):
            async with conn.transaction():
                await conn.execute('SELECT pg_advisory_xact_lock(hashtext($1))', route)
                existing = await conn.fetchval(
                    'SELECT "seq" FROM "egress_oneway_records" WHERE "route" = $1 AND "src_topic" = $2'
                    ' AND "src_partition" = $3 AND "src_offset" = $4',
                    route, src_topic, src_partition, src_offset)
                if existing is not None:
                    return existing
                seq = await conn.fetchval(
                    'SELECT COALESCE(MAX("seq"), 0) + 1 FROM "egress_oneway_records" WHERE "route" = $1', route)
                await conn.execute(
                    'INSERT INTO "egress_oneway_records" ("route", "seq", "key", "kind", "kind_version",'
                    ' "label_key", "label", "sha256", "src_topic", "src_partition", "src_offset", "recorded_at")'
                    ' VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9, $10, $11, $12)',
                    route, seq, key, kind, kind_version, label_key, json.dumps(label), sha256,
                    src_topic, src_partition, src_offset, now)
                return seq
        return self._call(_run)

    def record_handed_off(self, route, seq, event_id, topic, partition, offset, stamps, now) -> None:
        async def _run(conn):
            async with conn.transaction():
                await _upsert_ledger(conn, route, event_id, "handed_off", topic, partition, offset, stamps, now)
                await conn.execute(
                    'UPDATE "egress_oneway_records" SET "handed_off_at" = $3'
                    ' WHERE "route" = $1 AND "seq" = $2 AND "handed_off_at" IS NULL', route, seq, now)
        self._call(_run)

    def record_held(self, route, event_id, topic, partition, offset, stamps, now) -> None:
        async def _run(conn):
            await _upsert_ledger(conn, route, event_id, "held", topic, partition, offset, stamps, now)
        self._call(_run)

    def open_batches(self, route) -> list[tuple[str, int, datetime]]:
        async def _run(conn):
            return await conn.fetch(
                'SELECT "label_key", count(*) AS n, min("handed_off_at") AS first_at'
                ' FROM "egress_oneway_records" WHERE "route" = $1 AND "handed_off_at" IS NOT NULL'
                ' AND "manifest_seq" IS NULL GROUP BY "label_key"', route)
        return [(r["label_key"], r["n"], r["first_at"]) for r in self._call(_run)]

    def close_batch(self, route, label_key, limit, builder, now):
        async def _run(conn):
            async with conn.transaction():
                await conn.execute('SELECT pg_advisory_xact_lock(hashtext($1))', route)
                last = await conn.fetchrow(
                    'SELECT "seq", "sha256" FROM "egress_manifests" WHERE "route" = $1'
                    ' ORDER BY "seq" DESC LIMIT 1', route)
                rows: list[dict[str, Any]] = []
                if label_key is not None:
                    fetched = await conn.fetch(
                        'SELECT "seq", "key", "kind", "kind_version", "label_key", "label", "sha256"'
                        ' FROM "egress_oneway_records" WHERE "route" = $1 AND "label_key" = $2'
                        ' AND "handed_off_at" IS NOT NULL AND "manifest_seq" IS NULL'
                        ' ORDER BY "seq" LIMIT $3', route, label_key, limit)
                    rows = [dict(r, label=_json(r["label"])) for r in fetched]
                    if not rows:
                        return None
                built = builder(
                    last["seq"] if last else 0, last["sha256"] if last else manifest.ZERO_SHA, rows)
                await conn.execute(
                    'INSERT INTO "egress_manifests" ("route", "seq", "sha256", "prev_sha256", "label_key",'
                    ' "heartbeat", "count", "body", "state", "created_at")'
                    ' VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10)',
                    route, built.seq, built.sha256, built.prev_sha256, built.label_key, built.heartbeat,
                    built.count, json.dumps(built.body), built.state, now)
                if rows:
                    await conn.execute(
                        'UPDATE "egress_oneway_records" SET "manifest_seq" = $3'
                        ' WHERE "route" = $1 AND "seq" = ANY($2::bigint[])',
                        route, [r["seq"] for r in rows], built.seq)
                return built
        return self._call(_run)

    def pending_manifests(self, route) -> list[dict[str, Any]]:
        async def _run(conn):
            return await conn.fetch(
                'SELECT "seq", "sha256", "prev_sha256", "label_key", "heartbeat", "count", "body", "state"'
                ' FROM "egress_manifests" WHERE "route" = $1 AND "state" = \'pending\' ORDER BY "seq"', route)
        return [dict(r, body=_json(r["body"])) for r in self._call(_run)]

    def mark_sent(self, route, seq, now) -> None:
        async def _run(conn):
            await conn.execute(
                'UPDATE "egress_manifests" SET "state" = \'sent\', "sent_at" = $3'
                ' WHERE "route" = $1 AND "seq" = $2 AND "state" = \'pending\'', route, seq, now)
        self._call(_run)

    def last_manifest_at(self, route) -> datetime | None:
        async def _run(conn):
            return await conn.fetchval(
                'SELECT max("created_at") FROM "egress_manifests" WHERE "route" = $1', route)
        return self._call(_run)


# --- the process -----------------------------------------------------------------

@dataclass(frozen=True)
class Built:
    """A manifest as the store records it."""

    seq: int
    sha256: str
    prev_sha256: str
    label_key: str | None
    heartbeat: bool
    count: int
    body: dict[str, Any]
    state: str


def _reason(exc: BaseException) -> str:
    return "produce_failed" if isinstance(exc, delivery.DeliveryFailed) else "store_unavailable"


def _decode(payload: bytes) -> dict:
    record = json.loads(payload.decode("utf-8"))
    if not isinstance(record, dict):
        raise ValueError("not a JSON object")
    return record


class Handoff:
    """The hand-off for a set of one-way routes. Consumer, producer, store and
    clock are injected, as forwarder.py injects its own, so tests run on fakes.
    `clock` returns epoch seconds; the store is handed `datetime`s."""

    def __init__(
        self, routes: Sequence[Route], *, consumer, producer, store,
        declarations: Mapping[str, Any], kind_digests: Mapping[str, str],
        manifest_gates: dict[str, EgressGate], clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep, poll_timeout: float = POLL_TIMEOUT,
        retry_max_s: float = RETRY_MAX_S,
    ) -> None:
        if retry_max_s <= 0:
            raise ValueError(f"retry_max_s must be > 0 (got {retry_max_s}); unbounded retry is not an option")
        for route in routes:
            if route.kind not in declarations or route.kind not in kind_digests:
                raise StartRefused(f"route {route.name}: no declarations or schema digest for kind {route.kind}")
        self.routes = list(routes)
        self.consumer, self.producer, self.store = consumer, producer, store
        self.declarations, self.kind_digests = declarations, kind_digests
        self.manifest_gates = manifest_gates
        self.clock, self.poll_timeout, self.retry_max_s = clock, poll_timeout, retry_max_s
        self.flight = InFlight()
        self._wait = _make_wait(consumer, self.flight, sleep, clock)
        self._by_topic: dict[str, list[Route]] = {}
        for route in self.routes:
            self._by_topic.setdefault(route.sink_topic, []).append(route)
        self.counts: dict[str, int] = {}
        self._started = _dt(clock())

    def topics(self) -> list[str]:
        return sorted(self._by_topic)

    def _bump(self, name: str) -> None:
        self.counts[name] = self.counts.get(name, 0) + 1

    def _now(self) -> datetime:
        return _dt(self.clock())

    # start: pending manifests first
    def start(self) -> None:
        self._started = self._now()
        for route in self.routes:
            self._flush_pending(route)

    # one pass
    def run_once(self) -> bool:
        msg = self.consumer.poll(self.poll_timeout)
        if msg is not None and msg.error():
            log.warning("consumer error")
            msg = None
        if msg is not None:
            self._handle(msg)
        for route in self.routes:
            try:
                self._tick(route)
            except Exception as exc:  # noqa: BLE001 -- retried on the next pass
                log.warning("manifest_tick_failed route=%s reason=%s", route.name, _reason(exc))
        return msg is not None

    # --- records -----------------------------------------------------------------
    def _handle(self, msg) -> None:
        routes = self._by_topic.get(msg.topic(), [])
        try:
            record = _decode(msg.value())
        except Exception:  # noqa: BLE001 -- any decode failure is the same fact
            for route in routes:
                log.warning("undecodable route=%s reason=undecodable", route.name)
                self._bump("undecodable")
        else:
            self.flight.begin(msg.topic(), msg.partition())
            try:
                for route in routes:
                    if self._hand_off(route, msg, record) == "abandoned":
                        return  # revoked mid-retry: not committed, the next owner replays it
            finally:
                self.flight.end()
        _commit(self.consumer, msg, self.counts)

    def _retry(self, attempt: Callable[[], None], ctx: Callable[[], str]) -> tuple[str, str | None]:
        """Run `attempt` until it succeeds, the budget runs out or the
        partition is revoked: ("ok"|"exhausted"|"abandoned", reason)."""
        delay, first = INITIAL_BACKOFF_S, self.clock()
        while True:
            try:
                attempt()
                return "ok", None
            except Exception as exc:  # noqa: BLE001 -- every failure here is retried
                reason = _reason(exc)
            log.warning("retrying %s reason=%s", ctx(), reason)
            if self.clock() - first > self.retry_max_s:
                return "exhausted", reason
            if not self._wait(delay):
                return "abandoned", reason
            delay = min(delay * 2, MAX_BACKOFF_S)

    def _hand_off(self, route: Route, msg, record: Mapping[str, Any]) -> str:
        decl = self.declarations[route.kind]
        key = pointer.get(record, decl.key, default=None)
        if not isinstance(key, str) or not key:
            # The gate refuses a keyless record on a one-way route (key_missing), so
            # only a writer other than the gate can put one on the sink topic. It was
            # never admitted: it is not handed off, and the error says so.
            log.error("no_key route=%s reason=no_key_not_admitted_by_gate", route.name)
            self._bump("no_key")
            return "skipped"
        stamps = episode_stamps(decl, record)
        topic, partition, offset = msg.topic(), msg.partition(), msg.offset()
        label = extract_label_at(record, decl.label)
        shaped = {"originator_nation": label.originator_nation, "releasable_to": sorted(label.releasable_to)}
        try:
            keyed = lk1.compile_lk1(
                route.declared_label["policy"], shaped["originator_nation"], shaped["releasable_to"])
        except ValueError:
            keyed = None
        if keyed is None:
            self._bump("label_unkeyable")
            outcome, _ = self._retry(
                lambda: self.store.record_held(
                    route.name, key, topic, partition, offset, stamps, self._now()),
                lambda: f"held route={route.name} key={key}")
            return self._finish_held(route, key, None, outcome, "label_unkeyable")
        label_key = keyed[0]
        sha = sha256_hex(record)
        state: dict[str, Any] = {"seq": None, "produced": False}

        def attempt() -> None:
            if state["seq"] is None:
                state["seq"] = self.store.assign_record(
                    route.name, key, route.kind, self.kind_digests[route.kind], label_key, shaped, sha,
                    topic, partition, offset, self._now())
            if not state["produced"]:
                # produces: @config:OPENDDIL_EGRESS_ROUTES_PATH.handoff_topic
                delivery.send_one(self.producer, route.handoff_topic, msg.value(), msg.key())
                state["produced"] = True
            self.store.record_handed_off(
                route.name, state["seq"], key, topic, partition, offset, stamps, self._now())

        outcome, reason = self._retry(
            attempt, lambda: f"route={route.name} seq={state['seq']} key={key}")
        if outcome == "ok":
            self._bump("handed_off")
            log.info("handed_off route=%s seq=%s key=%s", route.name, state["seq"], key)
            return "handed_off"
        if outcome == "abandoned":
            return "abandoned"
        if state["produced"]:
            # Handed off but the ledger write never landed: not held, and not
            # committed. Stop; the restart reuses the seq and records it.
            log.error("handoff_unrecorded route=%s seq=%s key=%s reason=%s", route.name, state["seq"], key, reason)
            raise RuntimeError(f"route {route.name}: record {key} was handed off but could not be recorded")
        outcome, _ = self._retry(
            lambda: self.store.record_held(route.name, key, topic, partition, offset, stamps, self._now()),
            lambda: f"held route={route.name} seq={state['seq']} key={key}")
        return self._finish_held(route, key, state["seq"], outcome, "retry_exhausted")

    def _finish_held(self, route: Route, key: str, seq: int | None, outcome: str, why: str) -> str:
        if outcome == "abandoned":
            return "abandoned"
        if outcome != "ok":
            raise RuntimeError(f"route {route.name}: record {key} could not be recorded held")
        self._bump("held")
        log.warning("held route=%s seq=%s key=%s reason=%s", route.name, seq, key, why)
        return "held"

    # --- manifests ---------------------------------------------------------------
    def _send(self, route: Route, seq: int, body: Mapping[str, Any], sha256: str) -> bool:
        raw = canonical_bytes(body)
        if sha256_hex(body) != sha256:
            log.error("manifest_digest_mismatch route=%s seq=%s reason=stored_body_changed", route.name, seq)
            return False
        try:
            # produces: @config:OPENDDIL_EGRESS_ROUTES_PATH.handoff_topic
            delivery.send_one(self.producer, route.handoff_topic, raw, f"{route.name}:{seq}".encode())
            self.store.mark_sent(route.name, seq, self._now())
        except Exception as exc:  # noqa: BLE001 -- stays pending, retried before anything new
            log.warning("manifest_not_sent route=%s seq=%s reason=%s", route.name, seq, _reason(exc))
            return False
        self._bump("manifest_sent")
        log.info("manifest_sent route=%s seq=%s", route.name, seq)
        return True

    def _flush_pending(self, route: Route) -> bool:
        """Produce every pending manifest in seq order. False if one stays pending."""
        for row in self.store.pending_manifests(route.name):
            if not self._send(route, row["seq"], row["body"], row["sha256"]):
                return False
        return True

    def _builder(self, route: Route, *, label: Mapping[str, Any] | None, heartbeat: bool):
        gate = self.manifest_gates[route.name]
        now = self.clock()

        def build(last_seq: int, last_sha: str, rows: list[dict[str, Any]]) -> Built:
            body = manifest.build_body(
                route=route.name, destination=route.destination, seq=last_seq + 1, prev_sha256=last_sha,
                emitted_at=_iso(now), rows=rows,
                label=label if label is not None else rows[0]["label"], heartbeat=heartbeat)
            problem = manifest.check_shape(body)
            decision = replace(gate.decide(body, key=body["key"]), route=route.name)
            EgressGate.log(decision)
            refused = problem is not None or not decision.allowed
            if problem is not None:
                log.error("manifest_shape route=%s seq=%s reason=shape", route.name, body["seq"])
            return Built(
                seq=body["seq"], sha256=sha256_hex(body), prev_sha256=last_sha,
                label_key=None if heartbeat else rows[0]["label_key"], heartbeat=heartbeat,
                count=body["count"], body=body, state="refused" if refused else "pending")
        return build

    def _close(self, route: Route, label_key: str | None, limit: int, *, label, heartbeat: bool) -> bool:
        built = self.store.close_batch(
            route.name, label_key, limit, self._builder(route, label=label, heartbeat=heartbeat), self._now())
        if built is None:
            return False
        if built.state == "refused":
            self._bump("manifest_refused")
            log.error("manifest_refused route=%s seq=%s count=%s reason=gate", route.name, built.seq, built.count)
            return True
        log.info("manifest_built route=%s seq=%s count=%s heartbeat=%s",
                 route.name, built.seq, built.count, built.heartbeat)
        self._flush_pending(route)
        return True

    def _tick(self, route: Route) -> None:
        if not self._flush_pending(route):
            return  # a pending manifest goes before any new one
        every_n, every_s = route.manifest_every_records, route.manifest_every_s
        span = timedelta(seconds=every_s)
        while True:
            now = self._now()
            due = next((b for b in self.store.open_batches(route.name)
                        if b[1] >= every_n or now - b[2] >= span), None)
            if due is None or not self._close(route, due[0], every_n, label=None, heartbeat=False):
                break
            if self.store.pending_manifests(route.name):
                return
        if self.store.open_batches(route.name):
            return
        last = self.store.last_manifest_at(route.name) or self._started
        if self._now() - last >= span:
            self._close(route, None, 0, label=manifest.label_from_declared(route.declared_label), heartbeat=True)


# --- main ------------------------------------------------------------------------

def _stop(signum, _frame):
    global _running
    log.info("signal %s: draining and stopping", signum)
    _running = False


def main() -> int:
    from confluent_kafka import Consumer, Producer  # noqa: PLC0415
    from confluent_kafka.admin import AdminClient  # noqa: PLC0415

    import startup  # noqa: PLC0415
    from gate import REGISTRY_VERSIONS_RETRY_DELAYS, AuthzUnavailable  # noqa: PLC0415
    from routes import load_routes  # noqa: PLC0415

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s [handoff] %(message)s",
        stream=sys.stdout)
    if RETRY_MAX_S <= 0:
        log.error("FATAL: OPENDDIL_HANDOFF_RETRY_MAX_S must be > 0 (got %s); unbounded retry is not an option",
                  RETRY_MAX_S)
        return 2
    kinds_dir = Path(os.getenv("OPENDDIL_EGRESS_KINDS_DIR", str(Path(__file__).parent / "kind-schemas")))
    try:
        system = load_system_kinds(DEFAULT_SYSTEM_KINDS_DIR)
        raw_schemas = eligibility.load_raw_schemas(kinds_dir)
        known = kinds.load_kinds(kinds_dir) if kinds_dir.is_dir() else {}
        declarations = kinds.load_declarations(kinds_dir) if kinds_dir.is_dir() else {}
        routes = [r for r in load_routes(os.getenv("OPENDDIL_EGRESS_ROUTES_PATH"), known.keys(), raw_schemas)
                  if r.one_way]
        if not routes:
            raise StartRefused("no one-way route in the route table")
        kind_digests = {r.kind: sha256_hex(raw_schemas[r.kind]) for r in routes if r.kind in raw_schemas}
    except Exception as exc:  # noqa: BLE001 -- a bad table must not start the hand-off
        log.error("FATAL: %s", exc)
        return 2

    admin = AdminClient({"bootstrap.servers": BROKERS})
    startup.require_topics(admin, sorted({r.sink_topic for r in routes} | {r.handoff_topic for r in routes}))
    dsn = startup.store_dsn_from_env()
    asyncio.run(startup.require_tables(dsn, HANDOFF_TABLES))

    def build_gates() -> dict[str, EgressGate]:
        return {r.name: EgressGate.for_destination(r.destination, **manifest_gate_args(system)) for r in routes}

    try:
        gates = build_gates()
        check_start(routes, gates, partition_counts(admin, [r.handoff_topic for r in routes]), now=time.time())
    except (AuthzUnavailable, StartRefused) as exc:
        log.error("FATAL: %s", exc)
        return 2

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    consumer = Consumer({
        "bootstrap.servers": BROKERS, "group.id": GROUP, "auto.offset.reset": "earliest",
        "enable.auto.commit": False})
    producer = Producer({"bootstrap.servers": BROKERS, "enable.idempotence": True})
    try:
        handoff = Handoff(
            routes, consumer=consumer, producer=producer, store=HandoffStore(dsn),
            declarations=declarations, kind_digests=kind_digests, manifest_gates=gates)
        consumer.subscribe(handoff.topics(), on_revoke=handoff.flight.on_revoke)
        handoff.start()
    except (StartRefused, RuntimeError) as exc:
        log.error("FATAL: %s", exc)
        return 2

    last_ask = last_log = time.monotonic()
    try:
        while _running:
            if REGISTRY_REFRESH_S > 0 and time.monotonic() - last_ask >= REGISTRY_REFRESH_S:
                attempt = 0
                while True:
                    try:
                        fresh = build_gates()
                        break
                    except AuthzUnavailable as exc:
                        if attempt >= len(REGISTRY_VERSIONS_RETRY_DELAYS):
                            log.error("FATAL: PDP unreachable at refresh: %s", exc)
                            return 2
                        time.sleep(REGISTRY_VERSIONS_RETRY_DELAYS[attempt])
                        attempt += 1
                if any(g.trust_on_behalf_of for g in fresh.values()):
                    log.error("FATAL: a destination now trusts on_behalf_of; a one-way route must not")
                    return 2
                for name, gate in fresh.items():
                    gate.counts = handoff.manifest_gates[name].counts
                handoff.manifest_gates.update(fresh)
                last_ask = time.monotonic()
            handoff.run_once()
            if time.monotonic() - last_log >= COUNTER_LOG_INTERVAL_S:
                log.info("counters %s", json.dumps(handoff.counts, sort_keys=True))
                last_log = time.monotonic()
    finally:
        log.info("counters %s", json.dumps(handoff.counts, sort_keys=True))
        producer.flush(10)
        consumer.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
