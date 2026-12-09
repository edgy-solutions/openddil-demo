"""Tests for egress/handoff.py: the one-way hand-off process and its manifests
(ADR-0061 Decision 5; spec pieces 2 and 3).

Everything runs on fakes: a consumer, a producer, an in-memory ledger store
and a clock. No broker, no database, no network. The real-broker/Postgres
test is test_handoff_kafka.py.

Needs openddil_kinds / openddil_labels on PYTHONPATH (the image copies them
to /proto).
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import socket
import sys
import types
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import forwarder as forwarder_mod  # noqa: E402
import handoff  # noqa: E402
import manifest  # noqa: E402
from boundary_standin import TopicStandin  # noqa: E402
from gate import EgressGate  # noqa: E402
from kinds import Declarations  # noqa: E402
from openddil_labels import lk1  # noqa: E402
from routes import Route  # noqa: E402

T0 = 1_700_000_000.0
POLICY = "pol-a"
DECLARED = {"policy": POLICY, "v": 1,
            "dims": {"nation": {"author": "ATL", "release": ["ATL", "BDR"]}}}
DECLARED_KEY = lk1.compile_lk1(POLICY, "ATL", ["ATL", "BDR"])[0]
KIND_SHA = "d" * 64
LABEL_A = {"originator_nation": "ATL", "releasable_to": ["BDR"]}
LABEL_B = {"originator_nation": "BDR", "releasable_to": ["ATL"]}


def _label_key(label):
    return lk1.compile_lk1(POLICY, label["originator_nation"], label["releasable_to"])[0]


def _route(**over):
    fields = dict(
        name="r1", source_topic="src", destination="dest-a", sink_topic="sink-1", kind="Status",
        one_way=True, handoff_topic="hand-1", manifest_every_records=3, manifest_every_s=60,
        declared_label=DECLARED, declared_label_key=DECLARED_KEY, declared_by="owner")
    fields.update(over)
    return Route(**fields)


def _record(n, label=LABEL_A, **over):
    rec = {"id": f"e{n}", "n": n, "label": label}
    rec.update(over)
    return rec


class _Msg:
    def __init__(self, topic, key, value, partition=0, offset=0):
        self._t, self._k, self._v, self._p, self._o = topic, key, value, partition, offset

    def topic(self): return self._t
    def key(self): return self._k
    def value(self): return self._v
    def partition(self): return self._p
    def offset(self): return self._o
    def error(self): return None


def _msg(n, label=LABEL_A, *, offset=None, topic="sink-1", **over):
    rec = _record(n, label, **over)
    return _Msg(topic, rec["id"].encode(), json.dumps(rec).encode(),
                offset=n if offset is None else offset)


class _Clock:
    def __init__(self):
        self.t = T0

    def now(self):
        return self.t

    def sleep(self, d):
        self.t += d

    def advance(self, d):
        self.t += d


class _Consumer:
    def __init__(self, events, messages=()):
        self.events, self.messages, self.committed = events, list(messages), []

    paused = False

    def assignment(self):
        return [types.SimpleNamespace(topic="sink-1", partition=0)]

    def pause(self, parts): self.paused = True
    def resume(self, parts): self.paused = False
    def seek(self, tp): pass

    def poll(self, timeout):
        if self.paused:
            return None  # a paused partition yields nothing
        return self.messages.pop(0) if self.messages else None

    def commit(self, msg, asynchronous=False):
        self.events.append(("commit", msg.offset()))
        self.committed.append(msg)


class _Producer:
    """produce() queues; flush() reports each delivery. `fail` is a predicate
    on (topic, key) that makes the delivery report an error."""

    def __init__(self, events):
        self.events, self.sent, self.fail, self._queue = events, [], None, []

    def produce(self, topic, value=None, key=None, callback=None):
        self._queue.append((topic, value, key, callback))

    def flush(self, timeout=None):
        queue, self._queue = self._queue, []
        for topic, value, key, callback in queue:
            err = "broker said no" if self.fail and self.fail(topic, key) else None
            if err is None:
                self.sent.append((topic, key, value))
                self.events.append(("produce", topic, key))
            callback(err, None)


class _Store:
    """The in-memory ledger store, with the same guard the SQL has."""

    def __init__(self, events):
        self.events = events
        self.records, self.ledger, self.manifests = [], {}, []

    # records
    def assign_record(self, route, key, kind, kind_version, label_key, label, sha256,
                      src_topic, src_partition, src_offset, now):
        for r in self.records:
            if (r["route"], r["src_topic"], r["src_partition"], r["src_offset"]) == (
                    route, src_topic, src_partition, src_offset):
                return r["seq"]
        seq = 1 + max([r["seq"] for r in self.records if r["route"] == route], default=0)
        self.records.append(dict(
            route=route, seq=seq, key=key, kind=kind, kind_version=kind_version,
            label_key=label_key, label=label, sha256=sha256, src_topic=src_topic,
            src_partition=src_partition, src_offset=src_offset, recorded_at=now,
            handed_off_at=None, manifest_seq=None))
        self.events.append(("assign", seq))
        return seq

    def _ledger(self, route, event_id, outcome, topic, partition, offset, stamps, now):
        row = self.ledger.get((route, event_id))
        if row is None:
            self.ledger[(route, event_id)] = dict(
                outcome=outcome, http_status=None, case_id=None, topic=topic, partition=partition,
                kafka_offset=offset, first_recorded_at=now, recorded_at=now, **stamps)
        elif row["outcome"] not in ("delivered", "handed_off") or outcome == row["outcome"]:
            row.update(outcome=outcome, topic=topic, partition=partition, kafka_offset=offset,
                       recorded_at=now)

    def record_handed_off(self, route, seq, event_id, topic, partition, offset, stamps, now):
        self._ledger(route, event_id, "handed_off", topic, partition, offset, stamps, now)
        for r in self.records:
            if (r["route"], r["seq"]) == (route, seq) and r["handed_off_at"] is None:
                r["handed_off_at"] = now
        self.events.append(("handed_off", seq))

    def record_held(self, route, event_id, topic, partition, offset, stamps, now):
        self._ledger(route, event_id, "held", topic, partition, offset, stamps, now)
        self.events.append(("held", event_id))

    # manifests
    def open_batches(self, route):
        groups = {}
        for r in self.records:
            if r["route"] == route and r["handed_off_at"] is not None and r["manifest_seq"] is None:
                n, first = groups.get(r["label_key"], (0, None))
                groups[r["label_key"]] = (n + 1, r["handed_off_at"] if first is None else min(first, r["handed_off_at"]))
        return [(k, n, first) for k, (n, first) in groups.items()]

    def close_batch(self, route, label_key, limit, builder, now):
        mine = [m for m in self.manifests if m["route"] == route]
        last = max(mine, key=lambda m: m["seq"]) if mine else None
        rows = [r for r in sorted(self.records, key=lambda r: r["seq"])
                if r["route"] == route and r["handed_off_at"] is not None
                and r["manifest_seq"] is None and label_key is not None and r["label_key"] == label_key][:limit]
        if label_key is not None and not rows:
            return None
        built = builder(last["seq"] if last else 0, last["sha256"] if last else manifest.ZERO_SHA,
                        [dict(r) for r in rows])
        self.manifests.append(dict(
            route=route, seq=built.seq, sha256=built.sha256, prev_sha256=built.prev_sha256,
            label_key=built.label_key, heartbeat=built.heartbeat, count=built.count,
            body=json.loads(json.dumps(built.body)), state=built.state, created_at=now, sent_at=None))
        for r in rows:
            r["manifest_seq"] = built.seq
        return built

    def pending_manifests(self, route):
        return [dict(m) for m in sorted(self.manifests, key=lambda m: m["seq"])
                if m["route"] == route and m["state"] == "pending"]

    def mark_sent(self, route, seq, now):
        for m in self.manifests:
            if (m["route"], m["seq"]) == (route, seq):
                m["state"], m["sent_at"] = "sent", now

    def last_manifest_at(self, route):
        times = [m["created_at"] for m in self.manifests if m["route"] == route]
        return max(times) if times else None


class _Rig:
    pass


def _system():
    return handoff.load_system_kinds(handoff.DEFAULT_SYSTEM_KINDS_DIR)


def _gate(nations=("ATL", "BDR"), accepts=("Status", "EgressManifest"), trust=False):
    return EgressGate(
        "dest-a", nations, accepts=accepts, trust_on_behalf_of=trust,
        **handoff.manifest_gate_args(_system()))


def _rig(messages=(), *, route=None, gate=None, retry_max_s=10.0, store=None, start=True):
    rig = _Rig()
    rig.events = []
    rig.clock = _Clock()
    rig.route = route or _route()
    rig.consumer = _Consumer(rig.events, messages)
    rig.producer = _Producer(rig.events)
    rig.store = store or _Store(rig.events)
    rig.gate = gate or _gate()
    rig.build = lambda: handoff.Handoff(
        [rig.route], consumer=rig.consumer, producer=rig.producer, store=rig.store,
        declarations={"Status": Declarations(key="/id", label="/label")},
        kind_digests={"Status": KIND_SHA}, manifest_gates={rig.route.name: rig.gate},
        clock=rig.clock.now, sleep=rig.clock.sleep, poll_timeout=1.0, retry_max_s=retry_max_s)
    rig.h = rig.build()
    if start:
        rig.h.start()
    return rig


def _drain(rig):
    while rig.h.run_once():
        pass


def _records_sent(rig):
    return [s for s in rig.producer.sent if not s[1].startswith(b"r1:")]


def _manifests_sent(rig):
    return [s for s in rig.producer.sent if s[1].startswith(b"r1:")]


# --- piece 2: the per-message flow ----------------------------------------------

def test_an_admitted_record_is_produced_to_handoff_topic_with_identical_bytes_and_key():
    msg = _msg(1)
    rig = _rig([msg])
    _drain(rig)
    assert rig.producer.sent == [("hand-1", b"e1", msg.value())]


def test_a_handed_off_row_is_written_and_the_offset_commits_after_it():
    rig = _rig([_msg(1)])
    _drain(rig)
    row = rig.store.ledger[("r1", "e1")]
    assert row["outcome"] == "handed_off"
    assert row["http_status"] is None and row["case_id"] is None
    assert (row["topic"], row["partition"], row["kafka_offset"]) == ("sink-1", 0, 1)
    kinds = [e[0] for e in rig.events]
    assert kinds.index("produce") < kinds.index("handed_off") < kinds.index("commit")
    assert rig.store.records[0]["handed_off_at"] is not None


def test_the_produce_fails_until_the_retry_limit_the_record_is_recorded_held_and_committed():
    rig = _rig([_msg(1)], retry_max_s=5.0)
    rig.producer.fail = lambda topic, key: topic == "hand-1"
    _drain(rig)
    assert rig.producer.sent == []
    assert rig.store.ledger[("r1", "e1")]["outcome"] == "held"
    assert rig.store.records[0]["handed_off_at"] is None
    assert [m.offset() for m in rig.consumer.committed] == [1]
    assert rig.clock.t - T0 >= 5.0


def test_a_replay_of_the_same_source_position_reuses_its_seq_and_no_second_row_appears():
    rig = _rig([_msg(1, offset=7), _msg(1, offset=7)])
    _drain(rig)
    assert [r["seq"] for r in rig.store.records] == [1]
    assert len(_records_sent(rig)) == 2  # produced again; the far side deduplicates by key


def test_a_new_message_with_the_same_key_gets_a_new_seq_and_the_ledger_row_keeps_first_recorded_at():
    rig = _rig([_msg(1, offset=7)])
    _drain(rig)
    first = rig.store.ledger[("r1", "e1")]["first_recorded_at"]
    rig.clock.advance(5)
    rig.consumer.messages.append(_msg(1, offset=8))
    _drain(rig)
    assert [r["seq"] for r in rig.store.records] == [1, 2]
    row = rig.store.ledger[("r1", "e1")]
    assert row["first_recorded_at"] == first and row["recorded_at"] != first


def test_a_held_row_never_replaces_a_handed_off_row_in_the_guard():
    sql = handoff.LEDGER_GUARD
    assert "NOT IN ('delivered', 'handed_off')" in sql
    assert 'excluded."outcome" = "egress_delivered_events"."outcome"' in sql
    rig = _rig([_msg(1, offset=7)])
    _drain(rig)
    rig.store.record_held("r1", "e1", "sink-1", 0, 7, {}, rig.clock.now())
    assert rig.store.ledger[("r1", "e1")]["outcome"] == "handed_off"


def test_an_undecodable_message_is_not_handed_off_and_is_committed():
    bad = _Msg("sink-1", b"x", b"\xff not json", offset=3)
    rig = _rig([bad])
    _drain(rig)
    assert rig.producer.sent == [] and rig.store.records == []
    assert rig.h.counts["undecodable"] == 1
    assert [m.offset() for m in rig.consumer.committed] == [3]


def test_the_manifest_gate_reads_the_manifest_kinds_declared_key():
    """A one-way gate with no key pointer refuses everything (key_missing), so the
    manifest gate must carry EgressManifest's declared key pointer."""
    args = handoff.manifest_gate_args(_system())
    assert args["key_pointer"] == _system().declarations["EgressManifest"].key == "/key"
    assert args["one_way"] is True


