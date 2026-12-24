"""Unit tests: the release interlock step of the intake gate (ADR-0052).

The check is switched on by an `interlock` block on the intake entry, never
by a kind's name. It runs after every ordinary step and, with no block, the
gate behaves exactly as before. An admit is not a statement that the work
is safe. No container, no port, no network, no database.
"""
from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import logging
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import intake  # noqa: E402
from gate import AuthzUnavailable, EgressGate, Label  # noqa: E402
from intake import (  # noqa: E402
    ADMIT,
    DECIDED,
    REASON_APPROVER_UNENTITLED,
    REASON_INTERLOCK_CONFLICT,
    REASON_INTERLOCK_STATE_UNKNOWN,
    REASON_LABEL_MISMATCH,
    REASON_SCHEMA_INVALID,
    SKIPPED_UNCHANGED,
    STATE_WANTED,
    AnsweredMap,
    AnswersSpec,
    ApproversSpec,
    ExistingRecord,
    IntakeConfigError,
    IntakeEntry,
    IntakeStore,
    InterlockSpec,
    PollSpec,
    _process_artifact,
    decide_artifact,
    load_intake_config,
    run_poll,
)
from interlock import AssetState, Rule  # noqa: E402
from kinds import load_declarations, load_kinds  # noqa: E402

TESTDATA = Path(__file__).parent / "testdata"
NOW = datetime(2026, 12, 24, 4, 0, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 12, 24, 3, 0, 0, tzinfo=timezone.utc)

EVENT_R_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "x-openddil": {"key": "/ident", "label": "/audience"},
    "properties": {"ident": {"type": "string"}, "audience": {"type": "object"}},
}

TODAY_KEYS = [
    "decision_id", "allowed", "reason", "key", "kind", "source_destination", "answered_id",
    "approvers", "on_behalf_of", "policy_version", "corpus_version", "versions_from",
    "detail", "provisional", "provisional_since",
]


@pytest.fixture
def kinds_dir(tmp_path):
    d = tmp_path / "kinds"
    d.mkdir()
    shutil.copy(TESTDATA / "WorkRelease.schema.json", d / "WorkRelease.schema.json")
    (d / "EventR.schema.json").write_text(json.dumps(EVENT_R_SCHEMA), encoding="utf-8")
    return d


@pytest.fixture
def validate(kinds_dir):
    return load_kinds(kinds_dir)["WorkRelease"]


@pytest.fixture
def decl(kinds_dir):
    return load_declarations(kinds_dir)["WorkRelease"]


def make_entry(interlock=InterlockSpec("/asset_id", "/task_refs")) -> IntakeEntry:
    return IntakeEntry(
        name="releases",
        source_destination="system:relay-a",
        kind="WorkRelease",
        poll=PollSpec(url="http://stand-in/artifacts", interval_s=5.0, items_pointer="/items"),
        answers=AnswersSpec(
            topic="answers-topic", kind="EventR",
            ref_pointer="/answers_event", id_pointer="/ident",
        ),
        approvers=ApproversSpec(array_pointer="/approval_chain", subject_field="subject"),
        onward_topic="work-releases",
        on_behalf_of_pointer="/on_behalf_of",
        interlock=interlock,
    )


def release(**overrides) -> dict:
    base: dict[str, Any] = {
        "release_id": "rel-1",
        "asset_id": "asset-1",
        "owning_tier": "edge-07",
        "label": {"originator_nation": "ATL", "releasable_to": ["ATL", "BRV"]},
        "approval_chain": [{"subject": "system:approver-a"}],
        "task_refs": ["task-class-a"],
        "answers_event": "rec-1",
    }
    base.update(overrides)
    return base


def answered_map_with(id_value="rec-1", *, releasable_to=("ATL", "BRV")) -> AnsweredMap:
    answered = AnsweredMap()
    answered.put(id_value, Label(originator_nation="ATL", releasable_to=tuple(releasable_to)))
    answered.caught_up = True
    return answered


def resolved_gate() -> EgressGate:
    return EgressGate("system:approver-a", ("ATL", "BRV"), destination_known=True)


def unentitled_gate() -> EgressGate:
    return EgressGate("system:approver-a", ["ZZZ"], destination_known=True)


def clear_state(**kw) -> AssetState:
    base = dict(
        platform_variant="variant-a", reporting_status="reporting",
        emitting=False, emitting_at=T1, launcher_raised=False, launcher_raised_at=T1,
        launches_in_flight=0, launches_in_flight_at=None,
        munitions_in_flight=0, munitions_in_flight_at=None,
        launches_unresolved=0, launches_unresolved_at=None,
    )
    base.update(kw)
    return AssetState(**base)


RULES = {"variant-a": [Rule("task-class-a", (
    "emitting", "launcher_raised", "round_in_flight", "round_unresolved"))]}


