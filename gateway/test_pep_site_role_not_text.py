"""The site declaration gate and a role that is not text.

The PDP's answer carries the subject's role as the policy gives it. Both
routes, the post and the get, test it against the configured list. A role
that is a list or a mapping cannot be looked up in that list at all: before
this was handled, the lookup raised, the client got no HTTP answer and nothing
recorded the refusal. A number, a boolean or a null was refused, and the
post's refusal line printed it.

Here every such role is refused the same way at both routes: a 403 with the
usual cause, one recorded refusal, nothing read from the store and nothing
sent on, and one line that gives the role's type and length and never its
content.

The fake PDP in test_pep_arrivals answers with whatever role its table holds,
so this file adds its subjects to that table.
"""
from __future__ import annotations

import logging

import pytest

from test_pep_arrivals import (  # noqa: F401 -- env and pep_url are fixtures
    ENT, _req, env, pep_url, state)
from test_pep_site_declaration import (  # noqa: F401 -- site and dsite are fixtures
    OLD_ID, _body, _decisions, _post, _row, _sent, dsite, site)

MARK = "zq-marker-23"

# subject -> (the role the PDP answers with, the shape the line must give,
#             text that must not be in any log line)
NOT_TEXT = {
    "rs-list": (["edge-operator", MARK], "list of length 2", (MARK,)),
    "rs-list-of-one": (["edge-operator"], "list of length 1", ("['edge",)),
    "rs-dict": ({MARK: "edge-operator"}, "dict of length 1", (MARK,)),
    "rs-int": (90817, "int", ("90817",)),
    "rs-float": (908.25, "float", ("908.25",)),
    "rs-true": (True, "bool", ("role=True",)),
    "rs-null": (None, "NoneType", ("role=None",)),
}
for _subject, (_role, _shape, _absent) in NOT_TEXT.items():
    ENT[_subject] = (["ATL", "BDR"], _role)

CAUSE = "role may not declare for a site"
URL = "/declarations/site"


def _gate_lines(caplog):
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("SITE DECLARATION REFUSED subject=")]


def _nothing_done():
    return state["calls"] == [] and state["shape_reads"] == []


def _refused_once(caplog, subject, key):
    """One refusal record, for this subject, with the usual cause under `key`,
    and no member that holds a role."""
    (d,) = _decisions(caplog)
    return d["subject"] == subject and d[key] == CAUSE and "role" not in d


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_the_post_refuses_a_role_that_is_not_text(site, subject, caplog, capfd):
    _role, shape, absent = NOT_TEXT[subject]
    caplog.set_level(logging.DEBUG)
    status, out = _post(site, subject, **_body())
    assert status == 403 and out["cause"] == CAUSE
    assert _nothing_done() and not _sent()
    assert _gate_lines(caplog) == [
        f"SITE DECLARATION REFUSED subject={subject} role: expected text, got {shape}"]
    assert _refused_once(caplog, subject, "reason")
    for word in absent:
        assert word not in caplog.text
    assert "Traceback" not in capfd.readouterr().err


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_the_get_refuses_a_role_that_is_not_text(site, subject, caplog, capfd):
    _role, shape, absent = NOT_TEXT[subject]
    state["site_rows"] = [_row()]
    caplog.set_level(logging.DEBUG)
    status, out = _req(site + URL, subject)
    assert status == 403 and "declarations" not in out
    assert _nothing_done()
    assert _gate_lines(caplog) == [
        f"SITE DECLARATION REFUSED subject={subject} role: expected text, got {shape}"]
    assert _refused_once(caplog, subject, "cause")
    for word in absent:
        assert word not in caplog.text
    assert "Traceback" not in capfd.readouterr().err


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_the_withdrawal_refuses_a_role_that_is_not_text(site, subject, caplog):
    """A withdrawal goes through the same post, so the same gate: the stored
    declaration is not read and nothing is sent."""
    shape = NOT_TEXT[subject][1]
    state["site_rows"] = [_row()]
    caplog.set_level(logging.DEBUG)
    status, out = _post(site, subject, declaration_id=OLD_ID, status="withdrawn",
                        reason="no longer true")
    assert status == 403 and out["cause"] == CAUSE
    assert _nothing_done() and not _sent()
    assert _gate_lines(caplog) == [
        f"SITE DECLARATION REFUSED subject={subject} role: expected text, got {shape}"]


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_with_dimensions_judged_the_gate_still_answers_first(dsite, subject):
    """The dimension door reads the role too. It is never reached."""
    assert _post(dsite, subject, **_body())[0] == 403
    assert _req(dsite + URL, subject)[0] == 403
    assert _nothing_done() and not _sent()


def test_a_list_holding_an_allowed_role_is_not_that_role(site):
    """The one a careless fix would let through: the only member is a role
    the gate allows."""
    assert ENT["rs-list-of-one"][1] == [ENT["op-both"][1]]
    assert _req(site + URL, "op-both")[0] == 200
    assert _req(site + URL, "rs-list-of-one")[0] == 403
    assert _post(site, "rs-list-of-one", **_body())[0] == 403
    assert not _sent()
    assert _post(site, "op-both", **_body())[0] == 201
    assert len(_sent()) == 1


