"""Unit tests for egress/routes.py — ADR-0043.

Run: `python -m pytest egress/test_routes.py -q` from openddil-demo/.

No Kafka: `run_once` is exercised with fake consumer and producer objects
(the same injection seam test_gate.py uses for the PDP answer), so
confluent_kafka is never imported here.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import delivery  # noqa: E402
import routes as routes_mod  # noqa: E402
from gate import ADMIT, REASON_NO_OVERLAP, EgressGate  # noqa: E402
from routes import Route, RouteError, load_routes, run_once  # noqa: E402


def _write_routes(tmp_path, entries) -> str:
    path = tmp_path / "routes.json"
    path.write_text(json.dumps(entries))
    return str(path)


# --- load_routes --------------------------------------------------------

def test_env_fallback_reproduces_todays_single_route(monkeypatch):
    monkeypatch.delenv("OPENDDIL_EGRESS_ROUTES_PATH", raising=False)
    result = load_routes(None, known_kinds=())
    assert result == [Route(
        name=None,
        source_topic=routes_mod.SOURCE_TOPIC,
        destination=routes_mod.DESTINATION,
        sink_topic=routes_mod.SINK_TOPIC,
        kind=None,
        group=None,
    )]


def test_duplicate_name_fails_naming_the_entry(tmp_path):
    path = _write_routes(tmp_path, [
        {"name": "r1", "source_topic": "t1", "destination": "system:dest-a", "sink_topic": "s1"},
        {"name": "r1", "source_topic": "t2", "destination": "system:dest-b", "sink_topic": "s2"},
    ])
    with pytest.raises(RouteError) as exc:
        load_routes(path, known_kinds=())
    assert "r1" in str(exc.value)


def test_unknown_kind_fails_naming_the_entry(tmp_path):
    path = _write_routes(tmp_path, [
        {"name": "r1", "source_topic": "t1", "destination": "system:dest-a",
         "sink_topic": "s1", "kind": "KindA"},
    ])
    with pytest.raises(RouteError) as exc:
        load_routes(path, known_kinds=())
    assert "r1" in str(exc.value)
    assert "KindA" in str(exc.value)


def test_per_route_group_fails_naming_the_entry(tmp_path):
    path = _write_routes(tmp_path, [
        {"name": "r1", "source_topic": "t1", "destination": "system:dest-a",
         "sink_topic": "s1", "group": "custom-group"},
    ])
    with pytest.raises(RouteError) as exc:
        load_routes(path, known_kinds=())
    assert "r1" in str(exc.value)
    assert "not supported in this pass" in str(exc.value)


def test_a_known_kind_loads_cleanly(tmp_path):
    path = _write_routes(tmp_path, [
        {"name": "r1", "source_topic": "t1", "destination": "system:dest-a",
         "sink_topic": "s1", "kind": "KindA"},
    ])
    loaded = load_routes(path, known_kinds=["KindA"])
    assert loaded == [Route(
        name="r1", source_topic="t1", destination="system:dest-a",
        sink_topic="s1", kind="KindA", group=None,
    )]


# --- run_once: the fan-out ------------------------------------------------

class _FakeMessage:
    def __init__(self, topic, key, value):
        self._topic, self._key, self._value = topic, key, value

    def topic(self):
        return self._topic

    def key(self):
        return self._key

    def value(self):
        return self._value

    def error(self):
        return None


class _FakeConsumer:
    def __init__(self, messages):
        self._messages = list(messages)
        self.committed = []

    def poll(self, timeout):
        if not self._messages:
            return None
        return self._messages.pop(0)

    def commit(self, msg, asynchronous=False):
        self.committed.append(msg)


class _FakeProducer:
    """`produce` only queues a callback; `flush` is what actually invokes
    it — the same two-step shape `delivery.send_one` relies on against a
    real `confluent_kafka.Producer`. `fail=True` has every delivery report
    back an error, standing in for a broker that refused the write."""

    def __init__(self, *, fail=False):
        self.produced = []
        self.fail = fail
        self._pending = []

    def produce(self, topic, value=None, key=None, callback=None):
        self.produced.append((topic, value, key))
        self._pending.append((callback, topic, key))

    def poll(self, timeout):
        pass

    def flush(self, timeout):
        for callback, topic, key in self._pending:
            if callback is not None:
                callback(f"broker refused {topic}" if self.fail else None, None)
        self._pending.clear()
        return 0


def test_two_route_fan_out_decides_both_produces_only_admitted_commits_once(monkeypatch):
    route_a = Route(name="to-a", source_topic="asset-status",
                     destination="system:dest-a", sink_topic="sink-a")
    route_b = Route(name="to-b", source_topic="asset-status",
                     destination="system:dest-b", sink_topic="sink-b")

    gate_a = EgressGate("system:dest-a", ["ATL"])  # will admit
    gate_b = EgressGate("system:dest-b", ["BDR"])  # will refuse: no overlap

    record = {"asset_id": "dis:1:1:1000", "originator_nation": "ATL", "releasable_to": []}
    message = _FakeMessage("asset-status", b"k1", json.dumps(record).encode())

    consumer = _FakeConsumer([message])
    producer = _FakeProducer()

    logged = []
    monkeypatch.setattr(routes_mod.EgressGate, "log",
                         staticmethod(lambda d: logged.append(d)))

    processed = run_once(
        consumer, producer,
        routes_by_topic={"asset-status": [route_a, route_b]},
        gates={route_a: gate_a, route_b: gate_b},
        decode=lambda payload: json.loads(payload.decode()),
        poll_timeout=1.0,
    )

    assert processed is True
    assert len(logged) == 2
    assert {d.route for d in logged} == {"to-a", "to-b"}
    by_route = {d.route: d for d in logged}
    assert by_route["to-a"].allowed and by_route["to-a"].reason == ADMIT
    assert not by_route["to-b"].allowed and by_route["to-b"].reason == REASON_NO_OVERLAP

    assert producer.produced == [("sink-a", message.value(), b"k1")]
    assert consumer.committed == [message]


def test_a_failed_sink_delivery_raises_and_the_offset_is_not_committed(monkeypatch):
    route_a = Route(name="to-a", source_topic="asset-status",
                     destination="system:dest-a", sink_topic="sink-a")
    gate_a = EgressGate("system:dest-a", ["ATL"])  # will admit

    record = {"asset_id": "dis:1:1:1000", "originator_nation": "ATL", "releasable_to": []}
    message = _FakeMessage("asset-status", b"k1", json.dumps(record).encode())

    consumer = _FakeConsumer([message])
    producer = _FakeProducer(fail=True)

    logged = []
    monkeypatch.setattr(routes_mod.EgressGate, "log",
                         staticmethod(lambda d: logged.append(d)))

    with pytest.raises(delivery.DeliveryFailed):
        run_once(
            consumer, producer,
            routes_by_topic={"asset-status": [route_a]},
            gates={route_a: gate_a},
            decode=lambda payload: json.loads(payload.decode()),
            poll_timeout=1.0,
        )

    # The DECISION was logged (the decision was made) even though the sink
    # write that followed it was never confirmed delivered.
    assert len(logged) == 1
    assert logged[0].allowed and logged[0].reason == ADMIT

    assert consumer.committed == []


# --- one-way routes (ADR-0061 Decision 5; spec piece 1) -----------------------

ONE_WAY_SCHEMA = {
    "x-closure": "enforce",
    "x-cross-domain": "eligible",
    "type": "object",
    "additionalProperties": False,
    "properties": {"asset_id": {"type": "string", "pattern": "^[a-z0-9:]{1,40}$"}},
}
LABEL = {
    "policy": "pol-a", "v": 1,
    "dims": {"nation": {"author": "ATL", "release": ["ATL", "BDR"]}},
}


def _ow(**over):
    entry = {
        "name": "ow1", "source_topic": "t1", "destination": "system:dest-a",
        "sink_topic": "stage1", "kind": "KindA", "one_way": True,
        "handoff_topic": "handoff1", "manifest": {"every_records": 10, "every_s": 60},
        "declared_label": LABEL, "declared_by": "site-a",
    }
    entry.update(over)
    return {k: v for k, v in entry.items() if v is not None}


def _load(tmp_path, entries, schemas=None, kinds=("KindA",)):
    if schemas is None:
        schemas = {"KindA": ONE_WAY_SCHEMA}
    return load_routes(_write_routes(tmp_path, entries), known_kinds=kinds, kind_schemas=schemas)


def test_1a_one_way_not_a_bool_is_refused(tmp_path):
    with pytest.raises(RouteError) as exc:
        _load(tmp_path, [_ow(one_way="yes")])
    assert "'ow1'" in str(exc.value) and "one_way" in str(exc.value)


@pytest.mark.parametrize("field", ["kind", "handoff_topic", "manifest", "declared_label", "declared_by"])
def test_1b_each_missing_field_is_named(tmp_path, field):
    with pytest.raises(RouteError) as exc:
        _load(tmp_path, [_ow(**{field: None})])
    assert "'ow1'" in str(exc.value) and field in str(exc.value)


def test_1b_all_missing_fields_are_named_together(tmp_path):
    entry = _ow(handoff_topic=None, manifest=None, declared_by=None)
    with pytest.raises(RouteError) as exc:
        _load(tmp_path, [entry])
    for field in ("handoff_topic", "manifest", "declared_by"):
        assert field in str(exc.value)


@pytest.mark.parametrize("manifest", [
    {"every_records": 0, "every_s": 60}, {"every_records": 1001, "every_s": 60},
    {"every_records": 10, "every_s": 0}, {"every_records": 10, "every_s": 3601},
    {"every_records": True, "every_s": 60}, {"every_records": 10}, "x",
])
def test_1b_a_malformed_manifest_is_refused(tmp_path, manifest):
    with pytest.raises(RouteError) as exc:
        _load(tmp_path, [_ow(manifest=manifest)])
    assert "'ow1'" in str(exc.value) and "manifest" in str(exc.value)


def test_1b_blank_declared_by_is_refused(tmp_path):
    with pytest.raises(RouteError) as exc:
        _load(tmp_path, [_ow(declared_by="  ")])
    assert "declared_by" in str(exc.value)


def test_1c_handoff_topic_equal_to_own_sink_topic_is_refused(tmp_path):
    with pytest.raises(RouteError) as exc:
        _load(tmp_path, [_ow(handoff_topic="stage1")])
    assert "'ow1'" in str(exc.value) and "handoff_topic" in str(exc.value)


def test_1c_handoff_topic_equal_to_another_routes_sink_topic_is_refused(tmp_path):
    other = {"name": "r2", "source_topic": "t2", "destination": "system:dest-b", "sink_topic": "handoff1"}
    with pytest.raises(RouteError) as exc:
        _load(tmp_path, [_ow(), other])
    assert "'ow1'" in str(exc.value) and "handoff1" in str(exc.value)


def test_1c_two_routes_sharing_a_handoff_topic_are_refused(tmp_path):
    second = _ow(name="ow2", sink_topic="stage2", source_topic="t2")
    with pytest.raises(RouteError) as exc:
        _load(tmp_path, [_ow(), second])
    assert "handoff1" in str(exc.value)


def test_1d_an_ineligible_kind_is_refused_with_the_load_refusals(tmp_path):
    schema = dict(ONE_WAY_SCHEMA, **{"x-closure": "report"})
    with pytest.raises(RouteError) as exc:
        _load(tmp_path, [_ow()], schemas={"KindA": schema})
    msg = str(exc.value)
    assert "'ow1'" in msg and "KindA" in msg and "eligible_in_report" in msg


def test_1d_an_undeclared_kind_is_refused(tmp_path):
    with pytest.raises(RouteError) as exc:
        _load(tmp_path, [_ow()], schemas={})
    assert "'ow1'" in str(exc.value) and "kind_undeclared" in str(exc.value)


def test_1d_a_one_way_route_cannot_load_without_the_schemas(tmp_path):
    path = _write_routes(tmp_path, [_ow()])
    with pytest.raises(RouteError) as exc:
        load_routes(path, known_kinds=("KindA",))
    assert "'ow1'" in str(exc.value)


def test_1e_one_way_and_not_on_one_destination_refuses_both_routes(tmp_path):
    plain = {"name": "r2", "source_topic": "t2", "destination": "system:dest-a", "sink_topic": "s2"}
    with pytest.raises(RouteError) as exc:
        _load(tmp_path, [_ow(), plain])
    assert "'ow1'" in str(exc.value) and "'r2'" in str(exc.value)


@pytest.mark.parametrize("label", [
    "x", {}, {"policy": "pol-a", "v": 1},
    {"policy": "Bad Policy", "v": 1, "dims": {"nation": {"author": "ATL", "release": None}}},
    {"policy": "pol-a", "v": 1, "dims": {"nation": {"author": "atl", "release": None}}},
    dict(LABEL, extra=1),
])
def test_1f_a_label_that_does_not_compile_is_refused(tmp_path, label):
    with pytest.raises(RouteError) as exc:
        _load(tmp_path, [_ow(declared_label=label)])
    assert "'ow1'" in str(exc.value) and "declared_label" in str(exc.value)


def test_a_correct_one_way_route_loads_with_its_fields(tmp_path):
    [r] = _load(tmp_path, [_ow()])
    assert r.one_way is True
    assert r.handoff_topic == "handoff1"
    assert r.manifest_every_records == 10 and r.manifest_every_s == 60
    assert r.declared_label == LABEL
    assert r.declared_by == "site-a"
    assert r.declared_label_key.startswith("lk1:")


def test_a_route_file_with_no_one_way_route_loads_as_before(tmp_path):
    path = _write_routes(tmp_path, [
        {"name": "r1", "source_topic": "t1", "destination": "system:dest-a", "sink_topic": "s1"},
    ])
    [r] = load_routes(path, known_kinds=())
    assert r == Route(name="r1", source_topic="t1", destination="system:dest-a", sink_topic="s1")
    assert r.one_way is False and r.handoff_topic is None and r.declared_label_key is None
