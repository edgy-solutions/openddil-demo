"""C-4: /egress/decisions and /egress/cases under the key rule.

With OPENDDIL_LABEL_KEY_FILTER on, both routes admit a record iff its
label_key is in the viewer's admitted set. With it off they keep the nation
rule. The H1 fixture is test_pep_label_dims.py's: an ATL asset held by H1,
a viewer with no holder (`atl_no_holder`) and one with it (`atl_h1`).
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import egress_view
from test_pep_label_dims import (  # noqa: F401 -- fixtures
    H1_KEY, REL_KEY, SUBJECT, env, rig,
)

pane_state: dict = {}


class FakePane(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802
        body = pane_state["cases"] if self.path.startswith("/cases") else pane_state["decisions"]
        out = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture
def pane(env, monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakePane)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(env, "EGRESS_PANE", f"http://127.0.0.1:{srv.server_port}")
    pane_state.clear()
    pane_state["decisions"] = {
        "destination": "system:x", "policy_version": "p1", "corpus_version": "c1",
        "admitted": 3, "refused": 0,
        "records": [
            {"asset_id": "keyed-h1", "originator_nation": "ATL", "releasable_to": [],
             "allowed": True, "reason": None, "decision_id": "d1", "label_key": H1_KEY},
            {"asset_id": "keyed-rel", "originator_nation": "ATL", "releasable_to": [],
             "allowed": False, "reason": "x", "decision_id": "d2", "label_key": REL_KEY},
            {"asset_id": "nokey", "originator_nation": "ATL", "releasable_to": [],
             "allowed": True, "reason": None, "decision_id": "d3", "label_key": None},
        ]}
    pane_state["cases"] = {"cases": []}
    yield env
    srv.shutdown()


def _get(url, subject):
    req = urllib.request.Request(url)
    req.add_header("X-OpenDDIL-Subject", SUBJECT[subject])
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _dec(base, subject):
    return _get(f"{base}/egress/decisions?destination=system%3Ax", subject)


def _ids(body):
    return [r["asset_id"] for r in body["records"]]


def _logged(env, monkeypatch):
    out: list[dict] = []
    real = env.record_decision
    monkeypatch.setattr(env, "record_decision", lambda **f: (out.append(f), real(**f))[1])
    return out


from test_pep_label_dims import state as dims_state  # noqa: E402


# ---- /egress/decisions ------------------------------------------------------
def test_decisions_switch_on_the_key_rule_decides(pane, monkeypatch):
    base = dims_state["base"]
    code, body = _dec(base, "atl_h1")
    assert code == 200 and _ids(body) == ["keyed-h1", "keyed-rel"]
    assert (body["admitted"], body["refused"]) == (1, 1)
    code, body = _dec(base, "atl_no_holder")
    assert code == 200
    assert "keyed-h1" not in _ids(body)
    assert body["withheld"] == 1
    assert "viewer_nations" not in body


def test_decisions_h1_is_shown_to_the_holder_and_hidden_from_the_other(pane):
    base = dims_state["base"]
    _, held = _dec(base, "atl_h1")
    _, plain = _dec(base, "atl_no_holder")
    assert "keyed-h1" in _ids(held)
    assert "keyed-h1" not in _ids(plain)
    assert held["withheld"] == 1 and plain["withheld"] == 1


def test_decisions_no_response_record_carries_label_key(pane, monkeypatch):
    base = dims_state["base"]
    for subject in ("atl_h1", "atl_no_holder"):
        _, body = _dec(base, subject)
        assert all("label_key" not in r for r in body["records"])
    monkeypatch.setattr(pane, "LABEL_KEY_FILTER", False)
    _, body = _dec(base, "atl_h1")
    assert body["records"] and all("label_key" not in r for r in body["records"])


def test_decisions_switch_off_the_nation_rule_shows_h1_to_both(pane, monkeypatch):
    base = dims_state["base"]
    monkeypatch.setattr(pane, "LABEL_KEY_FILTER", False)
    for subject in ("atl_h1", "atl_no_holder"):
        _, body = _dec(base, subject)
        assert _ids(body) == ["keyed-h1", "keyed-rel", "nokey"]
        assert "keyed-h1" in _ids(body)
        assert body["viewer_nations"] == ["ATL"]


def test_decisions_switch_off_answer_is_what_filter_decisions_gives(pane, monkeypatch):
    base = dims_state["base"]
    monkeypatch.setattr(pane, "LABEL_KEY_FILTER", False)
    sent = json.loads(json.dumps(pane_state["decisions"]))
    for r in sent["records"]:
        r.pop("label_key")
    want = egress_view.filter_decisions(sent, ["ATL"])
    _, body = _dec(base, "atl_h1")
    assert body == want


def test_decision_line_carries_a_key_count_and_no_key_text(pane, monkeypatch):
    base = dims_state["base"]
    logged = _logged(pane, monkeypatch)
    _dec(base, "atl_h1")
    line = [f for f in logged if "shown" in f][-1]
    assert isinstance(line["admitted_keys"], int)
    assert H1_KEY not in json.dumps(line, default=str)
    assert REL_KEY not in json.dumps(line, default=str)


# ---- /egress/cases ----------------------------------------------------------
def _asset_rows(key):
    return [{"asset_id": "asset-a", "edge_id": None, "region_id": None,
             "originator_nation": "ATL", "releasable_to": "{}", "label_key": key}]


CASE = {"route": "r", "case_id": "c1", "episode_id": "e1", "event_id": "ev",
        "asset_id": "asset-a", "component": "k", "fault_code": "F",
        "delivered_at": "2026-11-01T10:00:00+00:00",
        "disposition_state": "decided", "disposition": {"kind": "k"}}


def _cases(base, subject):
    return _get(f"{base}/egress/cases?asset_id=asset-a", subject)


def test_cases_asset_with_the_h1_key_shows_to_the_holder_only(pane, monkeypatch):
    base = dims_state["base"]
    monkeypatch.setattr(pane, "_reports_rows", lambda t: _asset_rows(H1_KEY))
    pane_state["cases"] = {"cases": [dict(CASE)]}
    code, held = _cases(base, "atl_h1")
    assert code == 200 and [c["case_id"] for c in held["cases"]] == ["c1"]
    code, plain = _cases(base, "atl_no_holder")
    assert code == 200 and plain == {"cases": []}


def test_cases_unlabelled_asset_shows_to_nobody(pane, monkeypatch):
    base = dims_state["base"]
    monkeypatch.setattr(pane, "_reports_rows", lambda t: _asset_rows(None))
    pane_state["cases"] = {"cases": [dict(CASE)]}
    for subject in ("atl_h1", "atl_no_holder"):
        assert _cases(base, subject)[1] == {"cases": []}


def test_cases_action_key_outside_the_admitted_set_reads_withheld(pane, monkeypatch):
    base = dims_state["base"]
    monkeypatch.setattr(pane, "_reports_rows", lambda t: _asset_rows(REL_KEY))
    pane_state["cases"] = {"cases": [
        {**CASE, "case_id": "c-h1", "action_labels": {"originator_nation": "ATL",
                                                       "label_key": H1_KEY}},
        {**CASE, "case_id": "c-rel", "action_labels": {"originator_nation": "ATL",
                                                        "label_key": REL_KEY}},
        {**CASE, "case_id": "c-none", "action_labels": {"originator_nation": "ATL",
                                                         "label_key": None}},
    ]}
    logged = _logged(pane, monkeypatch)
    code, body = _cases(base, "atl_no_holder")
    assert code == 200
    by = {c["case_id"]: c for c in body["cases"]}
    assert by["c-h1"]["disposition_state"] == "withheld" and by["c-h1"]["disposition"] is None
    assert by["c-none"]["disposition_state"] == "withheld"
    assert by["c-rel"]["disposition_state"] == "decided"
    assert all("action_labels" not in c and "label_key" not in c for c in body["cases"])
    line = [f for f in logged if "withheld" in f][-1]
    assert line["withheld"] == 2 and isinstance(line["admitted_keys"], int)
    assert H1_KEY not in json.dumps(line, default=str)


def test_cases_switch_off_keeps_the_nation_rule(pane, monkeypatch):
    base = dims_state["base"]
    monkeypatch.setattr(pane, "LABEL_KEY_FILTER", False)
    rows = [{"asset_id": "asset-a", "edge_id": None, "region_id": None,
             "originator_nation": "ATL", "releasable_to": "{}", "label_key": H1_KEY}]
    monkeypatch.setattr(pane, "_reports_rows", lambda t: rows)
    pane_state["cases"] = {"cases": [{**CASE, "action_labels": {"originator_nation": "BDR",
                                                                 "releasable_to": []}}]}
    logged = _logged(pane, monkeypatch)
    code, body = _cases(base, "atl_no_holder")
    assert code == 200 and body["cases"][0]["disposition_state"] == "withheld"
    assert all("admitted_keys" not in f for f in logged)
    pane_state["cases"] = {"cases": [{**CASE, "action_labels": {"originator_nation": "ATL",
                                                                 "releasable_to": []}}]}
    assert _cases(base, "atl_no_holder")[1]["cases"][0]["disposition_state"] == "decided"


def test_cases_empty_string_asset_key_shows_to_nobody(pane, monkeypatch):
    base = dims_state["base"]
    monkeypatch.setattr(pane, "_reports_rows", lambda t: _asset_rows(""))
    pane_state["cases"] = {"cases": [dict(CASE)]}
    for subject in ("atl_h1", "atl_no_holder"):
        assert _cases(base, subject) == (200, {"cases": []})


def test_cases_empty_string_action_key_reads_withheld(pane, monkeypatch):
    base = dims_state["base"]
    monkeypatch.setattr(pane, "_reports_rows", lambda t: _asset_rows(H1_KEY))
    pane_state["cases"] = {"cases": [
        {**CASE, "case_id": "c-empty", "action_labels": {"originator_nation": "ATL",
                                                          "label_key": ""}},
        {**CASE, "case_id": "c-h1", "action_labels": {"originator_nation": "ATL",
                                                       "label_key": H1_KEY}},
    ]}
    code, body = _cases(base, "atl_h1")
    assert code == 200
    by = {c["case_id"]: c for c in body["cases"]}
    assert by["c-empty"]["disposition_state"] == "withheld" and by["c-empty"]["disposition"] is None
    assert by["c-h1"]["disposition_state"] == "decided"


def test_cases_mixed_rows_one_admitted_key_makes_the_asset_visible(pane, monkeypatch):
    base = dims_state["base"]
    rows = _asset_rows(None) + _asset_rows("") + _asset_rows(H1_KEY)
    monkeypatch.setattr(pane, "_reports_rows", lambda t: rows)
    pane_state["cases"] = {"cases": [dict(CASE)]}
    code, held = _cases(base, "atl_h1")
    assert code == 200 and [c["case_id"] for c in held["cases"]] == ["c1"]
    assert _cases(base, "atl_no_holder") == (200, {"cases": []})


def test_cases_mixed_rows_without_an_admitted_key_hide_the_asset(pane, monkeypatch):
    base = dims_state["base"]
    rows = _asset_rows(None) + _asset_rows("") + _asset_rows("k-not-admitted")
    monkeypatch.setattr(pane, "_reports_rows", lambda t: rows)
    pane_state["cases"] = {"cases": [dict(CASE)]}
    for subject in ("atl_h1", "atl_no_holder"):
        assert _cases(base, subject) == (200, {"cases": []})


def test_cases_a_keyed_row_of_another_asset_does_not_show_this_one(pane, monkeypatch):
    base = dims_state["base"]
    rows = _asset_rows(None) + [{**_asset_rows(H1_KEY)[0], "asset_id": "asset-b"}]
    monkeypatch.setattr(pane, "_reports_rows", lambda t: rows)
    pane_state["cases"] = {"cases": [dict(CASE)]}
    assert _cases(base, "atl_h1") == (200, {"cases": []})


# ---- egress_view.filter_decisions_by_key -----------------------------------
def _rec(key, allowed=True, **kw):
    r = {"asset_id": "a", "allowed": allowed, "originator_nation": "ATL"}
    if key != "absent":
        r["label_key"] = key
    return {**r, **kw}


def test_by_key_four_record_cases():
    payload = {"destination": "d", "policy_version": "p", "corpus_version": "c",
               "fleet_summary": {"x": 1},
               "records": [_rec("k1"), _rec("k2", allowed=False), _rec(None), _rec(""),
                           _rec(7), _rec("absent")]}
    out = egress_view.filter_decisions_by_key(payload, {"k1"})
    assert [r["allowed"] for r in out["records"]] == [True]
    assert all("label_key" not in r for r in out["records"])
    assert out["withheld"] == 4
    assert (out["admitted"], out["refused"]) == (1, 0)
    assert "viewer_nations" not in out and "fleet_summary" not in out
    assert out["destination"] == "d"
    # the input is not changed
    assert payload["records"][0]["label_key"] == "k1"


def test_by_key_recomputes_admitted_and_refused_over_shown():
    payload = {"records": [_rec("k1"), _rec("k1", allowed=False), _rec("k2")]}
    out = egress_view.filter_decisions_by_key(payload, {"k1"})
    assert (out["admitted"], out["refused"], out["withheld"]) == (1, 1, 0)


@pytest.mark.parametrize("bad", [None, [], {"records": None}, {"records": ["x"]},
                                 {"records": [_rec("k1"), 3]}, {}])
def test_by_key_malformed_input_raises(bad):
    with pytest.raises(ValueError):
        egress_view.filter_decisions_by_key(bad, {"k1"})