def test_a_record_with_no_lk1_key_is_never_handed_off_and_is_recorded_held():
    unkeyable = {"originator_nation": None, "releasable_to": ["BDR"]}
    rig = _rig([_msg(1, label=unkeyable)])
    _drain(rig)
    assert rig.producer.sent == [] and rig.store.records == []
    assert rig.store.ledger[("r1", "e1")]["outcome"] == "held"
    assert rig.h.counts["label_unkeyable"] == 1
    assert len(rig.consumer.committed) == 1


def test_the_record_row_carries_the_gates_label_shape_the_route_policy_key_and_the_kind_digest():
    rig = _rig([_msg(1, label={"originator_nation": " ATL ", "releasable_to": ["BDR", "BDR", ""]})])
    _drain(rig)
    row = rig.store.records[0]
    assert row["label"] == LABEL_A
    assert row["label_key"] == _label_key(LABEL_A)
    assert row["kind_version"] == KIND_SHA
    assert row["sha256"] == handoff.sha256_hex(json.loads(rig.producer.sent[0][2]))


def test_the_retry_limit_must_be_positive():
    with pytest.raises(ValueError):
        _rig(retry_max_s=0, start=False)


def test_a_one_way_only_process_refuses_a_route_that_is_not_one_way():
    with pytest.raises(handoff.StartRefused) as exc:
        handoff.check_start([_route(one_way=False)], {"r1": _gate()}, {}, now=T0)
    assert "r1" in str(exc.value)


