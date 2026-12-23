"""Unit tests for egress/intake.py — ADR-0046 v2 §5, §6.

Run: `python -m pytest egress/test_intake.py -q` from openddil-demo/.

Neutral fixture per the repo's rule (see test_assembler.py's module
docstring): `KindQ` (the artifact) and `KindR` (the record it answers),
with pointers deliberately unlike any real schema — `/ident`, `/audience`,
`/tier`, `/answers_id`, `/endorsed_by`, `/relayed_by` — proof the code
reads the declarations rather than a hard-coded field name.

No HTTP, no broker, no PDP, no Postgres: `fetch`/`store`/`gate_for`/
`produce`/the `AnsweredMap` are all injected, the same seam
`routes.run_once` and `assembler.handle_cm_state_message` give their own
callers.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import delivery  # noqa: E402
from gate import AuthzUnavailable, EgressGate, Label  # noqa: E402
from intake import (  # noqa: E402
    REASON_ANSWERED_RECORD_UNKNOWN,
    REASON_APPROVER_UNENTITLED,
    REASON_APPROVER_UNRESOLVED,
    REASON_APPROVERS_MISSING,
    REASON_LABEL_MISMATCH,
    REASON_ON_BEHALF_OF_UNTRUSTED,
    REASON_SCHEMA_INVALID,
    ADMIT,
    AnsweredMap,
    _AnswersConsumer,
    _log_declared_versions,
    _short,
    ApproversSpec,
    AnswersSpec,
    ExistingRecord,
    IntakeConfigError,
    IntakeEntry,
    PollSpec,
    canonical_sha256,
    contract_version_status,
    decide_artifact,
    is_provisional,
    load_intake_config,
    run_poll,
)
from kinds import Declarations, VersionsDecl, validator_for  # noqa: E402

NOW = datetime(2026, 10, 2, tzinfo=timezone.utc)

QUOTE_DECL = Declarations(key="/ident", label="/audience", owning_tier="/tier")
RECORD_DECL = Declarations(key="/ident", label="/audience")
VERSIONED_DECL = Declarations(
    key="/ident", label="/audience",
    versions=VersionsDecl(pointer="/contract_version", accepts=("1", "2")),
)

QUOTE_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {
        "ident": {"type": "string"},
        "tier": {"type": "string"},
        "audience": {
            "type": "object",
            "properties": {
                "originator_nation": {"type": ["string", "null"]},
                "releasable_to": {"type": "array", "items": {"type": "string"}},
            },
        },
        "answers_id": {"type": "string"},
        "endorsed_by": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"subject": {"type": "string"}},
            },
        },
        "relayed_by": {"type": "string"},
    },
    "required": ["ident"],
}

VALIDATE_QUOTE = validator_for(QUOTE_SCHEMA)


def make_entry(*, on_behalf_of_pointer=None) -> IntakeEntry:
    return IntakeEntry(
        name="quotes",
        source_destination="system:relay-a",
        kind="KindQ",
        poll=PollSpec(url="http://stand-in/artifacts", interval_s=5.0, items_pointer="/items"),
        answers=AnswersSpec(
            topic="answers-topic", kind="KindR",
            ref_pointer="/answers_id", id_pointer="/ident",
        ),
        approvers=ApproversSpec(array_pointer="/endorsed_by", subject_field="subject"),
        onward_topic="release-requests",
        on_behalf_of_pointer=on_behalf_of_pointer,
    )


def artifact(**overrides) -> dict:
    base = {
        "ident": "art-1",
        "tier": "edge-07",
        "audience": {"originator_nation": "ATL", "releasable_to": ["ATL", "BRV"]},
        "answers_id": "rec-1",
        "endorsed_by": [{"subject": "system:approver-a"}],
    }
    base.update(overrides)
    return base


def answered_map_with(id_value: str, *, originator_nation="ATL",
                       releasable_to=("ATL", "BRV"), caught_up=True) -> AnsweredMap:
    answered = AnsweredMap()
    answered.put(id_value, Label(originator_nation=originator_nation,
                                  releasable_to=tuple(releasable_to)))
    answered.caught_up = caught_up
    return answered


def resolved_gate(nations=("ATL", "BRV"), *, trust_on_behalf_of=False) -> EgressGate:
    return EgressGate("system:approver-a", nations, destination_known=True,
                       trust_on_behalf_of=trust_on_behalf_of)


def unresolved_gate() -> EgressGate:
    return EgressGate("system:unknown", [], destination_known=False)


def unentitled_gate() -> EgressGate:
    return EgressGate("system:approver-a", ["ZZZ"], destination_known=True)


# --- decide_artifact: admit ---------------------------------------------

def test_decide_admits():
    entry = make_entry()
    answered = answered_map_with("rec-1")
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
    )
    assert outcome.decision.allowed is True
    assert outcome.decision.reason == ADMIT
    assert outcome.decision.approvers == ("system:approver-a",)
    assert outcome.owning_tier == "edge-07"


def test_decide_admits_with_entitled_on_behalf_of():
    entry = make_entry(on_behalf_of_pointer="/relayed_by")
    answered = answered_map_with("rec-1")
    gates = {
        "system:approver-a": resolved_gate(),
        "system:relay-a": resolved_gate(trust_on_behalf_of=True),
        "system:relay-subject": resolved_gate(),
    }
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        artifact(relayed_by="system:relay-subject"),
        existing_sha256=None, answered=answered, gate_for=gates.__getitem__,
    )
    assert outcome.decision.allowed is True
    assert outcome.decision.on_behalf_of == "system:relay-subject"


# --- schema_invalid -------------------------------------------------------

def test_decide_schema_invalid():
    entry = make_entry()
    answered = answered_map_with("rec-1")
    bad = artifact()
    del bad["ident"]
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, bad,
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
    )
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_SCHEMA_INVALID


# --- label_mismatch --------------------------------------------------------

def test_decide_label_mismatch():
    entry = make_entry()
    answered = answered_map_with("rec-1", releasable_to=("CRN",))
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
    )
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_LABEL_MISMATCH


def test_decide_label_mismatch_lists_approver_subjects_as_found_unresolved():
    """label_mismatch is decided before any approver is resolved or
    entitlement-checked, but the artifact's declared approver subjects are
    still named on the line — found, not resolved."""
    entry = make_entry()
    answered = answered_map_with("rec-1", releasable_to=("CRN",))
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        artifact(endorsed_by=[{"subject": "system:approver-a"},
                               {"subject": "system:approver-b"}]),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
    )
    assert outcome.decision.reason == REASON_LABEL_MISMATCH
    assert outcome.decision.approvers == ("system:approver-a", "system:approver-b")


# --- answered_record_unknown vs deferred -----------------------------------

def test_decide_defers_when_not_caught_up():
    entry = make_entry()
    answered = AnsweredMap()
    answered.caught_up = False
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
    )
    assert outcome.status == "deferred"
    assert outcome.decision is None


def test_decide_refuses_answered_record_unknown_once_caught_up():
    entry = make_entry()
    answered = AnsweredMap()
    answered.caught_up = True
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
    )
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_ANSWERED_RECORD_UNKNOWN


# --- approvers --------------------------------------------------------------

def test_decide_approver_unresolved():
    entry = make_entry()
    answered = answered_map_with("rec-1")
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: unresolved_gate(),
    )
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_APPROVER_UNRESOLVED


def test_decide_approver_unentitled():
    entry = make_entry()
    answered = answered_map_with("rec-1")
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: unentitled_gate(),
    )
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_APPROVER_UNENTITLED


def test_decide_approvers_missing():
    entry = make_entry()
    answered = answered_map_with("rec-1")
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(endorsed_by=[]),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
    )
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_APPROVERS_MISSING


# --- registry versions: startup vs. decision ---------------------------------

STARTUP_VERSIONS = {"policy_version": "startup-pv", "corpus_version": "startup-cv"}


def test_schema_invalid_cites_startup_versions():
    """A pre-PDP refusal (no gate is ever asked for schema_invalid) cites the
    startup-loaded versions, never 'unknown', and says so with
    versions_from=startup."""
    entry = make_entry()
    answered = answered_map_with("rec-1")
    bad = artifact()
    del bad["ident"]
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, bad,
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        startup_versions=STARTUP_VERSIONS,
    )
    assert outcome.decision.reason == REASON_SCHEMA_INVALID
    assert outcome.decision.policy_version == "startup-pv"
    assert outcome.decision.corpus_version == "startup-cv"
    assert outcome.decision.versions_from == "probe"


def test_answered_record_unknown_cites_startup_versions():
    entry = make_entry()
    answered = AnsweredMap()
    answered.caught_up = True
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        startup_versions=STARTUP_VERSIONS,
    )
    assert outcome.decision.reason == REASON_ANSWERED_RECORD_UNKNOWN
    assert outcome.decision.versions_from == "probe"
    assert outcome.decision.policy_version == "startup-pv"


def test_label_mismatch_cites_startup_versions():
    entry = make_entry()
    answered = answered_map_with("rec-1", releasable_to=("CRN",))
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        startup_versions=STARTUP_VERSIONS,
    )
    assert outcome.decision.reason == REASON_LABEL_MISMATCH
    assert outcome.decision.versions_from == "probe"


def test_approvers_missing_cites_startup_versions():
    entry = make_entry()
    answered = answered_map_with("rec-1")
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(endorsed_by=[]),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        startup_versions=STARTUP_VERSIONS,
    )
    assert outcome.decision.reason == REASON_APPROVERS_MISSING
    assert outcome.decision.versions_from == "probe"


def test_without_startup_versions_pre_pdp_refusal_still_says_unknown_by_default():
    """Every existing caller that does not pass `startup_versions` keeps
    today's literal default — this parameter is additive."""
    entry = make_entry()
    answered = answered_map_with("rec-1")
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(endorsed_by=[]),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
    )
    assert outcome.decision.policy_version == "unknown"
    assert outcome.decision.versions_from == "probe"


