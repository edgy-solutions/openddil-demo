"""Area 2: compacted changelog topics (the restore path of Faust / Kafka Streams)."""
import os
import time

import pytest

from conftest import read_all, topic_config

PARTS = 3


def test_compact_config_visible(admin, make_topic):
    t = make_topic(partitions=PARTS, config={"cleanup.policy": "compact"})
    assert topic_config(admin, t)["cleanup.policy"] == "compact"


def test_restore_last_value_and_order(bootstrap, make_topic, make_producer):
    t = make_topic(partitions=PARTS, config={"cleanup.policy": "compact"})
    p = make_producer()
    keys = [f"key{i}".encode() for i in range(12)]  # hashed over partitions
    rounds = 5
    for r in range(rounds):
        for k in keys:
            p.produce(t, key=k, value=f"{k.decode()}:{r}".encode())
    assert p.flush(30) == 0
    recs = read_all(bootstrap, t, PARTS)
    assert len({r[0] for r in recs}) > 1, "keys should land on more than one partition"
    last = {}
    per_key_rounds = {}
    for part, off, k, v in recs:
        last[k] = v
        per_key_rounds.setdefault((part, k), []).append(int(v.decode().split(":")[1]))
    for k in keys:
        assert last[k] == f"{k.decode()}:{rounds - 1}".encode()
    for rs in per_key_rounds.values():
        assert rs == sorted(rs), "per-key order within a partition must be kept"


def test_tombstone_readable(bootstrap, make_topic, make_producer):
    t = make_topic(partitions=1, config={"cleanup.policy": "compact"})
    p = make_producer()
    p.produce(t, key=b"a", value=b"1")
    p.produce(t, key=b"a", value=None)
    assert p.flush(30) == 0
    recs = read_all(bootstrap, t, 1)
    assert recs[-1][2] == b"a" and recs[-1][3] is None


@pytest.mark.slow
def test_compaction_actually_runs(bootstrap, make_topic, make_producer, wait_s):
    t = make_topic(partitions=1, config={
        "cleanup.policy": "compact",
        "segment.bytes": "1048576",  # Kafka's public minimum; every candidate accepts it
        "min.cleanable.dirty.ratio": "0.01",
    })
    p = make_producer(**{"batch.num.messages": 10})
    value = b"x" * 1000
    writes = 0
    for r in range(1500):  # ~3 MB in 1 MiB segments: at least two roll and become cleanable
        p.produce(t, key=b"hot", value=value)
        p.produce(t, key=b"pad%d" % r, value=value)  # fill segments so they roll
        writes += 1
        if r % 50 == 0:
            p.flush(30)
    assert p.flush(30) == 0
    hot_written = writes
    start = time.monotonic()
    count = None
    while time.monotonic() - start < wait_s:
        recs = read_all(bootstrap, t, 1)
        count = sum(1 for r in recs if r[2] == b"hot")
        if count < hot_written:
            break
        time.sleep(1)
    print(f"\nhot key: written={hot_written} readable={count} after {time.monotonic() - start:.1f}s")
    assert count is not None and count < hot_written, "compaction did not reduce the key's records in time"
