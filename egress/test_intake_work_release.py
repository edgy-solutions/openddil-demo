"""Unit tests: the work-release kind passes the intake gate like any kind.

These tests show that the work-release kind's schema, loaded as any overlay
kind is, passes the intake gate by the same steps every kind does, with no
code that names the kind. The fixture (testdata/WorkRelease.schema.json) is
a named kind on purpose; the other intake tests use neutral kinds. The
kind's field names are not frozen. An admitted release is not a statement
that the work is safe.

No container, no port, no network.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from gate import EgressGate, Label  # noqa: E402
from intake import (  # noqa: E402
    ADMIT,
    DECIDED,
    DEFERRED,
    REASON_ANSWERED_RECORD_UNKNOWN,
    REASON_APPROVER_UNENTITLED,
    REASON_APPROVER_UNRESOLVED,
    REASON_APPROVERS_MISSING,
    REASON_LABEL_MISMATCH,
    REASON_ON_BEHALF_OF_UNTRUSTED,
    REASON_SCHEMA_INVALID,
    SKIPPED_UNCHANGED,
    AnsweredMap,
    AnswersSpec,
    ApproversSpec,
    IntakeEntry,
    PollSpec,
    canonical_sha256,
    decide_artifact,
    load_intake_config,
)
from kinds import Declarations, load_declarations, load_kinds  # noqa: E402

TESTDATA = Path(__file__).parent / "testdata"

EVENT_R_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "x-openddil": {"key": "/ident", "label": "/audience"},
    "properties": {"ident": {"type": "string"}, "audience": {"type": "object"}},
}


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


def make_entry(on_behalf_of_pointer="/on_behalf_of") -> IntakeEntry:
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
        on_behalf_of_pointer=on_behalf_of_pointer,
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


def without(key: str, **overrides) -> dict:
    out = release(**overrides)
    del out[key]
    return out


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


def decide(validate, decl, artifact, *, entry=None, answered=None,
           gate_for=None, existing_sha256=None, now=None, provisional_since=None):
    extra: dict[str, Any] = {}
    if now is not None or provisional_since is not None:
        extra = {"now": now, "provisional_since": provisional_since}
    return decide_artifact(
        entry or make_entry(), decl, validate, artifact,
        existing_sha256=existing_sha256,
        answered=answered if answered is not None else answered_map_with("rec-1"),
        gate_for=gate_for or (lambda subject: resolved_gate()),
        **extra,
    )


# --- loaders ---------------------------------------------------------------

def test_declarations_come_from_the_schema_file(decl):
    expected = {"key": "/release_id", "label": "/label", "owning_tier": "/owning_tier"}
    for f in dataclasses.fields(Declarations):
        assert getattr(decl, f.name) == expected.get(f.name), f.name


def test_load_intake_config_accepts_a_work_release_entry(tmp_path, kinds_dir):
    config = [{
        "name": "releases",
        "source_destination": "system:relay-a",
        "kind": "WorkRelease",
        "poll": {"url": "http://stand-in/artifacts", "interval_s": 5.0, "items_pointer": "/items"},
        "answers": {"topic": "answers-topic", "kind": "EventR",
                    "ref_pointer": "/answers_event", "id_pointer": "/ident"},
        "approvers": {"array_pointer": "/approval_chain", "subject_field": "subject"},
        "onward_topic": "work-releases",
        "on_behalf_of_pointer": "/on_behalf_of",
    }]
    path = tmp_path / "intake.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    entries = load_intake_config(path, load_declarations(kinds_dir))
    assert len(entries) == 1
    assert entries[0].kind == "WorkRelease"
    assert entries[0].answers.kind == "EventR"
    assert entries[0].approvers.array_pointer == "/approval_chain"
    assert entries[0].on_behalf_of_pointer == "/on_behalf_of"


# --- admit -----------------------------------------------------------------

def test_valid_release_is_admitted(validate, decl):
    outcome = decide(validate, decl, release())
    assert outcome.status == DECIDED
    assert outcome.decision.allowed is True
    assert outcome.decision.reason == ADMIT
    assert outcome.key == "rel-1"
    assert outcome.owning_tier == "edge-07"
    assert outcome.decision.kind == "WorkRelease"
    assert outcome.decision.answered_id == "rec-1"
    assert outcome.decision.approvers == ("system:approver-a",)
    assert outcome.label.originator_nation == "ATL"
    assert sorted(outcome.label.releasable_to) == ["ATL", "BRV"]


# --- schema_invalid --------------------------------------------------------

SCHEMA_INVALID_CASES = [
    pytest.param(without("release_id"), id="missing-release_id"),
    pytest.param(without("asset_id"), id="missing-asset_id"),
    pytest.param(without("owning_tier"), id="missing-owning_tier"),
    pytest.param(without("label"), id="missing-label"),
    pytest.param(without("approval_chain"), id="missing-approval_chain"),
    pytest.param(without("task_refs"), id="missing-task_refs"),
    pytest.param(release(release_id=""), id="empty-release_id"),
    pytest.param(release(asset_id=""), id="empty-asset_id"),
    pytest.param(release(owning_tier=""), id="empty-owning_tier"),
    pytest.param(release(label="ATL"), id="label-is-string"),
    pytest.param(release(task_refs=[]), id="task_refs-empty"),
    pytest.param(release(task_refs="task-class-a"), id="task_refs-is-string"),
    pytest.param(release(task_refs=[""]), id="task_refs-empty-item"),
    pytest.param(release(task_refs=[7]), id="task_refs-number-item"),
    pytest.param(release(task_refs=["a", "a"]), id="task_refs-repeated"),
    pytest.param(release(approval_chain="system:approver-a"), id="approval_chain-is-string"),
    pytest.param(release(approval_chain=[{}]), id="approval_chain-item-no-subject"),
    pytest.param(release(approval_chain=[{"subject": ""}]), id="approval_chain-empty-subject"),
    pytest.param(release(approval_chain=["system:approver-a"]), id="approval_chain-item-not-object"),
    pytest.param(release(on_behalf_of=7), id="on_behalf_of-number"),
    pytest.param(release(task=7), id="task-number"),
    pytest.param(release(answers_event=7), id="answers_event-number"),
]


@pytest.mark.parametrize("artifact", SCHEMA_INVALID_CASES)
def test_malformed_release_is_schema_invalid(validate, decl, artifact):
    outcome = decide(validate, decl, copy.deepcopy(artifact))
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_SCHEMA_INVALID


def test_empty_label_is_schema_invalid(validate, decl):
    outcome = decide(validate, decl, release(label={}))
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_SCHEMA_INVALID


def test_singular_task_ref_is_schema_invalid(validate, decl):
    artifact = without("task_refs", task_ref="task-class-a")
    outcome = decide(validate, decl, artifact)
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_SCHEMA_INVALID


# --- a field the schema does not name ---------------------------------------
# A release lets work start, so a field the gate does not read must not ride
# along unseen. The schema names every field a release may carry, at the top
# and in an approval chain entry, and refuses any other.

def _schema() -> dict:
    return json.loads((TESTDATA / "WorkRelease.schema.json").read_text(encoding="utf-8"))


UNNAMED_VALUE = "value-that-must-not-be-echoed"

UNNAMED_TOP_FIELDS = [
    "note",
    "task_ref",          # the singular, beside a good `task_refs`
    "taskRefs",
    "interlock",
    "override",
    "x-anything",
    "Release_Id",        # names are matched as written
    "",
]


@pytest.mark.parametrize("field", UNNAMED_TOP_FIELDS)
def test_a_release_with_a_field_the_schema_does_not_name_is_refused(validate, decl, field):
    outcome = decide(validate, decl, release(**{field: UNNAMED_VALUE}))
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_SCHEMA_INVALID
    # The detail says which field was not expected and never carries its value.
    assert repr(field) in outcome.decision.detail
    assert UNNAMED_VALUE not in outcome.decision.detail


@pytest.mark.parametrize("value", [None, 0, False, "", [], {}])
def test_an_unnamed_field_is_refused_whatever_it_holds(validate, decl, value):
    outcome = decide(validate, decl, release(note=value))
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_SCHEMA_INVALID


@pytest.mark.parametrize("field", ["role", "signature", "Subject", "on_behalf_of"])
def test_an_approval_chain_entry_with_an_unnamed_field_is_refused(validate, decl, field):
    chain = [{"subject": "system:approver-a"},
             {"subject": "system:approver-b", field: UNNAMED_VALUE}]
    outcome = decide(validate, decl, release(approval_chain=chain))
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_SCHEMA_INVALID
    assert UNNAMED_VALUE not in outcome.decision.detail


def test_every_field_the_schema_names_still_passes_the_schema_together(validate, decl):
    artifact = release(task="replace the feed horn", on_behalf_of="system:planner-a")
    assert set(artifact) == set(_schema()["properties"])
    assert validate(artifact) is None
    # Whether this source may speak for another is a later step's question,
    # so the gate is asked without that one field.
    del artifact["on_behalf_of"]
    outcome = decide(validate, decl, artifact)
    assert outcome.decision.allowed is True
    assert outcome.decision.reason == ADMIT


def test_the_label_may_carry_properties_the_schema_does_not_list(validate, decl):
    # The label is the one object left open, and its schema says so: its
    # properties belong to the label, and the gate compares the whole of it
    # with the answered record's.
    assert _schema()["properties"]["label"]["additionalProperties"] is True
    label = {"originator_nation": "ATL", "releasable_to": ["ATL", "BRV"]}
    outcome = decide(validate, decl, release(label=label))
    assert outcome.decision.allowed is True


def test_the_schema_closes_the_release_and_the_chain_entry_and_nothing_else():
    schema = _schema()
    closed = []

    def walk(node, where):
        if isinstance(node, dict):
            if node.get("additionalProperties") is False:
                closed.append(where)
            for key, child in node.items():
                walk(child, f"{where}/{key}")
        elif isinstance(node, list):
            for i, child in enumerate(node):
                walk(child, f"{where}/{i}")

    walk(schema, "")
    assert closed == ["", "/properties/approval_chain/items"]


# --- schema accepts ---------------------------------------------------------

@pytest.mark.parametrize("artifact", [
    pytest.param(release(task="replace the feed horn"), id="free-text-task"),
    pytest.param(release(task_refs=["task-class-a", "task-class-b"]), id="two-task_refs"),
    pytest.param(release(on_behalf_of=""), id="empty-on_behalf_of"),
])
def test_schema_valid_release_is_admitted(validate, decl, artifact):
    outcome = decide(validate, decl, artifact)
    assert outcome.decision.allowed is True
    assert outcome.decision.reason == ADMIT
    if artifact.get("on_behalf_of") == "":
        assert outcome.decision.on_behalf_of is None


def test_free_text_task_changes_only_the_body_hash(validate, decl):
    plain = decide(validate, decl, release())
    texted = decide(validate, decl, release(task="replace the feed horn"))
    assert plain.decision.allowed and texted.decision.allowed
    assert plain.decision.reason == texted.decision.reason
    assert plain.decision.approvers == texted.decision.approvers
    assert plain.decision.answered_id == texted.decision.answered_id
    assert plain.label == texted.label
    assert plain.body_sha256 != texted.body_sha256


# --- answered record --------------------------------------------------------

def test_release_defers_when_answered_map_not_caught_up(validate, decl):
    answered = AnsweredMap()
    answered.caught_up = False
    outcome = decide(validate, decl, release(), answered=answered)
    assert outcome.status == DEFERRED
    assert outcome.decision is None


def test_release_refused_when_answered_record_unknown_once_caught_up(validate, decl):
    answered = AnsweredMap()
    answered.caught_up = True
    outcome = decide(validate, decl, release(), answered=answered)
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_ANSWERED_RECORD_UNKNOWN


# Every intake kind answers a known record today. Whether a release may answer
# nothing is an open question for the project owner; this pins the present rule.
def test_release_naming_no_answered_record_is_refused_today(validate, decl):
    outcome = decide(validate, decl, without("answers_event"),
                     answered=answered_map_with("rec-1", caught_up=True))
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_ANSWERED_RECORD_UNKNOWN
    assert outcome.decision.answered_id is None


NOW = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_release_with_unknown_answered_record_is_provisional_inside_the_timeout(validate, decl):
    answered = AnsweredMap()
    answered.caught_up = True
    outcome = decide(validate, decl, release(), answered=answered, now=NOW)
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_ANSWERED_RECORD_UNKNOWN
    assert outcome.decision.provisional is True
    assert outcome.decision.provisional_since == NOW.isoformat()
    assert "provisional until" in outcome.decision.detail


def test_release_naming_no_answered_record_is_provisional_inside_the_timeout(validate, decl):
    outcome = decide(validate, decl, without("answers_event"),
                     answered=answered_map_with("rec-1", caught_up=True), now=NOW)
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_ANSWERED_RECORD_UNKNOWN
    assert outcome.decision.answered_id is None
    assert outcome.decision.provisional is True
    assert outcome.decision.provisional_since == NOW.isoformat()
    assert "provisional until" in outcome.decision.detail


def test_release_with_unknown_answered_record_is_final_after_the_timeout(validate, decl):
    answered = AnsweredMap()
    answered.caught_up = True
    timeout_s = make_entry().answers.provisional_timeout_s
    since = NOW - timedelta(seconds=timeout_s + 1)
    outcome = decide(validate, decl, release(), answered=answered,
                     now=NOW, provisional_since=since)
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_ANSWERED_RECORD_UNKNOWN
    assert outcome.decision.provisional is False
    assert outcome.decision.detail.endswith("final")


def test_release_label_differing_from_answered_record_is_label_mismatch(validate, decl):
    outcome = decide(validate, decl, release(),
                     answered=answered_map_with("rec-1", releasable_to=("CRN",)))
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_LABEL_MISMATCH


# --- approvers --------------------------------------------------------------

def test_empty_approval_chain_is_approvers_missing_not_schema_invalid(validate, decl):
    outcome = decide(validate, decl, release(approval_chain=[]))
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_APPROVERS_MISSING


def test_unresolved_approver_is_refused(validate, decl):
    outcome = decide(validate, decl, release(), gate_for=lambda subject: unresolved_gate())
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_APPROVER_UNRESOLVED


def test_unentitled_approver_is_refused(validate, decl):
    outcome = decide(validate, decl, release(), gate_for=lambda subject: unentitled_gate())
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_APPROVER_UNENTITLED


# --- on_behalf_of -----------------------------------------------------------

def test_on_behalf_of_from_untrusted_source_is_refused(validate, decl):
    gates = {
        "system:approver-a": resolved_gate(),
        "system:relay-a": resolved_gate(trust_on_behalf_of=False),
    }
    outcome = decide(validate, decl, release(on_behalf_of="system:relay-subject"),
                     gate_for=gates.__getitem__)
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_ON_BEHALF_OF_UNTRUSTED


def test_on_behalf_of_from_trusted_source_with_entitled_subject_is_admitted(validate, decl):
    gates = {
        "system:approver-a": resolved_gate(),
        "system:relay-a": resolved_gate(trust_on_behalf_of=True),
        "system:relay-subject": resolved_gate(),
    }
    outcome = decide(validate, decl, release(on_behalf_of="system:relay-subject"),
                     gate_for=gates.__getitem__)
    assert outcome.decision.allowed is True
    assert outcome.decision.on_behalf_of == "system:relay-subject"


def test_on_behalf_of_unknown_subject_is_refused(validate, decl):
    gates = {
        "system:approver-a": resolved_gate(),
        "system:relay-a": resolved_gate(trust_on_behalf_of=True),
        "system:relay-subject": unresolved_gate(),
    }
    outcome = decide(validate, decl, release(on_behalf_of="system:relay-subject"),
                     gate_for=gates.__getitem__)
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_APPROVER_UNRESOLVED
    assert outcome.decision.approvers == ("system:approver-a",)
    assert outcome.decision.on_behalf_of == "system:relay-subject"
    assert "on_behalf_of" in outcome.decision.detail


def test_on_behalf_of_subject_without_the_entitlement_is_refused(validate, decl):
    gates = {
        "system:approver-a": resolved_gate(),
        "system:relay-a": resolved_gate(trust_on_behalf_of=True),
        "system:relay-subject": unentitled_gate(),
    }
    outcome = decide(validate, decl, release(on_behalf_of="system:relay-subject"),
                     gate_for=gates.__getitem__)
    assert outcome.decision.allowed is False
    assert outcome.decision.reason == REASON_APPROVER_UNENTITLED
    assert outcome.decision.approvers == ("system:approver-a",)
    assert outcome.decision.on_behalf_of == "system:relay-subject"
    assert "on_behalf_of" in outcome.decision.detail


# --- dedup ------------------------------------------------------------------

def test_unchanged_release_body_is_skipped(validate, decl):
    outcome = decide(validate, decl, release(),
                     existing_sha256=canonical_sha256(release()))
    assert outcome.status == SKIPPED_UNCHANGED


# --- guards -----------------------------------------------------------------

def test_schema_description_says_names_not_frozen_and_not_a_safety_statement():
    schema = json.loads((TESTDATA / "WorkRelease.schema.json").read_text(encoding="utf-8"))
    assert "not frozen" in schema["description"]
    assert "not a statement that the work is safe" in schema["description"]


def guarded_files(root: Path) -> list[str]:
    return [
        p.relative_to(root).as_posix() for p in sorted(root.rglob("*.py"))
        if not p.name.startswith("test_")
    ]


def files_naming_the_kind(root: Path) -> list[str]:
    names = guarded_files(root)
    # A guard that read nothing would pass for nothing.
    assert names, f"the name guard read no file under {root}"
    return [
        name for name in names
        if "WorkRelease" in (root / name).read_text(encoding="utf-8")
    ]


def test_no_non_test_code_names_the_kind():
    root = Path(__file__).parent
    assert "intake.py" in guarded_files(root)
    assert files_naming_the_kind(root) == []


def test_the_name_guard_refuses_a_folder_it_reads_nothing_from(tmp_path):
    with pytest.raises(AssertionError, match="read no file"):
        files_naming_the_kind(tmp_path)
    _write_tree(tmp_path, {"test_only.py": "x = 1\n", "notes.txt": "WorkRelease\n"})
    with pytest.raises(AssertionError, match="read no file"):
        files_naming_the_kind(tmp_path)
    _write_tree(tmp_path, {"one.py": "x = 1\n"})
    assert files_naming_the_kind(tmp_path) == []


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def test_the_name_guard_reaches_subfolders(tmp_path):
    _write_tree(tmp_path, {
        "top.py": "x = 1\n",
        "test_top.py": "x = 1\n",
        "sub/inner.py": "x = 1\n",
        "sub/test_inner.py": "x = 1\n",
        "sub/deeper/leaf.py": "x = 1\n",
    })
    assert guarded_files(tmp_path) == ["sub/deeper/leaf.py", "sub/inner.py", "top.py"]


def test_the_name_guard_reports_a_subfolder_file_naming_the_kind(tmp_path):
    _write_tree(tmp_path, {
        "sub/inner.py": "KIND = 'WorkRelease'\n",
        "sub/test_inner.py": "KIND = 'WorkRelease'\n",
    })
    assert files_naming_the_kind(tmp_path) == ["sub/inner.py"]