def test_pdp_answered_decision_cites_its_own_versions_not_startup():
    """Once a gate is actually asked (admit, or any reason reached only
    after `gate_for` is called), the decision cites THAT gate's own
    versions and says versions_from=decision — even when startup versions
    were also loaded."""
    entry = make_entry()
    answered = answered_map_with("rec-1")
    gate = EgressGate(
        "system:approver-a", ("ATL", "BRV"), destination_known=True,
        policy_version="gate-pv", corpus_version="gate-cv",
    )
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: gate,
        startup_versions=STARTUP_VERSIONS,
    )
    assert outcome.decision.allowed is True
    assert outcome.decision.policy_version == "gate-pv"
    assert outcome.decision.corpus_version == "gate-cv"
    assert outcome.decision.versions_from == "decision"


# --- on_behalf_of_untrusted --------------------------------------------------

def test_decide_on_behalf_of_untrusted():
    entry = make_entry(on_behalf_of_pointer="/relayed_by")
    answered = answered_map_with("rec-1")
    gates = {
        "system:approver-a": resolved_gate(),
        "system:relay-a": resolved_gate(trust_on_behalf_of=False),
    }
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        artifact(relayed_by="system:relay-subject"),
        existing_sha256=None, answered=answered, gate_for=gates.__getitem__,
    )
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_ON_BEHALF_OF_UNTRUSTED


@pytest.mark.parametrize("subject_gate", [unresolved_gate, unentitled_gate],
                         ids=["unresolved", "unentitled"])
def test_decide_on_behalf_of_subject_is_checked_like_an_approver(subject_gate):
    """A trusted source does not vouch for the subject it relays: that
    subject is resolved and entitlement-checked exactly as an approver is."""
    entry = make_entry(on_behalf_of_pointer="/relayed_by")
    answered = answered_map_with("rec-1")
    gates = {
        "system:approver-a": resolved_gate(),
        "system:relay-a": resolved_gate(trust_on_behalf_of=True),
        "system:relay-subject": subject_gate(),
    }
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        artifact(relayed_by="system:relay-subject"),
        existing_sha256=None, answered=answered, gate_for=gates.__getitem__,
    )
    assert outcome.decision.allowed is False
    expected = (REASON_APPROVER_UNRESOLVED if subject_gate is unresolved_gate
                else REASON_APPROVER_UNENTITLED)
    assert outcome.decision.reason == expected
    assert outcome.decision.on_behalf_of == "system:relay-subject"


# --- dedup by body hash ------------------------------------------------------

def test_decide_skips_unchanged_body():
    entry = make_entry()
    answered = answered_map_with("rec-1")
    one = artifact()
    from intake import canonical_sha256
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, one,
        existing_sha256=canonical_sha256(one), answered=answered,
        gate_for=lambda subject: resolved_gate(),
    )
    assert outcome.status == "skipped_unchanged"
    assert outcome.decision is None


def test_decide_redecides_changed_body_as_a_revision():
    entry = make_entry()
    answered = answered_map_with("rec-1")
    original = artifact()
    changed = artifact(tier="edge-09")
    from intake import canonical_sha256
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, changed,
        existing_sha256=canonical_sha256(original), answered=answered,
        gate_for=lambda subject: resolved_gate(),
    )
    assert outcome.status == "decided"
    assert outcome.decision.allowed is True
    assert outcome.owning_tier == "edge-09"


