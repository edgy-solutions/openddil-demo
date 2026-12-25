"""Unit tests for interlock.py: the pure release-interlock check (ADR-0052).

A pass is not a statement that the work is safe. No container, no port,
no network, no database.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import interlock  # noqa: E402
from interlock import (  # noqa: E402
    STATES, AssetState, Rule, check, not_read_record,
)

NOW = datetime(2026, 12, 24, 4, 0, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 12, 24, 3, 0, 0, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 24, 3, 30, 0, tzinfo=timezone.utc)
T1S, T2S = "2026-12-24T03:00:00Z", "2026-12-24T03:30:00Z"
NOWS = "2026-12-24T04:00:00Z"
RECORD_KEYS = ["asset_id", "variant", "reporting_status", "read_at", "unknown_because",
               "task_refs", "unmatched_task_refs", "checked_states", "not_covered"]


def state(**kw) -> AssetState:
    base = dict(
        platform_variant="variant-a", reporting_status="reporting",
        emitting=False, emitting_at=T1, launcher_raised=False, launcher_raised_at=T1,
        launches_in_flight=0, launches_in_flight_at=None,
        munitions_in_flight=0, munitions_in_flight_at=None,
        launches_unresolved=0, launches_unresolved_at=None,
    )
    base.update(kw)
    return AssetState(**base)


def rules_for(*pairs, variant="variant-a") -> dict:
    return {variant: [Rule(ref, tuple(sw)) for ref, sw in pairs]}


def run(rules, st, asset="asset-1", refs=("task-1",)):
    return check(rules, st, asset, list(refs) if refs is not None else None, now=NOW)


ALL = rules_for(("task-1", STATES))


# --- Rule ------------------------------------------------------------------

def test_rule_refuses_unknown_state():
    with pytest.raises(ValueError):
        Rule("t", ("not_a_state",))


def test_rule_refuses_empty_refuse_while():
    with pytest.raises(ValueError):
        Rule("t", ())


def test_rule_refuses_repeated_state():
    with pytest.raises(ValueError):
        Rule("t", ("emitting", "emitting"))


@pytest.mark.parametrize("ref", ["", None, 3])
def test_rule_refuses_bad_task_ref(ref):
    with pytest.raises(ValueError):
        Rule(ref, ("emitting",))


def test_states_vocabulary_and_order():
    assert STATES == ("emitting", "launcher_raised", "round_in_flight", "round_unresolved")


# --- unknown cases A to F ----------------------------------------------------

def assert_unknown(res, detail, because):
    assert res.reason == "interlock_state_unknown"
    assert res.detail == detail
    assert res.record["unknown_because"] == because
    assert res.record["checked_states"] == []


@pytest.mark.parametrize("asset", [None, "", 5])
def test_a_no_asset(asset):
    res = run(ALL, state(), asset=asset)
    assert_unknown(res, "interlock_state_unknown: the artifact names no asset", "no_asset")
    assert res.record["asset_id"] is None


@pytest.mark.parametrize("refs", [None, [], [""], ["ok", 4], "task-1", ["TOKEN-xyz", 7]])
def test_b_no_task_refs(refs):
    res = check(ALL, state(), "asset-1", refs, now=NOW)
    assert_unknown(res, "interlock_state_unknown: the artifact declares no task class",
                   "no_task_refs")
    assert res.record["task_refs"] == []


def test_b_never_echoes_the_bad_value():
    res = check(ALL, state(), "asset-1", ["RECOGNISABLE-STRING", 12345], now=NOW)
    assert "RECOGNISABLE-STRING" not in res.detail
    assert "RECOGNISABLE-STRING" not in json.dumps(res.record)
    assert "12345" not in res.detail


def test_c_never_observed():
    res = run(ALL, None)
    assert_unknown(
        res, "interlock_state_unknown: the asset was never observed "
             "(no telemetry_latest_state row)", "never_observed")


STALE_HEAD = ("interlock_state_unknown: the stored record is stale "
              "(telemetry_latest_state.reporting_status={shown}); stored values, not used: ")


@pytest.mark.parametrize("status,shown", [("stale", "stale"), (None, "null")])
def test_d_stale(status, shown):
    res = run(ALL, state(reporting_status=status))
    assert_unknown(
        res, STALE_HEAD.format(shown=shown)
        + f"emitting=false (observed {T1S}, 3600 s before the read); "
          f"launcher_raised=false (observed {T1S}, 3600 s before the read)", "stale")


def test_d_beats_a_stored_true():
    res = run(ALL, state(reporting_status="stale", emitting=True))
    assert res.reason == "interlock_state_unknown"
    assert res.record["unknown_because"] == "stale"


def test_d_stale_true_is_unknown_and_the_detail_gives_its_time_and_age():
    """A stored true on a stale record is not a conflict and not a clear: the
    reason stays unknown, and the detail says what was stored, when, and how
    long before the read."""
    res = run(ALL, state(reporting_status="stale", emitting=True, emitting_at=T2,
                         launcher_raised=True, launcher_raised_at=T1))
    assert_unknown(
        res, STALE_HEAD.format(shown="stale")
        + f"emitting=true (observed {T2S}, 1800 s before the read); "
          f"launcher_raised=true (observed {T1S}, 3600 s before the read)", "stale")


def test_d_stale_value_with_no_time_is_not_shown():
    """A stored state with no time beside it is never shown, true or false."""
    for value in (True, False):
        res = run(ALL, state(reporting_status="stale", emitting=value, emitting_at=None))
        assert res.reason == "interlock_state_unknown"
        assert "emitting stored with no time, value not shown" in res.detail
        assert "emitting=true" not in res.detail and "emitting=false" not in res.detail


def test_d_stale_never_observed_and_a_time_after_the_read():
    later = datetime(2026, 12, 24, 4, 0, 30, tzinfo=timezone.utc)
    res = run(ALL, state(reporting_status="stale", emitting=None, emitting_at=None,
                         launcher_raised=True, launcher_raised_at=later))
    assert_unknown(
        res, STALE_HEAD.format(shown="stale")
        + "emitting never observed; "
          "launcher_raised=true (observed 2026-12-24T04:00:30Z, 30 s after the read)", "stale")


def test_d_stale_age_reads_a_time_with_no_zone_as_utc():
    res = run(ALL, state(reporting_status="stale", emitting=True,
                         emitting_at=datetime(2026, 12, 24, 3, 59, 0)))
    assert "emitting=true (observed 2026-12-24T03:59:00Z, 60 s before the read)" in res.detail


@pytest.mark.parametrize("variant", [None, ""])
def test_e_variant_not_recorded(variant):
    res = run(ALL, state(platform_variant=variant))
    assert_unknown(res, "interlock_state_unknown: the asset's variant is not recorded",
                   "variant_not_recorded")


@pytest.mark.parametrize("rules", [{}, {"variant-a": []}, {"other": [Rule("task-1", ("emitting",))]}])
def test_f_no_rules(rules):
    res = run(rules, state())
    assert_unknown(res, "interlock_state_unknown: no rules for variant variant-a", "no_rules")


# --- each state alone -------------------------------------------------------

def only(name):
    return rules_for(("task-1", (name,)))


def test_emitting_conflict_and_clear():
    res = run(only("emitting"), state(emitting=True, emitting_at=T1))
    assert res.reason == "interlock_conflict"
    assert res.detail == (
        "interlock_conflict: emitting=true (telemetry_latest_state.emitting, "
        f"observed {T1S})")
    assert res.record["checked_states"][0]["result"] == "conflict"
    assert run(only("emitting"), state()).reason is None


def test_launcher_raised_conflict_and_clear():
    res = run(only("launcher_raised"), state(launcher_raised=True, launcher_raised_at=T2))
    assert res.reason == "interlock_conflict"
    assert res.detail == (
        "interlock_conflict: launcher_raised=true (telemetry_latest_state.launcher_raised, "
        f"observed {T2S})")
    assert run(only("launcher_raised"), state()).reason is None


def test_round_in_flight_conflict_and_clear():
    res = run(only("round_in_flight"),
              state(launches_in_flight=1, launches_in_flight_at=T1))
    assert res.detail == (
        "interlock_conflict: round_in_flight=true (effector_launch.terminal_state, "
        f"observed {T1S})")
    clear = run(only("round_in_flight"), state())
    assert clear.reason is None
    cs = clear.record["checked_states"][0]
    assert cs["value"] is False and cs["observed_at"] == NOWS


def test_round_unresolved_conflict_and_clear():
    res = run(only("round_unresolved"),
              state(launches_unresolved=2, launches_unresolved_at=T2))
    assert res.detail == (
        "interlock_conflict: round_unresolved=true (effector_launch.terminal_state, "
        f"observed {T2S})")
    assert run(only("round_unresolved"), state()).reason is None


@pytest.mark.parametrize("name", ["emitting", "launcher_raised"])
@pytest.mark.parametrize("value", [True, False])
def test_a_state_stored_without_time_is_not_shown(name, value):
    """A stored safety state never expires, so it is shown only with its
    stored time. With no time beside it the value is not shown, true or
    false, in the detail or the record, and the release is still refused."""
    res = run(only(name), state(**{name: value, name + "_at": None}))
    assert res.reason == "interlock_state_unknown"
    assert res.detail == (
        f"interlock_state_unknown: {name} (stored with no time, value not shown; "
        f"telemetry_latest_state.{name})")
    entry = res.record["checked_states"][0]
    assert (entry["value"], entry["observed_at"], entry["result"]) == (None, None, "unknown")


def test_a_true_state_without_time_beside_a_conflict_is_not_shown():
    """Beside a real conflict, a true state with no time is listed among the
    unknown states and not as a second conflict."""
    res = run(rules_for(("task-1", ("emitting", "launcher_raised"))),
              state(emitting=True, emitting_at=T1, launcher_raised=True, launcher_raised_at=None))
    assert res.reason == "interlock_conflict"
    assert "launcher_raised=true" not in res.detail
    assert "launcher_raised (stored with no time, value not shown)" in res.detail
    values = {c["state"]: c["value"] for c in res.record["checked_states"]}
    assert values == {"emitting": True, "launcher_raised": None}


def test_emitting_none_is_unknown():
    res = run(only("emitting"), state(emitting=None, emitting_at=None))
    assert res.reason == "interlock_state_unknown"
    assert res.detail == (
        "interlock_state_unknown: emitting (never observed; "
        "telemetry_latest_state.emitting)")


def test_naive_datetime_is_taken_as_utc():
    res = run(only("emitting"), state(emitting=True, emitting_at=datetime(2026, 12, 24, 3, 0, 0)))
    assert T1S in res.detail


# --- round_in_flight sources -------------------------------------------------

def test_round_in_flight_sources():
    rules = only("round_in_flight")
    launches = run(rules, state(launches_in_flight=1, launches_in_flight_at=T1))
    assert launches.record["checked_states"][0]["source"] == "effector_launch.terminal_state"
    muns = run(rules, state(munitions_in_flight=1, munitions_in_flight_at=T1))
    assert muns.record["checked_states"][0]["source"] == "munition_track.terminal_state"
    both = run(rules, state(launches_in_flight=1, launches_in_flight_at=T1,
                            munitions_in_flight=2, munitions_in_flight_at=T2))
    cs = both.record["checked_states"][0]
    assert cs["source"] == "effector_launch.terminal_state and munition_track.terminal_state"
    assert cs["observed_at"] == T2S
    assert T2S in both.detail
    neither = run(rules, state()).record["checked_states"][0]
    assert neither["source"] == "effector_launch.terminal_state and munition_track.terminal_state"


def test_negative_count_is_unknown():
    res = run(only("round_unresolved"), state(launches_unresolved=-1))
    assert res.reason == "interlock_state_unknown"
    assert "count unreadable" in res.detail


# --- combining ---------------------------------------------------------------

def test_conflict_wins_over_unknown_and_detail_carries_both():
    res = run(rules_for(("task-1", ("emitting", "launcher_raised"))),
              state(emitting=True, emitting_at=T1, launcher_raised=None, launcher_raised_at=None))
    assert res.reason == "interlock_conflict"
    assert res.detail == (
        "interlock_conflict: emitting=true (telemetry_latest_state.emitting, "
        f"observed {T1S}); unknown: launcher_raised (never observed)")


def test_two_conflicts_in_states_order():
    res = run(rules_for(("task-1", ("round_unresolved", "emitting"))),
              state(emitting=True, emitting_at=T1,
                    launches_unresolved=1, launches_unresolved_at=T2))
    assert res.detail == (
        "interlock_conflict: emitting=true (telemetry_latest_state.emitting, "
        f"observed {T1S}); round_unresolved=true (effector_launch.terminal_state, "
        f"observed {T2S})")


def test_two_unknowns_are_joined():
    res = run(rules_for(("task-1", ("emitting", "launcher_raised"))),
              state(emitting=None, emitting_at=None, launcher_raised=None,
                    launcher_raised_at=None))
    assert res.detail == (
        "interlock_state_unknown: emitting (never observed; telemetry_latest_state.emitting); "
        "launcher_raised (never observed; telemetry_latest_state.launcher_raised)")


# --- matching ----------------------------------------------------------------

def test_two_task_refs_union_of_states():
    rules = rules_for(("task-1", ("round_unresolved",)), ("task-2", ("emitting",)))
    res = run(rules, state(), refs=("task-1", "task-2"))
    assert [c["state"] for c in res.record["checked_states"]] == ["emitting", "round_unresolved"]
    assert res.record["unmatched_task_refs"] == []


NO_RULE = ("interlock_no_rule: variant variant-a has no rule for {n} of the {m} declared "
           "task classes (named in unmatched_task_refs); a release is refused unless every "
           "declared task class has a rule")


@pytest.mark.parametrize("emitting", [False, True])
def test_task_class_with_no_rule_is_refused_with_its_own_reason(emitting):
    """A class nobody wrote a rule for is refused whatever the state says:
    not admitted with nothing checked, and not called a conflict or unknown."""
    res = run(rules_for(("task-1", ("emitting",))), state(emitting=emitting), refs=("task-9",))
    assert res.reason == "interlock_no_rule"
    assert res.detail == NO_RULE.format(n=1, m=1)
    assert res.record["checked_states"] == []
    assert res.record["unmatched_task_refs"] == ["task-9"]
    assert res.record["unknown_because"] is None


def test_mixed_release_is_refused_even_when_the_matched_classes_are_clear():
    rules = rules_for(("task-1", ("emitting",)))
    res = run(rules, state(), refs=("task-1", "task-9"))
    assert res.reason == "interlock_no_rule"
    assert res.detail == NO_RULE.format(n=1, m=2)
    assert res.record["unmatched_task_refs"] == ["task-9"]
    assert [(c["state"], c["result"]) for c in res.record["checked_states"]] == [
        ("emitting", "clear")]


def test_mixed_release_with_a_conflict_keeps_the_no_rule_reason_and_names_the_conflict():
    rules = rules_for(("task-1", ("emitting", "launcher_raised")))
    res = run(rules, state(emitting=True, launcher_raised=None, launcher_raised_at=None),
              refs=("task-9", "task-1", "task-8"))
    assert res.reason == "interlock_no_rule"
    assert res.detail == (
        NO_RULE.format(n=2, m=3)
        + f"; on the classes with a rule: emitting=true (telemetry_latest_state.emitting, "
          f"observed {T1S}); unknown: launcher_raised (never observed)")
    assert res.record["unmatched_task_refs"] == ["task-9", "task-8"]


def test_no_rule_detail_never_carries_the_class_name():
    res = run(rules_for(("task-1", ("emitting",))), state(), refs=("RECOGNISABLE-CLASS",))
    assert res.reason == "interlock_no_rule"
    assert "RECOGNISABLE-CLASS" not in res.detail
    assert res.record["unmatched_task_refs"] == ["RECOGNISABLE-CLASS"]


def test_every_declared_class_with_a_rule_is_still_admitted_when_clear():
    rules = rules_for(("task-1", ("emitting",)), ("task-2", ("launcher_raised",)))
    res = run(rules, state(), refs=("task-1", "task-2"))
    assert res.reason is None and res.record["unmatched_task_refs"] == []


def test_all_clear():
    res = run(ALL, state())
    assert res.reason is None
    assert res.detail.startswith("no declared conflict at ")
    assert res.detail.endswith("not a statement that the work is safe")
    assert NOWS in res.detail


# --- the record --------------------------------------------------------------

def test_record_key_order_and_json():
    for res in (run(ALL, state()), run(ALL, None), run(ALL, state(emitting=True)),
                check(ALL, state(), None, None, now=NOW)):
        assert list(res.record) == RECORD_KEYS
        json.dumps(res.record)
    rec = run(ALL, state()).record
    assert rec["asset_id"] == "asset-1" and rec["variant"] == "variant-a"
    assert rec["reporting_status"] == "reporting" and rec["read_at"] == NOWS
    assert list(rec["checked_states"][0]) == [
        "state", "value", "source", "observed_at", "result", "why"]


# --- what the check does not cover -------------------------------------------

UNRECORDED = "unrecorded_launch"


def test_a_count_of_zero_reads_as_no_round_and_the_record_names_the_gap():
    """Pins a known gap, not a guarantee: with no stored launch row the two
    round states read clear and the release is admitted. A launch nobody
    recorded would look the same, and the record says so."""
    rules = rules_for(("task-1", ("round_in_flight", "round_unresolved")))
    res = run(rules, state(launches_in_flight=0, munitions_in_flight=0, launches_unresolved=0))
    assert res.reason is None
    assert [(c["state"], c["value"], c["result"]) for c in res.record["checked_states"]] == [
        ("round_in_flight", False, "clear"), ("round_unresolved", False, "clear")]
    assert res.record["not_covered"] == [{
        "gap": UNRECORDED, "states": ["round_in_flight", "round_unresolved"],
        "means": interlock.GAP_UNRECORDED_LAUNCH_MEANS}]
    assert "never recorded cannot be seen" in interlock.GAP_UNRECORDED_LAUNCH_MEANS
    assert "not evidence" in interlock.GAP_UNRECORDED_LAUNCH_MEANS


@pytest.mark.parametrize("named,kw", [
    (("round_in_flight",), {}),
    (("round_unresolved",), {}),
    (("emitting", "round_in_flight"), {"launches_in_flight": 2, "launches_in_flight_at": T1}),
    (("round_unresolved",), {"launches_unresolved": None}),
])
def test_the_gap_is_named_whenever_a_round_state_was_evaluated(named, kw):
    """Clear, conflict or unknown: the gap goes with the round states that
    were read, and names exactly those."""
    res = run(rules_for(("task-1", named)), state(**kw))
    gaps = res.record["not_covered"]
    assert [g["gap"] for g in gaps] == [UNRECORDED]
    assert gaps[0]["states"] == [n for n in named if n.startswith("round_")]


def test_no_gap_is_named_when_no_round_state_was_evaluated():
    for res in (run(rules_for(("task-1", ("emitting", "launcher_raised"))), state()),
                run(ALL, None), run(ALL, state(reporting_status="stale")),
                run(rules_for(("task-1", ("emitting",))), state(), refs=("task-9",))):
        assert res.record["not_covered"] == []
    assert not_read_record("asset-1", NOW)["not_covered"] == []


def test_module_doc_names_the_gap():
    assert "never recorded" in interlock.__doc__
    assert "not_covered" in interlock.__doc__


def test_not_read_record():
    rec = not_read_record("asset-1", NOW)
    assert list(rec) == RECORD_KEYS
    assert rec["unknown_because"] == "not_read" and rec["asset_id"] == "asset-1"
    json.dumps(rec)


def test_module_doc_says_not_a_hazard_control():
    assert "not a hazard control" in interlock.__doc__