def decide(validate, decl, artifact, *, entry=None, state=None, rules=RULES, read=True,
           answered=None, gate_for=None):
    return decide_artifact(
        entry or make_entry(), decl, validate, artifact,
        existing_sha256=None,
        answered=answered if answered is not None else answered_map_with(),
        gate_for=gate_for or (lambda subject: resolved_gate()),
        now=NOW, interlock_rules=rules, asset_state=state, asset_state_read=read,
    )


# --- config ----------------------------------------------------------------

def _config(**extra) -> list:
    entry = {
        "name": "releases",
        "source_destination": "system:relay-a",
        "kind": "WorkRelease",
        "poll": {"url": "http://stand-in/artifacts", "interval_s": 5.0, "items_pointer": "/items"},
        "answers": {"topic": "answers-topic", "kind": "EventR",
                    "ref_pointer": "/answers_event", "id_pointer": "/ident"},
        "approvers": {"array_pointer": "/approval_chain", "subject_field": "subject"},
        "onward_topic": "work-releases",
    }
    entry.update(extra)
    return [entry]


def _load(tmp_path, kinds_dir, config):
    path = tmp_path / "intake.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return load_intake_config(path, load_declarations(kinds_dir))


def test_config_accepts_an_interlock_block(tmp_path, kinds_dir):
    entries = _load(tmp_path, kinds_dir, _config(
        interlock={"asset_pointer": "/asset_id", "task_refs_pointer": "/task_refs"}))
    assert entries[0].interlock == InterlockSpec("/asset_id", "/task_refs")


def test_config_without_the_block_has_no_interlock(tmp_path, kinds_dir):
    assert _load(tmp_path, kinds_dir, _config())[0].interlock is None


@pytest.mark.parametrize("block,field", [
    ("text", "interlock"),
    ([], "interlock"),
    ({"task_refs_pointer": "/t"}, "interlock.asset_pointer"),
    ({"asset_pointer": "", "task_refs_pointer": "/t"}, "interlock.asset_pointer"),
    ({"asset_pointer": "/a"}, "interlock.task_refs_pointer"),
    ({"asset_pointer": "/a", "task_refs_pointer": ""}, "interlock.task_refs_pointer"),
    ({"asset_pointer": "/a", "task_refs_pointer": 3}, "interlock.task_refs_pointer"),
])
def test_config_refuses_a_bad_interlock_block(tmp_path, kinds_dir, block, field):
    with pytest.raises(IntakeConfigError) as exc_info:
        _load(tmp_path, kinds_dir, _config(interlock=block))
    assert "'releases'" in str(exc_info.value)
    assert field in str(exc_info.value)


# --- the gate, through decide_artifact -------------------------------------

def test_entry_without_the_block_admits_with_todays_keys(validate, decl):
    out = decide(validate, decl, release(), entry=make_entry(interlock=None), read=False)
    assert out.status == DECIDED
    assert out.decision.allowed is True and out.decision.reason == ADMIT
    assert out.decision.interlock is None
    assert list(out.decision.as_json()) == TODAY_KEYS


@pytest.mark.parametrize("name,kw", [
    ("emitting", dict(emitting=True)),
    ("launcher_raised", dict(launcher_raised=True)),
    ("round_in_flight", dict(launches_in_flight=1, launches_in_flight_at=T1)),
    ("round_unresolved", dict(launches_unresolved=1, launches_unresolved_at=T1)),
])
def test_each_state_refuses_a_conflict(validate, decl, name, kw):
    out = decide(validate, decl, release(), state=clear_state(**kw))
    d = out.decision
    assert d.allowed is False and d.reason == REASON_INTERLOCK_CONFLICT
    assert f"{name}=true" in d.detail
    conflicting = [c["state"] for c in d.interlock["checked_states"]
                   if c["result"] == "conflict"]
    assert conflicting == [name]
    assert d.as_json()["interlock"] == d.interlock


@pytest.mark.parametrize("state,rules,because", [
    (clear_state(reporting_status="stale"), RULES, "stale"),
    (None, RULES, "never_observed"),
    (clear_state(), {}, "no_rules"),
    (clear_state(platform_variant=None), RULES, "variant_not_recorded"),
])
def test_unknown_state_refuses(validate, decl, state, rules, because):
    d = decide(validate, decl, release(), state=state, rules=rules).decision
    assert d.allowed is False and d.reason == REASON_INTERLOCK_STATE_UNKNOWN
    assert d.interlock["unknown_because"] == because


def test_all_clear_admits_with_the_record(validate, decl):
    d = decide(validate, decl, release(), state=clear_state()).decision
    assert d.allowed is True and d.reason == ADMIT
    assert d.detail.startswith("no declared conflict at ")
    assert d.detail.endswith("not a statement that the work is safe")
    assert d.interlock["unknown_because"] is None
    assert len(d.interlock["checked_states"]) == 4
    assert d.as_json()["interlock"] == d.interlock
    assert d.approvers == ("system:approver-a",)


