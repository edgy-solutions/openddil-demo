"""The discrepancy resolve gate and a role that is not text.

The PDP's answer carries the subject's role as the policy gives it. The gate
tests it against the configured list. A role that is a list or a mapping
cannot be looked up in that list at all: before this was handled, the lookup
raised, the client got no HTTP answer and nothing recorded the refusal. A
number, a boolean or a null was refused, and the cause sent to the client,
the decision record and the refusal line all printed it.

Here every such role is refused the same way: a 403 with one fixed cause,
nothing sent on, and one gate line that gives the role's type and length and
never its content. The cause names no role for a text role either: the role
goes to the gateway's own log line and nowhere else.

The fake PDP in test_pep_cm_write answers with whatever role its table holds,
so this file adds its subjects to that table.
"""
from __future__ import annotations

import json
import logging

import pytest

from test_pep_cm_write import (  # noqa: F401 -- the fixtures
    ENTITLEMENTS, RESOLVE_BODY, RESOLVE_URL, ROLES, _post, pep_factory,
    pep_url, state)

MARK = "zq-marker-17"
TEXT_ROLE = "zq-role-55"

# subject -> (the role the PDP answers with, the shape the line must give,
#             text that must not be in any log line or in the answer)
NOT_TEXT = {
    "rt-list": (["edge-operator", MARK], "list of length 2", (MARK,)),
    "rt-list-of-one": (["edge-operator"], "list of length 1", ("['edge",)),
    "rt-dict": ({MARK: "edge-operator"}, "dict of length 1", (MARK,)),
    "rt-int": (90817, "int", ("90817",)),
    "rt-float": (908.25, "float", ("908.25",)),
    "rt-true": (True, "bool", ("role=True", "role True")),
    "rt-null": (None, "NoneType", ("role=None", "role None")),
}
for _subject, (_role, _shape, _absent) in NOT_TEXT.items():
    ENTITLEMENTS[_subject] = ["ATL"]
    ROLES[_subject] = _role
ENTITLEMENTS["rt-text"] = ["ATL"]
ROLES["rt-text"] = TEXT_ROLE

CAUSE = "role may not resolve a discrepancy"


def _gate_lines(caplog):
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("CM RESOLVE REFUSED subject=")]


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_the_resolve_refuses_a_role_that_is_not_text(pep_url, subject, caplog, capfd):
    _role, shape, absent = NOT_TEXT[subject]
    caplog.set_level(logging.DEBUG)
    status, body = _post(pep_url + RESOLVE_URL, subject, RESOLVE_BODY)
    assert status == 403
    assert sorted(body) == ["cause", "error", "reference"]
    assert body["error"] == "cm discrepancy refused" and body["cause"] == CAUSE
    assert state["intake_calls"] == []
    assert _gate_lines(caplog) == [
        f"CM RESOLVE REFUSED subject={subject} role: expected text, got {shape}"]
    for word in absent:
        assert word not in caplog.text
        assert word not in json.dumps(body)
    assert "Traceback" not in capfd.readouterr().err


def test_a_list_holding_an_allowed_role_is_not_that_role(pep_url):
    """The one a careless fix would let through: the only member is a role
    the gate allows."""
    assert ROLES["rt-list-of-one"] == ["edge-operator"]
    assert "op.atl" not in ROLES  # the fake PDP answers edge-operator for it
    assert _post(pep_url + RESOLVE_URL, "rt-list-of-one", RESOLVE_BODY)[0] == 403
    assert state["intake_calls"] == []
    assert _post(pep_url + RESOLVE_URL, "op.atl", RESOLVE_BODY)[0] == 202
    assert len(state["intake_calls"]) == 1


def test_the_cause_names_no_role_for_a_text_role_outside_the_list(pep_url, caplog):
    """The role is in the gate line and nowhere else: not in the answer, not
    in the decision record and not in the refusal line beside it."""
    caplog.set_level(logging.DEBUG)
    status, body = _post(pep_url + RESOLVE_URL, "rt-text", RESOLVE_BODY)
    assert status == 403 and body["cause"] == CAUSE
    assert TEXT_ROLE not in json.dumps(body)
    assert state["intake_calls"] == []
    gate = f"CM RESOLVE REFUSED subject=rt-text role={TEXT_ROLE}"
    assert _gate_lines(caplog) == [gate]
    assert [r.getMessage() for r in caplog.records
            if TEXT_ROLE in r.getMessage()] == [gate]
    refused = [r.getMessage() for r in caplog.records
               if r.getMessage().startswith("CM WRITE REFUSED")]
    assert len(refused) == 1 and f"reason={CAUSE} subject=rt-text" in refused[0]
    records = [r.getMessage() for r in caplog.records
               if r.name == "pep.decision"]
    assert len(records) == 1
    record = json.loads(records[0].split("DECISION ", 1)[1])
    assert record["reason"] == CAUSE and record["allowed"] is False


def test_the_observer_gets_the_same_cause(pep_url):
    status, body = _post(pep_url + RESOLVE_URL, "obs.atl", RESOLVE_BODY)
    assert status == 403 and body["cause"] == CAUSE


def test_a_text_role_in_the_list_still_resolves(pep_url, caplog):
    caplog.set_level(logging.DEBUG)
    status, _body = _post(pep_url + RESOLVE_URL, "op.atl", RESOLVE_BODY)
    assert status == 202
    assert len(state["intake_calls"]) == 1
    assert _gate_lines(caplog) == []


def _records(caplog):
    return [json.loads(r.getMessage().split("DECISION ", 1)[1])
            for r in caplog.records if r.name == "pep.decision"]


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_the_refusal_record_keeps_the_asset_and_the_fault_code(pep_url, subject, caplog):
    """The refusal of a role that is not text is recorded like any other
    refusal at this gate: with the asset and the fault code the request
    named, and no member that holds a role."""
    caplog.set_level(logging.DEBUG)
    status, body = _post(pep_url + RESOLVE_URL, subject, RESOLVE_BODY)
    assert status == 403
    (record,) = _records(caplog)
    assert record["allowed"] is False and record["reason"] == CAUSE
    assert record["subject"] == subject
    assert record["asset_id"] == RESOLVE_BODY["asset_id"] == "atl-1"
    assert record["fault_code"] == RESOLVE_BODY["fault_code"] == "FC-100"
    assert record["decision_id"] == body["reference"]
    assert record["resource"] == "cm:discrepancy" and "role" not in record
    refused = [r.getMessage() for r in caplog.records
               if r.getMessage().startswith("CM WRITE REFUSED")]
    assert refused == [f"CM WRITE REFUSED ref={body['reference']} reason={CAUSE} "
                       f"subject={subject} asset_id=atl-1"]


def test_a_text_role_refused_keeps_them_in_its_record_too(pep_url, caplog):
    caplog.set_level(logging.DEBUG)
    status, _body = _post(pep_url + RESOLVE_URL, "rt-text", RESOLVE_BODY)
    assert status == 403
    (record,) = _records(caplog)
    assert (record["asset_id"], record["fault_code"]) == ("atl-1", "FC-100")


def test_both_gate_lines_are_written_as_warnings(pep_url, caplog):
    """Read at the level the gateway runs at, both lines are still there."""
    caplog.set_level(logging.DEBUG)
    for subject in ("rt-list", "rt-null", "rt-text"):
        assert _post(pep_url + RESOLVE_URL, subject, RESOLVE_BODY)[0] == 403
    levels = [(r.levelname, r.name) for r in caplog.records
              if r.getMessage().startswith("CM RESOLVE REFUSED subject=")]
    assert levels == [("WARNING", "pep")] * 3
