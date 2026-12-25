"""The subject-scoped table read and a role that is not text.

A subject-scoped table is read whole by an oversight role and narrowed to the
subject's own rows for everyone else. A role that is a list or a mapping
cannot be looked up in the oversight set at all: before this was handled,
the lookup raised and the client got no HTTP answer.

Here every such role is no oversight role: the read is narrowed to the
subject's own rows, like any role outside the set, and one line gives the
role's type and length and never its content.

The fake PDP in test_pep_route_audit answers with one of two fixed roles, so
the role under test is put into the PDP's decoded answer, one step later.
"""
from __future__ import annotations

import logging

import pytest

from test_pep_route_audit import (  # noqa: F401 -- the fixtures
    S, VIEWERS, _shape_get, pep_mod, rig)

MARK = "zq-marker-17"
SUBJECT = VIEWERS["atl"]["subject"]
OWN_ROWS = f"owner = '{SUBJECT}'"

# name -> (the role the PDP answers with, the shape the line must give,
#          text that must not be in any line the gateway's own log gets)
NOT_TEXT = {
    "list": (["auditor", MARK], "list of length 2", (MARK,)),
    "list-of-one": (["auditor"], "list of length 1", ("auditor",)),
    "dict": ({MARK: "auditor"}, "dict of length 1", (MARK, "auditor")),
    "int": (90817, "int", ("90817",)),
    "float": (908.25, "float", ("908.25",)),
    "true": (True, "bool", ("True",)),
    "null": (None, "NoneType", ("role=None", "got None;")),
}


@pytest.fixture
def read_as(rig, monkeypatch):
    pep = rig
    monkeypatch.setattr(pep, "LABELED_TABLES", {"asset_cm_state"})
    monkeypatch.setattr(pep, "SUBJECT_SCOPED_TABLES", {"subj_t": "owner"})
    monkeypatch.setattr(pep, "OVERSIGHT_ROLES", {"auditor"})
    real = pep.ask_topaz

    def read(role):
        def ask(subject):
            decision = real(subject)
            decision["role"] = role
            return decision
        monkeypatch.setattr(pep, "ask_topaz", ask)
        return _shape_get("atl", "subj_t")

    return read


def _wheres():
    return [q.get("where") for q in S.called("electric-get")]


def _own_log(caplog):
    """The gateway's own lines. The decision record is a separate log."""
    return [r.getMessage() for r in caplog.records if r.name == "pep"]


@pytest.mark.parametrize("name", sorted(NOT_TEXT))
def test_a_role_that_is_not_text_reads_its_own_rows_only(read_as, name, caplog, capfd):
    role, shape, absent = NOT_TEXT[name]
    caplog.set_level(logging.DEBUG)
    status, raw = read_as(role)
    assert status == 200, raw
    assert _wheres() == [[OWN_ROWS]]
    lines = [m for m in _own_log(caplog) if m.startswith("SHAPE subject=")]
    assert lines == [
        f"SHAPE subject={SUBJECT} table=subj_t role: expected text, got {shape}; "
        "narrowed to the subject's own rows"]
    for word in absent:
        for line in _own_log(caplog):
            assert word not in line
    assert "Traceback" not in capfd.readouterr().err


def test_a_list_holding_an_oversight_role_is_not_that_role(read_as):
    """The one a careless fix would let through: the only member is a role
    that reads the whole table."""
    status, raw = read_as("auditor")
    assert status == 200, raw
    status, raw = read_as(["auditor"])
    assert status == 200, raw
    assert _wheres() == [None, [OWN_ROWS]]


def test_a_text_role_outside_the_set_is_narrowed_as_before(read_as, caplog):
    caplog.set_level(logging.DEBUG)
    status, raw = read_as("supervisor")
    assert status == 200, raw
    assert _wheres() == [[OWN_ROWS]]
    assert [m for m in _own_log(caplog) if m.startswith("SHAPE subject=")] == []


@pytest.mark.parametrize("name", sorted(NOT_TEXT))
def test_the_line_is_written_as_a_warning(read_as, name, caplog):
    """Read at the level the gateway runs at, the line is still there."""
    caplog.set_level(logging.DEBUG)
    status, raw = read_as(NOT_TEXT[name][0])
    assert status == 200, raw
    levels = [r.levelname for r in caplog.records
              if r.name == "pep" and r.getMessage().startswith("SHAPE subject=")
              and "expected text" in r.getMessage()]
    assert levels == ["WARNING"]
