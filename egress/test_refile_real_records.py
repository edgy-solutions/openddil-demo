"""A refile after a resolve gets a new occurrence id, on records shaped as the
configuration service emits them.

`test_occurrence_refile.py` proves the contract on hand-made records of four
keys. Those carry no `discrepancy_id`. A record as the service emits it does,
and that id is THE SAME on a refile as on the episode it follows (a uuid5 of
asset, component and fault code). An occurrence id taken from it would reuse
the old case. This test feeds six records the service itself built.

The fixture `testdata/asset-cm-state-refile.jsonl` was captured from the
service's own emission code (its handlers run against a stub context, the
published `asset-cm-state` values parsed and re-dumped as compact JSON). The
values are invented: one asset, one fault, two reporters. Steps: opened,
revised, resolved, refiled, resolved, refiled again.

Run: `python -m pytest egress/test_refile_real_records.py -q` from openddil-demo/.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from assembler import episode_key, record_key  # noqa: E402
from test_assembler import _feed_cm  # noqa: E402
from test_occurrence_refile import _state, _Wire  # noqa: E402

FIXTURE = Path(__file__).parent / "testdata" / "asset-cm-state-refile.jsonl"
ASSET, COMPONENT, FAULT, EDGE = "dis:9:9:9001", "slot_a", "F-1234", "edge-03"
OPEN, REVISION, CLOSED_1, REFILE_1, CLOSED_2, REFILE_2 = range(6)


def _load():
    with FIXTURE.open(encoding="utf-8", newline="") as f:
        return [json.loads(line) for line in f.read().split("\n") if line]


def _open_entry(cm):
    (entry,) = cm["manual_discrepancies"]
    return entry


def _assemble(state, cm):
    """One cm-state record through the assembler: the produced records."""
    sink: list = []
    _feed_cm(state, cm, sink)
    return [(json.loads(payload), key) for _topic, payload, key in sink]


def test_fixture_guard_records_have_the_shape_the_tests_need():
    r = _load()
    assert len(r) == 6
    ids = {_open_entry(r[i])["discrepancy_id"] for i in (OPEN, REVISION, REFILE_1, REFILE_2)}
    assert len(ids) == 1
    t = [_open_entry(r[i])["detected_at_ns"] for i in (OPEN, REVISION, REFILE_1, REFILE_2)]
    assert t[0] == t[1]
    assert len({t[0], t[2], t[3]}) == 3
    for i in (CLOSED_1, CLOSED_2):
        assert r[i]["manual_discrepancies"] == []
    for cm in r:
        assert cm["originator_nation"] and cm["edge_id"]
        for key in ("originator_nation", "releasable_to", "edge_id", "region_id", "discrepancies"):
            assert key in cm
        assert cm["asset_id"] == ASSET and cm["edge_id"] == EDGE


def test_sequence_through_one_state_and_one_wire_gives_three_cases():
    r = _load()
    state, wire = _state(), _Wire()
    outcome, records = {}, {}
    for i, cm in enumerate(r):
        records[i] = _assemble(state, cm)
        outcome[i] = [wire.deliver(rec) for rec, _k in records[i]]
    assert outcome[OPEN] == [{"delivered": 1}]
    assert outcome[REVISION] == [{"duplicate": 1}]
    assert records[CLOSED_1] == [] and records[CLOSED_2] == []
    assert outcome[REFILE_1] == [{"delivered": 1}]
    assert outcome[REFILE_2] == [{"delivered": 1}]
    assert len(wire.posts) == 3

    ids = [records[i][0][0]["event_id"] for i in (OPEN, REFILE_1, REFILE_2)]
    assert len(set(ids)) == 3
    assert records[REVISION][0][0]["event_id"] == ids[0]
    for i, event_id in zip((OPEN, REFILE_1, REFILE_2), ids):
        assert wire.store._rows[("to-a", event_id)]["case_id"] == event_id
        assert records[i][0][1] == event_id.encode()
    assert [p["event_id"] for p in wire.posts] == ids
    assert len(wire.store._rows) == 3
    episodes = {records[i][0][0]["episode_id"] for i in (OPEN, REFILE_1, REFILE_2)}
    assert episodes == {episode_key("KindA", EDGE, ASSET, COMPONENT, FAULT)}


def test_the_id_does_not_come_from_the_discrepancy_id():
    r = _load()
    state = _state()
    for i, cm in enumerate(r):
        out = _assemble(state, cm)
        if i not in (OPEN, REFILE_1, REFILE_2):
            continue
        entry = _open_entry(cm)
        rec = out[0][0]
        assert rec["event_id"] != entry["discrepancy_id"]
        assert rec["episode_id"] != entry["discrepancy_id"]
        assert rec["event_id"] == record_key(
            "KindA", EDGE, ASSET, COMPONENT, FAULT, entry["detected_at_ns"])


def test_restart_between_close_and_refile_keeps_the_id_and_delivers_once():
    r = _load()
    state, wire = _state(), _Wire()
    for i in (OPEN, REVISION, CLOSED_1):
        for rec, _k in _assemble(state, r[i]):
            wire.deliver(rec)
    expected = _assemble(state, r[REFILE_1])[0][0]["event_id"]  # no restart

    restarted = _assemble(_state(), r[REFILE_1])[0][0]  # a fresh state at step 4
    assert restarted["event_id"] == expected
    assert wire.deliver(restarted) == {"delivered": 1}
    assert len(wire.posts) == 2
    again = _assemble(_state(), r[REFILE_1])[0][0]  # a second fresh state
    assert wire.deliver(again) == {"duplicate": 1}
    assert len(wire.posts) == 2


def test_json_round_trip_keeps_the_id_and_the_time_has_sub_second_precision():
    r = _load()
    for i in (OPEN, REFILE_1, REFILE_2):
        cm = r[i]
        again = json.loads(json.dumps(cm, separators=(",", ":")))
        a = _assemble(_state(), cm)[0][0]["event_id"]
        b = _assemble(_state(), again)[0][0]["event_id"]
        assert a == b
        ns = _open_entry(again)["detected_at_ns"]
        assert isinstance(ns, int) and ns % 1_000_000 != 0
        assert ns % 1_000_000_000 != 0


def test_a_filing_while_the_fault_is_open_opens_no_new_case_and_posts_nothing():
    r = _load()
    state, wire = _state(), _Wire()
    first = _assemble(state, r[OPEN])[0][0]
    assert wire.deliver(first) == {"delivered": 1}
    assert len(wire.posts) == 1
    revision = _assemble(state, r[REVISION])[0][0]
    assert [s["event_id"] for s in _open_entry(r[REVISION])["sources"]] == ["ev-1", "ev-2"]
    assert revision["event_id"] == first["event_id"]
    assert wire.deliver(revision) == {"duplicate": 1}
    assert len(wire.posts) == 1


def test_two_openings_in_the_same_second_have_different_ids():
    ns = _open_entry(_load()[OPEN])["detected_at_ns"]
    args = ("KindA", EDGE, ASSET, COMPONENT, FAULT)
    assert record_key(*args, ns) != record_key(*args, ns + 1)