def test_state_not_read_is_refused(validate, decl):
    d = decide(validate, decl, release(), state=clear_state(), read=False).decision
    assert d.allowed is False and d.reason == REASON_INTERLOCK_STATE_UNKNOWN
    assert d.detail == "interlock_state_unknown: the asset's state was not read"
    assert d.interlock["unknown_because"] == "not_read"


def test_the_interlock_runs_last(validate, decl):
    conflict = clear_state(emitting=True)
    out = decide(validate, decl, release(release_id=7), state=conflict)
    assert out.decision.reason == REASON_SCHEMA_INVALID
    assert out.decision.interlock is None and "interlock" not in out.decision.as_json()

    out = decide(validate, decl, release(), state=conflict,
                 answered=answered_map_with(releasable_to=("CRN",)))
    assert out.decision.reason == REASON_LABEL_MISMATCH
    assert out.decision.interlock is None and "interlock" not in out.decision.as_json()

    out = decide(validate, decl, release(), state=conflict,
                 gate_for=lambda subject: unentitled_gate())
    assert out.decision.reason == REASON_APPROVER_UNENTITLED
    assert out.decision.interlock is None and "interlock" not in out.decision.as_json()


# --- through _process_artifact / run_poll ----------------------------------

class FakeStore:
    def __init__(self, state=None, *, raises=None):
        self.state = state
        self.raises = raises
        self.reads: list[str] = []
        self.upserts: list[dict] = []
        self.existing: dict = {}

    async def get_existing(self, kind, key):
        return self.existing.get((kind, key))

    async def read_asset_state(self, asset_id):
        self.reads.append(asset_id)
        if self.raises is not None:
            raise self.raises
        return self.state

    async def upsert(self, **kw):
        self.upserts.append(kw)
        self.existing[(kw["kind"], kw["key"])] = ExistingRecord(
            body_sha256=kw["body_sha256"], decision=kw["decision"], decided_at=kw["decided_at"])


def process(validate, decl, artifact, store, *, entry=None, counters=None):
    produced: list[tuple] = []
    counters = {} if counters is None else counters
    asyncio.run(_process_artifact(
        entry or make_entry(), decl, validate, artifact,
        store=store, answered=answered_map_with(),
        gate_for=lambda subject: resolved_gate(),
        produce=lambda topic, value, key: produced.append((topic, value, key)),
        counters=counters, now=NOW, interlock_rules=RULES))
    return produced, counters


def test_conflict_is_stored_and_not_produced(validate, decl):
    store = FakeStore(clear_state(emitting=True))
    produced, counters = process(validate, decl, release(), store)
    assert produced == []
    assert counters["refused:interlock_conflict"] == 1
    assert len(store.upserts) == 1
    assert store.upserts[0]["decision"]["interlock"]["checked_states"]
    assert store.reads == ["asset-1"]


def test_admit_is_produced_once_and_stored_with_the_record(validate, decl):
    store = FakeStore(clear_state())
    produced, counters = process(validate, decl, release(), store)
    assert len(produced) == 1 and produced[0][0] == "work-releases"
    assert counters["admitted"] == 1
    assert len(store.upserts) == 1
    assert store.upserts[0]["decision"]["interlock"]["unknown_because"] is None


@pytest.mark.parametrize("refs", [["task-class-zz"], ["task-class-a", "task-class-zz"]])
def test_a_task_class_with_no_rule_is_refused_stored_and_not_produced(validate, decl, refs):
    """A clear state does not admit a release that declares a class with no
    rule, alone or beside a class that has one."""
    store = FakeStore(clear_state())
    produced, counters = process(validate, decl, release(task_refs=refs), store)
    assert produced == []
    assert counters == {"polled": 1, "decided": 1, "refused:interlock_no_rule": 1}
    decision = store.upserts[0]["decision"]
    assert decision["allowed"] is False and decision["reason"] == "interlock_no_rule"
    assert decision["interlock"]["unmatched_task_refs"] == ["task-class-zz"]
    assert "task-class-zz" not in decision["detail"]


def test_a_stale_record_is_refused_unknown_with_the_stored_time_and_age(validate, decl):
    store = FakeStore(clear_state(reporting_status="stale", emitting=True, emitting_at=T1))
    produced, counters = process(validate, decl, release(), store)
    assert produced == [] and counters["refused:interlock_state_unknown"] == 1
    detail = store.upserts[0]["decision"]["detail"]
    assert "emitting=true (observed 2026-12-24T03:00:00Z, 3600 s before the read)" in detail