def test_startup_refuses_when_handoff_topic_has_two_partitions():
    with pytest.raises(handoff.StartRefused) as exc:
        handoff.check_start([_route()], {"r1": _gate()}, {"hand-1": 2}, now=T0)
    assert "r1" in str(exc.value) and "hand-1" in str(exc.value)
    handoff.check_start([_route()], {"r1": _gate()}, {"hand-1": 1}, now=T0)


def test_startup_refuses_when_trust_on_behalf_of_is_true():
    with pytest.raises(handoff.StartRefused) as exc:
        handoff.check_start([_route()], {"r1": _gate(trust=True)}, {"hand-1": 1}, now=T0)
    assert "r1" in str(exc.value) and "dest-a" in str(exc.value)


def test_the_partition_count_is_read_from_the_brokers_metadata():
    class _Part:  # one entry per partition, as confluent_kafka's TopicMetadata
        pass

    class _Topic:
        def __init__(self, n): self.partitions = {i: _Part() for i in range(n)}

    class _Meta:
        topics = {"hand-1": _Topic(1), "hand-2": _Topic(3)}

    class _Admin:
        def list_topics(self, timeout=10.0): return _Meta()

    assert handoff.partition_counts(_Admin(), ["hand-1", "hand-2"]) == {"hand-1": 1, "hand-2": 3}