# --- run_poll: delivery failure, authz outage, HTTP failure -----------------

class _FakeStore:
    def __init__(self, existing: dict | None = None):
        self.existing = dict(existing or {})
        self.upserts: list[dict] = []

    async def get_existing(self, kind, key):
        return self.existing.get((kind, key))

    async def upsert(self, **kwargs):
        self.upserts.append(kwargs)
        self.existing[(kwargs["kind"], kwargs["key"])] = ExistingRecord(
            body_sha256=kwargs["body_sha256"], decision=kwargs["decision"],
            decided_at=kwargs["decided_at"],
        )


def _fetch_one(art: Mapping[str, Any]):
    def fetch(url, token=None):
        return {"items": [art]}
    return fetch


def test_run_poll_delivery_failure_stores_nothing_then_retry_produces():
    entry = make_entry()
    answered = answered_map_with("rec-1")
    store = _FakeStore()
    produced: list[tuple] = []
    state = {"fail": True}

    def flaky_produce(topic, value, key):
        if state["fail"]:
            raise delivery.DeliveryFailed(topic, key, "broker refused")
        produced.append((topic, value, key))

    counters: dict[str, int] = {}
    asyncio.run(run_poll(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        fetch=_fetch_one(artifact()), store=store, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        produce=flaky_produce, counters=counters, now=NOW,
    ))
    assert store.upserts == []
    assert counters["delivery_failed"] == 1

    state["fail"] = False
    asyncio.run(run_poll(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        fetch=_fetch_one(artifact()), store=store, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        produce=flaky_produce, counters=counters, now=NOW,
    ))
    assert len(produced) == 1
    assert len(store.upserts) == 1
    assert store.upserts[0]["decision"]["allowed"] is True


def test_run_poll_authz_outage_stores_nothing():
    entry = make_entry()
    answered = answered_map_with("rec-1")
    store = _FakeStore()
    counters: dict[str, int] = {}

    def outage(subject):
        raise AuthzUnavailable("topaz unreachable")

    asyncio.run(run_poll(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        fetch=_fetch_one(artifact()), store=store, answered=answered,
        gate_for=outage, produce=lambda *a: None, counters=counters, now=NOW,
    ))
    assert store.upserts == []
    assert counters["authz_unavailable"] == 1


def test_run_poll_http_failure_is_a_warning_not_fatal(caplog):
    entry = make_entry()
    answered = answered_map_with("rec-1")
    store = _FakeStore()
    counters: dict[str, int] = {}

    def failing_fetch(url, token=None):
        raise RuntimeError("HTTP 500")

    with caplog.at_level("WARNING"):
        asyncio.run(run_poll(
            entry, QUOTE_DECL, VALIDATE_QUOTE,
            fetch=failing_fetch, store=store, answered=answered,
            gate_for=lambda subject: resolved_gate(),
            produce=lambda *a: None, counters=counters, now=NOW,
        ))
    assert store.upserts == []
    assert "polled" not in counters
    assert any("intake poll failed" in rec.message for rec in caplog.records)


# --- answers consumer: caught up after a reset -------------------------------

_OFFSET_INVALID = -1001  # librdkafka's position before any message is consumed


class _FakeMsg:
    def __init__(self, partition: int, offset: int, value: Any):
        self._partition, self._offset, self._value = partition, offset, value

    def error(self):
        return None

    def value(self):
        return self._value

    def partition(self):
        return self._partition

    def offset(self):
        return self._offset


class _FakeAnswersKafka:
    """The answers topic as the broker serves it. Each partition holds
    `records` at offsets low..high-1; a reset leaves a partition empty,
    recreated at 0 or trimmed so low == high, and new records then land
    above the trim. Offset semantics follow librdkafka with no
    `auto.offset.reset`: an assignment below log start resets to END,
    and `position()` stays invalid until a message is consumed."""

    def __init__(self, partitions: dict[int, tuple[int, list]]):
        # partition -> (low, records); high = low + len(records)
        self.partitions = partitions
        self.next: dict[int, int] = {}
        self.consumed_to: dict[int, int] = {}

    def append(self, partition: int, record) -> None:
        self.partitions[partition][1].append(record)

    def _high(self, p: int) -> int:
        low, records = self.partitions[p]
        return low + len(records)

    def list_topics(self, topic, timeout):
        class _Meta:
            pass
        meta = _Meta()
        topic_meta = _Meta()
        topic_meta.partitions = {p: None for p in self.partitions}
        meta.topics = {topic: topic_meta}
        return meta

    def get_watermark_offsets(self, tp, timeout, cached):
        return self.partitions[tp.partition][0], self._high(tp.partition)

    def assign(self, assignments):
        from confluent_kafka import OFFSET_BEGINNING, OFFSET_END
        for tp in assignments:
            low, high = self.partitions[tp.partition][0], self._high(tp.partition)
            if tp.offset == OFFSET_BEGINNING:
                self.next[tp.partition] = low
            elif tp.offset == OFFSET_END or not low <= tp.offset <= high:
                self.next[tp.partition] = high  # out of range: reset to END
            else:
                self.next[tp.partition] = tp.offset

    def poll(self, timeout):
        for p, (low, records) in self.partitions.items():
            offset = self.next[p]
            if offset < low + len(records):
                self.next[p] = offset + 1
                self.consumed_to[p] = offset + 1
                return _FakeMsg(p, offset, records[offset - low])
        return None

    def position(self, tps):
        from confluent_kafka import TopicPartition
        return [TopicPartition(tp.topic, tp.partition,
                               self.consumed_to.get(tp.partition, _OFFSET_INVALID))
                for tp in tps]


def _answer(id_value: str) -> dict:
    return {"id": id_value,
            "audience": {"originator_nation": "ATL", "releasable_to": ["ATL"]}}


def _drain(consumer: _AnswersConsumer, answered: AnsweredMap | None = None) -> AnsweredMap:
    answered = answered if answered is not None else AnsweredMap()
    consumer.drain(answered, QUOTE_DECL, "/id", lambda raw: raw)
    return answered


def _drained(kafka: _FakeAnswersKafka) -> AnsweredMap:
    return _drain(_AnswersConsumer(kafka, "answers"))


def test_answers_consumer_empty_partitions_count_as_caught_up():
    # Recreated at 0 (low 0, empty) and trimmed (low 12, empty): nothing to read.
    kafka = _FakeAnswersKafka({0: (0, []), 1: (12, []), 2: (0, [])})
    assert _drained(kafka).caught_up is True