def test_entry_without_the_block_never_reads_the_state(validate, decl):
    store = FakeStore(clear_state(emitting=True))
    entry = make_entry(interlock=None)
    produced, _ = process(validate, decl, release(), store, entry=entry)
    assert len(produced) == 1 and store.reads == []
    assert list(store.upserts[0]["decision"]) == TODAY_KEYS

    store2 = FakeStore(clear_state(emitting=True))
    produced2: list[tuple] = []
    asyncio.run(run_poll(
        entry, decl, validate,
        fetch=lambda url, token=None: {"items": [release()]}, store=store2,
        answered=answered_map_with(), gate_for=lambda subject: resolved_gate(),
        produce=lambda t, v, k: produced2.append((t, v, k)), counters={}, now=NOW))
    assert len(produced2) == 1 and store2.reads == []


def test_run_poll_passes_the_rules_through(validate, decl):
    store = FakeStore(clear_state(emitting=True))
    produced: list[tuple] = []
    counters: dict[str, int] = {}
    asyncio.run(run_poll(
        make_entry(), decl, validate,
        fetch=lambda url, token=None: {"items": [release()]}, store=store,
        answered=answered_map_with(), gate_for=lambda subject: resolved_gate(),
        produce=lambda t, v, k: produced.append((t, v, k)), counters=counters, now=NOW,
        interlock_rules=RULES))
    assert produced == [] and counters["refused:interlock_conflict"] == 1


def test_unusable_asset_pointer_reads_nothing_and_refuses(validate, decl):
    store = FakeStore(clear_state())
    produced, counters = process(validate, decl, release(asset_id=""), store)
    assert store.reads == []
    assert produced == []
    assert len(store.upserts) == 1


def test_refused_release_with_unchanged_body_is_not_decided_again_today(validate, decl):
    store = FakeStore(clear_state(emitting=True))
    process(validate, decl, release(), store)
    assert store.reads == ["asset-1"]
    store.state = clear_state()
    produced, counters = process(validate, decl, release(), store)
    assert counters["skipped_unchanged"] == 1
    assert produced == []
    assert store.reads == ["asset-1"]
    assert len(store.upserts) == 1


# --- a failed state read: not a decision, tried again, never admitted ---------

DOWN = RuntimeError("could not connect to postgres://user:RECOGNISABLE-SECRET@store/db")
WAITING = {"polled": 1, "not_yet_checked": 1, "not_yet_checked_last_poll": 1}


def poll(validate, decl, store, items, counters, produced, *, gate_for=None, fetch=None):
    asyncio.run(run_poll(
        make_entry(), decl, validate,
        fetch=fetch or (lambda url, token=None: {"items": items}), store=store,
        answered=answered_map_with(), gate_for=gate_for or (lambda subject: resolved_gate()),
        produce=lambda t, v, k: produced.append((t, v, k)), counters=counters, now=NOW,
        interlock_rules=RULES))


def test_a_failing_state_read_is_not_a_decision_and_the_item_waits(validate, decl, caplog):
    """The read's error does not leave `_process_artifact`: nothing is
    decided, delivered or stored, and the item is counted as waiting."""
    store = FakeStore(raises=DOWN)
    with caplog.at_level(logging.INFO, logger=intake.log.name):
        produced, counters = process(validate, decl, release(), store)
    assert produced == [] and store.upserts == [] and store.reads == ["asset-1"]
    assert counters == WAITING
    assert "INTAKE_DECISION" not in caplog.text
    lines = [r.getMessage() for r in caplog.records if "not yet checked" in r.getMessage()]
    assert len(lines) == 1
    assert "entry=releases" in lines[0] and "(RuntimeError)" in lines[0]
    assert "not admitted" in lines[0] and "tried again next poll" in lines[0]


def test_the_log_line_gives_the_errors_type_and_never_its_text(validate, decl, caplog):
    with caplog.at_level(logging.DEBUG):
        process(validate, decl, release(), FakeStore(raises=DOWN))
    assert "RECOGNISABLE-SECRET" not in caplog.text and "postgres://" not in caplog.text


def test_a_failing_state_read_does_not_stop_the_poll(validate, decl):
    """One asset's failed read leaves the artifacts after it to be decided."""
    class OneDown(FakeStore):
        async def read_asset_state(self, asset_id):
            self.reads.append(asset_id)
            if asset_id == "asset-1":
                raise DOWN
            return self.state

    store, produced, counters = OneDown(clear_state()), [], {}
    items = [release(), release(release_id="rel-2", asset_id="asset-2")]
    poll(validate, decl, store, items, counters, produced)
    assert store.reads == ["asset-1", "asset-2"]
    assert [json.loads(v)["release_id"] for _, v, _ in produced] == ["rel-2"]
    assert [u["key"] for u in store.upserts] == ["rel-2"]
    assert counters == {"polled": 2, "decided": 1, "admitted": 1,
                        "not_yet_checked": 1, "not_yet_checked_last_poll": 1}