def test_no_http_call_is_made_the_injected_post_is_never_called(monkeypatch):
    calls = []
    monkeypatch.setattr(forwarder_mod, "_default_post", lambda *a, **k: calls.append("post"))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: calls.append("urlopen"))
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: calls.append("connect"))
    rig = _rig([_msg(1), _msg(2), _msg(3)])
    _drain(rig)
    rig.clock.advance(61)
    rig.h.run_once()
    assert calls == []
    assert len(rig.producer.sent) >= 4


def test_the_handoff_imports_no_http_module_and_names_no_post():
    banned = {"http", "urllib", "requests", "httpx", "socket", "aiohttp", "ssl", "forwarder"}
    for name in ("handoff.py", "manifest.py", "canonical.py"):
        text = (Path(__file__).parent / name).read_text(encoding="utf-8")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
            for mod in mods:
                top = mod.split(".")[0]
                if name == "handoff.py" and top == "forwarder":
                    continue  # shared backoff, in-flight and commit helpers; see handoff.py
                assert top not in banned, f"{name} imports {mod}"
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert not {"post", "_default_post", "urlopen"} & names, name


def test_it_never_consumes_handoff_topic():
    rig = _rig([_msg(1)])
    subscribed = rig.h.topics()
    assert subscribed == ["sink-1"]
    assert "hand-1" not in subscribed


