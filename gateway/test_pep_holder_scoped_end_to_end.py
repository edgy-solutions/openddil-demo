"""Holder-scoped widening, end to end through the gateway, under the second lab's revised
policy file (testdata/policy-first-dimension.second-lab-holder-scoped.json).

The file's `data_rights_holder` dimension is restrictive over the vocabulary ["H1"], with
`rights-steward` as its central widening role and `holder-steward` as its holder-scoped one.
Reuses test_pep_arrivals_dims.py's door, its amend read and its stubbed Topaz decision
(role, nation, holds, stewards).

A deployment needs OPENDDIL_ARRIVALS_DECLARE_ROLES to name `holder-steward` and
`rights-steward`: the arrivals gate decides before the door, and its default roles name
neither. Tests 2-5 here monkeypatch pep.ARRIVALS_DECLARE_ROLES to include both.
Everything is synthetic: invented nations and holders.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))
from openddil_labels.policy import load_policy  # noqa: E402
from test_pep_arrivals import ENT, _intake_calls, env, pep_url, state  # noqa: F401
from test_pep_arrivals_dims import (  # noqa: F401 -- fixtures and helpers
    DATA, H, INTAKE_PATH, _amend, _declare_dims, door)

FILE = DATA / "policy-first-dimension.second-lab-holder-scoped.json"
FILE_SHA256 = "d021844ac3a40513dda1a7e586f4a240374ea61c3b0b93d4fb80b7b50f5f98d6"
HOLDER, CENTRAL = "holder-steward", "rights-steward"
LAST_HOLDER_REFUSAL = f"value_not_stewarded: {H}"


def _hold_policy_set(pep, monkeypatch, tmp_path, pol):
    """Hold the nation-only testdata policies plus `pol` as the active policy."""
    for name in ("policy-nation-only.json", "policy-nation-only-other.json"):
        (tmp_path / name).write_bytes((DATA / name).read_bytes())
    (tmp_path / "policy-first-dimension.json").write_text(json.dumps(pol))
    (tmp_path / "set.json").write_text((DATA / "policy-set-after.json").read_text())
    held = pep._load_label_policy_set(str(tmp_path / "set.json"))
    monkeypatch.setattr(pep, "DOOR_POLICIES", held)
    return held


def _arrange(pep, monkeypatch, pol, stored, stewards, tmp_path):
    _hold_policy_set(pep, monkeypatch, tmp_path, pol)
    monkeypatch.setitem(ENT, "steward-h", (["ATL"], HOLDER))
    monkeypatch.setitem(ENT, "steward-c", (["ATL"], CENTRAL))
    state["stewards"] = {"steward-h": stewards}
    row = state["decl_rows"][0]
    row["declared_under"] = pol["policy"]["id"]
    row["dims"] = json.dumps({H: stored})


@pytest.fixture
def one_holder(door, monkeypatch, tmp_path):
    """The file as written, stored ["H1"], arrivals roles naming both stewards."""
    pep = state["pep"]
    monkeypatch.setattr(pep, "ARRIVALS_DECLARE_ROLES",
                        pep.ARRIVALS_DECLARE_ROLES | {HOLDER, CENTRAL})
    _arrange(pep, monkeypatch, json.loads(FILE.read_text()), ["H1"], {H: ["H1"]}, tmp_path)
    yield door
    state.pop("stewards", None)


@pytest.fixture
def two_holders(door, monkeypatch, tmp_path):
    """The file with "H2" appended to the vocabulary, a test-local copy; stored ["H1","H2"]."""
    pep = state["pep"]
    monkeypatch.setattr(pep, "ARRIVALS_DECLARE_ROLES",
                        pep.ARRIVALS_DECLARE_ROLES | {HOLDER, CENTRAL})
    pol = json.loads(FILE.read_text())
    pol["policy"]["dimensions"][1]["vocabulary"].append("H2")
    _arrange(pep, monkeypatch, pol, ["H1", "H2"], {H: ["H1"]}, tmp_path)
    yield door
    state.pop("stewards", None)


# --- 1. the file --------------------------------------------------------------
def test_the_file_loads_with_the_vendored_loader_and_its_hash_is_pinned():
    assert hashlib.sha256(FILE.read_bytes()).hexdigest() == FILE_SHA256
    pol = load_policy(str(FILE))
    assert pol.holder_widen_roles == {"nation": (), H: (HOLDER,)}
    assert pol.widen_roles[H] == (CENTRAL,)


# --- 2. one holder value ------------------------------------------------------
def test_with_one_holder_value_the_holder_scoped_role_cannot_remove_the_last_holder(one_holder):
    status, out = _amend(one_holder, "steward-h", dims={H: []}, reason="last holder left")
    assert (status, out["cause"]) == (400, LAST_HOLDER_REFUSAL), out
    assert not _intake_calls(INTAKE_PATH)


# --- 3. central ---------------------------------------------------------------
def test_the_central_role_removes_the_last_holder_with_central_authority(one_holder):
    status, out = _amend(one_holder, "steward-c", dims={H: []}, reason="last holder left")
    assert status == 201, out
    [rec] = _intake_calls(INTAKE_PATH)
    assert rec["dims"] == {H: []} and rec["authority"] == {H: "central"}
    assert out["amended"]["authority"] == {H: "central"}


# --- 4. a second holder -------------------------------------------------------
def test_with_two_holders_the_steward_removes_their_own_value_as_holder(two_holders):
    status, out = _amend(two_holders, "steward-h", dims={H: ["H2"]}, reason="H1 left")
    assert status == 201, out
    [rec] = _intake_calls(INTAKE_PATH)
    assert rec["dims"] == {H: ["H2"]} and rec["authority"] == {H: "holder"}
    assert out["amended"]["authority"] == {H: "holder"}


def test_with_two_holders_the_steward_cannot_remove_the_other_holder_and_nothing_names_it(
        two_holders, caplog):
    with caplog.at_level(logging.DEBUG):
        status, out = _amend(two_holders, "steward-h", dims={H: ["H1"]}, reason="x")
    assert (status, out["cause"]) == (400, LAST_HOLDER_REFUSAL), out
    assert not _intake_calls(INTAKE_PATH)
    assert "H2" not in json.dumps(out)
    assert not [r.getMessage() for r in caplog.records if "H2" in r.getMessage()]


def test_with_two_holders_the_central_role_removes_one_with_central_authority(two_holders):
    status, out = _amend(two_holders, "steward-c", dims={H: ["H1"]}, reason="central")
    assert status == 201, out
    [rec] = _intake_calls(INTAKE_PATH)
    assert rec["dims"] == {H: ["H1"]} and rec["authority"] == {H: "central"}
    assert out["amended"]["authority"] == {H: "central"}


def test_with_two_holders_a_steward_of_both_still_cannot_remove_the_last_holder(two_holders):
    state["stewards"] = {"steward-h": {H: ["H1", "H2"]}}
    status, out = _amend(two_holders, "steward-h", dims={H: []}, reason="all left")
    assert (status, out["cause"]) == (400, LAST_HOLDER_REFUSAL), out
    assert not _intake_calls(INTAKE_PATH)


# --- 5. declare ---------------------------------------------------------------
def test_declare_an_empty_holder_is_refused_for_the_steward(one_holder):
    status, out = _declare_dims(one_holder, "steward-h", dims={H: []})
    assert (status, out["cause"]) == (400, LAST_HOLDER_REFUSAL), out
    assert not _intake_calls(INTAKE_PATH)


def test_declare_an_empty_holder_is_accepted_for_the_central_role_with_central_authority(
        one_holder):
    status, out = _declare_dims(one_holder, "steward-c", dims={H: []})
    assert status == 201, out
    [rec] = _intake_calls(INTAKE_PATH)
    assert rec["dims"] == {H: []} and rec["authority"] == {H: "central"}
    assert out["declared"]["authority"] == {H: "central"}


# --- 6. the arrivals gate decides first ---------------------------------------
@pytest.mark.parametrize("subject", ["steward-h", "steward-c"])
def test_with_the_default_arrivals_roles_the_gate_refuses_before_the_door(
        door, monkeypatch, subject):
    pep = state["pep"]
    assert not {HOLDER, CENTRAL} & pep.ARRIVALS_DECLARE_ROLES
    monkeypatch.setitem(ENT, "steward-h", (["ATL"], HOLDER))
    monkeypatch.setitem(ENT, "steward-c", (["ATL"], CENTRAL))
    for status, out in (_amend(door, subject, dims={H: []}),
                        _declare_dims(door, subject, dims={H: []})):
        assert status == 403, out
        assert "role may not work the arrivals panel" in json.dumps(out), out
    assert not _intake_calls(INTAKE_PATH)


# --- 7. stewards grant no read ------------------------------------------------
def test_stewards_with_no_holds_are_not_admitted_to_a_held_label(
        door, monkeypatch, tmp_path):
    pep = state["pep"]
    pol = json.loads(FILE.read_text())
    held = _hold_policy_set(pep, monkeypatch, tmp_path, pol)
    stamped = pep.stamp(pep.declared_from_row("ATL", [], {H: ["H1"]}), held.policies[pol["policy"]["id"]],
                        life=None)
    key, body = stamped.label_key, stamped.body
    monkeypatch.setattr(pep, "LABEL_POLICIES", held)
    monkeypatch.setattr(pep, "_label_registry", lambda: [(key, body)])
    steward = {"allowed_nations": ["ATL"], "stewards": {H: ["H1"]}, "role": HOLDER}
    holder = {"allowed_nations": ["ATL"], "holds": {H: ["H1"]}, "role": HOLDER}
    assert pep._admitted_keys(pep._viewer(holder)) == [key]  # the row is readable by a hold
    assert pep._admitted_keys(pep._viewer(steward)) == []


# --- 8. central removes one holder only -----------------------------------------
def test_with_two_holders_the_central_role_removes_the_stewards_own_value_leaving_the_other(
        two_holders):
    """The other direction from the steward's: the central role removes H1, which the steward
    holds, and keeps H2. It is a central widening, never a holder one."""
    status, out = _amend(two_holders, "steward-c", dims={H: ["H2"]}, reason="H1 left")
    assert status == 201, out
    [rec] = _intake_calls(INTAKE_PATH)
    assert rec["dims"] == {H: ["H2"]} and rec["authority"] == {H: "central"}
    assert out["amended"]["authority"] == {H: "central"}


# --- 9. the default declare roles ----------------------------------------------
@pytest.fixture
def default_roles(door, monkeypatch, tmp_path):
    """The adopted file's shape, two holders, but with its widening roles renamed to roles that
    the DEFAULT arrivals roles name; pep.ARRIVALS_DECLARE_ROLES is left as the code sets it."""
    pep = state["pep"]
    pol = json.loads(FILE.read_text())
    dim = pol["policy"]["dimensions"][1]
    dim["vocabulary"].append("H2")
    dim["widen_roles"], dim["holder_widen_roles"] = ["supervisor"], ["regional-operator"]
    _arrange(pep, monkeypatch, pol, ["H1", "H2"], {H: ["H1"]}, tmp_path)
    monkeypatch.setitem(ENT, "steward-h", (["ATL"], "regional-operator"))
    monkeypatch.setitem(ENT, "steward-c", (["ATL"], "supervisor"))
    yield door
    state.pop("stewards", None)


def test_the_default_declare_roles_let_a_steward_and_a_central_role_through_gate_and_door(
        default_roles):
    assert {"regional-operator", "supervisor"} <= state["pep"].ARRIVALS_DECLARE_ROLES
    status, out = _amend(default_roles, "steward-h", dims={H: ["H2"]}, reason="H1 left")
    assert status == 201, out
    assert _intake_calls(INTAKE_PATH)[0]["authority"] == {H: "holder"}
    state["pep"]._amend_pending.clear()
    status, out = _declare_dims(default_roles, "steward-c", dims={H: []})
    assert status == 201, out
    assert _intake_calls(INTAKE_PATH)[1]["authority"] == {H: "central"}


def test_known_gap_the_default_declare_roles_do_not_name_the_adopted_files_stewards(door):
    """KNOWN GAP: the adopted file names `holder-steward` and `rights-steward` as its widening
    roles, but the default OPENDDIL_ARRIVALS_DECLARE_ROLES names neither, so with the default
    both are refused at the gate and can never widen. The default should include them (or the
    file should name roles the default has). Test 6 pins the refusal; this pins the cause."""
    pol = load_policy(str(FILE))
    file_roles = set(pol.widen_roles[H]) | set(pol.holder_widen_roles[H])
    assert file_roles == {HOLDER, CENTRAL}
    assert file_roles - state["pep"].ARRIVALS_DECLARE_ROLES == file_roles