@pytest.mark.parametrize("later,reason", [
    (clear_state(), "admit"), (clear_state(emitting=True), "interlock_conflict"),
    (None, "interlock_state_unknown")])
def test_the_waiting_item_is_never_admitted_meanwhile_and_is_decided_when_the_read_works(
        validate, decl, later, reason):
    """Two polls with the store down, then one with it up. Nothing is stored
    while it waits, so the unchanged body is decided on the first good read:
    a failed read never becomes a final refusal of the release."""
    store, produced, counters = FakeStore(raises=DOWN), [], {}
    for n in (1, 2):
        poll(validate, decl, store, [release()], counters, produced)
        assert produced == [] and store.upserts == [] and store.existing == {}
        assert counters == {"polled": n, "not_yet_checked": n, "not_yet_checked_last_poll": 1}
    store.raises, store.state = None, later
    poll(validate, decl, store, [release()], counters, produced)
    assert store.reads == ["asset-1"] * 3
    assert len(store.upserts) == 1 and store.upserts[0]["decision"]["reason"] == reason
    assert len(produced) == (1 if reason == "admit" else 0)
    assert counters["not_yet_checked"] == 2 and counters["not_yet_checked_last_poll"] == 0
    assert counters["decided"] == 1


def test_the_last_poll_figure_keeps_its_value_when_a_poll_fetches_nothing(validate, decl):
    store, produced, counters = FakeStore(raises=DOWN), [], {}
    poll(validate, decl, store, [release()], counters, produced)

    def no_fetch(url, token=None):
        raise OSError("source down")
    poll(validate, decl, store, [], counters, produced, fetch=no_fetch)
    assert counters["not_yet_checked_last_poll"] == 1
    poll(validate, decl, store, [], counters, produced)
    assert counters["not_yet_checked_last_poll"] == 0 and counters["not_yet_checked"] == 1


def test_an_entry_without_the_block_shows_no_waiting_figure(validate, decl):
    counters: dict[str, int] = {}
    asyncio.run(run_poll(
        make_entry(interlock=None), decl, validate,
        fetch=lambda url, token=None: {"items": [release()]}, store=FakeStore(raises=DOWN),
        answered=answered_map_with(), gate_for=lambda subject: resolved_gate(),
        produce=lambda t, v, k: None, counters=counters, now=NOW, interlock_rules=RULES))
    assert counters == {"polled": 1, "decided": 1, "admitted": 1}


def test_a_cancelled_read_is_not_taken_for_a_failed_one(validate, decl):
    """Shutdown cancels the read; that must leave, not be counted as waiting."""
    store, counters = FakeStore(raises=asyncio.CancelledError()), {}
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_process_artifact(
            make_entry(), decl, validate, release(), store=store,
            answered=answered_map_with(), gate_for=lambda subject: resolved_gate(),
            produce=lambda t, v, k: None, counters=counters, now=NOW, interlock_rules=RULES))
    assert counters == {"polled": 1} and store.upserts == []


def test_the_case_poll_counts_a_waiting_item_and_resets_the_figure(validate, decl):
    class CaseStore(FakeStore):
        async def open_cases(self, route, kind, *, since):
            return [intake.CaseRow(case_id="case-1", first_recorded_at=NOW)]

    entry = dataclasses.replace(make_entry(), poll=PollSpec(
        url=None, interval_s=5.0, items_pointer="",
        case_url_template="http://stand-in/cases/{case_id}/release", cases_from_route="route-x"))
    store, produced, counters = CaseStore(raises=DOWN), [], {}

    def tick():
        asyncio.run(run_poll(
            entry, decl, validate, fetch=lambda *a, **k: pytest.fail("list fetch"),
            fetch_case=lambda url, token=None: (200, release()), store=store,
            answered=answered_map_with(), gate_for=lambda subject: resolved_gate(),
            produce=lambda t, v, k: produced.append((t, v, k)), counters=counters, now=NOW,
            interlock_rules=RULES))

    intake._CASE_CURSORS.pop("releases", None)
    intake._CASE_FORBIDDEN.pop("releases", None)
    try:
        tick()
        assert produced == [] and store.upserts == []
        assert counters["not_yet_checked"] == 1 and counters["not_yet_checked_last_poll"] == 1
        store.raises, store.state = None, clear_state()
        tick()
        assert len(produced) == 1 and len(store.upserts) == 1
        assert counters["not_yet_checked"] == 1 and counters["not_yet_checked_last_poll"] == 0
    finally:
        intake._CASE_CURSORS.pop("releases", None)
        intake._CASE_FORBIDDEN.pop("releases", None)


# --- the state is read only after the gate's own steps ------------------------

