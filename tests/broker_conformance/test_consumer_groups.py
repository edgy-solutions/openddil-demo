"""Area 1: consumer groups. Manual commits throughout."""
import time
import uuid

from confluent_kafka import Consumer, TopicPartition

from conftest import poll_until

N = 200
PARTS = 4


def produce(make_producer, topic, n=N, start=0):
    p = make_producer()  # acks=all, idempotent
    for i in range(start, start + n):
        p.produce(topic, key=f"k{i}".encode(), value=f"v{i}".encode())
    assert p.flush(30) == 0


def consumer(bootstrap, group, **over):
    conf = {
        "bootstrap.servers": bootstrap,
        "group.id": group,
        "enable.auto.commit": False,
        "auto.offset.reset": "earliest",
        "session.timeout.ms": 10000,
    }
    conf.update(over)
    return Consumer(conf)


def test_two_consumers_split_and_consume_exactly_once(bootstrap, make_topic, make_producer):
    topic = make_topic(partitions=PARTS)
    produce(make_producer, topic)
    group = f"g-{uuid.uuid4().hex[:8]}"
    cs = [consumer(bootstrap, group), consumer(bootstrap, group)]
    seen = []
    try:
        # Without commits, a rebalance after the first consumer has read
        # hands its partitions over from the start, and the records are
        # read again. That is correct at-least-once behaviour, not a broker
        # fault. So pause every partition as it is assigned, and read only
        # once both consumers hold a split covering all partitions.
        def assign_paused(cons, tps):
            cons.assign(tps)
            cons.pause(tps)

        for c in cs:
            c.subscribe([topic], on_assign=assign_paused)
        deadline = time.monotonic() + 60

        def assigned():
            return all(c.assignment() for c in cs) and \
                sum(len(c.assignment()) for c in cs) == PARTS

        while time.monotonic() < deadline and not assigned():
            for c in cs:
                m = c.poll(0.2)
                assert m is None or m.error(), "a paused partition delivered a record"
        assert assigned(), "both consumers should hold assignments covering all partitions"
        for c in cs:
            c.resume(c.assignment())
        while time.monotonic() < deadline and len(seen) < N:
            for c in cs:
                m = c.poll(0.2)
                if m is not None and not m.error():
                    seen.append((m.partition(), m.offset(), m.value()))
        assert assigned(), "both consumers should hold assignments covering all partitions"
        parts = [{tp.partition for tp in c.assignment()} for c in cs]
        assert not (parts[0] & parts[1])
        # keep draining briefly to catch duplicates
        end = time.monotonic() + 2
        while time.monotonic() < end:
            for c in cs:
                m = c.poll(0.2)
                if m is not None and not m.error():
                    seen.append((m.partition(), m.offset(), m.value()))
        keys = [(p, o) for p, o, _ in seen]
        assert len(keys) == len(set(keys)), "a record was delivered twice"
        assert sorted(v for _, _, v in seen) == sorted(f"v{i}".encode() for i in range(N))
    finally:
        for c in cs:
            c.close()


def test_committed_offsets_survive_close(bootstrap, make_topic, make_producer):
    topic = make_topic(partitions=1)
    produce(make_producer, topic, 20)
    group = f"g-{uuid.uuid4().hex[:8]}"
    c = consumer(bootstrap, group)
    first = []
    try:
        c.subscribe([topic])
        deadline = time.monotonic() + 30
        while len(first) < 10 and time.monotonic() < deadline:
            m = c.poll(0.5)
            if m is not None and not m.error():
                first.append(m)
        assert len(first) == 10
        c.commit(message=first[-1], asynchronous=False)  # commits offset 10
    finally:
        c.close()
    c2 = consumer(bootstrap, group)
    got = []
    try:
        c2.subscribe([topic])
        deadline = time.monotonic() + 30
        while len(got) < 10 and time.monotonic() < deadline:
            m = c2.poll(0.5)
            if m is not None and not m.error():
                got.append(m.offset())
        assert got == list(range(10, 20)), got
    finally:
        c2.close()


def test_admin_group_apis(bootstrap, admin, make_topic, make_producer):
    from confluent_kafka import ConsumerGroupTopicPartitions

    topic = make_topic(partitions=2)
    produce(make_producer, topic, 10)
    group = f"g-{uuid.uuid4().hex[:8]}"
    c = consumer(bootstrap, group)
    try:
        c.subscribe([topic])
        got = []
        deadline = time.monotonic() + 30
        while len(got) < 10 and time.monotonic() < deadline:
            m = c.poll(0.5)
            if m is not None and not m.error():
                got.append(m)
        assert len(got) == 10
        c.commit(asynchronous=False)
        end = {}
        for m in got:
            end[m.partition()] = max(end.get(m.partition(), -1), m.offset() + 1)

        def listed():
            res = admin.list_consumer_groups().result(timeout=30)
            return [g for g in res.valid if g.group_id == group]

        assert poll_until(listed, 15), "group not listed"
        desc = admin.describe_consumer_groups([group])[group].result(timeout=30)
        assert desc.group_id == group
        assert len(desc.members) == 1, "live member should be described"
        offs = admin.list_consumer_group_offsets([ConsumerGroupTopicPartitions(group)])[group].result(timeout=30)
        committed = {tp.partition: tp.offset for tp in offs.topic_partitions if tp.topic == topic}
        assert committed == end
    finally:
        c.close()
