"""The link control gate and a role that is not text.

The PDP's answer carries the subject's role as the policy gives it. A change
to a link (a post) tests it against the configured list. A role that is a
list or a mapping cannot be looked up in that list at all: before this was
handled, the lookup raised, the client got no HTTP answer and nothing
recorded the refusal. A number or a boolean was refused, and both the
refusal line and the recorded refusal carried it.

Here every such role is judged as no role: a 403 with the usual reason, one
recorded refusal whose role is null, nothing sent on, and one line that
gives the role's type and length and never its content. A read never looks
at the role, so it is served as before.

The fake PDP in test_pep_wan_control turns a role it does not hold into
"observer" and cannot answer with a null, so this file puts its own answer
in front of it for its own subjects and leaves every other subject alone.
"""
from __future__ import annotations

import io
import json
import logging

import pytest

import test_pep_wan_control as base
from test_pep_wan_control import (  # noqa: F401 -- the last three are fixtures
    GOOD_BODY, NO_TOXICS, _decisions, _get, _post, state,
    pep_factory, root_url, tier_url)

MARK = "zq-marker-41"

# subject -> (the role the PDP answers with, the shape the line must give,
#             text that must not be in any log line)
NOT_TEXT = {
    "rw-list": (["supervisor", MARK], "list of length 2", (MARK,)),
    "rw-list-of-one": (["supervisor"], "list of length 1", ("['supervisor",)),
    "rw-dict": ({MARK: "link-control"}, "dict of length 1", (MARK,)),
    "rw-int": (9081726354, "int", ("9081726354",)),
    "rw-float": (908172.625, "float", ("908172.625",)),
    "rw-true": (True, "bool", ("role=True", '"role": true')),
    "rw-null": (None, "NoneType", ()),
}
LONG = "rw-long-list"
LONG_ROLE = [MARK] * 5000

CAUSE = "role not permitted to change a link"
REASON = "changing a link needs one of the roles: link-control, supervisor"
UPLINK = "/proxies/uplink"
CHILD = "/proxies/edge-01"

_plain_answer = base.FakeTopaz.do_POST


def _answer(self):
    raw = self.rfile.read(int(self.headers["Content-Length"]))
    subject = json.loads(json.loads(raw)["input"])["subject"]
    if subject == LONG:
        role = LONG_ROLE
    elif subject in NOT_TEXT:
        role = NOT_TEXT[subject][0]
    else:
        self.rfile = io.BytesIO(raw)
        return _plain_answer(self)
    x = {"allow": True, "allowed_nations": [], "subject_known": True,
         "policy_version": "p1", "corpus_version": "c1", "role": role}
    out = json.dumps({"response": {"result": [{"bindings": {"x": x}}]}}).encode()
    self.send_response(200)
    self.send_header("Content-Length", str(len(out)))
    self.end_headers()
    self.wfile.write(out)


@pytest.fixture(autouse=True)
def _pdp_answers_these_subjects_as_given(monkeypatch):
    monkeypatch.setattr(base.FakeTopaz, "do_POST", _answer)


def _shape_lines(caplog):
    return [(r.levelname, r.getMessage()) for r in caplog.records
            if "expected text" in r.getMessage()]


def _refusal_lines(caplog):
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("GATEWAY REFUSED ref=")]


