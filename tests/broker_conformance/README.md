# Broker conformance suite (Kafka protocol only)

Checks that a broker does the five things OpenDDIL relies on. It uses only
confluent-kafka's Producer, Consumer and AdminClient: no rpk, no Redpanda Admin
API (9644), no HTTP, no Schema Registry. CI does not collect this directory.

## Run

    python -m pip install -r tests/broker_conformance/requirements.txt
    PYTHON=python3 scripts/broker-conformance.sh              # pinned Redpanda in Docker, torn down after
    scripts/broker-conformance.sh --bootstrap host:9092       # any broker, no Docker
    scripts/broker-conformance.sh -- -m "not slow"            # extra pytest arguments after --

Without `BROKER_CONFORMANCE_BOOTSTRAP` the whole directory is skipped. Other variables:
`BROKER_CONFORMANCE_PROFILE` (default `redpanda-v26.1.7`) and
`BROKER_CONFORMANCE_WAIT_S` (default 900, the bound on each housekeeping wait: long enough for
Kafka's 5-minute retention check and a 10-minute compaction pass on the broker's own defaults).
The script does not take the shared test lock; wrap it in the lock yourself.
Test topics are named `conf-<test>-<uuid8>` and deleted at teardown.

## What each test checks

1. `test_consumer_groups.py`: two consumers in one group on 4 partitions both get
   assignments and consume every record exactly once; a committed offset survives
   close and the next consumer resumes after it; `list_consumer_groups`,
   `describe_consumer_groups` and `list_consumer_group_offsets` show the group, its
   live member and the committed offsets. Manual commits.
2. `test_compacted_changelog.py`: `cleanup.policy=compact` shows in `describe_configs`;
   reading from the beginning gives the last written value per key and keeps per-key
   order within a partition (the Faust / Kafka Streams restore); a tombstone is
   readable; (`slow`) compaction really removes records of a hot key.
3. `test_topic_creation.py`: CreateTopics with partitions and configs
   (`cleanup.policy`, `retention.bytes`, `segment.bytes`); `validate_only` creates
   nothing; a duplicate fails with TOPIC_ALREADY_EXISTS; CreatePartitions raises the
   count; a produce to a missing topic fails as the profile says and creates nothing.
4. `test_retention_size.py` (`slow`): with `retention.bytes` at two segments and `segment.bytes`
   at 1 MiB,
   the low watermark rises, the high watermark does not move, nothing below the low
   watermark is readable. Bytes, segment size and time are printed (run with `-s`).
5. `test_keyless_compacted.py`: the exact delivery result of a null-key record on a
   compacted topic, checked against the profile.

Producers use `acks=all` and `enable.idempotence=true`. The two tests that expect a
produce failure set `message.timeout.ms=15000` so the outcome is reported, not retried
for the default 5 minutes.

## Profiles

`profiles/<name>.json` records behaviour that legitimately differs between
Kafka-protocol brokers: the result of a null-key produce to a compacted topic, and of a
produce to a missing topic with auto-create off. **The values were observed on this
broker, not derived from a specification.** A broker change shows up as a diff against
the profile, not as proof of correctness. Apache Kafka rejects null-key records on a
compacted topic; a producer must not rely on acceptance.

`apache-kafka-4.4.0.json` was recorded from Kafka 4.4.0 (the yardstick's image): it rejects the
null-key record with INVALID_RECORD and fails a produce to a missing topic as Redpanda does.
Run with `BROKER_CONFORMANCE_PROFILE=apache-kafka-4.4.0`.

## Housekeeping settings

`compose.yml` passes `redpanda start --set redpanda.log_compaction_interval_ms=2000
--set redpanda.auto_create_topics_enabled=false`.
v26.1.7 accepts `--set` there (its log warns "Unknown property ... for node config store",
but the values still seed the cluster config; checked in the container's
`config_cache.yaml`), so no `.bootstrap.yaml` is used. The container's default dev mode
would otherwise turn auto-create on. Every `segment.bytes` the suite sets is 1 MiB (1048576), Apache Kafka's public minimum,
which every candidate accepts; the tests write enough data to roll several segments.
The suite never uses a broker's test-only setting (such as Kafka's `internal.segment.bytes`).
Segments only roll between record batches, so those tests produce small batches
(`batch.num.messages`).
Auto-create stays off, as in the labs. The broker publishes only the
Kafka listener, on 127.0.0.1:29092 only, advertised as `127.0.0.1:29092` (not `localhost`,
which may resolve to ::1 first, where nothing listens). The health check is a
bash `/dev/tcp` connect to that port, so it needs no Admin API.