def test_logs_carry_route_seq_key_and_reason_only(caplog):
    caplog.set_level(logging.DEBUG, logger="egress.handoff")
    rig = _rig([_msg(1, label={"originator_nation": "ATL", "releasable_to": ["BDR"]}, secret="PAYLOAD-X")])
    rig.consumer.messages.append(_Msg("sink-1", b"bad", b"{", offset=9))
    _drain(rig)
    rig.clock.advance(61)
    rig.h.run_once()
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == "egress.handoff")
    assert "route=r1" in text and "seq=1" in text and "key=e1" in text
    for forbidden in ("ATL", "BDR", "PAYLOAD-X", "lk1", "releasable", "pol-a"):
        assert forbidden not in text


# --- piece 3: manifests ---------------------------------------------------------

def _manifest_bodies(rig):
    return [json.loads(m[2]) for m in _manifests_sent(rig)]


def test_every_records_reached_makes_one_manifest_with_the_right_count_chain_and_digest():
    rig = _rig([_msg(n) for n in range(1, 7)])
    _drain(rig)
    sent = _manifests_sent(rig)
    bodies = _manifest_bodies(rig)
    assert [b["count"] for b in bodies] == [3, 3]
    assert (bodies[0]["first_seq"], bodies[0]["last_seq"]) == (1, 3)
    assert (bodies[1]["first_seq"], bodies[1]["last_seq"]) == (4, 6)
    assert bodies[0]["prev_sha256"] == manifest.ZERO_SHA
    assert bodies[1]["prev_sha256"] == hashlib.sha256(sent[0][2]).hexdigest()
    stored = {m["seq"]: m for m in rig.store.manifests}
    assert stored[1]["sha256"] == hashlib.sha256(sent[0][2]).hexdigest()
    assert stored[1]["state"] == "sent" and stored[1]["sent_at"] is not None
    assert sent[0][1] == b"r1:1" and sent[0][0] == "hand-1"
    assert sent[0][2] == handoff.canonical_bytes(bodies[0])
    assert bodies[0]["label"] == LABEL_A


