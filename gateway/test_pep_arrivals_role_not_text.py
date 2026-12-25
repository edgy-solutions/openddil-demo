"""The arrivals gate and a role that is not text.

The PDP's answer carries the subject's role as the policy gives it. The gate
tests it against the configured list. A role that is a list or a mapping
cannot be looked up in that list at all: before this was handled, the lookup
raised, the client got no HTTP answer and nothing recorded the refusal. A
number, a boolean or a null was refused, and the refusal line printed it.

Here every such role is refused the same way: a 403 with the usual cause,
nothing sent on, and one refusal line that gives the role's type and length
and never its content.

The fake PDP in test_pep_arrivals answers with whatever role its table holds,
so this file adds its subjects to that table.
"""
from __future__ import annotations

import logging

import pytest

from test_pep_arrivals import (  # noqa: F401 -- env and pep_url are fixtures
    ENT, GOOD, _declare, _req, env, pep_url, state)

MARK = "zq-marker-17"

# subject -> (the role the PDP answers with, the shape the line must give,
#             text that must not be in any log line)
NOT_TEXT = {
    "rt-list": (["edge-operator", MARK], "list of length 2", (MARK,)),
    "rt-list-of-one": (["edge-operator"], "list of length 1", ("['edge",)),
    "rt-dict": ({MARK: "edge-operator"}, "dict of length 1", (MARK,)),
    "rt-int": (90817, "int", ("90817",)),
    "rt-float": (908.25, "float", ("908.25",)),
    "rt-true": (True, "bool", ("role=True",)),
    "rt-null": (None, "NoneType", ("role=None",)),
}
for _subject, (_role, _shape, _absent) in NOT_TEXT.items():
    ENT[_subject] = (["ATL"], _role)

CAUSE = "role may not work the arrivals panel"


def _gate_lines(caplog):
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("ARRIVALS REFUSED subject=")]


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_the_read_refuses_a_role_that_is_not_text(pep_url, subject, caplog, capfd):
    _role, shape, absent = NOT_TEXT[subject]
    caplog.set_level(logging.DEBUG)
    status, body = _req(pep_url + "/arrivals?edge_id=edge-a", subject)
    assert status == 403 and body["cause"] == CAUSE
    assert state["calls"] == [] and state["shape_reads"] == []
    assert _gate_lines(caplog) == [
        f"ARRIVALS REFUSED subject={subject} role: expected text, got {shape}"]
    for word in absent:
        assert word not in caplog.text
    assert "Traceback" not in capfd.readouterr().err


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_the_declare_refuses_a_role_that_is_not_text(pep_url, subject, caplog, capfd):
    _role, shape, absent = NOT_TEXT[subject]
    caplog.set_level(logging.DEBUG)
    status, body = _declare(pep_url, subject)
    assert status == 403 and body["cause"] == CAUSE
    assert state["calls"] == [] and state["shape_reads"] == []
    assert _gate_lines(caplog) == [
        f"ARRIVALS REFUSED subject={subject} role: expected text, got {shape}"]
    for word in absent:
        assert word not in caplog.text
    assert "Traceback" not in capfd.readouterr().err


def test_a_list_holding_an_allowed_role_is_not_that_role(pep_url):
    """The one a careless fix would let through: the first member is a role
    the gate allows."""
    assert ENT["rt-list-of-one"][1] == [ENT["op-atl"][1]]
    assert _req(pep_url + "/arrivals?edge_id=edge-a", "op-atl")[0] == 200
    assert _req(pep_url + "/arrivals?edge_id=edge-a", "rt-list-of-one")[0] == 403


@pytest.mark.parametrize("subject", ["obs-atl"] + sorted(NOT_TEXT))
def test_the_role_is_tested_before_the_edge(pep_url, subject):
    """An edge this gateway does not own answers 404 to a role that may work
    the panel, and 403 to one that may not, text or not."""
    assert _req(pep_url + "/arrivals?edge_id=elsewhere", "op-atl")[0] == 404
    assert _req(pep_url + "/arrivals?edge_id=elsewhere", subject)[0] == 403


def test_a_text_role_outside_the_list_is_refused_as_before(pep_url, caplog):
    caplog.set_level(logging.DEBUG)
    status, body = _req(pep_url + "/arrivals?edge_id=edge-a", "obs-atl")
    assert status == 403 and body["cause"] == CAUSE
    assert _gate_lines(caplog) == ["ARRIVALS REFUSED subject=obs-atl role=observer"]


def test_a_text_role_in_the_list_still_declares(pep_url):
    status, _body = _declare(pep_url)
    assert status == 201
    assert [p for p, _b in state["calls"]] == ["/asset-declarations"]
    assert GOOD["edge_id"] == "edge-a"