def test_answers_consumer_not_caught_up_until_it_has_read_to_startup_high():
    kafka = _FakeAnswersKafka({0: (0, []), 1: (0, [_answer("rec-a"), _answer("rec-b")])})
    consumer = _AnswersConsumer(kafka, "answers")
    kafka.poll = lambda timeout: None  # the broker has not served anything yet
    assert _drain(consumer).caught_up is False
    del kafka.poll
    answered = _drain(consumer)
    assert answered.caught_up is True
    assert answered.get("rec-b") is not None


def test_answers_consumer_reads_a_record_landed_above_a_trim():
    # A reset trimmed partition 1 to log start 10; one answer landed since.
    kafka = _FakeAnswersKafka({0: (0, []), 1: (10, [_answer("rec-after-reset")])})
    answered = _drained(kafka)
    assert answered.get("rec-after-reset") is not None
    assert answered.caught_up is True


def test_answers_consumer_empty_at_start_then_filled_still_reads_it():
    kafka = _FakeAnswersKafka({0: (0, []), 1: (10, [])})
    consumer = _AnswersConsumer(kafka, "answers")
    assert _drain(consumer).caught_up is True
    kafka.append(1, _answer("rec-later"))
    answered = AnsweredMap()
    _drain(consumer, answered)
    assert answered.get("rec-later") is not None


def test_run_poll_orphan_answer_after_reset_is_refused_with_reason(caplog):
    # A fresh refusal right after a reset is provisional (see the
    # provisional-refusal tests below) rather than final on the spot — this
    # test only pins down the shared shape (reason, logging, storing).
    answered = _drained(_FakeAnswersKafka({0: (0, []), 1: (12, [])}))
    store = _FakeStore()
    counters: dict[str, int] = {}
    with caplog.at_level("INFO"):
        asyncio.run(run_poll(
            make_entry(), QUOTE_DECL, VALIDATE_QUOTE,
            fetch=_fetch_one(artifact(answers_id="rec-gone")), store=store,
            answered=answered, gate_for=lambda subject: resolved_gate(),
            produce=lambda *a: None, counters=counters, now=NOW,
        ))
    assert "deferred" not in counters
    assert counters["provisional:" + REASON_ANSWERED_RECORD_UNKNOWN] == 1
    assert len(store.upserts) == 1
    decision = store.upserts[0]["decision"]
    assert decision["allowed"] is False
    assert decision["reason"] == REASON_ANSWERED_RECORD_UNKNOWN
    assert decision["provisional"] is True
    assert "rec-gone" in decision["detail"]
    assert any("INTAKE_DECISION" in rec.message
               and REASON_ANSWERED_RECORD_UNKNOWN in rec.message
               for rec in caplog.records)


# --- config errors are fatal -------------------------------------------------

def test_load_intake_config_unknown_kind_raises(tmp_path):
    config_path = tmp_path / "intake.json"
    config_path.write_text(
        '[{"name": "n1", "source_destination": "system:relay-a", "kind": "NoSuchKind",'
        ' "poll": {"url": "http://x", "interval_s": 5, "items_pointer": ""},'
        ' "answers": {"topic": "t", "kind": "KindR", "ref_pointer": "/a", "id_pointer": "/b"},'
        ' "approvers": {"array_pointer": "/e", "subject_field": "subject"},'
        ' "onward_topic": "o"}]',
        encoding="utf-8",
    )
    with pytest.raises(IntakeConfigError):
        load_intake_config(config_path, {"KindQ": QUOTE_DECL, "KindR": RECORD_DECL})


def test_load_intake_config_missing_poll_url_raises(tmp_path):
    config_path = tmp_path / "intake.json"
    config_path.write_text(
        '[{"name": "n1", "source_destination": "system:relay-a", "kind": "KindQ",'
        ' "poll": {"url": "", "interval_s": 5, "items_pointer": ""},'
        ' "answers": {"topic": "t", "kind": "KindR", "ref_pointer": "/a", "id_pointer": "/b"},'
        ' "approvers": {"array_pointer": "/e", "subject_field": "subject"},'
        ' "onward_topic": "o"}]',
        encoding="utf-8",
    )
    with pytest.raises(IntakeConfigError):
        load_intake_config(config_path, {"KindQ": QUOTE_DECL, "KindR": RECORD_DECL})


def test_load_intake_config_valid_entry_loads(tmp_path):
    config_path = tmp_path / "intake.json"
    config_path.write_text(
        '[{"name": "n1", "source_destination": "system:relay-a", "kind": "KindQ",'
        ' "poll": {"url": "http://x", "interval_s": 5, "items_pointer": ""},'
        ' "answers": {"topic": "t", "kind": "KindR", "ref_pointer": "/a", "id_pointer": "/b"},'
        ' "approvers": {"array_pointer": "/e", "subject_field": "subject"},'
        ' "onward_topic": "o"}]',
        encoding="utf-8",
    )
    entries = load_intake_config(config_path, {"KindQ": QUOTE_DECL, "KindR": RECORD_DECL})
    assert len(entries) == 1
    assert entries[0].name == "n1"
    assert entries[0].on_behalf_of_pointer is None
    assert entries[0].poll.auth is None


def _intake_config_with_poll_auth(tmp_path, auth_obj: str) -> Path:
    config_path = tmp_path / "intake.json"
    config_path.write_text(
        '[{"name": "n1", "source_destination": "system:relay-a", "kind": "KindQ",'
        ' "poll": {"url": "http://x", "interval_s": 5, "items_pointer": ""'
        + (", \"auth\": " + auth_obj if auth_obj else "") +
        '},'
        ' "answers": {"topic": "t", "kind": "KindR", "ref_pointer": "/a", "id_pointer": "/b"},'
        ' "approvers": {"array_pointer": "/e", "subject_field": "subject"},'
        ' "onward_topic": "o"}]',
        encoding="utf-8",
    )
    return config_path


def test_load_intake_config_poll_auth_parses(tmp_path):
    config_path = _intake_config_with_poll_auth(
        tmp_path,
        '{"token_url": "http://example.invalid/t", "client_id": "c1", '
        '"client_secret_file": "/etc/secret"}',
    )
    [entry] = load_intake_config(config_path, {"KindQ": QUOTE_DECL, "KindR": RECORD_DECL})
    assert entry.poll.auth.token_url == "http://example.invalid/t"
    assert entry.poll.auth.client_id == "c1"
    assert entry.poll.auth.client_secret_file == "/etc/secret"


