"""Unit tests for egress/startup.py — R6b named startup refusals.

No real broker, no real postgres: `require_topics` takes anything shaped
like confluent_kafka's `AdminClient` (a `.list_topics(timeout=...)`
returning an object with `.topics`); `require_tables` takes an injected
async `connect` returning a fake connection with `fetchval`/`close`.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from startup import require_columns, require_tables, require_topics, store_dsn_from_env  # noqa: E402


# --- require_topics -----------------------------------------------------


class _FakeMetadata:
    def __init__(self, topic_names: list[str]) -> None:
        self.topics = {name: object() for name in topic_names}


class _FakeAdmin:
    def __init__(self, topic_names: list[str]) -> None:
        self._metadata = _FakeMetadata(topic_names)

    def list_topics(self, timeout: float = 10.0):
        return self._metadata


class _UnreachableAdmin:
    def list_topics(self, timeout: float = 10.0):
        raise RuntimeError("broker unreachable")


def test_require_topics_all_present_proceeds():
    admin = _FakeAdmin(["topic-a", "topic-b"])
    require_topics(admin, ["topic-a", "topic-b"])  # must not raise/exit


def test_require_topics_missing_topic_exits_3_with_one_line(caplog):
    admin = _FakeAdmin(["topic-a"])
    with pytest.raises(SystemExit) as exc_info:
        require_topics(admin, ["topic-a", "topic-missing"])
    assert exc_info.value.code == 3
    lines = [r.message for r in caplog.records if "STARTUP_REFUSED" in r.message]
    assert lines == ["STARTUP_REFUSED missing_topic topic-missing"]


def test_require_topics_several_missing_logs_one_line_each(caplog):
    admin = _FakeAdmin([])
    with pytest.raises(SystemExit) as exc_info:
        require_topics(admin, ["topic-b", "topic-a"])
    assert exc_info.value.code == 3
    lines = [r.message for r in caplog.records if "STARTUP_REFUSED" in r.message]
    assert lines == [
        "STARTUP_REFUSED missing_topic topic-a",
        "STARTUP_REFUSED missing_topic topic-b",
    ]


def test_require_topics_unreachable_broker_exits_3(caplog):
    with pytest.raises(SystemExit) as exc_info:
        require_topics(_UnreachableAdmin(), ["topic-a"])
    assert exc_info.value.code == 3
    assert any(
        r.message.startswith("STARTUP_REFUSED unreachable broker")
        for r in caplog.records
    )


def test_require_topics_empty_list_proceeds():
    require_topics(_UnreachableAdmin(), [])  # nothing wanted, nothing checked


# --- require_tables -------------------------------------------------------


class _FakeConn:
    def __init__(self, existing: set[str]) -> None:
        self._existing = existing
        self.closed = False

    async def fetchval(self, query: str, table: str) -> Any:
        return table if table in self._existing else None

    async def close(self) -> None:
        self.closed = True


def _fake_connect(existing: set[str]):
    async def connect(dsn: str) -> _FakeConn:
        return _FakeConn(existing)
    return connect


def _unreachable_connect():
    async def connect(dsn: str):
        raise OSError("postgres unreachable")
    return connect


def test_require_tables_all_present_proceeds():
    asyncio.run(require_tables(
        "postgres://stand-in", ["intake_records"],
        connect=_fake_connect({"intake_records"}),
    ))  # must not raise/exit


def test_require_tables_missing_table_exits_3_with_one_line(caplog):
    with pytest.raises(SystemExit) as exc_info:
        asyncio.run(require_tables(
            "postgres://stand-in", ["intake_records", "ghost_table"],
            connect=_fake_connect({"intake_records"}),
        ))
    assert exc_info.value.code == 3
    lines = [r.message for r in caplog.records if "STARTUP_REFUSED" in r.message]
    assert lines == ["STARTUP_REFUSED missing_table ghost_table"]


def test_require_tables_unreachable_postgres_exits_3(caplog):
    with pytest.raises(SystemExit) as exc_info:
        asyncio.run(require_tables(
            "postgres://stand-in", ["intake_records"],
            connect=_unreachable_connect(),
        ))
    assert exc_info.value.code == 3
    assert any(
        r.message.startswith("STARTUP_REFUSED unreachable postgres")
        for r in caplog.records
    )


def test_require_tables_closes_the_connection_even_when_missing():
    conn_holder: list[_FakeConn] = []

    async def connect(dsn: str) -> _FakeConn:
        conn = _FakeConn(set())
        conn_holder.append(conn)
        return conn

    with pytest.raises(SystemExit):
        asyncio.run(require_tables("postgres://stand-in", ["ghost_table"], connect=connect))
    assert conn_holder[0].closed is True


def test_require_tables_empty_list_proceeds():
    asyncio.run(require_tables(
        "postgres://stand-in", [], connect=_unreachable_connect(),
    ))  # nothing wanted, nothing checked


# --- store_dsn_from_env: PG* environment first, DSN only as compose fallback


def _clear_store_env(monkeypatch):
    for k in ("POSTGRES_DSN", "PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD"):
        monkeypatch.delenv(k, raising=False)


def test_store_dsn_set_is_used(monkeypatch):
    _clear_store_env(monkeypatch)
    monkeypatch.setenv("POSTGRES_DSN", "postgres://u:pw-test-only@h:5432/d")
    monkeypatch.setenv("PGHOST", "ignored")
    assert store_dsn_from_env() == "postgres://u:pw-test-only@h:5432/d"


def test_store_pghost_only_connects_with_dsn_none(monkeypatch):
    import asyncio
    import sys
    import types

    _clear_store_env(monkeypatch)
    monkeypatch.setenv("PGHOST", "db.internal")
    monkeypatch.setenv("PGPASSWORD", "pw-test-only")
    dsn = store_dsn_from_env()
    assert dsn is None

    seen = []

    class _Conn:
        async def fetchval(self, *a):
            return "x"

        async def close(self):
            pass

    async def fake_connect(*args, **kwargs):
        seen.append(args)
        return _Conn()

    fake = types.SimpleNamespace(connect=fake_connect)
    monkeypatch.setitem(sys.modules, "asyncpg", fake)
    asyncio.run(require_tables(dsn, ["intake_records"]))
    assert seen == [(None,)]


def test_store_neither_set_exits(monkeypatch):
    _clear_store_env(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        store_dsn_from_env()
    assert exc.value.code == 2


# --- require_columns ------------------------------------------------------


class _ColumnsConn:
    def __init__(self, columns: dict[str, set[str]]) -> None:
        self._columns = columns
        self.closed = False

    async def fetch(self, query: str, table: str) -> list[dict]:
        return [{"attname": c} for c in sorted(self._columns.get(table, ()))]

    async def close(self) -> None:
        self.closed = True


def _columns_connect(columns: dict[str, set[str]], holder: list | None = None):
    async def connect(dsn: str) -> _ColumnsConn:
        conn = _ColumnsConn(columns)
        if holder is not None:
            holder.append(conn)
        return conn
    return connect


def test_require_columns_all_present_proceeds():
    asyncio.run(require_columns(
        "postgres://stand-in", {"intake_records": ["label", "label_key"]},
        connect=_columns_connect({"intake_records": {"kind", "label", "label_key"}}),
    ))  # must not raise/exit


def test_require_columns_names_every_missing_column_and_exits_3(caplog):
    with pytest.raises(SystemExit) as exc_info:
        asyncio.run(require_columns(
            "postgres://stand-in", {"intake_records": ["kind", "label", "label_key"]},
            connect=_columns_connect({"intake_records": {"kind"}}),
        ))
    assert exc_info.value.code == 3
    lines = [r.message for r in caplog.records if "STARTUP_REFUSED" in r.message]
    assert lines == ["STARTUP_REFUSED missing_column intake_records.label",
                     "STARTUP_REFUSED missing_column intake_records.label_key"]


def test_require_columns_one_missing_names_only_that_one(caplog):
    with pytest.raises(SystemExit):
        asyncio.run(require_columns(
            "postgres://stand-in", {"intake_records": ["label", "label_key"]},
            connect=_columns_connect({"intake_records": {"label"}}),
        ))
    lines = [r.message for r in caplog.records if "STARTUP_REFUSED" in r.message]
    assert lines == ["STARTUP_REFUSED missing_column intake_records.label_key"]


def test_require_columns_a_missing_table_is_left_to_require_tables():
    asyncio.run(require_columns(
        "postgres://stand-in", {"ghost_table": ["label_key"]},
        connect=_columns_connect({}),
    ))  # no such table: require_tables reports it, this does not


def test_require_columns_closes_the_connection_even_when_missing():
    holder: list[_ColumnsConn] = []
    with pytest.raises(SystemExit):
        asyncio.run(require_columns(
            "postgres://stand-in", {"intake_records": ["label_key"]},
            connect=_columns_connect({"intake_records": {"kind"}}, holder)))
    assert holder[0].closed is True


def test_require_columns_unreachable_postgres_exits_3(caplog):
    with pytest.raises(SystemExit) as exc_info:
        asyncio.run(require_columns(
            "postgres://stand-in", {"intake_records": ["label_key"]},
            connect=_unreachable_connect()))
    assert exc_info.value.code == 3


def test_require_columns_nothing_wanted_proceeds():
    asyncio.run(require_columns("postgres://stand-in", {}, connect=_unreachable_connect()))


def test_the_intake_checks_every_column_its_insert_writes():
    import intake
    src = Path(intake.__file__).read_text()
    insert = src.split("INSERT INTO intake_records (", 1)[1].split(")", 1)[0]
    written = {c.strip() for c in insert.split(",")}
    assert written == set(intake.INTAKE_RECORD_COLUMNS)