EARLIER_REFUSALS = [
    ("schema_invalid", dict(release_id=7), {}, None),
    ("answered_record_unknown", dict(answers_event="rec-none"), {}, None),
    ("label_mismatch", {}, dict(releasable_to=("CRN",)), None),
    ("approver_unentitled", {}, {}, "unentitled"),
]


@pytest.mark.parametrize("reason,over,answered_kw,gate", EARLIER_REFUSALS)
@pytest.mark.parametrize("store_up", [True, False])
def test_an_artifact_an_earlier_step_refuses_never_reads_the_state(
        validate, decl, reason, over, answered_kw, gate, store_up):
    """Refused by its own reason whether the store is up or down: a failed
    read cannot hold back an artifact that would never have reached it."""
    store = FakeStore(clear_state()) if store_up else FakeStore(raises=DOWN)
    produced: list[tuple] = []
    counters: dict[str, int] = {}
    asyncio.run(_process_artifact(
        make_entry(), decl, validate, release(**over), store=store,
        answered=answered_map_with(**answered_kw),
        gate_for=(lambda s: unentitled_gate()) if gate else (lambda s: resolved_gate()),
        produce=lambda t, v, k: produced.append((t, v, k)),
        counters=counters, now=NOW, interlock_rules=RULES))
    assert store.reads == []
    assert produced == [] and len(store.upserts) == 1
    assert store.upserts[0]["decision"]["reason"] == reason
    assert "not_yet_checked" not in counters


def test_no_answer_from_the_gate_never_reads_the_state(validate, decl):
    def gate_down(subject):
        raise AuthzUnavailable("authz down")

    store, counters = FakeStore(clear_state()), {}
    asyncio.run(_process_artifact(
        make_entry(), decl, validate, release(), store=store, answered=answered_map_with(),
        gate_for=gate_down, produce=lambda t, v, k: None,
        counters=counters, now=NOW, interlock_rules=RULES))
    assert store.reads == [] and store.upserts == []
    assert counters == {"polled": 1, "authz_unavailable": 1}


def test_an_unchanged_stored_release_never_reads_the_state(validate, decl):
    store = FakeStore(clear_state())
    process(validate, decl, release(), store)
    store.raises = DOWN
    _, counters = process(validate, decl, release(), store)
    assert store.reads == ["asset-1"] and counters == {"polled": 1, "skipped_unchanged": 1}


# --- decide_artifact asks for the state and finishes without the gates ---------

def test_decide_asks_for_the_state_only_after_every_step_has_passed(validate, decl):
    asked: list[str] = []

    def gate_for(subject):
        asked.append(subject)
        return resolved_gate()

    out = decide_artifact(
        make_entry(), decl, validate, release(), existing_sha256=None,
        answered=answered_map_with(), gate_for=gate_for, now=NOW,
        interlock_rules=RULES, state_on_request=True)
    assert out.status == STATE_WANTED and out.decision is None
    assert out.asset_id == "asset-1" and out.key == "rel-1"
    before = list(asked)
    assert before == ["system:approver-a"]

    done = out.resume(clear_state(emitting=True))
    assert done.status == intake.DECIDED and done.decision.reason == "interlock_conflict"
    assert done.decision.approvers == ("system:approver-a",)
    assert done.decision.answered_id == "rec-1" and done.label is not None
    assert out.resume(clear_state()).decision.allowed is True
    assert out.resume(None).decision.interlock["unknown_because"] == "never_observed"
    assert asked == before


def test_decide_wants_no_state_when_the_artifact_names_no_asset(validate, decl):
    entry = make_entry(interlock=InterlockSpec("/not_there", "/task_refs"))
    out = decide_artifact(
        entry, decl, validate, release(), existing_sha256=None,
        answered=answered_map_with(), gate_for=lambda s: resolved_gate(), now=NOW,
        interlock_rules=RULES, state_on_request=True)
    assert out.status == intake.DECIDED and out.resume is None
    assert out.decision.allowed is False
    assert out.decision.interlock["unknown_because"] == "no_asset"


def test_decide_never_wants_state_for_an_entry_without_the_block(validate, decl):
    out = decide_artifact(
        make_entry(interlock=None), decl, validate, release(), existing_sha256=None,
        answered=answered_map_with(), gate_for=lambda s: resolved_gate(), now=NOW,
        interlock_rules=RULES, state_on_request=True)
    assert out.status == intake.DECIDED and out.decision.reason == "admit"


def test_a_state_already_read_is_used_and_not_asked_for(validate, decl):
    out = decide_artifact(
        make_entry(), decl, validate, release(), existing_sha256=None,
        answered=answered_map_with(), gate_for=lambda s: resolved_gate(), now=NOW,
        interlock_rules=RULES, asset_state=clear_state(emitting=True),
        asset_state_read=True, state_on_request=True)
    assert out.status == intake.DECIDED and out.decision.reason == "interlock_conflict"