def test_load_intake_config_poll_auth_missing_field_raises(tmp_path):
    config_path = _intake_config_with_poll_auth(
        tmp_path, '{"token_url": "http://example.invalid/t"}')
    with pytest.raises(IntakeConfigError, match="n1"):
        load_intake_config(config_path, {"KindQ": QUOTE_DECL, "KindR": RECORD_DECL})


def test_load_intake_config_poll_auth_unknown_key_raises(tmp_path):
    config_path = _intake_config_with_poll_auth(
        tmp_path,
        '{"token_url": "http://example.invalid/t", "client_id": "c1", '
        '"client_secret_file": "/etc/secret", "extra": "nope"}',
    )
    with pytest.raises(IntakeConfigError, match="n1"):
        load_intake_config(config_path, {"KindQ": QUOTE_DECL, "KindR": RECORD_DECL})


# --- run_poll: poll.auth ------------------------------------------------

class _FakeAuth:
    def __init__(self, token):
        self._token = token

    def token(self):
        return self._token


def make_entry_with_auth(auth) -> IntakeEntry:
    entry = make_entry()
    return IntakeEntry(
        name=entry.name, source_destination=entry.source_destination, kind=entry.kind,
        poll=PollSpec(url=entry.poll.url, interval_s=entry.poll.interval_s,
                      items_pointer=entry.poll.items_pointer, auth=auth),
        answers=entry.answers, approvers=entry.approvers,
        onward_topic=entry.onward_topic, on_behalf_of_pointer=entry.on_behalf_of_pointer,
    )


def test_run_poll_none_token_skips_poll_counted_no_credential(caplog):
    entry = make_entry_with_auth(_FakeAuth(None))
    answered = answered_map_with("rec-1")
    store = _FakeStore()
    counters: dict[str, int] = {}

    def fetch_must_not_be_called(url, token=None):
        pytest.fail("fetch must not be called when the token is None")

    with caplog.at_level("WARNING"):
        asyncio.run(run_poll(
            entry, QUOTE_DECL, VALIDATE_QUOTE,
            fetch=fetch_must_not_be_called, store=store, answered=answered,
            gate_for=lambda subject: resolved_gate(),
            produce=lambda *a: None, counters=counters, now=NOW,
        ))

    assert store.upserts == []
    assert counters.get("no_credential") == 1
    assert "polled" not in counters
    assert any("no_credential" in rec.message for rec in caplog.records)


def test_run_poll_with_auth_passes_token_to_fetch():
    entry = make_entry_with_auth(_FakeAuth("auth-token-xyz"))
    answered = answered_map_with("rec-1")
    store = _FakeStore()
    counters: dict[str, int] = {}
    seen = {}

    def fetch(url, token=None):
        seen["token"] = token
        return {"items": [artifact()]}

    asyncio.run(run_poll(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        fetch=fetch, store=store, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        produce=lambda *a: None, counters=counters, now=NOW,
    ))

    assert seen["token"] == "auth-token-xyz"
    assert counters.get("admitted") == 1


def test_http_fetch_sends_authorization_bearer_header(monkeypatch):
    from intake import http_fetch

    captured = {}

    class _FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"items": []}'

    def fake_urlopen(req, timeout=None):
        captured["headers"] = dict(req.header_items())
        return _FakeResponse()

    monkeypatch.setattr("intake.urllib.request.urlopen", fake_urlopen)
    http_fetch("http://stand-in/artifacts", "auth-token-xyz")
    assert captured["headers"].get("Authorization") == "Bearer auth-token-xyz"


# --- config: answers.provisional_timeout_s ----------------------------------

def _intake_config_with_provisional_timeout(tmp_path, raw_json: str | None) -> Path:
    config_path = tmp_path / "intake.json"
    extra = (', "provisional_timeout_s": ' + raw_json) if raw_json is not None else ""
    config_path.write_text(
        '[{"name": "n1", "source_destination": "system:relay-a", "kind": "KindQ",'
        ' "poll": {"url": "http://x", "interval_s": 5, "items_pointer": ""},'
        ' "answers": {"topic": "t", "kind": "KindR", "ref_pointer": "/a", "id_pointer": "/b"'
        + extra + '},'
        ' "approvers": {"array_pointer": "/e", "subject_field": "subject"},'
        ' "onward_topic": "o"}]',
        encoding="utf-8",
    )
    return config_path


def test_load_intake_config_provisional_timeout_s_defaults_to_900(tmp_path):
    config_path = _intake_config_with_provisional_timeout(tmp_path, None)
    [entry] = load_intake_config(config_path, {"KindQ": QUOTE_DECL, "KindR": RECORD_DECL})
    assert entry.answers.provisional_timeout_s == 900


def test_load_intake_config_provisional_timeout_s_explicit_parses(tmp_path):
    config_path = _intake_config_with_provisional_timeout(tmp_path, "120")
    [entry] = load_intake_config(config_path, {"KindQ": QUOTE_DECL, "KindR": RECORD_DECL})
    assert entry.answers.provisional_timeout_s == 120


@pytest.mark.parametrize("bad_json", ["0", "-1", "true", "1.5", '"60"'])
def test_load_intake_config_provisional_timeout_s_invalid_raises(tmp_path, bad_json):
    config_path = _intake_config_with_provisional_timeout(tmp_path, bad_json)
    with pytest.raises(IntakeConfigError, match="provisional_timeout_s"):
        load_intake_config(config_path, {"KindQ": QUOTE_DECL, "KindR": RECORD_DECL})


# --- decide_artifact: a provisional refusal for an unknown answered record --

def test_decide_provisional_refusal_when_now_given_no_provisional_since():
    entry = make_entry()
    answered = AnsweredMap()
    answered.caught_up = True
    now = datetime(2026, 10, 2, 12, 0, 0, tzinfo=timezone.utc)
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        now=now,
    )
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_ANSWERED_RECORD_UNKNOWN
    assert outcome.decision.provisional is True
    assert outcome.decision.provisional_since == now.isoformat()


def test_decide_provisional_still_within_timeout_keeps_original_since():
    entry = make_entry()
    answered = AnsweredMap()
    answered.caught_up = True
    now = datetime(2026, 10, 2, 12, 0, 0, tzinfo=timezone.utc)
    since = now - timedelta(seconds=100)
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        now=now, provisional_since=since,
    )
    assert outcome.decision.allowed is False
    assert outcome.decision.provisional is True
    assert outcome.decision.provisional_since == since.isoformat()