@pytest.mark.parametrize("subject", ["obs-atl"] + sorted(NOT_TEXT))
def test_the_role_is_tested_before_the_body(site, subject):
    """A body the route refuses answers 400 to a role that may declare, and
    403 to one that may not, text or not."""
    bad = _body(declared_by="x")
    assert _post(site, "op-both", **bad)[0] == 400
    assert _post(site, subject, **bad)[0] == 403


def test_a_text_role_outside_the_list_is_refused_as_before(site, caplog):
    caplog.set_level(logging.DEBUG)
    status, out = _post(site, "obs-atl", **_body())
    assert status == 403 and out["cause"] == CAUSE
    assert _gate_lines(caplog) == ["SITE DECLARATION REFUSED subject=obs-atl role=observer"]
    caplog.clear()
    assert _req(site + URL, "obs-atl")[0] == 403
    assert _gate_lines(caplog) == []
    assert _refused_once(caplog, "obs-atl", "cause")
    assert _nothing_done() and not _sent()


def test_a_text_role_in_the_list_still_declares_and_reads(site):
    assert _post(site, "op-both", **_body())[0] == 201
    (rec,) = _sent()
    assert rec["declared_role"] == "edge-operator"
    status, out = _req(site + URL, "op-both")
    assert status == 200 and "declarations" in out


# --- the level of the two lines, the records' members, and longer lists -----

# Longer lists: a line that printed only short lists whole would pass every
# case above.
LONGER = {
    "rs-list-of-three": [MARK, "edge-operator", MARK],
    "rs-long-list": [MARK] * 5000,
}
for _subject, _role in LONGER.items():
    ENT[_subject] = (["ATL", "BDR"], _role)


def _role_line_levels(caplog):
    return [(r.levelname, r.name) for r in caplog.records
            if r.getMessage().startswith("SITE DECLARATION REFUSED subject=")
            and "expected text" in r.getMessage()]


def _but_for_the_subject(d):
    """A record without the three members that differ from one request to
    the next: its id, its subject and its time."""
    return {k: v for k, v in d.items()
            if k not in ("decision_id", "subject", "ts")}


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_both_lines_are_written_as_warnings(site, subject, caplog):
    """Read at the level the gateway runs at, each line is still there."""
    caplog.set_level(logging.DEBUG)
    assert _post(site, subject, **_body())[0] == 403
    assert _role_line_levels(caplog) == [("WARNING", "pep")]
    caplog.clear()
    assert _req(site + URL, subject)[0] == 403
    assert _role_line_levels(caplog) == [("WARNING", "pep")]


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_the_gets_refusal_record_keeps_its_resource(site, subject, caplog):
    """The get's refusal of a role that is not text is recorded member for
    member like its refusal of a text role outside the list."""
    caplog.set_level(logging.DEBUG)
    assert _req(site + URL, "obs-atl")[0] == 403
    (usual,) = _decisions(caplog)
    caplog.clear()
    status, out = _req(site + URL, subject)
    assert status == 403
    (d,) = _decisions(caplog)
    assert d["outcome"] == "deny" and d["cause"] == CAUSE
    assert d["subject"] == subject and d["resource"] == URL
    assert d["decision_id"] and d["decision_id"] != usual["decision_id"]
    assert _but_for_the_subject(d) == _but_for_the_subject(usual)
    assert set(d) == set(usual) and "role" not in d
    assert {"decision_id", "outcome", "cause", "subject", "resource"} <= set(d)


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_the_posts_refusal_record_keeps_its_resource(site, subject, caplog):
    caplog.set_level(logging.DEBUG)
    assert _post(site, "obs-atl", **_body())[0] == 403
    (usual,) = _decisions(caplog)
    caplog.clear()
    status, out = _post(site, subject, **_body())
    assert status == 403
    (d,) = _decisions(caplog)
    assert d["allowed"] is False and d["reason"] == CAUSE
    assert d["subject"] == subject and d["resource"] == "declaration:site"
    assert d["decision_id"] == out["reference"] != usual["decision_id"]
    assert _but_for_the_subject(d) == _but_for_the_subject(usual)
    assert set(d) == set(usual) and "role" not in d
    assert {"decision_id", "allowed", "subject", "resource", "reason"} <= set(d)


@pytest.mark.parametrize("subject", sorted(LONGER))
def test_a_longer_list_adds_nothing_to_the_lines_or_the_records(
        site, subject, caplog, capfd):
    """Three members or five thousand: each line gives the length and no
    member, and no line or record grows with the list."""
    n = len(LONGER[subject])
    line = (f"SITE DECLARATION REFUSED subject={subject} role: expected text, "
            f"got list of length {n}")
    caplog.set_level(logging.DEBUG)
    status, out = _post(site, subject, **_body())
    assert status == 403 and out["cause"] == CAUSE
    assert _gate_lines(caplog) == [line]
    assert _refused_once(caplog, subject, "reason")
    assert MARK not in caplog.text
    assert all(len(r.getMessage()) < 600 for r in caplog.records)
    caplog.clear()
    assert _req(site + URL, subject)[0] == 403
    assert _gate_lines(caplog) == [line]
    assert _refused_once(caplog, subject, "cause")
    assert MARK not in caplog.text
    assert all(len(r.getMessage()) < 600 for r in caplog.records)
    assert _nothing_done() and not _sent()
    assert "Traceback" not in capfd.readouterr().err
