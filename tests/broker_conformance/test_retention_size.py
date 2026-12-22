"""Area 4: retention by size."""
import time

import pytest
from confluent_kafka import Consumer, TopicPartition

from conftest import read_all

SEGMENT = 1048576  # Kafka's public minimum for segment.bytes; every candidate accepts it
RETENTION = 2 * SEGMENT


@pytest.mark.slow
def test_size_retention_advances_low_watermark(bootstrap, make_topic, make_producer, wait_s):
    t = make_topic(partitions=1, config={
        "cleanup.policy": "delete",
        "retention.bytes": str(RETENTION),
        "segment.bytes": str(SEGMENT),
    })
    p = make_producer(**{"batch.num.messages": 10})
    value = b"r" * 1000
    total = 5000  # ~5 MB: several segments roll, well past the limit
    for i in range(total):
        p.produce(t, key=b"k", value=value)
        if i % 100 == 0:
            p.poll(0)
    assert p.flush(30) == 0
    c = Consumer({"bootstrap.servers": bootstrap, "group.id": "conf-wm", "enable.auto.commit": False})
    try:
        tp = TopicPartition(t, 0)
        start = time.monotonic()
        lo, hi = c.get_watermark_offsets(tp, timeout=15)
        hi0 = hi
        while lo == 0 and time.monotonic() - start < wait_s:
            time.sleep(1)
            lo, hi = c.get_watermark_offsets(tp, timeout=15)
        took = time.monotonic() - start
    finally:
        c.close()
    print(f"\nproduced ~{total * len(value)} bytes, retention.bytes={RETENTION}, "
          f"segment.bytes={SEGMENT}, low watermark {lo} after {took:.1f}s, high {hi}")
    assert lo > 0, "low watermark did not advance within the wait"
    assert hi == hi0 == total, "high watermark must not change"
    recs = read_all(bootstrap, t, 1)
    assert recs and min(r[1] for r in recs) >= lo
