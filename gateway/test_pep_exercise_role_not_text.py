"""The exercise control gate and a role that is not text.

The reset, its pre-flight and every named sequence need a role in the
configured list. A role that is a list or a mapping cannot be looked up in
that list at all: before this was handled, the lookup raised on every
exercise request from that subject, the status read and the open ops
included, and the client got no HTTP answer. A number or a boolean was
refused, and the refusal line printed it.

Here every such role may press nothing: the gated actions answer 403 with
the usual reason, nothing is sent on, and the refusal line gives the role's
type and length and never its content. The status read and the five open ops
still work for the subject, as they do for any known subject.

The fake PDP in test_pep_exercise_control answers with whatever role its
table holds, except that it turns a null role into an unknown subject. So a
null is put into the PDP's decoded answer here, one step later.
"""
from __future__ import annotations

import json
import logging

import pytest

from test_pep_exercise_control import (  # noqa: F401 -- the fixtures
    ORIGINAL_BODY, RESET_REFUSAL, SEQ_REFUSAL_TAIL, SUBJECT_ROLES, _get,
    _post, pep_factory, pep_url, state)

MARK = "zq-marker-17"

# subject -> (the role the PDP answers with, the shape the line must give,
#             text that must not be in any log line)
NOT_TEXT = {
    "rt-list": (["supervisor", MARK], "list of length 2", (MARK,)),
    "rt-list-of-one": (["supervisor"], "list of length 1", ("['super",)),
    "rt-dict": ({MARK: "supervisor"}, "dict of length 1", (MARK,)),
    "rt-int": (90817, "int", ("90817",)),
    "rt-float": (908.25, "float", ("908.25",)),
    "rt-true": (True, "bool", ("role=True",)),
    "rt-null": (None, "NoneType", ("role=None",)),
}
for _subject, (_role, _shape, _absent) in NOT_TEXT.items():
    SUBJECT_ROLES[_subject] = _role if _role is not None else "replaced-below"


@pytest.fixture
def url(pep_url, monkeypatch):
    import pep  # the module the harness loaded
    real = pep.ask_topaz

    def ask(subject):
        decision = real(subject)
        if subject == "rt-null":
            assert decision["role"] == "replaced-below"
            decision["role"] = None
        return decision

    monkeypatch.setattr(pep, "ask_topaz", ask)
    return pep_url


def _lines(caplog):
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("EXERCISE ")
            and " REFUSED subject=" in r.getMessage()]


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_the_gated_actions_refuse_a_role_that_is_not_text(url, subject, caplog, capfd):
    _role, shape, absent = NOT_TEXT[subject]
    note = f"role: expected text, got {shape}"
    caplog.set_level(logging.DEBUG)

    code, body = _post(url + "/exercise/op/reset", subject)
    assert code == 403
    assert json.loads(body) == {"error": "forbidden", "reason": RESET_REFUSAL}

    code, body = _post(url + "/exercise/op/cutheal", subject)
    assert code == 403
    assert json.loads(body) == {"error": "forbidden",
                                "reason": "cutheal " + SEQ_REFUSAL_TAIL}

    code, body = _get(url + "/exercise/reset/preflight", subject)
    assert code == 403
    assert json.loads(body) == {"error": "forbidden", "reason": RESET_REFUSAL}

    assert state["calls"] == []
    assert _lines(caplog) == [
        f"EXERCISE RESET REFUSED subject={subject} {note}",
        f"EXERCISE OP REFUSED subject={subject} {note} op=cutheal",
        f"EXERCISE RESET PREFLIGHT REFUSED subject={subject} {note}",
    ]
    for word in absent:
        assert word not in caplog.text
    assert "Traceback" not in capfd.readouterr().err


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_the_status_and_the_open_ops_still_answer(url, subject, caplog, capfd):
    """A known subject keeps the status read and the open ops whatever its
    role. The status says it may press nothing."""
    _role, _shape, absent = NOT_TEXT[subject]
    caplog.set_level(logging.DEBUG)
    state["body"] = json.dumps({"sequences": [{"name": "a"}],
                                "reset_job": {"state": "idle"}}).encode()
    try:
        code, body = _get(url + "/exercise/status", subject)
    finally:
        state["body"] = ORIGINAL_BODY
    assert code == 200
    doc = json.loads(body)
    assert doc["reset_job"] == {"state": "idle", "may_press": False}
    assert doc["sequences"] == [{"name": "a", "may_press": False}]

    code, _body = _post(url + "/exercise/op/pause", subject)
    assert code == 200
    assert [(c["method"], c["path"]) for c in state["calls"]] == [
        ("GET", "/exercise/status"), ("POST", "/exercise/op/pause")]
    assert _lines(caplog) == []
    for word in absent:
        assert word not in caplog.text
    assert "Traceback" not in capfd.readouterr().err


def test_a_list_holding_an_allowed_role_is_not_that_role(url):
    """The one a careless fix would let through: the only member is the role
    that may reset."""
    assert SUBJECT_ROLES["rt-list-of-one"] == [SUBJECT_ROLES["supervisor.1"]]
    assert _post(url + "/exercise/op/reset", "rt-list-of-one")[0] == 403
    assert state["calls"] == []
    assert _post(url + "/exercise/op/reset", "supervisor.1")[0] == 200
    assert [c["path"] for c in state["calls"]] == ["/exercise/op/reset"]


def test_a_text_role_outside_the_list_is_refused_as_before(url, caplog):
    caplog.set_level(logging.DEBUG)
    assert _post(url + "/exercise/op/reset", "operator.1")[0] == 403
    assert _post(url + "/exercise/op/cutheal", "operator.1")[0] == 403
    assert _get(url + "/exercise/reset/preflight", "operator.1")[0] == 403
    assert state["calls"] == []
    assert _lines(caplog) == [
        "EXERCISE RESET REFUSED subject=operator.1 role=edge-operator",
        "EXERCISE OP REFUSED subject=operator.1 role=edge-operator op=cutheal",
        "EXERCISE RESET PREFLIGHT REFUSED subject=operator.1 role=edge-operator",
    ]