def test_every_s_elapsed_with_a_part_batch_lists_only_what_was_handed_off():
    rig = _rig([_msg(1), _msg(2)])
    _drain(rig)
    assert _manifests_sent(rig) == []
    rig.clock.advance(61)
    rig.h.run_once()
    bodies = _manifest_bodies(rig)
    assert len(bodies) == 1 and bodies[0]["count"] == 2
    assert [e["key"] for e in bodies[0]["entries"]] == ["e1", "e2"]
    assert bodies[0]["heartbeat"] is False


def test_a_held_record_is_never_listed_in_a_manifest():
    rig = _rig([_msg(1), _msg(2)], retry_max_s=3.0)
    rig.producer.fail = lambda topic, key: key == b"e1"
    _drain(rig)
    rig.clock.advance(61)
    rig.h.run_once()
    assert [e["key"] for e in _manifest_bodies(rig)[0]["entries"]] == ["e2"]


def test_records_of_two_label_keys_interleaved_make_two_manifests_each_with_one_label():
    rig = _rig([_msg(1, LABEL_A), _msg(2, LABEL_B), _msg(3, LABEL_A), _msg(4, LABEL_B)],
               route=_route(manifest_every_records=2))
    _drain(rig)
    bodies = _manifest_bodies(rig)
    assert len(bodies) == 2
    assert {json.dumps(b["label"], sort_keys=True) for b in bodies} == {
        json.dumps(LABEL_A, sort_keys=True), json.dumps(LABEL_B, sort_keys=True)}
    for b in bodies:
        assert len({e["label_key"] for e in b["entries"]}) == 1
    assert sorted(e["seq"] for b in bodies for e in b["entries"]) == [1, 2, 3, 4]
    assert [b["seq"] for b in bodies] == [1, 2]


def test_idle_for_every_s_makes_a_heartbeat_with_no_entries_and_the_declared_label_chained():
    rig = _rig([_msg(1), _msg(2), _msg(3)])
    _drain(rig)
    rig.clock.advance(30)
    rig.h.run_once()
    assert len(_manifests_sent(rig)) == 1  # nothing yet: a manifest was produced 30 s ago
    rig.clock.advance(31)
    rig.h.run_once()
    sent = _manifests_sent(rig)
    hb = json.loads(sent[1][2])
    assert hb["heartbeat"] is True and hb["count"] == 0 and hb["entries"] == []
    assert "first_seq" not in hb and "last_seq" not in hb
    assert hb["label"] == manifest.label_from_declared(DECLARED)
    assert hb["prev_sha256"] == hashlib.sha256(sent[0][2]).hexdigest()
    row = [m for m in rig.store.manifests if m["seq"] == 2][0]
    assert row["heartbeat"] is True and row["label_key"] is None and row["count"] == 0


def test_a_heartbeat_is_not_made_while_a_batch_is_open():
    rig = _rig([_msg(1)])
    _drain(rig)
    rig.clock.advance(59)
    rig.h.run_once()
    assert _manifests_sent(rig) == []


def test_a_crash_after_the_pending_row_and_before_the_produce_restarts_with_the_same_bytes_and_seq():
    rig = _rig([_msg(n) for n in range(1, 4)])
    rig.producer.fail = lambda topic, key: key.startswith(b"r1:")
    _drain(rig)
    assert _manifests_sent(rig) == []
    pending = rig.store.pending_manifests("r1")
    assert [m["seq"] for m in pending] == [1]
    expected = handoff.canonical_bytes(pending[0]["body"])
    # restart: new process, same tables, a producer that works
    rig.producer = _Producer(rig.events)
    rig.h = rig.build()
    rig.h.start()
    sent = _manifests_sent(rig)
    assert [(s[1], s[2]) for s in sent] == [(b"r1:1", expected)]
    assert hashlib.sha256(expected).hexdigest() == rig.store.manifests[0]["sha256"]
    assert rig.store.manifests[0]["state"] == "sent"
    assert rig.store.pending_manifests("r1") == []