def test_decide_provisional_past_timeout_becomes_final():
    entry = make_entry()
    answered = AnsweredMap()
    answered.caught_up = True
    now = datetime(2026, 10, 2, 12, 0, 0, tzinfo=timezone.utc)
    since = now - timedelta(seconds=901)
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        now=now, provisional_since=since,
    )
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_ANSWERED_RECORD_UNKNOWN
    assert outcome.decision.provisional is False
    assert "900s; final" in outcome.decision.detail


def test_decide_admits_when_record_known_even_with_provisional_since_given():
    entry = make_entry()
    answered = answered_map_with("rec-1")
    now = datetime(2026, 10, 2, 12, 0, 0, tzinfo=timezone.utc)
    since = now - timedelta(seconds=100)
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        now=now, provisional_since=since,
    )
    assert outcome.decision.allowed is True
    assert outcome.decision.reason == ADMIT


def test_decide_without_now_is_plain_refusal_not_provisional():
    """Back-compat: existing callers that pass no `now` keep today's plain
    refusal — `provisional` stays False and is never set True by surprise."""
    entry = make_entry()
    answered = AnsweredMap()
    answered.caught_up = True
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
    )
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_ANSWERED_RECORD_UNKNOWN
    assert outcome.decision.provisional is False
    assert outcome.decision.provisional_since is None


def test_as_json_always_has_provisional_keys():
    entry = make_entry()
    answered = answered_map_with("rec-1")
    outcome = decide_artifact(
        entry, QUOTE_DECL, VALIDATE_QUOTE, artifact(),
        existing_sha256=None, answered=answered,
        gate_for=lambda subject: resolved_gate(),
    )
    payload = outcome.decision.as_json()
    assert payload["provisional"] is False
    assert "provisional_since" in payload


# --- is_provisional -----------------------------------------------------

def test_is_provisional_true_for_fresh_provisional_refusal():
    assert is_provisional({
        "reason": REASON_ANSWERED_RECORD_UNKNOWN, "provisional": True,
    }) is True


def test_is_provisional_false_for_final_refusal():
    assert is_provisional({
        "reason": REASON_ANSWERED_RECORD_UNKNOWN, "provisional": False,
    }) is False


def test_is_provisional_false_for_other_reasons():
    assert is_provisional({"reason": ADMIT, "provisional": False}) is False


def test_is_provisional_true_for_legacy_row_missing_the_key():
    assert is_provisional({"reason": REASON_ANSWERED_RECORD_UNKNOWN}) is True


# --- run_poll: a provisional refusal is re-decided, not hash-skipped --------

def _provisional_existing(sha: str, *, provisional_since) -> ExistingRecord:
    return ExistingRecord(
        body_sha256=sha,
        decision={
            "reason": REASON_ANSWERED_RECORD_UNKNOWN, "allowed": False,
            "provisional": True, "provisional_since": provisional_since.isoformat(),
        },
        decided_at=provisional_since,
    )


def test_run_poll_resolves_provisional_refusal_to_admit_when_record_arrives():
    entry = make_entry()
    art = artifact()
    sha = canonical_sha256(art)
    store = _FakeStore()
    store.existing[("KindQ", "art-1")] = _provisional_existing(
        sha, provisional_since=NOW - timedelta(seconds=100))
    answered = answered_map_with("rec-1")
    produced: list[tuple] = []
    counters: dict[str, int] = {}
    asyncio.run(run_poll(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        fetch=_fetch_one(art), store=store, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        produce=lambda *a: produced.append(a), counters=counters, now=NOW,
    ))
    assert len(produced) == 1
    assert len(store.upserts) == 1
    decision = store.upserts[0]["decision"]
    assert decision["allowed"] is True
    assert decision["provisional"] is False
    assert counters.get("resolved_provisional") == 1
    assert counters.get("admitted") == 1


def test_run_poll_holds_provisional_refusal_when_still_unknown_within_timeout(caplog):
    entry = make_entry()
    art = artifact()
    sha = canonical_sha256(art)
    store = _FakeStore()
    store.existing[("KindQ", "art-1")] = _provisional_existing(
        sha, provisional_since=NOW - timedelta(seconds=100))
    answered = AnsweredMap()
    answered.caught_up = True  # record still unknown
    produced: list[tuple] = []
    counters: dict[str, int] = {}
    with caplog.at_level("INFO"):
        asyncio.run(run_poll(
            entry, QUOTE_DECL, VALIDATE_QUOTE,
            fetch=_fetch_one(art), store=store, answered=answered,
            gate_for=lambda subject: resolved_gate(),
            produce=lambda *a: produced.append(a), counters=counters, now=NOW,
        ))
    assert produced == []
    assert store.upserts == []
    assert counters.get("held_provisional") == 1
    assert not any("INTAKE_DECISION" in rec.message for rec in caplog.records)


def test_run_poll_legacy_row_without_provisional_key_resolves_to_final_after_timeout():
    entry = make_entry()
    art = artifact()
    sha = canonical_sha256(art)
    store = _FakeStore()
    store.existing[("KindQ", "art-1")] = ExistingRecord(
        body_sha256=sha,
        decision={"reason": REASON_ANSWERED_RECORD_UNKNOWN, "allowed": False},
        decided_at=NOW - timedelta(seconds=2000),
    )
    answered = AnsweredMap()
    answered.caught_up = True  # record still unknown
    counters: dict[str, int] = {}
    asyncio.run(run_poll(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        fetch=_fetch_one(art), store=store, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        produce=lambda *a: None, counters=counters, now=NOW,
    ))
    assert len(store.upserts) == 1
    decision = store.upserts[0]["decision"]
    assert decision["allowed"] is False
    assert decision["provisional"] is False
    assert counters.get("resolved_provisional") == 1
    assert counters.get("refused:" + REASON_ANSWERED_RECORD_UNKNOWN) == 1


def test_run_poll_legacy_row_resolves_to_admit_when_record_now_known():
    entry = make_entry()
    art = artifact()
    sha = canonical_sha256(art)
    store = _FakeStore()
    store.existing[("KindQ", "art-1")] = ExistingRecord(
        body_sha256=sha,
        decision={"reason": REASON_ANSWERED_RECORD_UNKNOWN, "allowed": False},
        decided_at=NOW - timedelta(seconds=2000),
    )
    answered = answered_map_with("rec-1")
    counters: dict[str, int] = {}
    asyncio.run(run_poll(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        fetch=_fetch_one(art), store=store, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        produce=lambda *a: None, counters=counters, now=NOW,
    ))
    assert len(store.upserts) == 1
    assert store.upserts[0]["decision"]["allowed"] is True
    assert counters.get("resolved_provisional") == 1
    assert counters.get("admitted") == 1


