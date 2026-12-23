"""Who may read an asset declaration, and the switch for whether a withheld
part is shown as withheld.

A row of `asset_declaration` is read by the account that declared it and by a
central role (a role the declaration door names in `widen_roles`), and by
nobody else. That narrows what the label filter admits and never widens it.

Parts: the central function, GET /cm/sources, GET /v1/shape on the table, and
the parse of the switch. Everything is synthetic: invented nations and ids,
and a canary for the declarer's name.

Run:  python -m pytest -q gateway/test_pep_declaration_read.py
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from test_pep_sources_read import ASSET, BANDS, _cm, _decl, _logi, _tel

HERE = Path(__file__).resolve().parent
DATA = HERE / "testdata"
AFTER = DATA / "policy-set-after.json"          # active: first-dimension, widen_roles [supervisor]
DIM = "data_rights_holder"
CANARY = "CANARY-DECLARER-7E41"
OTHER = "op.atl"

# subject -> (nations, role)
ENT = {
    OTHER: (["ATL"], "observer"),
    CANARY: (["ATL"], "observer"),
    "sup.atl": (["ATL"], "supervisor"),
    "aud.atl": (["ATL"], "auditor"),
    "o'neil": (["ATL"], "observer"),
}
state: dict = {}


class FakeTopaz(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        subject = json.loads(body["input"])["subject"]
        nations, role = ENT.get(subject, ([], "observer"))
        x = {"allow": bool(nations), "allowed_nations": nations,
             "subject_known": subject in ENT, "policy_version": "p1",
             "corpus_version": "c1", "role": role}
        out = json.dumps({"response": {"result": [{"bindings": {"x": x}}]}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class FakeElectric(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query,
                                  keep_blank_values=True)
        state["electric_seen"].append(dict(q))
        out = json.dumps([{"headers": {"control": "up-to-date"}}]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("electric-handle", "h-1")
        self.send_header("electric-offset", "0_0")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def _serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture(scope="module")
def rig_mod():
    topaz, electric = _serve(FakeTopaz), _serve(FakeElectric)
    os.environ["OPENDDIL_ELECTRIC_URL"] = f"http://127.0.0.1:{electric.server_port}"
    os.environ["OPENDDIL_TOPAZ_URL"] = f"http://127.0.0.1:{topaz.server_port}"
    os.environ.pop("OPENDDIL_OIDC_ISSUER", None)
    sys.path.insert(0, str(HERE))
    sys.modules.pop("pep", None)
    import pep  # noqa: PLC0415 -- must follow the env above

    pep.AUTH_MODE = "header"
    front = _serve(pep.Pep)
    yield pep, f"http://127.0.0.1:{front.server_port}"
    for s in (front, topaz, electric):
        s.shutdown()


@pytest.fixture
def pep(rig_mod):
    return rig_mod[0]


@pytest.fixture
def base(rig_mod, monkeypatch):
    state["electric_seen"] = []
    monkeypatch.setattr(rig_mod[0], "SOURCE_BANDS", BANDS)
    monkeypatch.setattr(rig_mod[0], "DOOR_POLICIES", None)
    return rig_mod[1]


def _held(name):
    import pep as _p  # noqa: PLC0415

    return _p._load_label_policy_set(str(DATA / name))


# ---------------------------------------------------------------------------
# 1. the switch
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["false", " False ", "FALSE", "\tfAlSe\n"])
def test_only_the_literal_false_turns_hiding_off(pep, value):
    assert pep._env_hidden(value) is False


@pytest.mark.parametrize("value", [None, "", " ", "true", "TRUE", "0", "no", "off", "falsey"])
def test_anything_else_keeps_hiding_on(pep, value):
    assert pep._env_hidden(value) is True


def test_the_default_is_hidden(pep):
    assert pep.ASSET_EXISTENCE_HIDDEN is True
    assert pep.DECLARATION_TABLE == "asset_declaration"


@pytest.mark.parametrize("env_value, hidden", [(None, True), ("false", False), ("no", True)])
def test_the_environment_variable_reaches_the_gateway(env_value, hidden):
    """The gateway reads the switch once, when it is imported. A fresh
    interpreter imports it with the variable unset, set to `false` and set to
    another value, and prints the module constant the sources route reads."""
    name = "OPENDDIL_ASSET_EXISTENCE_HIDDEN"
    env = {k: v for k, v in os.environ.items() if k != name}
    env.update(OPENDDIL_ELECTRIC_URL="http://127.0.0.1:9", OPENDDIL_TOPAZ_URL="http://127.0.0.1:9")
    if env_value is not None:
        env[name] = env_value
    r = subprocess.run(
        [sys.executable, "-c", "import pep; print('hidden=%r' % pep.ASSET_EXISTENCE_HIDDEN)"],
        cwd=HERE, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-400:]
    assert r.stdout.strip().splitlines()[-1] == f"hidden={hidden!r}"


# ---------------------------------------------------------------------------
# 2. central
# ---------------------------------------------------------------------------

def test_central_door_off_nobody(pep, monkeypatch):
    monkeypatch.setattr(pep, "DOOR_POLICIES", None)
    for role in ("supervisor", "auditor", "observer", "", None):
        assert pep._central_dimensions(role) == ()
        assert pep._declaration_central(role) is False


def test_central_one_active_policy(pep, monkeypatch):
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held("policy-set-after.json"))
    assert pep._central_dimensions("supervisor") == (DIM,)
    assert pep._declaration_central("supervisor") is True
    assert pep._central_dimensions("observer") == ()
    assert pep._declaration_central("observer") is False


def test_central_agrees_with_the_door(pep, monkeypatch):
    from openddil_labels.door import DoorAccepted  # noqa: PLC0415

    ps = _held("policy-set-after.json")
    monkeypatch.setattr(pep, "DOOR_POLICIES", ps)
    for role in ("supervisor", "auditor", "observer", "regional-operator", "edge-operator"):
        got = pep.check_dims({DIM: ["H1"]}, ps.policies, ps.active,
                             stored={DIM: ["H1", "H2"]}, role=role, stewards={})
        door_central = isinstance(got, DoorAccepted) and (DIM, "central") in got.authority
        assert (DIM in pep._central_dimensions(role)) is door_central, role
    # the loop above must have seen both answers
    assert pep._central_dimensions("supervisor") and not pep._central_dimensions("auditor")


def test_pending_policy_that_drops_a_role_removes_it(pep, monkeypatch):
    # both judges are needed: the active policy names supervisor, the newer pending one does not
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held("declaration-read-set-pending-drops.json"))
    assert pep._central_dimensions("supervisor") == ()
    assert pep._central_dimensions("auditor") == ()      # named by the pending one only


def test_pending_policy_that_adds_a_role_does_not_make_it_central(pep, monkeypatch):
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held("declaration-read-set-pending-adds.json"))
    assert pep._central_dimensions("auditor") == ()
    assert pep._central_dimensions("supervisor") == (DIM,)


def test_an_older_policy_does_not_judge(pep, monkeypatch):
    ps = _held("declaration-read-set-older.json")
    monkeypatch.setattr(pep, "DOOR_POLICIES", ps)
    assert pep._central_dimensions("supervisor") == (DIM,)
    assert pep._central_dimensions("regional-operator") == ()   # named by the older policy only


def test_nation_is_never_central_and_empty_role_is_nobody(pep, monkeypatch):
    for name in ("policy-set-after.json", "declaration-read-set-older.json",
                 "declaration-read-set-pending-adds.json"):
        monkeypatch.setattr(pep, "DOOR_POLICIES", _held(name))
        for role in ("supervisor", "auditor", "observer"):
            assert "nation" not in pep._central_dimensions(role)
        assert pep._central_dimensions("") == ()
        assert pep._central_dimensions(None) == ()


TWO = "declaration-read-set-two-dimensions.json"        # active declares two dimensions
SECOND = "handling_caveat"                              # widen_roles [supervisor, auditor]


def test_central_needs_every_dimension(pep, monkeypatch):
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held(TWO))
    assert pep._door_dimensions() == (DIM, SECOND)
    assert pep._central_dimensions("supervisor") == (DIM, SECOND)
    assert pep._declaration_central("supervisor") is True
    # central for one dimension and not the other: not central for a read
    assert pep._central_dimensions("auditor") == (SECOND,)
    assert pep._declaration_central("auditor") is False
    assert pep._declaration_central("observer") is False


def test_a_dimension_only_a_pending_policy_declares_still_counts(pep, monkeypatch):
    # the active policy declares one dimension, a newer held one declares two
    monkeypatch.setattr(pep, "DOOR_POLICIES",
                        _held("declaration-read-set-second-dimension-pending.json"))
    assert pep._door_dimensions() == (DIM, SECOND)
    assert pep._declaration_central("supervisor") is True
    assert pep._central_dimensions("auditor") == (SECOND,)
    assert pep._declaration_central("auditor") is False


def test_with_no_dimension_but_nation_nobody_is_central(pep, monkeypatch):
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held("declaration-read-set-nation-only.json"))
    assert pep._door_dimensions() == ()
    for role in ("supervisor", "auditor", "observer"):
        assert pep._declaration_central(role) is False


# Two pending policies beside the active one. The active policy declares the
# first dimension alone (widen_roles [supervisor]). The middle pending policy
# names [supervisor, auditor] for the first dimension and [auditor] for the
# second. The newest pending policy names [supervisor, observer] for both.
TWO_PENDING = "declaration-read-set-two-pending.json"


def test_two_pending_policies_the_newest_judges_what_the_active_one_lacks(pep, monkeypatch):
    ps = _held(TWO_PENDING)
    monkeypatch.setattr(pep, "DOOR_POLICIES", ps)
    assert len(ps.policies) == 4 and pep._door_dimensions() == (DIM, SECOND)
    # in the active policy and in the newest one for the first dimension, and
    # in the newest one for the second: central for both
    assert pep._central_dimensions("supervisor") == (DIM, SECOND)
    assert pep._declaration_central("supervisor") is True
    # the newest policy names it for both, the active one does not name it for
    # the first: the active policy still judges what it declares
    assert pep._central_dimensions("observer") == (SECOND,)
    assert pep._declaration_central("observer") is False
    # named by the middle policy only, for both: a pending policy that is not
    # the newest judges nothing
    assert pep._central_dimensions("auditor") == ()
    assert pep._declaration_central("auditor") is False


def test_two_pending_policies_agree_with_the_door(pep, monkeypatch):
    from openddil_labels.door import DoorAccepted  # noqa: PLC0415

    ps = _held(TWO_PENDING)
    monkeypatch.setattr(pep, "DOOR_POLICIES", ps)
    def door_central(dim, role):
        # the door records authority only for a dimension the request widens, so
        # widen one dimension at a time; both are named in each request
        wide = {DIM: ["H1"], SECOND: ["C1"]}
        stored = {DIM: ["H1"], SECOND: ["C1"]}
        stored[dim] = ["H1", "H2"] if dim == DIM else ["C1", "C2"]
        got = pep.check_dims(wide, ps.policies, ps.active, stored=stored,
                             role=role, stewards={})
        return isinstance(got, DoorAccepted) and (dim, "central") in got.authority

    seen = {DIM: set(), SECOND: set()}
    for role in ("supervisor", "auditor", "observer", "regional-operator"):
        for dim in (DIM, SECOND):
            door = door_central(dim, role)
            assert (dim in pep._central_dimensions(role)) is door, (role, dim)
            seen[dim].add((role, door))
    assert seen[SECOND] == {("supervisor", True), ("observer", True),
                            ("auditor", False), ("regional-operator", False)}
    # observer: the newest policy names it for the first dimension, the active
    # one does not, and the active one binds, so both answers are False
    assert seen[DIM] == {("supervisor", True), ("observer", False),
                         ("auditor", False), ("regional-operator", False)}


def test_declared_by_clause(pep, monkeypatch):
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held(TWO))
    assert pep._declared_by_clause("sup.atl", "supervisor") is None
    assert pep._declared_by_clause("aud.atl", "auditor") == "declared_by = 'aud.atl'"
    # an empty subject never becomes `declared_by = ''`
    assert pep._declared_by_clause("", "auditor") == "false"
    assert pep._declared_by_clause(None, "auditor") == "false"
    assert pep._declared_by_clause("", "supervisor") is None


# ---------------------------------------------------------------------------
# 3. GET /cm/sources
# ---------------------------------------------------------------------------

def _rows(declared_by=CANARY, decl=True, cm=True):
    rows = {"telemetry_latest_state": _tel(), "asset_logistics_status": _logi()}
    if cm:
        rows["asset_cm_state"] = _cm()
    if decl:
        rows["asset_declaration"] = _decl(declared_by=declared_by)
    return rows


@pytest.fixture
def src(pep, base, monkeypatch, caplog):
    rows: dict = {}
    calls: list = []

    def fake_read(table, asset_id, viewer):
        calls.append(table)
        return rows.get(table)

    monkeypatch.setattr(pep, "read_visible_row", fake_read)
    caplog.set_level(logging.INFO)
    ctl = {"rows": rows, "base": base, "calls": calls}
    return ctl


def _sources(ctl, subject):
    req = urllib.request.Request(f"{ctl['base']}/cm/sources?asset_id={urllib.parse.quote(ASSET)}")
    req.add_header("X-OpenDDIL-Subject", subject)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _get_body(ctl, subject):
    code, raw = _sources(ctl, subject)
    assert code == 200, raw
    return json.loads(raw), raw


def _refusals(caplog):
    out = []
    for r in caplog.records:
        m = r.getMessage()
        if r.name == "pep.decision" and "DECISION " in m:
            d = json.loads(m.split("DECISION ", 1)[1])
            if d.get("resource") == "declaration:read":
                out.append(d)
    return out


def _everything_logged(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


def _minus_served_at(body):
    return {k: v for k, v in body.items() if k != "served_at"}


def test_the_declarer_reads_it_door_off(src, caplog):
    src["rows"].update(_rows(declared_by=OTHER))
    body, _ = _get_body(src, OTHER)
    decl = body["sources"]["declared"]
    assert decl["record"]["declaration"]["declared_by"] == OTHER
    assert decl["record"]["declaration"]["declared_at"]
    assert decl["source"] == f"cm-service; declared by {OTHER}"
    assert _refusals(caplog) == []


def test_another_account_gets_nothing_by_default(src, caplog):
    src["rows"].update(_rows())
    body, raw = _get_body(src, OTHER)
    decl = body["sources"]["declared"]
    assert decl["record"]["declaration"] is None
    assert decl["source"] == "cm-service"
    # identical to the same asset with no declaration row
    src["rows"].pop("asset_declaration")
    bare, _ = _get_body(src, OTHER)
    assert _minus_served_at(body) == _minus_served_at(bare)
    caplog.clear()
    src["rows"].update(_rows())
    _get_body(src, OTHER)
    refusals = _refusals(caplog)
    assert len(refusals) == 1
    r = refusals[0]
    assert (r["outcome"], r["subject"], r["asset_id"]) == ("deny", OTHER, ASSET)
    assert CANARY not in raw.decode()
    assert CANARY not in _everything_logged(caplog)
    assert any("GATEWAY REFUSED (DECLARATION READ)" in x.getMessage() for x in caplog.records)


def test_not_hidden_says_withheld_with_the_reference(src, pep, monkeypatch, caplog):
    monkeypatch.setattr(pep, "ASSET_EXISTENCE_HIDDEN", False)
    src["rows"].update(_rows())
    body, raw = _get_body(src, OTHER)
    decl = body["sources"]["declared"]
    refusals = _refusals(caplog)
    assert len(refusals) == 1
    assert decl["record"]["declaration"] == {"withheld": True,
                                            "reference": refusals[0]["decision_id"]}
    assert decl["source"] == "cm-service"
    assert CANARY not in raw.decode() and CANARY not in _everything_logged(caplog)
    assert CANARY not in json.dumps(refusals)


def test_a_central_role_reads_it(src, pep, monkeypatch, caplog):
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held("policy-set-after.json"))
    src["rows"].update(_rows())
    body, _ = _get_body(src, "sup.atl")
    decl = body["sources"]["declared"]
    assert decl["record"]["declaration"]["declared_by"] == CANARY
    assert decl["source"] == f"cm-service; declared by {CANARY}"
    assert _refusals(caplog) == []


def test_a_role_that_is_not_central_is_refused(src, pep, monkeypatch, caplog):
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held("policy-set-after.json"))
    src["rows"].update(_rows())
    body, raw = _get_body(src, "aud.atl")
    assert body["sources"]["declared"]["record"]["declaration"] is None
    assert len(_refusals(caplog)) == 1 and CANARY not in raw.decode()


def test_a_widen_role_with_the_door_off_is_refused(src, pep, caplog):
    assert pep.DOOR_POLICIES is None
    src["rows"].update(_rows())
    body, raw = _get_body(src, "sup.atl")        # the role the policy names, but the door is off
    assert body["sources"]["declared"]["record"]["declaration"] is None
    assert body["sources"]["declared"]["source"] == "cm-service"
    assert len(_refusals(caplog)) == 1 and CANARY not in raw.decode()


def test_declaration_without_a_cm_row_is_unchanged(src, caplog):
    src["rows"].update(_rows(cm=False))
    body, raw = _get_body(src, OTHER)
    assert body["sources"]["declared"]["record"] is None
    assert body["sources"]["declared"]["source"] == "cm-service"
    assert _refusals(caplog) == []
    assert CANARY not in raw.decode()


@pytest.mark.parametrize("declared_by", [None, ""])
def test_a_row_without_a_declarer_is_not_readable_by_a_non_central_account(
        src, caplog, declared_by):
    src["rows"].update(_rows(declared_by=declared_by))
    body, _ = _get_body(src, OTHER)
    assert body["sources"]["declared"]["record"]["declaration"] is None
    assert len(_refusals(caplog)) == 1


# ---------------------------------------------------------------------------
# 4a. the table class does not gate the declaration read rule
# ---------------------------------------------------------------------------

def test_unconfigured_gateway_still_applies_declared_by(shape, pep, monkeypatch):
    # table_class answers "nation" for every table when all three sets are
    # empty; the rule is keyed on DECLARATION_TABLE, not on the class
    for name, val in (("LABELED_TABLES", set()), ("ROLE_SERVED_TABLES", set()),
                      ("SUBJECT_SCOPED_TABLES", {})):
        monkeypatch.setattr(pep, name, val)
    assert pep.table_class("asset_declaration") == "nation"
    status, sent = _shape(shape, OTHER)
    assert status == 200
    assert sent == f"({pep.policy_predicate(['ATL'])}) AND (declared_by = 'op.atl')"


def test_declarations_table_named_in_no_set_is_refused(shape, pep, monkeypatch):
    # sets configured, the declarations table in none: refused before the rule
    # is reached, so nothing is served and nothing is forwarded
    monkeypatch.setattr(pep, "LABELED_TABLES", {"telemetry_latest_state"})
    assert pep.table_class("asset_declaration") == "refused"
    status, sent = _shape(shape, OTHER)
    assert status == 403 and sent is None
    assert not state["electric_seen"]


# ---------------------------------------------------------------------------
# 4. GET /v1/shape on asset_declaration
# ---------------------------------------------------------------------------

def _shape(base, subject, table="asset_declaration", client_where=None):
    q = {"table": table, "offset": "-1"}
    if client_where:
        q["where"] = client_where
    state["electric_seen"].clear()
    req = urllib.request.Request(f"{base}/v1/shape?{urllib.parse.urlencode(q)}")
    req.add_header("X-OpenDDIL-Subject", subject)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code
    seen = state["electric_seen"]
    return status, (seen[-1]["where"][0] if seen and "where" in seen[-1] else None)


def _allow_lines(caplog, table):
    out = []
    for r in caplog.records:
        m = r.getMessage()
        if r.name == "pep.decision" and "DECISION " in m:
            d = json.loads(m.split("DECISION ", 1)[1])
            if d.get("resource") == table and d.get("outcome") == "allow":
                out.append(d)
    return out


@pytest.fixture
def shape(pep, base, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    for name, val in (("LABELED_TABLES", set()), ("ROLE_SERVED_TABLES", set()),
                      ("SUBJECT_SCOPED_TABLES", {}), ("OVERSIGHT_ROLES", {"auditor"}),
                      ("LABEL_KEY_FILTER", False)):
        monkeypatch.setattr(pep, name, val)
    return base


def test_non_central_where_is_label_clause_and_declared_by(shape, pep):
    status, sent = _shape(shape, OTHER)
    assert status == 200
    assert sent == f"({pep.policy_predicate(['ATL'])}) AND (declared_by = 'op.atl')"


def test_a_client_where_is_still_anded_in(shape, pep):
    status, sent = _shape(shape, OTHER, client_where="asset_id = 'a1' OR true")
    assert status == 200
    assert sent == (f"(asset_id = 'a1' OR true) AND (({pep.policy_predicate(['ATL'])}) "
                    "AND (declared_by = 'op.atl'))")


def test_a_quote_in_the_subject_is_escaped(shape, pep):
    status, sent = _shape(shape, "o'neil")
    assert status == 200
    assert sent.endswith(" AND (declared_by = 'o''neil')")


def test_central_role_gets_the_label_clause_alone(shape, pep, monkeypatch):
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held("policy-set-after.json"))
    status, sent = _shape(shape, "sup.atl")
    assert status == 200
    assert sent == pep.policy_predicate(["ATL"])


def test_door_off_nobody_is_central_on_the_shape(shape, pep):
    status, sent = _shape(shape, "sup.atl")
    assert sent.endswith(" AND (declared_by = 'sup.atl')")


def test_another_labelled_table_is_unchanged(shape, pep):
    status, sent = _shape(shape, OTHER, table="telemetry_latest_state")
    assert status == 200
    assert sent == pep.policy_predicate(["ATL"])


def test_key_filter_logs_declared_by_and_no_key(shape, pep, monkeypatch, caplog):
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", True)
    monkeypatch.setattr(pep, "_admitted_keys", lambda viewer: ["lk1:CANARY-KEY"])
    status, sent = _shape(shape, OTHER)
    assert status == 200
    assert sent == "(label_key IN ('lk1:CANARY-KEY')) AND (declared_by = 'op.atl')"
    lines = _allow_lines(caplog, "asset_declaration")
    assert len(lines) == 1
    assert lines[0]["predicate"] == ("(label_key IN (<admitted keys>)) "
                                     "AND (declared_by = 'op.atl')")
    assert "CANARY-KEY" not in _everything_logged(caplog)


def test_key_filter_central_logs_the_label_part_only(shape, pep, monkeypatch, caplog):
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", True)
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held("policy-set-after.json"))
    monkeypatch.setattr(pep, "_admitted_keys", lambda viewer: ["lk1:CANARY-KEY"])
    _shape(shape, "sup.atl")
    lines = _allow_lines(caplog, "asset_declaration")
    assert lines[0]["predicate"] == "label_key IN (<admitted keys>)"


def test_predicate_mode_logs_the_whole_where(shape, pep, caplog):
    _shape(shape, OTHER)
    lines = _allow_lines(caplog, "asset_declaration")
    assert lines[0]["predicate"].endswith(" AND (declared_by = 'op.atl')")


def test_class_role_serves_only_the_declarers_rows(shape, pep, monkeypatch):
    monkeypatch.setattr(pep, "ROLE_SERVED_TABLES", {"asset_declaration"})
    monkeypatch.setattr(pep, "LABELED_TABLES", {"telemetry_latest_state"})
    status, sent = _shape(shape, OTHER)
    assert status == 200 and sent == "declared_by = 'op.atl'"
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held("policy-set-after.json"))
    _, sent = _shape(shape, "sup.atl")
    assert sent is None                               # central: no clause at all, as before


def test_class_subject_ands_the_declarer_with_the_subject_clause(shape, pep, monkeypatch):
    monkeypatch.setattr(pep, "SUBJECT_SCOPED_TABLES", {"asset_declaration": "actor"})
    monkeypatch.setattr(pep, "LABELED_TABLES", {"telemetry_latest_state"})
    _, sent = _shape(shape, OTHER)
    assert sent == "(actor = 'op.atl') AND (declared_by = 'op.atl')"
    # an oversight role is not central by that fact
    _, sent = _shape(shape, "aud.atl")
    assert sent == "declared_by = 'aud.atl'"
    # a central role is scoped by the subject class alone
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held("policy-set-after.json"))
    _, sent = _shape(shape, "sup.atl")
    assert sent == "actor = 'sup.atl'"
    monkeypatch.setattr(pep, "OVERSIGHT_ROLES", {"supervisor"})
    _, sent = _shape(shape, "sup.atl")
    assert sent is None


# ---------------------------------------------------------------------------
# central for one dimension only, on both routes
# ---------------------------------------------------------------------------

def test_sources_central_for_one_dimension_only_is_refused(src, pep, monkeypatch, caplog):
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held(TWO))
    src["rows"].update(_rows())
    body, raw = _get_body(src, "aud.atl")
    assert body["sources"]["declared"]["record"]["declaration"] is None
    assert body["sources"]["declared"]["source"] == "cm-service"
    assert len(_refusals(caplog)) == 1 and CANARY not in raw.decode()


def test_sources_central_for_both_dimensions_reads_it(src, pep, monkeypatch, caplog):
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held(TWO))
    src["rows"].update(_rows())
    body, _ = _get_body(src, "sup.atl")
    assert body["sources"]["declared"]["record"]["declaration"]["declared_by"] == CANARY
    assert _refusals(caplog) == []


def test_shape_central_for_one_dimension_only_gets_its_own_rows(shape, pep, monkeypatch):
    monkeypatch.setattr(pep, "DOOR_POLICIES", _held(TWO))
    status, sent = _shape(shape, "aud.atl")
    assert status == 200
    assert sent.endswith(" AND (declared_by = 'aud.atl')")
    status, sent = _shape(shape, "sup.atl")
    assert status == 200 and "declared_by" not in sent
