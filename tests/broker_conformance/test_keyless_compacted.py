"""Area 5: records with a null key on a compacted topic."""
import pytest

from conftest import read_all


def test_keyless_record_on_compacted_topic(bootstrap, make_topic, make_producer, profile):
    """Capture the delivery result for a null-key record on a compacted topic.

    Apache Kafka rejects such records (CORRUPT_MESSAGE / INVALID_RECORD,
    "Compacted topic cannot accept message without key"), so a producer that
    relies on acceptance would break on a broker change. The outcome here is
    recorded against the broker profile; it is observed, not required by any
    specification.
    """
    t = make_topic(partitions=1, config={"cleanup.policy": "compact"})
    # Idempotence off is not needed; retries are bounded by message.timeout.ms.
    p = make_producer(**{"message.timeout.ms": 15000})
    res = {}

    def cb(err, msg):
        res["err"] = err
        res["offset"] = msg.offset() if msg is not None else None

    p.produce(t, key=None, value=b"no-key", callback=cb)
    p.flush(30)
    err = res.get("err")
    exp = profile["keyless_compacted"]
    if err is None:
        observed = {"produce_error": "NONE", "offset": res["offset"]}
        recs = read_all(bootstrap, t, 1)
        readable = any(r[3] == b"no-key" and r[2] is None for r in recs)
        observed["readable_from_beginning"] = readable
        print(f"\nkeyless compacted: accepted at offset {res['offset']}, readable={readable}")
        assert exp["produce_error"] == "NONE"
        assert readable == exp["readable_from_beginning"]
    else:
        print(f"\nkeyless compacted: rejected {err.name()} ({err.code()}): {err}")
        assert err.name() == exp["produce_error"]