def test_run_poll_final_refusal_row_same_sha_is_skipped_even_if_record_now_known():
    entry = make_entry()
    art = artifact()
    sha = canonical_sha256(art)
    store = _FakeStore()
    store.existing[("KindQ", "art-1")] = ExistingRecord(
        body_sha256=sha,
        decision={
            "reason": REASON_ANSWERED_RECORD_UNKNOWN, "allowed": False,
            "provisional": False,
            "provisional_since": (NOW - timedelta(seconds=2000)).isoformat(),
        },
        decided_at=NOW - timedelta(seconds=2000),
    )
    answered = answered_map_with("rec-1")
    counters: dict[str, int] = {}
    asyncio.run(run_poll(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        fetch=_fetch_one(art), store=store, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        produce=lambda *a: None, counters=counters, now=NOW,
    ))
    assert store.upserts == []
    assert counters.get("skipped_unchanged") == 1
    assert "resolved_provisional" not in counters


def test_run_poll_admitted_row_same_sha_is_skipped():
    entry = make_entry()
    art = artifact()
    sha = canonical_sha256(art)
    store = _FakeStore()
    store.existing[("KindQ", "art-1")] = ExistingRecord(
        body_sha256=sha,
        decision={"reason": ADMIT, "allowed": True, "provisional": False,
                  "provisional_since": None},
        decided_at=NOW - timedelta(seconds=10),
    )
    answered = answered_map_with("rec-1")
    counters: dict[str, int] = {}
    asyncio.run(run_poll(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        fetch=_fetch_one(art), store=store, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        produce=lambda *a: None, counters=counters, now=NOW,
    ))
    assert store.upserts == []
    assert counters.get("skipped_unchanged") == 1


def test_run_poll_first_time_unknown_stores_provisional():
    entry = make_entry()
    art = artifact()
    store = _FakeStore()
    answered = AnsweredMap()
    answered.caught_up = True
    counters: dict[str, int] = {}
    asyncio.run(run_poll(
        entry, QUOTE_DECL, VALIDATE_QUOTE,
        fetch=_fetch_one(art), store=store, answered=answered,
        gate_for=lambda subject: resolved_gate(),
        produce=lambda *a: None, counters=counters, now=NOW,
    ))
    assert len(store.upserts) == 1
    decision = store.upserts[0]["decision"]
    assert decision["provisional"] is True
    assert counters.get("provisional:" + REASON_ANSWERED_RECORD_UNKNOWN) == 1


# --- declared contract versions (report mode) -------------------------------

def test_contract_version_status_absent_is_unversioned():
    assert contract_version_status(VERSIONED_DECL, {"ident": "a"}) == ("unversioned", None)


def test_contract_version_status_declared_string_and_int():
    assert contract_version_status(
        VERSIONED_DECL, {"contract_version": "2"}) == ("declared", "2")
    int_decl = Declarations(
        key="/ident", label="/audience",
        versions=VersionsDecl(pointer="/contract_version", accepts=(1, 2)))
    assert contract_version_status(int_decl, {"contract_version": 2}) == ("declared", 2)


def test_contract_version_status_respects_json_type():
    assert contract_version_status(
        VERSIONED_DECL, {"contract_version": 2}) == ("undeclared", 2)
    int_decl = Declarations(
        key="/ident", label="/audience",
        versions=VersionsDecl(pointer="/contract_version", accepts=(1,)))
    assert contract_version_status(
        int_decl, {"contract_version": True}) == ("undeclared", True)
    assert contract_version_status(
        int_decl, {"contract_version": "1"}) == ("undeclared", "1")


def test_contract_version_status_null_and_objects_are_undeclared():
    assert contract_version_status(
        VERSIONED_DECL, {"contract_version": None}) == ("undeclared", None)
    assert contract_version_status(
        VERSIONED_DECL, {"contract_version": {"a": 1}}) == ("undeclared", {"a": 1})


def test_contract_version_status_no_declaration_is_none():
    assert contract_version_status(RECORD_DECL, {"contract_version": "1"}) is None


def _decide_with(decl, art):
    return decide_artifact(
        make_entry(), decl, VALIDATE_QUOTE, art,
        existing_sha256=None, answered=answered_map_with("rec-1"),
        gate_for=lambda subject: resolved_gate(),
    )


def _decision_json(outcome) -> dict:
    # decision_id is random per call; everything else must be identical.
    data = dict(outcome.decision.as_json())
    data.pop("decision_id")
    return data


@pytest.mark.parametrize("extra,expected", [
    ({"contract_version": "1"}, ("declared", "1")),
    ({"contract_version": "9"}, ("undeclared", "9")),
    ({}, ("unversioned", None)),
])
def test_decide_with_versions_declared_decides_exactly_as_without(extra, expected):
    art = artifact(**extra)
    plain = _decide_with(RECORD_DECL, art)
    versioned = _decide_with(VERSIONED_DECL, art)

    assert _decision_json(versioned) == _decision_json(plain)
    assert versioned.decision.allowed is True
    assert versioned.contract_version == expected
    assert plain.contract_version is None


def test_decide_schema_invalid_still_carries_its_version_status():
    bad = artifact(contract_version="9")
    del bad["ident"]
    plain = _decide_with(RECORD_DECL, bad)
    versioned = _decide_with(VERSIONED_DECL, bad)

    assert versioned.decision.reason == REASON_SCHEMA_INVALID
    assert _decision_json(versioned) == _decision_json(plain)
    assert versioned.contract_version == ("undeclared", "9")


def _poll(art, decl, store, counters, answered=None, produced=None):
    def produce(topic, value, key):
        if produced is not None:
            produced.append((topic, value, key))

    asyncio.run(run_poll(
        make_entry(), decl, VALIDATE_QUOTE,
        fetch=_fetch_one(art), store=store,
        answered=answered or answered_map_with("rec-1"),
        gate_for=lambda subject: resolved_gate(),
        produce=produce, counters=counters, now=NOW,
    ))


def test_run_poll_counts_the_three_version_statuses():
    store = _FakeStore()
    counters: dict[str, int] = {}
    produced: list = []
    _poll(artifact(ident="a", contract_version="2"), VERSIONED_DECL, store, counters, produced=produced)
    _poll(artifact(ident="b", contract_version="9"), VERSIONED_DECL, store, counters, produced=produced)
    _poll(artifact(ident="c"), VERSIONED_DECL, store, counters, produced=produced)

    assert counters['versions:declared:"2"'] == 1
    assert counters["versions:undeclared"] == 1
    assert counters["versions:unversioned"] == 1
    assert not any(k.startswith("versions:undeclared:") for k in counters)
    assert counters["admitted"] == 3
    assert len(produced) == 3
    assert len(store.upserts) == 3


