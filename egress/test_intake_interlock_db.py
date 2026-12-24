"""Database test of `IntakeStore.read_asset_state`: its four statements run
against a real Postgres, started here in a container and removed afterwards.

This file runs only when asked for by name, so a plain run of the egress
tests never starts a container: it is skipped unless EGRESS_TEST_DB=1 or
EGRESS_TEST_PG_DSN is set.

Run: `EGRESS_TEST_DB=1 python -m pytest egress/test_intake_interlock_db.py -q`
from openddil-demo/. With the switch on, it is skipped cleanly when docker (or
asyncpg) is absent. With EGRESS_TEST_PG_DSN set, no container is started: that
server is used, and the role must be allowed to create and drop a database.

Every case runs on two sets of tables, each in a database of its own:

  own         the three tables made here, from the column definitions the
              store's migrations give them: the columns the read names and
              the ones a row cannot be inserted without.
  migrations  the store's own migrations, applied in filename order, from
              EGRESS_TEST_MIGRATIONS_DIR or the openddil-stack checkout next
              to this one. Skipped, with the reason, when that folder is not
              there or does not yet give the tables every column the read
              names.

What the pure tests cannot show and these do: that the four statements are
valid SQL for the real column types, that a count over no rows is 0 with no
time, that the asset id is bound and never spliced, that the four reads see
one snapshot, that the transaction is read-only, and that the connection is
closed when a statement fails.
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

# Asked for by name, or not run: nothing below may start a container unless
# one of these is set.
if os.environ.get("EGRESS_TEST_DB") != "1" and not os.environ.get("EGRESS_TEST_PG_DSN"):
    pytest.skip("the database test starts a Postgres container; set "
                "EGRESS_TEST_DB=1 to run it", allow_module_level=True)

asyncpg = pytest.importorskip("asyncpg")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import intake  # noqa: E402
from interlock import AssetState  # noqa: E402

REPO = HERE.parent.parent  # the directory holding openddil-demo and openddil-stack
MIGRATIONS_DIR = Path(
    os.environ.get("EGRESS_TEST_MIGRATIONS_DIR")
    or REPO / "openddil-stack" / "schema" / "migrations")
IMAGE = os.environ.get("EGRESS_TEST_PG_IMAGE", "postgres:15")
GIVEN_DSN = os.environ.get("EGRESS_TEST_PG_DSN")

# The three tables as the store's migrations define them, cut down to the
# columns the read names and the ones a row needs. Types, defaults and the
# two CHECK lists are the migrations' own.
OWN_TABLES = """
CREATE TABLE "public"."telemetry_latest_state" (
  "asset_id" text NOT NULL,
  "platform_variant" text NULL,
  "reporting_status" text NOT NULL DEFAULT 'reporting',
  "emitting" boolean NULL,
  "emitting_at" timestamptz NULL,
  "launcher_raised" boolean NULL,
  "launcher_raised_at" timestamptz NULL,
  "updated_at" timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY ("asset_id")
);
CREATE TABLE "public"."effector_launch" (
  "event_urn" text NOT NULL,
  "launcher_asset_id" text NOT NULL,
  "munition_type" text NOT NULL,
  "quantity" int NOT NULL,
  "launched_at" timestamptz NOT NULL,
  "terminal_state" text NULL,
  "updated_at" timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY ("event_urn"),
  CONSTRAINT "effector_launch_terminal_state_check" CHECK (
    "terminal_state" IN (
      'entity_impact', 'ground_impact', 'detonated', 'dud', 'other', 'unresolved'))
);
CREATE TABLE "public"."munition_track" (
  "munition_asset_id" text NOT NULL,
  "launcher_asset_id" text NULL,
  "munition_type" text NOT NULL,
  "ecef_x" double precision NOT NULL,
  "ecef_y" double precision NOT NULL,
  "ecef_z" double precision NOT NULL,
  "first_seen_at" timestamptz NOT NULL,
  "last_sample_at" timestamptz NOT NULL,
  "last_heard_at" timestamptz NOT NULL,
  "terminal_state" text NULL,
  "updated_at" timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY ("munition_asset_id"),
  CONSTRAINT "munition_track_terminal_state_check" CHECK (
    terminal_state IN (
      'entity_impact', 'ground_impact', 'detonated', 'dud', 'other', 'silent'))
);
"""

T0 = datetime(2026, 12, 24, 6, 0, 0, tzinfo=timezone.utc)


def at(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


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


async def _connect_when_up(dsn: str, timeout: float = 90.0):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return await asyncpg.connect(dsn)
        except Exception:  # noqa: BLE001 — the server is still starting
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(1.0)


def _with_database(dsn: str, name: str) -> str:
    head, _, _ = dsn.rpartition("/")
    return f"{head}/{name}"


async def _execute(dsn: str, sql: str, *args) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(sql, *args)
    finally:
        await conn.close()


def run_sql(dsn: str, sql: str, *args) -> None:
    asyncio.run(_execute(dsn, sql, *args))


@pytest.fixture(scope="module")
def server():
    """The DSN of a server this module may create databases on, and the
    version it reports. Starts one container unless EGRESS_TEST_PG_DSN names
    a server, and removes only the container it started."""
    started: list[str] = []
    try:
        if GIVEN_DSN:
            dsn = GIVEN_DSN
        else:
            if not _docker_ok():
                pytest.skip("docker is not available")
            name, port = f"intaketest-{uuid.uuid4().hex[:8]}-pg", _free_port()
            out = subprocess.run(
                ["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:5432",
                 "-e", "POSTGRES_PASSWORD=pw", IMAGE],
                capture_output=True, text=True, timeout=900)
            if out.returncode != 0:
                pytest.skip(f"docker run failed: {out.stderr.strip()[-300:]}")
            started.append(name)
            dsn = f"postgres://postgres:pw@127.0.0.1:{port}/postgres"

        async def _version() -> str:
            conn = await _connect_when_up(dsn)
            try:
                return await conn.fetchval("SHOW server_version")
            finally:
                await conn.close()

        version = asyncio.run(_version())
        print(f"\nintake state test: server {version}, "
              f"{'given by EGRESS_TEST_PG_DSN' if GIVEN_DSN else 'image ' + IMAGE}")
        yield {"dsn": dsn, "version": version}
    finally:
        for name in started:  # only the container this fixture started
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=120)


async def _missing_columns(dsn: str) -> list[str]:
    conn = await asyncpg.connect(dsn)
    try:
        missing = []
        for table, columns in intake.INTERLOCK_STATE_COLUMNS.items():
            rows = await conn.fetch(
                "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass($1)"
                " AND attnum > 0 AND NOT attisdropped", table)
            present = {r["attname"] for r in rows}
            missing += [f"{table}.{c}" for c in columns if c not in present]
        return missing
    finally:
        await conn.close()


@pytest.fixture(scope="module", params=["own", "migrations"])
def db(request, server):
    """The DSN of a fresh database holding the three tables, made one of the
    two ways the module doc names. Dropped afterwards."""
    name = f"intake_state_{uuid.uuid4().hex[:8]}_{request.param}"
    run_sql(server["dsn"], f'CREATE DATABASE "{name}"')
    dsn = _with_database(server["dsn"], name)
    try:
        if request.param == "own":
            run_sql(dsn, OWN_TABLES)
        else:
            files = sorted(MIGRATIONS_DIR.glob("*.sql"), key=lambda p: p.name)
            if not files:
                pytest.skip(f"no migrations found in {MIGRATIONS_DIR}")
            for migration in files:
                run_sql(dsn, migration.read_text(encoding="utf-8"))
            missing = asyncio.run(_missing_columns(dsn))
            if missing:
                pytest.skip(
                    f"the migrations in {MIGRATIONS_DIR} do not yet give "
                    + ", ".join(missing))
            print(f"\nintake state test: {len(files)} migrations applied")
        yield dsn
    finally:
        run_sql(server["dsn"], f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def new_asset() -> str:
    return f"asset-{uuid.uuid4().hex[:12]}"


def put_state(dsn: str, asset: str, **columns) -> None:
    names = ["asset_id", *columns]
    marks = ", ".join(f"${i + 1}" for i in range(len(names)))
    quoted = ", ".join(f'"{n}"' for n in names)
    run_sql(dsn, f'INSERT INTO telemetry_latest_state ({quoted}) VALUES ({marks})',
            asset, *columns.values())


def put_launch(dsn: str, launcher: str, terminal: str | None, updated: datetime) -> None:
    run_sql(
        dsn,
        'INSERT INTO effector_launch ("event_urn", "launcher_asset_id", "munition_type",'
        ' "quantity", "launched_at", "terminal_state", "updated_at")'
        " VALUES ($1, $2, '2.2.225.1.1.1.0', 1, $3, $4, $5)",
        f"urn:test:{uuid.uuid4().hex}", launcher, T0, terminal, updated)


def put_munition(dsn: str, launcher: str | None, terminal: str | None,
                 updated: datetime) -> None:
    run_sql(
        dsn,
        'INSERT INTO munition_track ("munition_asset_id", "launcher_asset_id", "munition_type",'
        ' "ecef_x", "ecef_y", "ecef_z", "first_seen_at", "last_sample_at", "last_heard_at",'
        ' "terminal_state", "updated_at")'
        " VALUES ($1, $2, '2.2.225.1.1.1.0', 1.0, 2.0, 3.0, $3, $3, $3, $4, $5)",
        f"munition-{uuid.uuid4().hex}", launcher, T0, terminal, updated)


def read(dsn: str, asset: str, **kw) -> AssetState | None:
    return asyncio.run(intake.IntakeStore(dsn).read_asset_state(asset, **kw))


# --- the first statement: the asset's own row --------------------------------

def test_no_row_for_the_asset_reads_as_none_even_with_rounds_stored(db):
    asset = new_asset()
    put_launch(db, asset, None, at(1))
    put_munition(db, asset, None, at(2))
    assert read(db, asset) is None


def test_a_row_with_nothing_observed_reads_nulls_and_counts_of_zero(db):
    asset = new_asset()
    put_state(db, asset)
    assert read(db, asset) == AssetState(
        platform_variant=None, reporting_status="reporting",
        emitting=None, emitting_at=None, launcher_raised=None, launcher_raised_at=None,
        launches_in_flight=0, launches_in_flight_at=None,
        munitions_in_flight=0, munitions_in_flight_at=None,
        launches_unresolved=0, launches_unresolved_at=None)


@pytest.mark.parametrize("emitting, raised", [(True, False), (False, True)])
def test_the_two_stored_states_come_back_with_their_stored_times(db, emitting, raised):
    asset = new_asset()
    put_state(db, asset, platform_variant="variant-a", reporting_status="stale",
              emitting=emitting, emitting_at=at(10), launcher_raised=raised,
              launcher_raised_at=at(20))
    state = read(db, asset)
    assert (state.platform_variant, state.reporting_status) == ("variant-a", "stale")
    assert (state.emitting, state.launcher_raised) == (emitting, raised)
    assert (state.emitting_at, state.launcher_raised_at) == (at(10), at(20))
    # A stored time comes back with its zone, so an age can be taken from it.
    assert state.emitting_at.utcoffset() == timedelta(0)


# --- the three counts --------------------------------------------------------

def test_launches_in_flight_counts_only_this_assets_rows_with_no_terminal_state(db):
    asset, other = new_asset(), new_asset()
    put_state(db, asset)
    put_launch(db, asset, None, at(30))
    put_launch(db, asset, None, at(50))
    put_launch(db, asset, "detonated", at(90))
    put_launch(db, asset, "unresolved", at(70))
    put_launch(db, other, None, at(99))
    state = read(db, asset)
    assert (state.launches_in_flight, state.launches_in_flight_at) == (2, at(50))
    assert (state.launches_unresolved, state.launches_unresolved_at) == (1, at(70))
    assert (state.munitions_in_flight, state.munitions_in_flight_at) == (0, None)


def test_munitions_in_flight_counts_only_this_launchers_rows_with_no_terminal_state(db):
    asset, other = new_asset(), new_asset()
    put_state(db, asset)
    put_munition(db, asset, None, at(11))
    put_munition(db, asset, None, at(13))
    put_munition(db, asset, None, at(12))
    put_munition(db, asset, "silent", at(80))
    put_munition(db, other, None, at(81))
    put_munition(db, None, None, at(82))
    state = read(db, asset)
    assert (state.munitions_in_flight, state.munitions_in_flight_at) == (3, at(13))
    assert (state.launches_in_flight, state.launches_unresolved) == (0, 0)


def test_only_the_unresolved_terminal_state_counts_as_unresolved(db):
    asset = new_asset()
    put_state(db, asset)
    for terminal in ("entity_impact", "ground_impact", "detonated", "dud", "other"):
        put_launch(db, asset, terminal, at(40))
    assert read(db, asset).launches_unresolved == 0
    put_launch(db, asset, "unresolved", at(41))
    put_launch(db, asset, "unresolved", at(43))
    state = read(db, asset)
    assert (state.launches_unresolved, state.launches_unresolved_at) == (2, at(43))
    assert state.launches_in_flight == 0


def test_the_counts_are_integers_the_check_can_compare(db):
    asset = new_asset()
    put_state(db, asset)
    put_launch(db, asset, None, at(5))
    state = read(db, asset)
    for value in (state.launches_in_flight, state.munitions_in_flight,
                  state.launches_unresolved):
        assert type(value) is int


# --- the asset id is a bound value -------------------------------------------

# Spliced into the statement in place of being bound, this id would make the
# WHERE clause true for every row.
HOSTILE = "' OR '1'='1"


def test_an_asset_id_with_a_quote_matches_nothing_else(db):
    put_state(db, new_asset(), emitting=True, emitting_at=at(1))
    assert read(db, uuid.uuid4().hex + HOSTILE) is None


def test_an_asset_stored_under_such_an_id_is_read_by_exactly_that_id(db):
    asset = uuid.uuid4().hex + HOSTILE
    put_state(db, asset, emitting=True, emitting_at=at(3))
    put_launch(db, asset, None, at(4))
    put_launch(db, new_asset(), None, at(5))
    state = read(db, asset)
    assert (state.emitting, state.launches_in_flight) == (True, 1)


# --- the transaction ---------------------------------------------------------

class Watched:
    """Stands in front of a real connection: counts the reads, can run a step
    after the first one, and records the transaction's settings and whether
    the connection was closed."""

    def __init__(self, conn, after_first=None):
        self._conn, self._after_first = conn, after_first
        self.reads, self.settings, self.closed = 0, None, False

    def transaction(self, **kw):
        return self._conn.transaction(**kw)

    async def fetchrow(self, sql, *args):
        row = await self._conn.fetchrow(sql, *args)
        self.reads += 1
        if self.reads == 1:
            self.settings = (
                await self._conn.fetchval("SELECT current_setting('transaction_read_only')"),
                await self._conn.fetchval("SELECT current_setting('transaction_isolation')"))
            if self._after_first is not None:
                await self._after_first()
        return row

    async def close(self):
        self.closed = True
        await self._conn.close()


def watched_connect(seen: list, after_first=None):
    async def connect(dsn):
        seen.append(Watched(await asyncpg.connect(dsn), after_first))
        return seen[-1]
    return connect


def test_the_four_reads_run_read_only_at_repeatable_read_and_the_connection_is_closed(db):
    asset, seen = new_asset(), []
    put_state(db, asset)
    read(db, asset, connect=watched_connect(seen))
    assert len(seen) == 1
    assert seen[0].reads == 4
    assert seen[0].settings == ("on", "repeatable read")
    assert seen[0].closed is True


def test_a_round_committed_between_the_reads_is_not_seen_by_this_read(db):
    # The four reads agree with each other: a launch committed by another
    # connection after the first statement is not in this read's counts, and
    # is in the next read's.
    asset, seen = new_asset(), []
    put_state(db, asset)
    put_launch(db, asset, None, at(1))

    async def another_connection_commits():
        await _execute(
            db,
            'INSERT INTO effector_launch ("event_urn", "launcher_asset_id", "munition_type",'
            ' "quantity", "launched_at", "terminal_state", "updated_at")'
            " VALUES ($1, $2, '2.2.225.1.1.1.0', 1, $3, NULL, $4)",
            f"urn:test:{uuid.uuid4().hex}", asset, T0, at(2))

    state = read(db, asset, connect=watched_connect(seen, another_connection_commits))
    assert (state.launches_in_flight, state.launches_in_flight_at) == (1, at(1))
    after = read(db, asset)
    assert (after.launches_in_flight, after.launches_in_flight_at) == (2, at(2))


def test_no_row_stops_after_the_first_statement_and_still_closes(db):
    seen = []
    assert read(db, new_asset(), connect=watched_connect(seen)) is None
    assert (seen[0].reads, seen[0].closed) == (1, True)


def test_a_failing_statement_raises_and_the_connection_is_closed(db):
    # A table the read names is taken away for the length of this test. The
    # error comes out as an exception, which is what the caller's "not yet
    # checked" path waits on, and the connection does not leak.
    asset, seen = new_asset(), []
    put_state(db, asset)
    run_sql(db, "ALTER TABLE munition_track RENAME TO munition_track_away")
    try:
        with pytest.raises(asyncpg.UndefinedTableError):
            read(db, asset, connect=watched_connect(seen))
    finally:
        run_sql(db, "ALTER TABLE munition_track_away RENAME TO munition_track")
    assert seen[0].closed is True
    assert read(db, asset) is not None


# --- the start-up check and the statements agree -----------------------------

def test_the_start_up_column_check_passes_on_these_tables(db):
    asyncio.run(intake.require_interlock_columns(db))


def test_a_write_inside_the_read_only_transaction_is_refused_by_the_server(db):
    # Shown directly, so the setting above is known to mean what it says here.
    async def attempt():
        conn = await asyncpg.connect(db)
        try:
            async with conn.transaction(readonly=True, isolation="repeatable_read"):
                await conn.execute(
                    "INSERT INTO telemetry_latest_state (asset_id) VALUES ($1)", new_asset())
        finally:
            await conn.close()

    with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
        asyncio.run(attempt())