# --- what still ends the process today, pinned ---------------------------------

def test_a_failing_read_of_the_stored_decision_still_propagates_today(validate, decl):
    # Today's behaviour, pinned and not changed here: only the asset state
    # read waits. An error reading the artifact's own stored row is not
    # caught, so it ends the poll as before.
    class ExistingDown(FakeStore):
        async def get_existing(self, kind, key):
            raise DOWN

    store = ExistingDown(clear_state())
    with pytest.raises(RuntimeError):
        process(validate, decl, release(), store)
    assert store.reads == [] and store.upserts == []


def test_only_the_state_read_is_caught_in_the_artifact_path():
    import ast
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(intake._process_artifact)))
    broad = [h for h in ast.walk(tree) if isinstance(h, ast.ExceptHandler)
             and ast.unparse(h.type) == "Exception"]
    assert len(broad) == 1
    guarded = [n for n in ast.walk(tree) if isinstance(n, ast.Try) and broad[0] in n.handlers]
    assert [ast.unparse(st) for st in guarded[0].body] == [
        "asset_state = await store.read_asset_state(outcome.asset_id)"]
    assert isinstance(broad[0].body[-1], ast.Return)


# --- IntakeStore.read_asset_state, with an injected connect ----------------

class _Tx:
    def __init__(self, conn, kwargs):
        conn.tx_kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, rows, *, raise_at=None):
        self.rows = list(rows)
        self.raise_at = raise_at
        self.calls: list[tuple] = []
        self.closed = False
        self.tx_kwargs = None

    def transaction(self, **kwargs):
        return _Tx(self, kwargs)

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        if self.raise_at is not None and len(self.calls) == self.raise_at:
            raise RuntimeError("select failed")
        return self.rows.pop(0)

    async def close(self):
        self.closed = True


def _connect_to(conn):
    async def connect(dsn):
        return conn
    return connect


STATE_ROW = {
    "platform_variant": "variant-a", "reporting_status": "reporting",
    "emitting": True, "emitting_at": T1, "launcher_raised": False, "launcher_raised_at": T1,
}


def test_read_asset_state_none_when_no_row_and_no_further_select():
    conn = FakeConn([None])
    result = asyncio.run(IntakeStore("dsn").read_asset_state("asset-1", connect=_connect_to(conn)))
    assert result is None
    assert len(conn.calls) == 1
    assert conn.closed is True
    assert conn.tx_kwargs == {"readonly": True, "isolation": "repeatable_read"}


def test_read_asset_state_maps_the_row_and_counts():
    t2 = datetime(2026, 12, 24, 3, 30, tzinfo=timezone.utc)
    conn = FakeConn([
        STATE_ROW,
        {"n": 1, "latest": T1}, {"n": 2, "latest": t2}, {"n": 3, "latest": None},
    ])
    result = asyncio.run(IntakeStore("dsn").read_asset_state("asset-1", connect=_connect_to(conn)))
    assert result == AssetState(
        platform_variant="variant-a", reporting_status="reporting",
        emitting=True, emitting_at=T1, launcher_raised=False, launcher_raised_at=T1,
        launches_in_flight=1, launches_in_flight_at=T1,
        munitions_in_flight=2, munitions_in_flight_at=t2,
        launches_unresolved=3, launches_unresolved_at=None)
    assert len(conn.calls) == 4
    assert conn.closed is True


def test_read_asset_state_statements_only_select_and_bind_the_id():
    conn = FakeConn([STATE_ROW, {"n": 0, "latest": None}, {"n": 0, "latest": None},
                     {"n": 0, "latest": None}])
    asyncio.run(IntakeStore("dsn").read_asset_state("asset-1; DROP", connect=_connect_to(conn)))
    for sql, args in conn.calls:
        assert sql.lstrip().upper().startswith("SELECT")
        assert "asset-1" not in sql and "DROP" not in sql
        assert args == ("asset-1; DROP",)


def test_read_asset_state_statements_name_their_table_and_filter():
    # A stand-in cannot run SQL, so this holds only each statement's shape:
    # which table it reads and which rows it counts. Whether the statements
    # run on a server is not shown by any test here.
    conn = FakeConn([STATE_ROW, {"n": 0, "latest": None}, {"n": 0, "latest": None},
                     {"n": 0, "latest": None}])
    asyncio.run(IntakeStore("dsn").read_asset_state("asset-1", connect=_connect_to(conn)))
    row_sql, launches_sql, munitions_sql, unresolved_sql = (
        " ".join(sql.split()) for sql, _ in conn.calls)
    assert row_sql.endswith("FROM telemetry_latest_state WHERE asset_id = $1")
    for column in ("platform_variant", "reporting_status", "emitting", "emitting_at",
                   "launcher_raised", "launcher_raised_at"):
        assert column in row_sql
    in_flight = "WHERE launcher_asset_id = $1 AND terminal_state IS NULL"
    assert launches_sql.endswith("FROM effector_launch " + in_flight)
    assert munitions_sql.endswith("FROM munition_track " + in_flight)
    assert unresolved_sql.endswith(
        "FROM effector_launch WHERE launcher_asset_id = $1 AND terminal_state = 'unresolved'")
    for counted in (launches_sql, munitions_sql, unresolved_sql):
        assert counted.startswith("SELECT count(*) AS n, max(updated_at) AS latest FROM ")