def test_run_poll_integer_and_string_versions_get_different_keys():
    decl = Declarations(
        key="/ident", label="/audience",
        versions=VersionsDecl(pointer="/contract_version", accepts=("2", 2)))
    store = _FakeStore()
    counters: dict[str, int] = {}
    _poll(artifact(ident="a", contract_version="2"), decl, store, counters)
    _poll(artifact(ident="b", contract_version=2), decl, store, counters)

    assert counters['versions:declared:"2"'] == 1
    assert counters["versions:declared:2"] == 1


def test_run_poll_unchanged_body_counts_once():
    store = _FakeStore()
    counters: dict[str, int] = {}
    art = artifact(contract_version="9")
    _poll(art, VERSIONED_DECL, store, counters)
    _poll(art, VERSIONED_DECL, store, counters)

    assert counters["versions:undeclared"] == 1
    assert counters["skipped_unchanged"] == 1
    assert counters["decided"] == 1


def test_run_poll_deferral_does_not_count_a_version():
    answered = answered_map_with("rec-1", caught_up=False)
    counters: dict[str, int] = {}
    _poll(artifact(answers_id="rec-gone", contract_version="9"),
          VERSIONED_DECL, _FakeStore(), counters, answered=answered)

    assert counters == {"polled": 1, "deferred": 1}


def test_run_poll_kind_without_versions_declaration_has_no_version_counters():
    counters: dict[str, int] = {}
    _poll(artifact(contract_version="9"), RECORD_DECL, _FakeStore(), counters)

    assert counters["admitted"] == 1
    assert not any(k.startswith("versions:") for k in counters)


def test_undeclared_warning_cadence_and_no_record_content_leaks(caplog):
    store = _FakeStore()
    counters: dict[str, int] = {}
    with caplog.at_level("WARNING", logger="egress.intake"):
        for i in range(12):
            _poll(artifact(ident=f"r{i}", contract_version="9", note="SENTINEL-XYZ"),
                  VERSIONED_DECL, store, counters)

    warnings = [r.getMessage() for r in caplog.records
                if "contract version undeclared" in r.getMessage()]
    assert len(warnings) == 2
    assert warnings[0].endswith("count=1")
    assert warnings[1].endswith("count=10")
    assert 'version="9"' in warnings[0]
    assert all("SENTINEL-XYZ" not in r.getMessage() for r in caplog.records)
    assert counters["versions:undeclared"] == 12


def test_undeclared_warning_truncates_a_long_version_value(caplog):
    long_value = "v" * 200
    with caplog.at_level("WARNING", logger="egress.intake"):
        _poll(artifact(contract_version=long_value), VERSIONED_DECL, _FakeStore(), {})

    message = next(r.getMessage() for r in caplog.records
                   if "contract version undeclared" in r.getMessage())
    assert json.dumps(long_value)[:40] in message
    assert "v" * 41 not in message


# --- _short: never serializes more than it shows -----------------------------

def test_short_leaves_short_scalars_as_before():
    assert _short("v1") == json.dumps("v1")
    assert _short(7) == "7"
    assert _short(1.5) == "1.5"
    assert _short(True) == "true"
    assert _short(None) == "null"


def test_short_cuts_a_long_int_and_a_long_string():
    assert _short(10 ** 100) == str(10 ** 100)[:40]
    assert _short("a" * 100) == json.dumps("a" * 40)


def test_short_huge_string_is_fast_and_bounded():
    import time
    big = "a" * 5_000_000
    t0 = time.perf_counter()
    out = _short(big)
    assert time.perf_counter() - t0 < 0.2
    assert len(out) <= 60


def test_short_deeply_nested_list_is_fast_bounded_and_does_not_raise():
    import time
    deep: list = []
    for _ in range(100_000):
        deep = [deep]
    t0 = time.perf_counter()
    out = _short(deep)
    assert time.perf_counter() - t0 < 0.2
    assert len(out) <= 60
    assert out == "<array, 1 items>"


def test_short_names_objects_and_unknown_types_without_walking_them():
    assert _short({"a": 1, "b": 2}) == "<object, 2 keys>"
    assert _short(b"xx") == "<bytes>"


def _undeclared_message(caplog, value):
    import time
    with caplog.at_level("WARNING", logger="egress.intake"):
        t0 = time.perf_counter()
        _poll(artifact(contract_version=value), VERSIONED_DECL, _FakeStore(), {})
        elapsed = time.perf_counter() - t0
    message = next(r.getMessage() for r in caplog.records
                   if "contract version undeclared" in r.getMessage())
    return message, elapsed


def test_undeclared_warning_with_a_five_million_char_version_is_short_and_fast(caplog):
    message, elapsed = _undeclared_message(caplog, "a" * 5_000_000)
    assert len(message) < 300
    assert elapsed < 0.5


def test_undeclared_warning_with_a_100k_deep_list_version_names_it_by_size(caplog):
    deep: list = []
    for _ in range(100_000):
        deep = [deep]
    # Driven at _count_contract_version: a record this deep never gets as far
    # as the warning through run_poll (canonical_sha256 recurses first).
    from intake import IntakeEntry, VERSION_UNDECLARED, _count_contract_version
    entry = IntakeEntry.__new__(IntakeEntry)
    object.__setattr__(entry, "name", "deep")
    with caplog.at_level("WARNING", logger="egress.intake"):
        _count_contract_version(entry, (VERSION_UNDECLARED, deep), {})
    message = next(r.getMessage() for r in caplog.records
                   if "contract version undeclared" in r.getMessage())
    assert "version=<array, 1 items>" in message
    assert len(message) < 300


def test_undeclared_warning_escapes_control_and_non_ascii_characters(caplog):
    message, _ = _undeclared_message(caplog, "a\n\r\x1bb\u00e9")
    assert all(32 <= ord(c) < 127 for c in message)
    assert "\\n" in message and "\\r" in message
    assert "\\u001b" in message and "\\u00e9" in message


# --- startup log line per versioned entry ------------------------------------

def test_startup_line_names_the_versions_of_a_versioned_entry(caplog):
    with caplog.at_level("INFO"):
        _log_declared_versions(make_entry(), VERSIONED_DECL)
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1
    assert "entry=quotes" in messages[0]
    assert "/contract_version" in messages[0]
    assert '["1", "2"]' in messages[0]


def test_startup_line_is_not_emitted_for_an_unversioned_entry(caplog):
    with caplog.at_level("INFO"):
        _log_declared_versions(make_entry(), QUOTE_DECL)
    assert not caplog.records
