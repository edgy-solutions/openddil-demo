"""Integration tests for egress/handoff.py against a real broker and a real
Postgres, both started here in containers and removed afterwards.

Run: `python -m pytest egress/test_handoff_broker.py -q -rs`. Skipped cleanly
when docker, the client libraries or the migrations are absent; with
OPENDDIL_REQUIRE_INTEGRATION=1 each of those skips is a failure instead (CI
sets it). Migrations come from OPENDDIL_STACK_MIGRATIONS, else openddil-stack's
schema/migrations. The policy service is not started: `gate.ask_topaz` is
replaced with a fixed answer, as test_refresh.py does.

  B1  a handoff_topic with two partitions refuses the start, naming the route;
      with one partition the start check passes.
  B2  every `handed_off` ledger row has a message on handoff_topic with the
      same key and byte-identical value, and the topic holds exactly as many
      records as egress_oneway_records has rows. With a producer that cannot
      reach a broker, no `handed_off` row is written and the record ends `held`.
  B3  when a batch closes, the manifest message sits at a higher offset than
      every record it lists, its row is `sent`, and every listed record row
      carries its manifest_seq.
  B4  a pending manifest (its produce failed) is produced by the next start,
      its row becomes `sent`, and a further start does not produce it again.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest


def _unavailable(msg: str, *, module: bool = False) -> None:
    """Skip, or fail when OPENDDIL_REQUIRE_INTEGRATION=1 (CI)."""
    if os.environ.get("OPENDDIL_REQUIRE_INTEGRATION") == "1":
        pytest.fail(msg, pytrace=False)
    pytest.skip(msg, allow_module_level=module)


try:
    import confluent_kafka  # noqa: F401
    from confluent_kafka import OFFSET_BEGINNING, Consumer, Producer, TopicPartition
    from confluent_kafka.admin import AdminClient, NewTopic
except ImportError as exc:
    _unavailable(f"confluent_kafka is not installed ({exc.name})", module=True)
try:
    import asyncpg
except ImportError as exc:
    _unavailable(f"asyncpg is not installed ({exc.name})", module=True)

sys.path.insert(0, str(Path(__file__).parent))

import gate as gate_mod  # noqa: E402
import handoff  # noqa: E402
from gate import EgressGate  # noqa: E402
from kinds import Declarations  # noqa: E402
from openddil_labels import lk1  # noqa: E402
from routes import Route  # noqa: E402

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
MIGRATIONS_DIR = Path(os.environ.get(
    "OPENDDIL_STACK_MIGRATIONS", str(REPO / "openddil-stack" / "schema" / "migrations")))
TABLE_MARKERS = ("egress_delivered_events", "egress_handed_off", "egress_manifests", "egress_oneway")
BROKER_IMAGE = "docker.redpanda.com/redpandadata/redpanda:v24.2.7"
POLICY = "pol-a"
DECLARED = {"policy": POLICY, "v": 1,
            "dims": {"nation": {"author": "ATL", "release": ["ATL", "BDR"]}}}
DECLARED_KEY = lk1.compile_lk1(POLICY, "ATL", ["ATL", "BDR"])[0]
KIND_SHA = "d" * 64
LABEL_A = {"originator_nation": "ATL", "releasable_to": ["BDR"]}


# --- environment ---------------------------------------------------------------

def _migrations() -> list[Path]:
    if not MIGRATIONS_DIR.is_dir():
        return []
    return sorted((p for p in MIGRATIONS_DIR.glob("*.sql") if any(m in p.name for m in TABLE_MARKERS)),
                  key=lambda p: p.name)


def _docker_ok() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def dsn():
    if not _docker_ok():
        _unavailable("docker is not available")
    migrations = _migrations()
    if not migrations:
        _unavailable(f"hand-off migrations not found under {MIGRATIONS_DIR}")
    name, port = f"hobroker-{uuid.uuid4().hex[:8]}-pg", _free_port()
    out = subprocess.run(
        ["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:5432",
         "-e", "POSTGRES_PASSWORD=pw", "-e", "POSTGRES_DB=openddil", "postgres:15"],
        capture_output=True, text=True, timeout=900)
    if out.returncode != 0:
        _unavailable(f"docker run failed: {out.stderr.strip()[-300:]}")
    url = f"postgres://postgres:pw@127.0.0.1:{port}/openddil"
    try:
        async def _prep():
            deadline = time.monotonic() + 90
            while True:
                try:
                    conn = await asyncpg.connect(url)
                    break
                except Exception:  # noqa: BLE001
                    if time.monotonic() > deadline:
                        raise
                    await asyncio.sleep(1.0)
            try:
                for migration in migrations:
                    await conn.execute(migration.read_text(encoding="utf-8"))
            finally:
                await conn.close()
        asyncio.run(_prep())
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=120)


@pytest.fixture(scope="module")
def bootstrap():
    if not _docker_ok():
        _unavailable("docker is not available")
    name, port = f"hobroker-{uuid.uuid4().hex[:8]}-rp", _free_port()
    addr = f"127.0.0.1:{port}"
    out = subprocess.run(
        ["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:9092", BROKER_IMAGE,
         "redpanda", "start", "--overprovisioned", "--smp", "1", "--memory", "512M",
         "--reserve-memory", "0M", "--node-id", "0", "--check=false",
         "--kafka-addr", "PLAINTEXT://0.0.0.0:9092",
         "--advertise-kafka-addr", f"PLAINTEXT://{addr}"],
        capture_output=True, text=True, timeout=900)
    if out.returncode != 0:
        _unavailable(f"docker run failed: {out.stderr.strip()[-300:]}")
    try:
        admin = AdminClient({"bootstrap.servers": addr})
        deadline = time.monotonic() + 90
        while True:
            try:
                admin.list_topics(timeout=5.0)
                break
            except Exception:  # noqa: BLE001 -- not up yet
                if time.monotonic() > deadline:
                    raise
                time.sleep(1.0)
        yield addr
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=120)


# --- helpers -------------------------------------------------------------------

def _sql(url, query, *args):
    async def _run():
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetch(query, *args)
        finally:
            await conn.close()
    return asyncio.run(_run())


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _create_topic(addr: str, name: str, partitions: int = 1) -> None:
    admin = AdminClient({"bootstrap.servers": addr})
    for fut in admin.create_topics([NewTopic(name, num_partitions=partitions, replication_factor=1)]).values():
        fut.result(timeout=30)
    deadline = time.monotonic() + 30
    while handoff.partition_counts(admin, [name]).get(name) != partitions:
        if time.monotonic() > deadline:
            raise AssertionError(f"topic {name} did not appear in metadata")
        time.sleep(0.5)


def _route(name, sink, hand, *, every_records=100):
    return Route(
        name=name, source_topic="src", destination="dest-a", sink_topic=sink, kind="Status",
        one_way=True, handoff_topic=hand, manifest_every_records=every_records,
        manifest_every_s=3600, declared_label=DECLARED, declared_label_key=DECLARED_KEY,
        declared_by="owner")


def _record(n):
    return {"id": f"e{n}", "n": n, "label": LABEL_A}


def _produce_sink(addr, topic, count):
    """Put `count` records on the sink topic; returns {key: value bytes}."""
    sent = {}
    producer = Producer({"bootstrap.servers": addr})
    for n in range(1, count + 1):
        rec = _record(n)
        value = json.dumps(rec).encode("utf-8")
        producer.produce(topic, value=value, key=rec["id"].encode("utf-8"))
        sent[rec["id"].encode("utf-8")] = value
    assert producer.flush(30) == 0
    return sent


def _read_topic(addr, topic, expect, wait_s=30.0):
    """Everything on partition 0 from the beginning, as (offset, key, value).
    Waits for `expect` messages, then two more seconds for any extra."""
    consumer = Consumer({"bootstrap.servers": addr, "group.id": _uid("reader"), "enable.auto.commit": False})
    consumer.assign([TopicPartition(topic, 0, OFFSET_BEGINNING)])
    out = []
    try:
        deadline = time.monotonic() + wait_s
        while len(out) < expect and time.monotonic() < deadline:
            msg = consumer.poll(1.0)
            if msg is not None and not msg.error():
                out.append((msg.offset(), msg.key(), msg.value()))
        quiet = time.monotonic() + 2.0
        while time.monotonic() < quiet:
            msg = consumer.poll(0.5)
            if msg is not None and not msg.error():
                out.append((msg.offset(), msg.key(), msg.value()))
    finally:
        consumer.close()
    return out


def _is_manifest(route, key):
    return key is not None and key.startswith(f"{route.name}:".encode())


class _ManifestBlocker:
    """A producer whose manifest messages (key `<route>:<seq>`) fail while
    `blocking`; everything else goes to the real producer."""

    def __init__(self, real, route):
        self.real, self.prefix, self.blocking = real, f"{route.name}:".encode(), True

    def produce(self, topic, value=None, key=None, callback=None):
        if self.blocking and key is not None and key.startswith(self.prefix):
            callback("blocked", None)
            return
        self.real.produce(topic, value=value, key=key, callback=callback)

    def flush(self, timeout=None):
        return self.real.flush(timeout)


@pytest.fixture()
def rigs():
    made = []
    yield made
    for consumer in made:
        try:
            consumer.close()
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture()
def pdp(monkeypatch):
    answer = {
        "allow": True, "allowed_nations": ["ATL", "BDR"], "policy_version": "p1", "corpus_version": "c1",
        "role": "observer", "subject_known": True, "accepts": ["Status", "EgressManifest"],
        "registry_version": "v1", "trust_on_behalf_of": False}
    monkeypatch.setattr(gate_mod, "ask_topaz", lambda subject: dict(answer))


def _gates(route):
    system = handoff.load_system_kinds(handoff.DEFAULT_SYSTEM_KINDS_DIR)
    return {route.name: EgressGate.for_destination(route.destination, **handoff.manifest_gate_args(system))}


def _build(rigs, addr, url, route, *, producer=None, retry_max_s=30.0, subscribe=True):
    consumer = Consumer({
        "bootstrap.servers": addr, "group.id": _uid("ho"), "auto.offset.reset": "earliest",
        "enable.auto.commit": False})
    rigs.append(consumer)
    if producer is None:
        producer = Producer({"bootstrap.servers": addr, "enable.idempotence": True})
    h = handoff.Handoff(
        [route], consumer=consumer, producer=producer, store=handoff.HandoffStore(url),
        declarations={"Status": Declarations(key="/id", label="/label")},
        kind_digests={"Status": KIND_SHA}, manifest_gates=_gates(route), poll_timeout=0.5,
        retry_max_s=retry_max_s)
    if subscribe:
        consumer.subscribe(h.topics(), on_revoke=h.flight.on_revoke)
    return h


def _pump(h, done, timeout=90.0):
    deadline = time.monotonic() + timeout
    while not done():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the hand-off")
        h.run_once()


# --- B1 ------------------------------------------------------------------------

def test_b1_handoff_topic_must_have_one_partition(bootstrap, pdp):
    two, one = _uid("b1-two"), _uid("b1-one")
    _create_topic(bootstrap, two, partitions=2)
    _create_topic(bootstrap, one, partitions=1)
    admin = AdminClient({"bootstrap.servers": bootstrap})
    bad = _route(_uid("b1r-bad"), _uid("b1-sink"), two)
    good = _route(_uid("b1r-good"), _uid("b1-sink"), one)
    with pytest.raises(handoff.StartRefused) as raised:
        handoff.check_start([bad], _gates(bad), handoff.partition_counts(admin, [two]), now=time.time())
    assert bad.name in str(raised.value) and "2 partitions" in str(raised.value)
    handoff.check_start([good], _gates(good), handoff.partition_counts(admin, [one]), now=time.time())


# --- B2 ------------------------------------------------------------------------

def test_b2_every_handed_off_row_has_its_message_on_the_topic(bootstrap, dsn, pdp, rigs):
    count = 5
    name, sink, hand = _uid("b2r"), _uid("b2-sink"), _uid("b2-hand")
    _create_topic(bootstrap, sink)
    _create_topic(bootstrap, hand)
    route = _route(name, sink, hand)
    sent = _produce_sink(bootstrap, sink, count)
    h = _build(rigs, bootstrap, dsn, route)
    h.start()
    _pump(h, lambda: h.counts.get("handed_off", 0) >= count)
    on_topic = [m for m in _read_topic(bootstrap, hand, count) if not _is_manifest(route, m[1])]
    by_key = {key: value for _, key, value in on_topic}
    rows = _sql(dsn, 'SELECT "event_id" FROM "egress_delivered_events" WHERE "route" = $1'
                     ' AND "outcome" = \'handed_off\'', name)
    assert len(rows) == count
    for row in rows:
        key = row["event_id"].encode("utf-8")
        assert key in by_key and by_key[key] == sent[key]
    records = _sql(dsn, 'SELECT "seq" FROM "egress_oneway_records" WHERE "route" = $1', name)
    assert len(on_topic) == len(records) == count


def test_b2_unreachable_broker_writes_no_handed_off_row_and_holds(bootstrap, dsn, pdp, rigs):
    name, sink, hand = _uid("b2x"), _uid("b2x-sink"), _uid("b2x-hand")
    _create_topic(bootstrap, sink)
    _create_topic(bootstrap, hand)
    route = _route(name, sink, hand)
    _produce_sink(bootstrap, sink, 1)
    dead = Producer({"bootstrap.servers": f"127.0.0.1:{_free_port()}", "message.timeout.ms": 2000})
    h = _build(rigs, bootstrap, dsn, route, producer=dead, retry_max_s=1.0)
    h.start()
    _pump(h, lambda: h.counts.get("held", 0) >= 1, timeout=60.0)
    outcomes = [r["outcome"] for r in _sql(
        dsn, 'SELECT "outcome" FROM "egress_delivered_events" WHERE "route" = $1', name)]
    assert outcomes == ["held"]
    rows = _sql(dsn, 'SELECT "handed_off_at" FROM "egress_oneway_records" WHERE "route" = $1', name)
    assert [r["handed_off_at"] for r in rows] == [None]
    assert _read_topic(bootstrap, hand, 0) == []


# --- B3 ------------------------------------------------------------------------

def test_b3_manifest_follows_every_record_it_lists(bootstrap, dsn, pdp, rigs):
    count = 3
    name, sink, hand = _uid("b3r"), _uid("b3-sink"), _uid("b3-hand")
    _create_topic(bootstrap, sink)
    _create_topic(bootstrap, hand)
    route = _route(name, sink, hand, every_records=count)
    _produce_sink(bootstrap, sink, count)
    h = _build(rigs, bootstrap, dsn, route)
    h.start()
    _pump(h, lambda: h.counts.get("manifest_sent", 0) >= 1)
    messages = _read_topic(bootstrap, hand, count + 1)
    manifests = [m for m in messages if _is_manifest(route, m[1])]
    records = [m for m in messages if not _is_manifest(route, m[1])]
    assert len(manifests) == 1 and len(records) == count
    offset, _, raw = manifests[0]
    body = json.loads(raw)
    offsets_by_sha = {handoff.sha256_hex(json.loads(value)): off for off, _, value in records}
    assert len(body["entries"]) == count
    for entry in body["entries"]:
        assert entry["sha256"] in offsets_by_sha
        assert offset > offsets_by_sha[entry["sha256"]]
    stored = _sql(dsn, 'SELECT "state" FROM "egress_manifests" WHERE "route" = $1 AND "seq" = $2',
                  name, body["seq"])
    assert [r["state"] for r in stored] == ["sent"]
    marked = _sql(dsn, 'SELECT "seq", "manifest_seq" FROM "egress_oneway_records" WHERE "route" = $1', name)
    assert {r["seq"] for r in marked} == {e["seq"] for e in body["entries"]}
    assert all(r["manifest_seq"] == body["seq"] for r in marked)


# --- B4 ------------------------------------------------------------------------

def test_b4_pending_manifest_is_produced_once_on_the_next_start(bootstrap, dsn, pdp, rigs):
    count = 2
    name, sink, hand = _uid("b4r"), _uid("b4-sink"), _uid("b4-hand")
    _create_topic(bootstrap, sink)
    _create_topic(bootstrap, hand)
    route = _route(name, sink, hand, every_records=count)
    _produce_sink(bootstrap, sink, count)
    real = Producer({"bootstrap.servers": bootstrap, "enable.idempotence": True})
    first = _build(rigs, bootstrap, dsn, route, producer=_ManifestBlocker(real, route))
    first.start()
    _pump(first, lambda: first.counts.get("handed_off", 0) >= count)
    for _ in range(3):
        first.run_once()
    states = [r["state"] for r in _sql(
        dsn, 'SELECT "state" FROM "egress_manifests" WHERE "route" = $1', name)]
    assert states == ["pending"]
    assert [m for m in _read_topic(bootstrap, hand, count) if _is_manifest(route, m[1])] == []

    second = _build(rigs, bootstrap, dsn, route, subscribe=False)
    second.start()
    states = [r["state"] for r in _sql(
        dsn, 'SELECT "state" FROM "egress_manifests" WHERE "route" = $1', name)]
    assert states == ["sent"]
    messages = _read_topic(bootstrap, hand, count + 1)
    assert len([m for m in messages if _is_manifest(route, m[1])]) == 1

    third = _build(rigs, bootstrap, dsn, route, subscribe=False)
    third.start()
    messages = _read_topic(bootstrap, hand, count + 1)
    assert len([m for m in messages if _is_manifest(route, m[1])]) == 1
    assert len(messages) == count + 1
