"""Area 3: topic creation from the client (auto-create is off)."""
import uuid

from confluent_kafka import KafkaError, KafkaException
from confluent_kafka.admin import NewPartitions, NewTopic
import pytest

from conftest import poll_until, topic_config

CFG = {"cleanup.policy": "compact,delete", "retention.bytes": "1048576", "segment.bytes": "1048576"}


def _name():
    return f"conf-create-{uuid.uuid4().hex[:8]}"


def test_create_with_configs(admin, make_topic):
    t = make_topic(partitions=3, config=CFG)
    md = admin.list_topics(t, timeout=10).topics[t]
    assert len(md.partitions) == 3
    got = topic_config(admin, t)
    for k, v in CFG.items():
        assert got[k] == v, (k, got[k])


def test_validate_only_creates_nothing(admin):
    n = _name()
    admin.create_topics([NewTopic(n, 1, 1)], validate_only=True)[n].result(timeout=30)
    assert n not in admin.list_topics(timeout=10).topics


def test_create_existing_fails(admin, make_topic):
    t = make_topic()
    with pytest.raises(KafkaException) as ei:
        admin.create_topics([NewTopic(t, 1, 1)])[t].result(timeout=30)
    assert ei.value.args[0].code() == KafkaError.TOPIC_ALREADY_EXISTS


def test_create_partitions_raises_count(admin, make_topic):
    t = make_topic(partitions=2)
    admin.create_partitions([NewPartitions(t, 5)])[t].result(timeout=30)

    def grown():
        return len(admin.list_topics(t, timeout=10).topics[t].partitions) == 5

    assert poll_until(grown, 20)


def test_produce_to_missing_topic(bootstrap, admin, make_producer, profile):
    n = _name()
    # A bounded message timeout so the outcome is an error, not a long retry.
    p = make_producer(**{"message.timeout.ms": 15000})
    result = {}

    def cb(err, msg):
        result["err"] = err

    p.produce(n, key=b"k", value=b"v", callback=cb)
    p.flush(30)
    err = result.get("err")
    observed = err.name() if err else "NONE"
    print(f"\nmissing-topic produce error: {observed} ({err})")
    assert observed == profile["missing_topic_produce"]["error"]
    md = admin.list_topics(n, timeout=10).topics.get(n)
    md_err = md.error.name() if md is not None and md.error else "NONE"
    print(f"missing-topic metadata error: {md_err}")
    assert md_err == profile["missing_topic_produce"]["metadata_error"]
    assert n not in admin.list_topics(timeout=10).topics, "auto-create must be off"
