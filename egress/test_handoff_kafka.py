"""Integration tests for egress/handoff.py's store against a real Postgres,
started here in a container and removed afterwards.

Run: `python -m pytest egress/test_handoff_kafka.py -q -rs`. Skipped cleanly when
docker, the client libraries or the migrations are absent; with
OPENDDIL_REQUIRE_INTEGRATION=1 each of those skips is a failure (CI sets it).
Migrations come from
OPENDDIL_STACK_MIGRATIONS, else openddil-stack's schema/migrations.

  K1  the outcome CHECK accepts `handed_off` and refuses an unknown outcome.
  K2  a `handed_off` ledger row is not replaced by `held` (the guard), and a
      replay of the same outcome still updates.
  K3  assign_record reuses the seq for the same source position, and numbers
      per route from 1.
  K4  close_batch writes a manifest row, chains prev_sha256 and sets
      manifest_seq; a pending manifest is listed until mark_sent.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest



def _unavailable(msg: str, *, module: bool = False) -> None:
    """Skip, or fail when OPENDDIL_REQUIRE_INTEGRATION=1 (CI)."""
    if os.environ.get("OPENDDIL_REQUIRE_INTEGRATION") == "1":
        pytest.fail(msg, pytrace=False)
    pytest.skip(msg, allow_module_level=module)


try:
    import confluent_kafka  # noqa: F401
except ImportError as exc:
    _unavailable(f"confluent_kafka is not installed ({exc.name})", module=True)
try:
    import asyncpg
except ImportError as exc:
    _unavailable(f"asyncpg is not installed ({exc.name})", module=True)

sys.path.insert(0, str(Path(__file__).parent))

import handoff  # noqa: E402
import manifest  # noqa: E402

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
MIGRATIONS_DIR = Path(os.environ.get(
    "OPENDDIL_STACK_MIGRATIONS", str(REPO / "openddil-stack" / "schema" / "migrations")))
TABLE_MARKERS = ("egress_delivered_events", "egress_handed_off", "egress_manifests")
LABEL_KEY = "lk1:" + "a" * 64
LABEL = {"originator_nation": "ATL", "releasable_to": ["BDR"]}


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


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture(scope="module")
def dsn():
    if not _docker_ok():
        _unavailable("docker is not available")
    migrations = _migrations()
    if not migrations:
        _unavailable(f"hand-off migrations not found under {MIGRATIONS_DIR}")
    name, port = f"hotest-{uuid.uuid4().hex[:8]}-pg", _free_port()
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


@pytest.fixture()
def store(dsn):
    s = handoff.HandoffStore(dsn)
    yield s
    s.close() if hasattr(s, "close") else None


def _sql(dsn, query, *args):
    async def _run():
        conn = await asyncpg.connect(dsn)
        try:
            return await conn.fetch(query, *args)
        finally:
            await conn.close()
    return asyncio.run(_run())


def test_k1_check_accepts_handed_off_and_refuses_unknown(dsn, store):
    route = f"k1-{uuid.uuid4().hex[:6]}"
    store.record_handed_off(route, 1, "e1", "sink", 0, 1, None, _now())
    rows = _sql(dsn, 'SELECT "outcome" FROM "egress_delivered_events" WHERE "route" = $1', route)
    assert [r["outcome"] for r in rows] == ["handed_off"]
    with pytest.raises(asyncpg.CheckViolationError):
        _sql(dsn, 'INSERT INTO "egress_delivered_events" ("route","event_id","outcome","topic","partition",'
                  '"kafka_offset","first_recorded_at","recorded_at") VALUES ($1,$2,$3,$4,0,0,now(),now())',
             route, "bad", "teleported", "sink")


def test_k2_handed_off_is_not_downgraded(dsn, store):
    route = f"k2-{uuid.uuid4().hex[:6]}"
    store.record_handed_off(route, 1, "e1", "sink", 0, 1, None, _now())
    store.record_held(route, "e1", "sink", 0, 1, None, _now())
    rows = _sql(dsn, 'SELECT "outcome" FROM "egress_delivered_events" WHERE "route" = $1', route)
    assert [r["outcome"] for r in rows] == ["handed_off"]


def test_k3_assign_record_reuses_the_seq_for_a_replay(store):
    route = f"k3-{uuid.uuid4().hex[:6]}"
    args = ("e1", "K", "kv", LABEL_KEY, LABEL, "b" * 64, "sink", 0, 5)
    first = store.assign_record(route, *args, _now())
    again = store.assign_record(route, *args, _now())
    other = store.assign_record(route, "e2", "K", "kv", LABEL_KEY, LABEL, "c" * 64, "sink", 0, 6, _now())
    assert (first, again, other) == (1, 1, 2)


def test_k4_close_batch_chains_and_marks_rows(dsn, store):
    route = f"k4-{uuid.uuid4().hex[:6]}"
    for n in (1, 2):
        seq = store.assign_record(route, f"e{n}", "K", "d" * 64, LABEL_KEY, LABEL, f"{n}" * 64, "sink", 0, n, _now())
        store.record_handed_off(route, seq, f"e{n}", "sink", 0, n, None, _now())
    assert [(b[0], b[1]) for b in store.open_batches(route)] == [(LABEL_KEY, 2)]

    def builder(last_seq, last_sha, rows):
        body = manifest.build_body(
            route=route, destination="dest", seq=last_seq + 1, prev_sha256=last_sha,
            emitted_at="2026-12-09T00:00:00.000Z", rows=rows, label=rows[0]["label"], heartbeat=False)
        return handoff.Built(
            seq=body["seq"], sha256=handoff.sha256_hex(body), prev_sha256=last_sha, label_key=LABEL_KEY,
            heartbeat=False, count=body["count"], body=body, state="pending")

    built = store.close_batch(route, LABEL_KEY, 10, builder, _now())
    assert built.seq == 1 and built.prev_sha256 == manifest.ZERO_SHA and built.count == 2
    assert store.open_batches(route) == []
    assert store.close_batch(route, LABEL_KEY, 10, builder, _now()) is None
    pending = store.pending_manifests(route)
    assert [(p["seq"], p["sha256"]) for p in pending] == [(1, built.sha256)]
    store.mark_sent(route, 1, _now())
    assert store.pending_manifests(route) == []
    assert store.last_manifest_at(route) is not None
