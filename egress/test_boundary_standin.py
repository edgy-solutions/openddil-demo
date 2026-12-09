"""Tests for egress/boundary_standin.py, and the guard that the forwarder
never treats a silent one-way boundary as a delivery.

Run: `python -m pytest egress/test_boundary_standin.py -q`. Loopback only;
no broker, no database.
"""
from __future__ import annotations

import json
import socket
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).parent))

import forwarder as forwarder_mod  # noqa: E402
from boundary_standin import HttpStandin, TopicStandin  # noqa: E402
from forwarder import ForwardRoute, run_once  # noqa: E402


class _Msg:
    def __init__(self, topic, key, value, partition=0, offset=0):
        self._t, self._k, self._v, self._p, self._o = topic, key, value, partition, offset

    def topic(self): return self._t
    def key(self): return self._k
    def value(self): return self._v
    def partition(self): return self._p
    def offset(self): return self._o
    def error(self): return None


class _Consumer:
    def __init__(self, messages):
        self._messages = list(messages)
        self.committed = []
        self.events = []

    def poll(self, timeout):
        self.events.append("poll")
        return self._messages.pop(0) if self._messages else None

    def assignment(self):
        return []

    def pause(self, partitions): self.events.append("pause")
    def resume(self, partitions): self.events.append("resume")
    def seek(self, tp): self.events.append("seek")

    def commit(self, msg, asynchronous=False):
        self.events.append("commit")
        self.committed.append(msg)


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def now(self): return self.t
    def sleep(self, d): self.t += d


class _Ledger:
    """Records every write, in order, so a transient `delivered` is seen."""

    def __init__(self):
        self.rows = {}
        self.writes = []  # (outcome, event_id)

    def lookup(self, route, event_id):
        return self.rows.get((route, event_id))

    def upsert_held(self, *, route, event_id, **_kw):
        self.writes.append(("held", event_id))
        self.rows[(route, event_id)] = {"outcome": "held"}

    def upsert_failed(self, *, route, event_id, **_kw):
        self.writes.append(("failed", event_id))
        self.rows[(route, event_id)] = {"outcome": "failed"}

    def upsert_delivered(self, *, route, event_id, **_kw):
        self.writes.append(("delivered", event_id))
        self.rows[(route, event_id)] = {"outcome": "delivered"}


def _post(url, body, timeout=0.5):
    p = urlparse(url)
    s = socket.create_connection((p.hostname, p.port), timeout=timeout)
    req = (f"POST {p.path} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
           f"Content-Length: {len(body)}\r\n\r\n").encode() + body
    s.sendall(req)
    return s


def test_http_face_receives_body_and_writes_nothing():
    with HttpStandin() as st:
        s = _post(st.url, b'{"a":1}', timeout=0.4)
        try:
            try:
                got = s.recv(1024)
            except socket.timeout:
                got = b""
        finally:
            s.close()
        assert got == b""
        for _ in range(50):
            if st.received():
                break
            time.sleep(0.02)
        [(path, headers, body)] = st.received()
        assert path == "/ingest"
        assert headers == {"content-type": "application/json"}
        assert body == b'{"a":1}'
    assert st.bytes_written == 0


def test_topic_face_splits_records_and_manifests_and_cannot_write():
    msgs = [
        _Msg("hand-off", b"k1", b'{"a":1}', offset=0),
        _Msg("hand-off", None, json.dumps({"manifest_version": 1, "n": 1}).encode(), offset=1),
        _Msg("hand-off", b"k2", b"not json", offset=2),
        _Msg("hand-off", b"k3", b'[1,2]', offset=3),
    ]
    consumer = _Consumer(msgs)
    face = TopicStandin(consumer, "hand-off")
    assert face.drain(10, 0.0) == 4
    assert [m.offset for m in face.records()] == [0, 2, 3]
    assert [m.offset for m in face.manifests()] == [1]
    assert face.records()[0].key == b"k1" and face.records()[0].partition == 0
    for name in ("produce", "send", "flush", "write", "commit"):
        assert not hasattr(face, name)
    assert "commit" not in consumer.events


def test_forwarder_never_records_delivered_against_a_one_way_boundary(monkeypatch):
    """Guard. The forwarder, with its real `_default_post`, posts to a
    boundary that reads the body and never answers. It must end the record
    `held` (retry budget spent) and never write a `delivered` row.

    This passes on master by design: the forwarder already records delivered
    only on a 2xx. It guards against a future change that treats a silent
    boundary as success."""
    monkeypatch.setattr(forwarder_mod, "HTTP_TIMEOUT_S", 0.2)
    clock = _Clock()
    ledger = _Ledger()
    message = _Msg("sink-a", b"k1", json.dumps({"event_id": "E1"}).encode(), offset=7)
    consumer = _Consumer([message])
    counts: dict[str, int] = {}
    with HttpStandin() as st:
        route = ForwardRoute(name="to-a", sink_topic="sink-a", url=st.url, kind="KindA",
                             dedupe_field="event_id")
        run_once(
            consumer, routes_by_topic={"sink-a": [route]},
            decode=lambda b: json.loads(b.decode("utf-8")),
            post=forwarder_mod._default_post, sleep=clock.sleep, clock=clock.now,
            poll_timeout=0.0, counts=counts, store=ledger,
            read_token=lambda p: None, retry_max_s=3.0,
            log_outcome=lambda *a, **k: None,
        )
        received = st.received()
        written = st.bytes_written
    assert received and all(json.loads(b)["id"] == "k1" for _, _, b in received)
    assert written == 0
    assert all(outcome != "delivered" for outcome, _ in ledger.writes)
    assert ledger.rows[("to-a", "E1")]["outcome"] == "held"
    assert counts.get("delivered") is None
    assert counts["exhausted"] == 1
    # held on exhaustion is given up on: committed exactly once, like any held.
    assert consumer.committed == [message]
    assert consumer.events.count("commit") == 1
