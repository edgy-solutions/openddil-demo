"""The intake row carries the record's label (label_carry.py, and IntakeStore.upsert's columns)."""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from intake import IntakeStore, run_poll  # noqa: E402
from label_carry import label_columns  # noqa: E402
import test_intake as ti  # noqa: E402


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _rec(label) -> dict:
    return {"provenance": {"label": label}}


def test_no_label_leaves_both_columns_null():
    for rec in ({}, {"provenance": {}}, {"provenance": "x"}, _rec(None), _rec("x"), _rec([]),
                _rec({}), _rec({"key": ""}), _rec({"key": None, "body": _b64(b"{}")}),
                _rec({"key": 7})):
        assert label_columns(rec) == (None, None)


def test_a_refusal_keeps_its_key_and_drops_the_body():
    assert label_columns(_rec({"key": "refused:dimension_missing"})) == ("refused:dimension_missing", None)
    assert label_columns(_rec({"key": "refused:no_policy", "body": _b64(b'{"a":1}')})) == ("refused:no_policy", None)


@pytest.mark.parametrize("reason", ["", "Bad", "a b", "a:b", "x-y", "caf\u00e9"])
def test_a_malformed_reason_is_replaced(reason):
    assert label_columns(_rec({"key": "refused:" + reason, "body": _b64(b"{}")})) == (
        "refused:reason_malformed", None)


def test_a_good_body_is_decoded():
    body = {"a": [1, 2], "b": {"c": "d"}}
    assert label_columns(_rec({"key": "k1", "body": _b64(json.dumps(body).encode())})) == ("k1", body)


@pytest.mark.parametrize("body,step", [
    ("!!not base64!!", "base64"),
    (None, "base64"),
    (7, "base64"),
    (_b64(b"\xff\xfe\xfa"), "utf8"),
    (_b64(b"{not json"), "json"),
    (_b64(b"[1, 2]"), "not_object"),
    (_b64(b'"s"'), "not_object"),
    (_b64(b"null"), "not_object"),
])
def test_each_undecodable_step_is_named(body, step):
    rec = _rec({"key": "k1"} if body is None else {"key": "k1", "body": body})
    assert label_columns(rec) == ("k1", {"undecodable": step})


# --- the INSERT ... ON CONFLICT ----------------------------------------------

class _Db:
    """A stand-in for asyncpg: one table keyed by (kind, key); the statement's own text decides
    which columns a conflict replaces."""

    def __init__(self):
        self.rows, self.sql = {}, []

    async def execute(self, sql, *args):
        self.sql.append(sql)
        cols = [c.strip() for c in sql.split("intake_records (", 1)[1].split(")", 1)[0].split(",")]
        row = dict(zip(cols, args))
        k = (row["kind"], row["key"])
        if k in self.rows:
            updated = {c.split("=")[0].strip()
                       for c in sql.split("DO UPDATE SET", 1)[1].split(",")}
            self.rows[k].update({c: v for c, v in row.items() if c in updated})
        else:
            self.rows[k] = row

    async def close(self):
        pass


@pytest.fixture
def db(monkeypatch):
    d = _Db()

    async def connect(dsn):
        return d
    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(connect=connect))
    return d


def _upsert(store, **kw):
    base = dict(kind="q", key="k", originator_nation="ATL", releasable_to=[], owning_tier="t",
                body={}, body_sha256="s", decision={}, decided_at=datetime.now(timezone.utc))
    asyncio.run(store.upsert(**{**base, **kw}))


def test_the_insert_names_both_columns_in_values_and_in_the_update(db):
    _upsert(IntakeStore("dsn"), label={"a": 1}, label_key="k1")
    sql = db.sql[0]
    assert "label, label_key" in sql and "$11" in sql
    assert "label = EXCLUDED.label" in sql and "label_key = EXCLUDED.label_key" in sql
    row = db.rows[("q", "k")]
    assert json.loads(row["label"]) == {"a": 1} and row["label_key"] == "k1"


def test_an_upsert_replaces_or_clears_an_earlier_label(db):
    store = IntakeStore("dsn")
    _upsert(store, label={"a": 1}, label_key="k1")
    _upsert(store, label={"b": 2}, label_key="k2")
    row = db.rows[("q", "k")]
    assert json.loads(row["label"]) == {"b": 2} and row["label_key"] == "k2"
    _upsert(store, label=None, label_key="refused:no_policy")
    row = db.rows[("q", "k")]
    assert row["label"] is None and row["label_key"] == "refused:no_policy"
    _upsert(store)
    row = db.rows[("q", "k")]
    assert row["label"] is None and row["label_key"] is None


def test_run_poll_hands_the_store_the_records_label():
    entry = ti.make_entry()
    store = ti._FakeStore()
    label = {"key": "k1", "body": _b64(b'{"a":1}')}
    art = ti.artifact(provenance={"label": label})
    asyncio.run(run_poll(
        entry, ti.QUOTE_DECL, ti.VALIDATE_QUOTE,
        fetch=ti._fetch_one(art), store=store, answered=ti.answered_map_with("rec-1"),
        gate_for=lambda subject: ti.resolved_gate(),
        produce=lambda topic, value, key: None, counters={}, now=ti.NOW,
    ))
    assert len(store.upserts) == 1
    assert (store.upserts[0]["label_key"], store.upserts[0]["label"]) == ("k1", {"a": 1})
