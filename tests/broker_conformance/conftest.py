"""Fixtures for the broker conformance suite (Kafka protocol only)."""
import json
import os
import pathlib
import time
import uuid

import pytest

BOOTSTRAP = os.environ.get("BROKER_CONFORMANCE_BOOTSTRAP")
PROFILE_NAME = os.environ.get("BROKER_CONFORMANCE_PROFILE", "redpanda-v26.1.7")
WAIT_S = float(os.environ.get("BROKER_CONFORMANCE_WAIT_S", "900"))
PROFILE_DIR = pathlib.Path(__file__).parent / "profiles"


def pytest_configure(config):
    config.addinivalue_line("markers", "slow: waits for broker housekeeping (compaction, retention)")


def pytest_collection_modifyitems(config, items):
    if BOOTSTRAP:
        return
    skip = pytest.mark.skip(
        reason="BROKER_CONFORMANCE_BOOTSTRAP is not set; run scripts/broker-conformance.sh "
        "or set it to HOST:PORT of a Kafka-protocol broker"
    )
    here = str(pathlib.Path(__file__).parent)
    for item in items:
        if str(item.fspath).startswith(here):
            item.add_marker(skip)


@pytest.fixture(scope="session")
def bootstrap():
    return BOOTSTRAP


@pytest.fixture(scope="session")
def wait_s():
    return WAIT_S


@pytest.fixture(scope="session")
def profile():
    path = PROFILE_DIR / f"{PROFILE_NAME}.json"
    return json.loads(path.read_text())


@pytest.fixture(scope="session")
def admin(bootstrap):
    from confluent_kafka.admin import AdminClient

    return AdminClient({"bootstrap.servers": bootstrap})


def wait_future(fut, timeout=30):
    return fut.result(timeout=timeout)


def poll_until(fn, timeout, interval=0.5):
    """Call fn until it returns truthy or timeout; return the last value."""
    deadline = time.monotonic() + timeout
    val = fn()
    while not val and time.monotonic() < deadline:
        time.sleep(interval)
        val = fn()
    return val


@pytest.fixture
def make_topic(admin, request):
    """Create a uniquely named topic; delete every one created at teardown."""
    from confluent_kafka.admin import NewTopic

    created = []

    def _make(partitions=1, config=None, suffix=None):
        base = (suffix or request.node.name).replace("test_", "").replace("[", "-").replace("]", "")
        name = f"conf-{base[:60]}-{uuid.uuid4().hex[:8]}"
        fs = admin.create_topics(
            [NewTopic(name, num_partitions=partitions, replication_factor=1, config=config or {})]
        )
        fs[name].result(timeout=30)
        created.append(name)
        # wait until metadata shows all partitions
        def ready():
            md = admin.list_topics(name, timeout=10).topics.get(name)
            return md is not None and len(md.partitions) == partitions and md.error is None
        assert poll_until(ready, 30), f"topic {name} not visible in metadata"
        return name

    yield _make
    if created:
        for name, f in admin.delete_topics(created, operation_timeout=30).items():
            try:
                f.result(timeout=30)
            except Exception:
                pass


@pytest.fixture
def make_producer(bootstrap):
    from confluent_kafka import Producer

    def _make(**over):
        conf = {
            "bootstrap.servers": bootstrap,
            "acks": "all",
            "enable.idempotence": True,
        }
        conf.update(over)
        return Producer(conf)

    return _make


def topic_config(admin, name):
    from confluent_kafka.admin import ConfigResource

    res = ConfigResource(ConfigResource.Type.TOPIC, name)
    cfg = admin.describe_configs([res])[res].result(timeout=30)
    return {k: v.value for k, v in cfg.items()}


def read_all(bootstrap, topic, partitions, timeout=30, idle=3.0):
    """Read every partition from the beginning up to the high watermark at start.

    Returns list of (partition, offset, key, value) in per-partition order.
    """
    from confluent_kafka import Consumer, TopicPartition

    c = Consumer({
        "bootstrap.servers": bootstrap,
        "group.id": f"conf-reader-{uuid.uuid4().hex[:8]}",
        "enable.auto.commit": False,
        "auto.offset.reset": "earliest",
    })
    try:
        ends = {}
        for p in range(partitions):
            lo, hi = c.get_watermark_offsets(TopicPartition(topic, p), timeout=15)
            ends[p] = (lo, hi)
        c.assign([TopicPartition(topic, p, lo) for p, (lo, hi) in ends.items()])
        out = []
        done = {p for p, (lo, hi) in ends.items() if lo >= hi}
        deadline = time.monotonic() + timeout
        while len(done) < partitions and time.monotonic() < deadline:
            m = c.poll(1.0)
            if m is None or m.error():
                continue
            out.append((m.partition(), m.offset(), m.key(), m.value()))
            if m.offset() >= ends[m.partition()][1] - 1:
                done.add(m.partition())
        return out
    finally:
        c.close()