def _refused(caplog, capfd, subject, path, status, body, action):
    """The whole refusal of a change by a subject whose role is not text."""
    shape = "list of length 5000" if subject == LONG else NOT_TEXT[subject][1]
    absent = (MARK,) if subject == LONG else NOT_TEXT[subject][2]
    assert status == 403
    out = json.loads(body)
    assert out["error"] == "forbidden" and out["reason"].startswith(REASON)
    assert set(out) == {"error", "reason"}
    assert state["wan_calls"] == []
    assert _shape_lines(caplog) == [(
        "WARNING",
        f"WAN CONTROL subject={subject} role: expected text, got {shape}; "
        "judged as no role")]
    (rec,) = _decisions(caplog)
    assert rec["outcome"] == "deny" and rec["cause"] == CAUSE
    assert "role" in rec and rec["role"] is None
    assert rec["subject"] == subject and rec["resource"] == path
    assert rec["action"] == action and rec["via"] == "header"
    assert rec["policy_version"] == "p1" and rec["corpus_version"] == "c1"
    (line,) = _refusal_lines(caplog)
    assert line == (f"GATEWAY REFUSED ref={rec['decision_id']} cause={CAUSE} "
                    f"user={subject} role=None resource={path}")
    for word in absent:
        assert word not in caplog.text
    assert "Traceback" not in capfd.readouterr().err
    return rec


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_a_sever_is_refused_for_a_role_that_is_not_text(tier_url, subject, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    status, body = _post(tier_url + UPLINK, subject, GOOD_BODY)
    rec = _refused(caplog, capfd, subject, UPLINK, status, body, "link.sever")
    assert rec["enabled"] is False and "toxics" not in rec
    assert rec["proxy"] == "uplink-region-east"


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_a_restore_is_refused_for_a_role_that_is_not_text(tier_url, subject, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    status, body = _post(tier_url + CHILD, subject, {"enabled": True})
    rec = _refused(caplog, capfd, subject, CHILD, status, body, "link.restore")
    assert rec["enabled"] is True and rec["proxy"] == "uplink-edge-01"


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_a_toxics_change_is_refused_for_a_role_that_is_not_text(tier_url, subject, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    status, body = _post(tier_url + CHILD, subject, {"toxics": {"latency_ms": 100}})
    rec = _refused(caplog, capfd, subject, CHILD, status, body, "link.toxics")
    assert rec["toxics"] == dict(NO_TOXICS, latency_ms=100) and "enabled" not in rec


def test_a_root_refuses_it_for_a_child_link_too(root_url, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    status, body = _post(root_url + "/proxies/edge-03", "rw-dict", GOOD_BODY)
    rec = _refused(caplog, capfd, "rw-dict", "/proxies/edge-03", status, body, "link.sever")
    assert rec["proxy"] == "uplink-edge-03"


@pytest.mark.parametrize("role", [["supervisor"], ["link-control"],
                                  ["link-control", "supervisor"]])
def test_a_list_that_holds_an_allowed_role_is_not_that_role(
        tier_url, role, monkeypatch, caplog, capfd):
    monkeypatch.setitem(NOT_TEXT, "rw-list-of-one",
                        (role, f"list of length {len(role)}", ("['",)))
    caplog.set_level(logging.DEBUG)
    status, body = _post(tier_url + UPLINK, "rw-list-of-one", {"enabled": True})
    _refused(caplog, capfd, "rw-list-of-one", UPLINK, status, body, "link.restore")


def test_a_very_long_role_adds_nothing_to_the_lines_or_the_record(tier_url, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    status, body = _post(tier_url + UPLINK, LONG, GOOD_BODY)
    _refused(caplog, capfd, LONG, UPLINK, status, body, "link.sever")
    assert all(len(r.getMessage()) < 600 for r in caplog.records)


def test_an_empty_role_list_still_refuses_it(tier_url, monkeypatch, caplog, capfd):
    import pep  # noqa: PLC0415
    monkeypatch.setattr(pep, "WAN_CONTROL_ROLES", frozenset())
    caplog.set_level(logging.DEBUG)
    status, body = _post(tier_url + UPLINK, "rw-null", GOOD_BODY)
    assert status == 403 and state["wan_calls"] == []
    (rec,) = _decisions(caplog)
    assert rec["outcome"] == "deny" and rec["role"] is None
    assert len(_shape_lines(caplog)) == 1


@pytest.mark.parametrize("subject", sorted(NOT_TEXT))
def test_a_read_is_served_as_before_and_says_nothing_of_the_role(tier_url, subject, caplog, capfd):
    """A read never looks at the role: any subject the PDP knows may read."""
    state["proxy_map"] = {"uplink-region-east": {"name": "uplink-region-east",
                                                 "enabled": True}}
    caplog.set_level(logging.DEBUG)
    listing, _ = _get(tier_url + "/proxies/", subject)
    one, _ = _get(tier_url + UPLINK, subject)
    assert listing == 200 and one == 200
    assert [c["method"] for c in state["wan_calls"]] == ["GET", "GET"]
    assert _decisions(caplog) == [] and _shape_lines(caplog) == []
    for word in NOT_TEXT[subject][2]:
        assert word not in caplog.text
    assert "Traceback" not in capfd.readouterr().err


@pytest.mark.parametrize("body, status", [
    (b"{not json", 400),
    ({"enabled": "no"}, 400),
    ({"enabled": False, "extra": 1}, 400),
])
def test_the_body_is_judged_before_the_role(tier_url, body, status, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    code, _ = _post(tier_url + UPLINK, "rw-list", body)
    assert code == status and state["wan_calls"] == []
    assert _decisions(caplog) == [] and _shape_lines(caplog) == []
    assert "Traceback" not in capfd.readouterr().err


def test_a_text_role_outside_the_list_is_refused_as_before(tier_url, caplog):
    caplog.set_level(logging.DEBUG)
    status, body = _post(tier_url + UPLINK, "observer.1", GOOD_BODY)
    assert status == 403 and json.loads(body)["reason"].startswith(REASON)
    (rec,) = _decisions(caplog)
    assert rec["outcome"] == "deny" and rec["role"] == "observer"
    assert _refusal_lines(caplog) == [
        f"GATEWAY REFUSED ref={rec['decision_id']} cause={CAUSE} "
        f"user=observer.1 role=observer resource={UPLINK}"]
    assert _shape_lines(caplog) == []


def test_a_text_role_in_the_list_still_changes_a_link(tier_url, caplog):
    caplog.set_level(logging.DEBUG)
    status, _ = _post(tier_url + UPLINK, "supervisor.1", GOOD_BODY)
    assert status == 200 and len(state["wan_calls"]) == 1
    (rec,) = _decisions(caplog)
    assert rec["outcome"] == "allow" and rec["role"] == "supervisor"
    assert _shape_lines(caplog) == [] and _refusal_lines(caplog) == []