@pytest.mark.parametrize("raise_at", [1, 3])
def test_read_asset_state_closes_the_connection_when_a_select_raises(raise_at):
    conn = FakeConn([STATE_ROW, {"n": 0, "latest": None}, {"n": 0, "latest": None},
                     {"n": 0, "latest": None}], raise_at=raise_at)
    with pytest.raises(RuntimeError):
        asyncio.run(IntakeStore("dsn").read_asset_state("a", connect=_connect_to(conn)))
    assert conn.closed is True


# --- start-up: every column the state read names ----------------------------

# Written out here, not taken from the code under test.
STORE_COLUMNS = {
    "telemetry_latest_state": {
        "asset_id", "edge_id", "platform_variant", "reporting_status", "emitting",
        "emitting_at", "launcher_raised", "launcher_raised_at"},
    "effector_launch": {"event_urn", "launcher_asset_id", "terminal_state", "updated_at"},
    "munition_track": {"track_urn", "launcher_asset_id", "terminal_state", "updated_at"},
}


class _ColumnsConn:
    def __init__(self, columns):
        self._columns = columns
        self.closed = False

    async def fetch(self, query, table):
        return [{"column_name": c} for c in sorted(self._columns.get(table, set()))]

    async def close(self):
        self.closed = True


def _columns_connect(columns):
    async def connect(dsn):
        return _ColumnsConn(columns)
    return connect


def test_start_up_passes_a_store_with_every_column_the_read_names():
    asyncio.run(intake.require_interlock_columns(
        "dsn", connect=_columns_connect(STORE_COLUMNS)))


@pytest.mark.parametrize("table,column", [
    ("telemetry_latest_state", "asset_id"),
    ("telemetry_latest_state", "platform_variant"),
    ("telemetry_latest_state", "reporting_status"),
    ("telemetry_latest_state", "emitting"),
    ("telemetry_latest_state", "emitting_at"),
    ("telemetry_latest_state", "launcher_raised"),
    ("telemetry_latest_state", "launcher_raised_at"),
    ("effector_launch", "launcher_asset_id"),
    ("effector_launch", "terminal_state"),
    ("effector_launch", "updated_at"),
    ("munition_track", "launcher_asset_id"),
    ("munition_track", "terminal_state"),
    ("munition_track", "updated_at"),
])
def test_start_up_refuses_a_store_missing_a_column_the_read_names(table, column, caplog):
    columns = {t: set(c) for t, c in STORE_COLUMNS.items()}
    columns[table].discard(column)
    with pytest.raises(SystemExit) as exc_info:
        asyncio.run(intake.require_interlock_columns(
            "dsn", connect=_columns_connect(columns)))
    assert exc_info.value.code == 3
    assert f"STARTUP_REFUSED missing_column {table} {column}" in caplog.text


def test_start_up_checks_exactly_the_columns_the_four_statements_name():
    conn = FakeConn([STATE_ROW, {"n": 0, "latest": None}, {"n": 0, "latest": None},
                     {"n": 0, "latest": None}])
    asyncio.run(IntakeStore("dsn").read_asset_state("asset-1", connect=_connect_to(conn)))
    named: dict[str, set[str]] = {}
    for sql, _ in conn.calls:
        flat = re.sub(r"'[^']*'", "", " ".join(sql.split()))
        table = re.search(r" FROM (\w+)", flat).group(1)
        # Keywords are upper case in the statements; what is left in lower
        # case is the table, the two aggregates, their two aliases, and columns.
        words = set(re.findall(r"[a-z_]+", flat)) - {table, "count", "max", "n", "latest"}
        named.setdefault(table, set()).update(words)
    assert len(conn.calls) == 4
    assert named == {t: set(c) for t, c in intake.INTERLOCK_STATE_COLUMNS.items()}


def test_the_runner_makes_the_column_check_for_an_entry_with_an_interlock():
    source = inspect.getsource(intake._main_async)
    assert "if with_interlock:\n            await require_interlock_columns(store_dsn)" in source
    assert "require_columns(" not in source.replace("require_interlock_columns(", "")