def test_a_pending_manifest_that_could_not_be_produced_is_retried_before_any_new_manifest():
    rig = _rig([_msg(n) for n in range(1, 4)])
    rig.producer.fail = lambda topic, key: key.startswith(b"r1:")
    _drain(rig)
    rig.producer.fail = None
    rig.h.run_once()
    assert [s[1] for s in _manifests_sent(rig)] == [b"r1:1"]


def test_a_manifest_is_produced_only_after_every_record_it_lists_was_acknowledged():
    rig = _rig([_msg(n) for n in range(1, 4)])
    _drain(rig)
    order = [e[2] for e in rig.events if e[0] == "produce"]
    assert order == [b"e1", b"e2", b"e3", b"r1:1"]


def test_a_gate_refusal_at_run_time_stores_the_manifest_refused_and_the_next_chains_to_its_digest(caplog):
    caplog.set_level(logging.ERROR, logger="egress.handoff")
    rig = _rig([_msg(n) for n in range(1, 4)], gate=_gate(nations=("CAR",)))
    _drain(rig)
    assert _manifests_sent(rig) == []
    refused = rig.store.manifests[0]
    assert refused["state"] == "refused" and refused["seq"] == 1
    assert all(r["manifest_seq"] == 1 for r in rig.store.records)
    assert rig.h.counts["manifest_refused"] == 1
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    rig.h.manifest_gates["r1"] = _gate()
    rig.consumer.messages.extend(_msg(n) for n in range(4, 7))
    _drain(rig)
    second = _manifest_bodies(rig)[0]
    assert second["seq"] == 2 and second["prev_sha256"] == refused["sha256"]


def test_startup_refuses_when_accepts_lacks_egress_manifest():
    with pytest.raises(handoff.StartRefused) as exc:
        handoff.check_start([_route()], {"r1": _gate(accepts=("Status",))}, {"hand-1": 1}, now=T0)
    assert "r1" in str(exc.value) and "EgressManifest" in str(exc.value)


def test_startup_refuses_when_the_trial_heartbeat_is_refused_and_never_produces_it():
    rig = _rig(gate=_gate(nations=("CAR",)), start=False)
    with pytest.raises(handoff.StartRefused) as exc:
        handoff.check_start([rig.route], {"r1": rig.gate}, {"hand-1": 1}, now=T0)
    assert "r1" in str(exc.value)
    assert rig.producer.sent == [] and rig.store.manifests == []


def test_the_far_side_stand_in_reads_the_stream_and_verify_passes_a_clean_one():
    rig = _rig([_msg(n) for n in range(1, 4)] + [_msg(4)])
    _drain(rig)
    rig.clock.advance(61)
    rig.h.run_once()

    class _Far:
        def __init__(self, sent):
            self.q = [_Msg(t, k, v, offset=i) for i, (t, k, v) in enumerate(sent)]

        def poll(self, timeout):
            return self.q.pop(0) if self.q else None

    standin = TopicStandin(_Far(rig.producer.sent), "hand-1")
    standin.drain(100, 0.0)
    manifests = [m.value for m in standin.manifests()]
    records = [(m.key, m.value) for m in standin.records()]
    assert len(manifests) == 2 and len(records) == 4
    assert manifest.verify(manifests, records) == []
    # and it can fail: drop a record
    assert [f.kind for f in manifest.verify(manifests, records[:2] + records[3:])] == ["record_missing"]
