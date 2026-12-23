"""The declaration door for dims: POST /arrivals/declare with `dims` and POST /arrivals/amend-dims.

Reuses test_pep_arrivals.py's real local Topaz and intake servers and its Electric stub
(`pep._follow_shape`), and adds a stub of the amend route's own read of `asset_declaration`
that honours the viewer's row filter, as a leaky store would not. Everything here is
synthetic: invented nations ATL and BDR, invented ids, canary strings for what must never be
logged or echoed.
"""
from __future__ import annotations

import datetime
import json
import logging
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import test_pep_arrivals as base
from test_pep_arrivals import (  # noqa: F401 -- fixtures and helpers
    ENT, GOOD, OBSERVED, _declare, _intake_calls, _req, _set_rows, env, pep_url, state)

DATA = Path(__file__).resolve().parent / "testdata"
AFTER, BEFORE = DATA / "policy-set-after.json", DATA / "policy-set-before.json"
POLICY_ID = json.loads((DATA / "policy-first-dimension.json").read_text())["policy"]["id"]
INTAKE_PATH = "/asset-declarations"
CANARY = "CANARY-5C21-VALUE"
H = "data_rights_holder"

STORED = {
    "asset_id": "dis:1:1:7", "edge_id": "edge-a", "serial": "SN-1", "unit": "u1",
    "originator_nation": "ATL", "releasable_to": "{BDR}", "baseline_id": "SENTRY-B1",
    "region_id": "reg-1", "owning_tier": "tier-s", "declared_by": "op-atl",
    "source": "declare", "declared_under": POLICY_ID,
    "dims": json.dumps({H: ["H1"]}), "declared_at": "2026-12-01 10:00:00+00",
}


def _amend_shape(table, where, columns, default_key):
    """The amend read: the stored rows that match the asset and the edge, and, only when the
    where text carries the real row filter of the viewer, the rows that viewer may see."""
    if table == "asset_declaration" and "asset_id = " in where and "edge_id = " in where:
        state["shape_reads"].append((table, where, columns))
        if state.get("electric_down"):
            raise state["electric_down"]
        lit = state["pep"]._sql_str
        rows = [r for r in state["decl_rows"] if "asset_id = " + lit(r["asset_id"]) + " AND" in where
                and "edge_id = " + lit(r["edge_id"]) + ")" in where]
        m = re.search(r"originator_nation IN \(([^)]*)\)", where)
        nations = re.findall(r"'([^']*)'", m.group(1)) if m else []
        pep = state["pep"]
        if where.endswith("false"):
            rows = []
        elif m and pep.policy_predicate(nations) in where:
            rows = [r for r in rows if pep.egress_view.is_visible(
                {"originator_nation": r.get("originator_nation"),
                 "releasable_to": pep._pg_array(r.get("releasable_to"))}, nations)]
        return [dict(r) for r in rows]
    return base._fake_shape(table, where, columns, default_key)


@pytest.fixture
def door(env, pep_url, monkeypatch):
    pep = env[0]
    state.update(pep=pep, decl_rows=[dict(STORED)])
    monkeypatch.setattr(pep, "ARRIVALS_DIMS", True)
    monkeypatch.setattr(pep, "DOOR_POLICIES", pep._load_label_policy_set(str(AFTER)))
    monkeypatch.setattr(pep, "_follow_shape", _amend_shape)
    monkeypatch.setattr(pep, "_amend_pending", {})
    monkeypatch.setitem(ENT, "op-reg", (["ATL"], "regional-operator"))
    return pep_url


def _amend(url, subject="op-atl", **over):
    body = {"asset_id": "dis:1:1:7", "edge_id": "edge-a", "dims": {H: ["H1", "H2"]},
            "reason": "holder added", **over}
    body = {k: v for k, v in body.items() if v is not ...}
    return _req(url + "/arrivals/amend-dims", subject, body)


def _declare_dims(url, subject="op-atl", dims=None, **over):
    return _declare(url, subject, dims={H: ["H1"]} if dims is None else dims, **over)


def _caught_up(pep, posted):
    """The store now shows what the intake was sent."""
    row = state["decl_rows"][0]
    row["dims"] = json.dumps(posted["dims"])
    row["declared_at"] = posted["declared_at"].replace("T", " ").replace("Z", "+00")


# --- switch off: everything answers as today ---------------------------------
def test_off_declare_with_dims_is_an_unknown_field(pep_url):
    status, out = _declare(pep_url, "op-atl", dims={H: ["H1"]})
    assert status == 400 and out["cause"] == "unknown field: dims"
    assert not _intake_calls(INTAKE_PATH)


def test_declared_under_is_always_an_unknown_field(door):
    status, out = _declare(door, "op-atl", dims={H: ["H1"]}, declared_under="x")
    assert status == 400 and out["cause"] == "unknown field: declared_under"


def test_off_amend_dims_is_an_unknown_post_route(pep_url):
    got = _req(pep_url + "/arrivals/amend-dims", "op-atl", {"asset_id": "x"})
    ref = _req(pep_url + "/arrivals/no-such-route", "op-atl", {"asset_id": "x"})
    strip = lambda o: {k: v for k, v in o.items() if k != "reference"}  # noqa: E731
    assert got[0] == ref[0] == 404 and strip(got[1]) == strip(ref[1])
    assert not _intake_calls(INTAKE_PATH)


def test_off_the_posted_record_has_no_new_member(pep_url, env):
    assert _declare(pep_url, "op-atl")[0] == 201
    [rec] = _intake_calls(INTAKE_PATH)
    assert set(rec) == {"asset_id", "serial", "unit", "originator_nation", "releasable_to",
                        "baseline_id", "declared_by", "declared_at", "source", "edge_id",
                        "region_id", "owning_tier"}
    assert env[0].DOOR_POLICIES is None and env[0].ARRIVALS_DIMS is False


# --- declare with dims --------------------------------------------------------
def test_declare_with_dims_under_the_active_policy(door):
    status, out = _declare_dims(door)
    assert status == 201, out
    [rec] = _intake_calls(INTAKE_PATH)
    assert rec["dims"] == {H: ["H1"]} and rec["declared_under"] == POLICY_ID
    assert out["declared"] == rec
    assert rec["source"] == "declare" and rec["owning_tier"] == "tier-x"


def test_declare_dims_are_stored_sorted(door):
    assert _declare_dims(door, dims={H: ["H2", "H1"]})[0] == 201
    assert _intake_calls(INTAKE_PATH)[0]["dims"] == {H: ["H1", "H2"]}


def test_declare_without_dims_is_unchanged_under_a_nation_only_active_policy(door, monkeypatch):
    pep = state["pep"]
    monkeypatch.setattr(pep, "DOOR_POLICIES", pep._load_label_policy_set(str(BEFORE)))
    assert _declare(door, "op-atl")[0] == 201
    [rec] = _intake_calls(INTAKE_PATH)
    assert "dims" not in rec and "declared_under" not in rec


def test_declare_without_dims_is_refused_when_the_active_policy_declares_one(door):
    status, out = _declare(door, "op-atl")
    assert status == 400 and out["cause"] == f"dimension_missing: {H}"
    assert not _intake_calls(INTAKE_PATH)


@pytest.mark.parametrize("subject", ["op-atl", "sup"])
def test_a_second_declare_before_the_store_shows_the_first_is_refused(door, subject):
    assert _declare_dims(door, dims={H: ["H1"]})[0] == 201
    status, out = _declare_dims(door, subject, dims={H: ["H2"]})
    assert status == 404 and out["cause"] == "asset is not awaiting declaration at this edge"
    assert len(_intake_calls(INTAKE_PATH)) == 1


def test_a_failed_declare_does_not_block_the_next(door):
    state["status"][INTAKE_PATH] = 500
    assert _declare_dims(door)[0] == 502
    state["status"].clear()
    assert _declare_dims(door)[0] == 201


def test_off_a_second_declare_answers_as_today(pep_url, env):
    assert _declare(pep_url, "op-atl")[0] == 201
    assert _declare(pep_url, "op-atl")[0] == 201
    assert env[0]._amend_pending == {}


def test_declare_decision_line_names_policy_dimensions_and_widened(door, caplog):
    with caplog.at_level(logging.INFO):
        assert _declare_dims(door, "sup", dims={H: []})[0] == 201
    lines = [r.getMessage() for r in caplog.records if "DECISION" in r.getMessage()]
    assert any(f"declared_under={POLICY_ID} dims={H} widened={H}" in m for m in lines), lines
    caplog.clear()
    state["pep"]._amend_pending.clear()
    with caplog.at_level(logging.INFO):
        assert _declare_dims(door, "op-atl")[0] == 201
    lines = [r.getMessage() for r in caplog.records if "DECISION" in r.getMessage()]
    assert any(f"dims={H} widened=-" in m for m in lines), lines


@pytest.mark.parametrize("dims,status,cause", [
    ({H: "H1"}, 400, "dims_malformed"),
    ({H: [1]}, 400, "dims_malformed"),
    ({H: ["ZZ"]}, 400, f"value_out_of_vocabulary: {H}"),
    ({}, 400, f"dimension_missing: {H}"),
    ({H: ["H1"], "nation": ["ATL"]}, 400, "dimension_undeclared: nation"),
    ({H: ["H1"], CANARY: ["x"]}, 400, "dimension_undeclared"),
    ({H: []}, 403, f"role_not_named_for_dimension: {H}"),
])
def test_declare_door_refusals(door, dims, status, cause):
    got, out = _declare_dims(door, dims=dims)
    assert (got, out["cause"]) == (status, cause), out
    assert CANARY not in json.dumps(out)
    assert not _intake_calls(INTAKE_PATH)


@pytest.mark.parametrize("subject", ["op-atl", "op-reg", "sup"])
def test_any_declaring_role_adds_a_holder(door, subject):
    assert _declare_dims(door, subject)[0] == 201
    _caught_up(state["pep"], _intake_calls(INTAKE_PATH)[0])
    assert _amend(door, subject)[0] == 201


@pytest.mark.parametrize("role_ok", [("op-atl", 403), ("op-reg", 403), ("sup", 201)])
def test_empty_list_needs_the_named_role_at_declare(door, role_ok):
    subject, want = role_ok
    assert _declare_dims(door, subject, dims={H: []})[0] == want


@pytest.mark.parametrize("role_ok", [("op-atl", 403), ("sup", 201)])
def test_empty_list_needs_the_named_role_at_amend(door, role_ok):
    subject, want = role_ok
    assert _amend(door, subject, dims={H: []})[0] == want


@pytest.mark.parametrize("role_ok", [("op-atl", 403), ("sup", 201)])
def test_dropping_a_holder_needs_the_named_role_at_amend(door, role_ok):
    state["decl_rows"][0]["dims"] = json.dumps({H: ["H1", "H2"]})
    subject, want = role_ok
    assert _amend(door, subject, dims={H: ["H2"]})[0] == want


@pytest.mark.parametrize("role_ok", [("op-atl", 403), ("sup", 201)])
def test_removal_needs_the_named_role_at_amend(door, monkeypatch, role_ok):
    pep = state["pep"]
    monkeypatch.setattr(pep, "DOOR_POLICIES", pep._load_label_policy_set(str(BEFORE)))
    subject, want = role_ok
    status, out = _amend(door, subject, dims={})
    assert status == want, out
    if want == 403:
        assert out["cause"] == f"role_not_named_for_dimension: {H}"
    else:
        assert _intake_calls(INTAKE_PATH)[0]["dims"] == {}


# --- amend: reads, answers, the record sent ----------------------------------
def test_amend_sends_the_whole_stored_record_with_the_new_dims(door):
    before = datetime.datetime.now(datetime.timezone.utc)
    status, out = _amend(door)
    assert status == 201, out
    [rec] = _intake_calls(INTAKE_PATH)
    assert {k: rec[k] for k in ("asset_id", "serial", "unit", "originator_nation",
                                "releasable_to", "baseline_id", "edge_id", "region_id",
                                "owning_tier")} == {
        "asset_id": "dis:1:1:7", "serial": "SN-1", "unit": "u1", "originator_nation": "ATL",
        "releasable_to": ["BDR"], "baseline_id": "SENTRY-B1", "edge_id": "edge-a",
        "region_id": "reg-1", "owning_tier": "tier-s"}
    assert rec["dims"] == {H: ["H1", "H2"]} and rec["declared_under"] == POLICY_ID
    assert rec["declared_by"] == "op-atl" and rec["source"] == "amend-dims"
    assert rec["reason"] == "holder added"
    assert set(rec) == {"asset_id", "serial", "unit", "originator_nation", "releasable_to",
                        "baseline_id", "edge_id", "region_id", "owning_tier", "dims",
                        "declared_under", "declared_by", "declared_at", "source", "reason"}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", rec["declared_at"])
    sent = datetime.datetime.strptime(rec["declared_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(
        tzinfo=datetime.timezone.utc)
    assert before <= sent
    assert out["amended"] == {"asset_id": "dis:1:1:7", "declared_at": rec["declared_at"],
                              "declared_under": POLICY_ID, "dimensions": [H]}
    assert out["reference"] and set(out) == {"amended", "reference"}
    assert _intake_calls("/cm-events") == []


def test_amend_reads_through_the_viewers_own_row_filter(door):
    assert _amend(door)[0] == 201
    [(table, where, cols)] = [r for r in state["shape_reads"] if r[0] == "asset_declaration"
                              and "edge_id = " in r[1] and "asset_id = " in r[1]]
    assert "asset_id = 'dis:1:1:7' AND edge_id = 'edge-a'" in where
    assert state["pep"].policy_predicate(["ATL"]) in where


def test_amend_404_is_one_answer_for_invisible_undeclared_and_other_edge(door):
    causes = set()
    # a declaration this subject may not see
    state["decl_rows"][0].update(originator_nation="BDR", releasable_to="{}")
    causes.add(_amend(door)[1]["cause"])
    got = _amend(door)
    assert got[0] == 404
    # not declared at all
    state["decl_rows"] = []
    got = _amend(door)
    assert got[0] == 404
    causes.add(got[1]["cause"])
    # declared, but at another edge
    state["decl_rows"] = [dict(STORED, edge_id="edge-b")]
    got = _amend(door)
    assert got[0] == 404
    causes.add(got[1]["cause"])
    assert causes == {"asset has no declaration at this edge"}
    assert not _intake_calls(INTAKE_PATH)


def test_amend_403_when_the_stored_nation_is_not_one_the_subject_may_declare(door):
    state["decl_rows"][0].update(originator_nation="BDR", releasable_to="{ATL}")
    status, out = _amend(door)
    assert status == 403 and out["cause"] == "originator_nation is not one this subject may declare"
    assert not _intake_calls(INTAKE_PATH)


def test_amend_409_when_the_stored_declaration_is_not_older_than_now(door):
    state["decl_rows"][0]["declared_at"] = "2999-01-01 00:00:00+00"
    status, out = _amend(door)
    assert status == 409 and out["cause"] == "declaration is newer than this gateway's clock"
    assert not _intake_calls(INTAKE_PATH)


def test_amend_409_when_dims_are_unchanged(door):
    status, out = _amend(door, dims={H: ["H1"]})
    assert status == 409 and out["cause"] == "dims are unchanged"
    state["decl_rows"][0]["dims"] = json.dumps({H: ["H2", "H1"]})
    assert _amend(door, dims={H: ["H1", "H2"]})[1]["cause"] == "dims are unchanged"
    assert not _intake_calls(INTAKE_PATH)


@pytest.mark.parametrize("raw", ["not json", "[1]", "5", '"x"'])
def test_amend_409_when_the_stored_dims_do_not_decode(door, raw):
    state["decl_rows"][0]["dims"] = raw
    status, out = _amend(door)
    assert status == 409 and out["cause"] == "stored declaration could not be read"


def test_amend_reads_a_stored_row_with_no_dims_as_none(door):
    state["decl_rows"][0]["dims"] = None
    assert _amend(door, dims={H: ["H1"]})[0] == 201


def test_amend_409_when_a_stored_member_is_unreadable(door):
    state["decl_rows"][0]["releasable_to"] = 5
    assert _amend(door)[1]["cause"] == "stored declaration could not be read"
    state["decl_rows"][0].update(releasable_to="{BDR}", declared_at="soon")
    assert _amend(door)[1]["cause"] == "stored declaration could not be read"


def test_amend_502_when_electric_is_down(door):
    state["electric_down"] = state["pep"].ElectricUnavailable("down")
    status, out = _amend(door)
    assert status == 502 and out["cause"].startswith("electric unavailable")
    assert not _intake_calls(INTAKE_PATH)


# --- amend: body and gates ---------------------------------------------------
@pytest.mark.parametrize("over,cause", [
    ({"extra": 1}, "unknown field: extra"),
    ({"declared_under": "x"}, "unknown field: declared_under"),
    ({"reason": ...}, "reason must be a non-empty string"),
    ({"reason": "  "}, "reason must be a non-empty string"),
    ({"reason": "x" * 501}, "reason must be at most 500 characters"),
    ({"dims": ...}, "dims must be an object"),
    ({"dims": [1]}, "dims must be an object"),
    ({"dims": None}, "dims must be an object"),
    ({"asset_id": ""}, "asset_id must be a non-empty string"),
    ({"asset_id": 3}, "asset_id must be a non-empty string"),
])
def test_amend_body_rules(door, over, cause):
    status, out = _amend(door, **over)
    assert (status, out["cause"]) == (400, cause), out
    assert not _intake_calls(INTAKE_PATH)


def test_amend_reason_of_500_characters_is_accepted(door):
    assert _amend(door, reason="x" * 500)[0] == 201


def test_amend_missing_edge_is_refused_before_any_read(door):
    status, out = _amend(door, edge_id=...)
    assert status == 404 and out["cause"] == "edge not owned by this gateway"
    assert not any(r[0] == "asset_declaration" and "AND edge_id" in r[1]
                   for r in state["shape_reads"])


def test_amend_gates_as_declare_does(door):
    assert _req(door + "/arrivals/amend-dims", None, {"asset_id": "x"})[0] == 401
    assert _amend(door, "nobody")[0] == 403
    assert _amend(door, "obs-atl")[0] == 403
    assert _amend(door, edge_id="elsewhere")[0] == 404


def test_amend_pre_checks_as_declare_does(door):
    def post(url, data, ctype="application/json", extra=()):
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("X-OpenDDIL-Subject", "op-atl")
        req.add_header("Content-Type", ctype)
        for k, v in extra:
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    for path in ("/arrivals/declare", "/arrivals/amend-dims"):
        assert post(door + path, b"{}", "text/plain") == 415
        assert post(door + path, b"{", "application/json") == 400
        assert post(door + path, b"{}", extra=[("Origin", "https://elsewhere.invalid")]) == 403
        assert post(door + path, b'{"x":"' + b"a" * 9000 + b'"}') == 413


def test_amend_404_when_the_arrivals_routes_are_not_configured(door, monkeypatch):
    monkeypatch.setattr(state["pep"], "ARRIVALS_INTAKE_URL", "")
    status, out = _amend(door)
    assert status == 404 and "not configured" in json.dumps(out)


# --- amend: projection lag ---------------------------------------------------
def test_second_amend_waits_for_the_store_then_goes_through(door):
    pep = state["pep"]
    assert _amend(door)[0] == 201
    [first] = _intake_calls(INTAKE_PATH)
    assert "dis:1:1:7" in pep._amend_pending
    status, out = _amend(door, reason="again")
    assert status == 409 and out["cause"] == "an earlier amend is not yet stored; try again"
    assert len(_intake_calls(INTAKE_PATH)) == 1
    _caught_up(pep, first)
    status, out = _amend(door, "sup", dims={H: ["H1"]}, reason="back")
    assert status == 201, out
    assert len(_intake_calls(INTAKE_PATH)) == 2
    assert _intake_calls(INTAKE_PATH)[1]["dims"] == {H: ["H1"]}


def test_a_slow_amend_that_read_the_older_row_is_refused_after_the_store_caught_up(door, monkeypatch):
    """Amend B is sent and stored, a third amend sees B's row, then amend A
    arrives having read the row from before B. A must not be judged on it."""
    pep = state["pep"]
    old = dict(state["decl_rows"][0])
    assert _amend(door)[0] == 201
    _caught_up(pep, _intake_calls(INTAKE_PATH)[0])
    assert _amend(door, reason="same")[1]["cause"] == "dims are unchanged"
    state["decl_rows"][0] = old
    status, out = _amend(door, reason="slow")
    assert status == 409 and out["cause"] == "an earlier amend is not yet stored; try again", out
    assert len(_intake_calls(INTAKE_PATH)) == 1


def test_a_pending_entry_expires(door, monkeypatch):
    pep = state["pep"]
    assert _amend(door)[0] == 201
    assert _amend(door)[0] == 409
    monkeypatch.setattr(pep, "AMEND_PENDING_MAX_S", 0)
    assert _amend(door)[0] == 201
    assert len(_intake_calls(INTAKE_PATH)) == 2


def test_the_pending_limit_is_five_minutes(env):
    assert env[0].AMEND_PENDING_MAX_S == 300


def test_pending_entries_are_per_asset(door):
    pep = state["pep"]
    state["decl_rows"].append(dict(STORED, asset_id="dis:1:1:8"))
    assert _amend(door)[0] == 201
    assert _amend(door, asset_id="dis:1:1:8")[0] == 201
    assert set(pep._amend_pending) == {"dis:1:1:7", "dis:1:1:8"}


def test_intake_failure_is_a_502_and_sets_no_pending_entry(door, monkeypatch):
    pep = state["pep"]
    state["status"][INTAKE_PATH] = 500
    status, out = _amend(door)
    assert status == 502 and out["cause"] == "declaration intake returned HTTP 500"
    assert pep._amend_pending == {}
    state["status"].clear()
    assert _amend(door)[0] == 201
    pep._amend_pending.clear()
    monkeypatch.setattr(pep, "ARRIVALS_INTAKE_URL", "http://127.0.0.1:1/asset-declarations")
    status, out = _amend(door)
    assert status == 502 and "unreachable" in out["cause"]
    assert pep._amend_pending == {}


def test_unchanged_is_not_blocked_by_and_sets_no_pending_entry(door):
    assert _amend(door, dims={H: ["H1"]})[0] == 409
    assert state["pep"]._amend_pending == {}


def test_concurrent_amends_cannot_both_pass(door):
    import threading  # noqa: PLC0415

    results = []

    def go(i):
        results.append(_amend(door, dims={H: ["H1", "H2"]}, reason=f"r{i}")[0])

    threads = [threading.Thread(target=go, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == [201] + [409] * 5, results
    assert len(_intake_calls(INTAKE_PATH)) == 1


# --- nothing from the body or the row reaches a log, a decision line or a reply -
def test_no_dims_value_reason_or_nation_in_the_amend_path_output(door, caplog):
    state["decl_rows"][0]["unit"] = "u1"
    with caplog.at_level(logging.DEBUG):
        seen = [
            _amend(door, reason=f"why {CANARY}"),
            _amend(door, dims={H: [CANARY]}, reason=f"why {CANARY}"),
            _amend(door, dims={H: ["H1"], CANARY: [CANARY]}, reason=CANARY),
            _amend(door, dims={H: CANARY}, reason=CANARY),
            _amend(door, dims={"nation": [CANARY]}, reason=CANARY),
            _amend(door, reason=CANARY, extra=CANARY),
            _amend(door, reason=CANARY * 100),
        ]
    assert [s for s, _ in seen][:1] == [201]
    text = "\n".join(r.getMessage() for r in caplog.records)
    replies = json.dumps([o for _, o in seen])
    assert any("DECISION" in r.getMessage() for r in caplog.records)  # positive control
    assert CANARY not in text, [r.getMessage() for r in caplog.records if CANARY in r.getMessage()]
    assert "ATL" not in text and "BDR" not in text
    assert "ATL" not in replies and "BDR" not in replies
    # refusals name no value; only the first reply is a success and it carries no value either
    assert CANARY not in replies


# --- the read path does not move with the switch -----------------------------
def test_the_read_path_is_unaffected_by_the_switch_with_the_key_filter_off(env, monkeypatch):
    pep = env[0]
    viewer = {"nation": ["ATL"]}
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", False)
    monkeypatch.setattr(pep, "LABEL_POLICIES", None)
    monkeypatch.setattr(pep, "LABEL_POLICY", None)
    off = (pep._held_policies(), pep.row_filter(viewer))
    monkeypatch.setattr(pep, "ARRIVALS_DIMS", True)
    monkeypatch.setattr(pep, "DOOR_POLICIES", pep._load_label_policy_set(str(AFTER)))
    assert pep._held_policies() is None and pep.LABEL_POLICY is None and pep.LABEL_POLICIES is None
    assert (pep._held_policies(), pep.row_filter(viewer)) == off
    assert off[1] == pep.policy_predicate(["ATL"])


# --- start --------------------------------------------------------------------
def _start(pep, monkeypatch, *, index="", file="", key_filter=False, dims=True):
    for name, value in (("LABEL_POLICY", None), ("LABEL_POLICIES", None), ("DOOR_POLICIES", None),
                        ("LABEL_POLICY_SET", str(index)), ("LABEL_POLICY_FILE", str(file)),
                        ("LABEL_KEY_FILTER", key_filter), ("ARRIVALS_DIMS", dims)):
        monkeypatch.setattr(pep, name, value)


@pytest.mark.parametrize("key_filter", [False, True])
def test_start_refuses_the_switch_with_no_policy_set(env, monkeypatch, caplog, key_filter):
    pep = env[0]
    _start(pep, monkeypatch, key_filter=key_filter)
    with caplog.at_level(logging.ERROR, logger=pep.log.name), pytest.raises(SystemExit) as exc:
        pep._load_label_policy_at_start()
    assert exc.value.code == 2 and pep.DOOR_POLICIES is None
    assert any("arrivals_dims_needs_policy_set" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("key_filter", [False, True])
def test_start_refuses_a_single_policy_file_for_the_door(env, monkeypatch, caplog, key_filter):
    pep = env[0]
    _start(pep, monkeypatch, file=DATA / "policy-first-dimension.json", key_filter=key_filter)
    with caplog.at_level(logging.ERROR, logger=pep.log.name), pytest.raises(SystemExit) as exc:
        pep._load_label_policy_at_start()
    assert exc.value.code == 2 and pep.DOOR_POLICIES is None and pep.LABEL_POLICY is None
    assert any("arrivals_dims_needs_policy_set" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("key_filter", [False, True])
def test_start_refuses_a_broken_set(env, monkeypatch, tmp_path, caplog, key_filter):
    pep = env[0]
    (tmp_path / "idx.json").write_text('{"policy_set": {"active": "a.json"}}')
    _start(pep, monkeypatch, index=tmp_path / "idx.json", key_filter=key_filter)
    with caplog.at_level(logging.ERROR, logger=pep.log.name), pytest.raises(SystemExit) as exc:
        pep._load_label_policy_at_start()
    assert exc.value.code == 2 and pep.DOOR_POLICIES is None
    assert any("policy_set_malformed" in r.getMessage() for r in caplog.records)


def test_start_refuses_a_missing_set_file(env, monkeypatch, tmp_path):
    pep = env[0]
    _start(pep, monkeypatch, index=tmp_path / "gone.json")
    with pytest.raises(SystemExit) as exc:
        pep._load_label_policy_at_start()
    assert exc.value.code == 2 and pep.DOOR_POLICIES is None


def test_start_loads_the_door_policies_with_the_key_filter_off(env, monkeypatch):
    pep = env[0]
    _start(pep, monkeypatch, index=AFTER)
    pep._load_label_policy_at_start()
    assert pep.DOOR_POLICIES.active == POLICY_ID
    assert pep.LABEL_POLICIES is None and pep.LABEL_POLICY is None
    assert pep._held_policies() is None


def test_start_with_the_key_filter_on_holds_the_same_set_for_both(env, monkeypatch):
    pep = env[0]
    _start(pep, monkeypatch, index=AFTER, key_filter=True)
    pep._load_label_policy_at_start()
    assert pep.DOOR_POLICIES is pep.LABEL_POLICIES and pep.DOOR_POLICIES is not None


def test_start_with_the_switch_off_does_not_load_door_policies(env, monkeypatch, caplog):
    pep = env[0]
    _start(pep, monkeypatch, index=AFTER, dims=False)
    with caplog.at_level(logging.INFO, logger=pep.log.name):
        pep._load_label_policy_at_start()
    assert pep.DOOR_POLICIES is None
    assert any("OPENDDIL_LABEL_POLICY_SET is set and ignored" in r.getMessage()
               for r in caplog.records)


def test_the_ignored_line_is_not_logged_for_a_set_the_door_uses(env, monkeypatch, caplog):
    pep = env[0]
    _start(pep, monkeypatch, index=AFTER)
    with caplog.at_level(logging.INFO, logger=pep.log.name):
        pep._load_label_policy_at_start()
    assert not any("set and ignored" in r.getMessage() for r in caplog.records)


# --- holder-scoped widening: stewards reach both doors -----------------------
@pytest.fixture
def holder_door(door, monkeypatch, tmp_path):
    """The door under a policy whose holder dimension names `regional-operator` as holder-scoped
    and `supervisor` as central; the subject `op-reg` is a steward of H1 only."""
    pol = json.loads((DATA / "policy-first-dimension.json").read_text())
    dim = pol["policy"]["dimensions"][1]
    dim["widen_roles"], dim["holder_widen_roles"] = ["supervisor"], ["regional-operator"]
    (tmp_path / "p.json").write_text(json.dumps(pol))
    for name in ("policy-nation-only.json", "policy-nation-only-other.json"):
        (tmp_path / name).write_bytes((DATA / name).read_bytes())
    (tmp_path / "policy-first-dimension.json").write_text(json.dumps(pol))
    (tmp_path / "set.json").write_text((DATA / "policy-set-after.json").read_text())
    pep = state["pep"]
    monkeypatch.setattr(pep, "DOOR_POLICIES", pep._load_label_policy_set(str(tmp_path / "set.json")))
    state["stewards"] = {"op-reg": {H: ["H1"]}}
    state["decl_rows"][0]["dims"] = json.dumps({H: ["H1", "H2"]})
    yield door
    state.pop("stewards", None)


def test_amend_by_a_steward_removing_their_value_is_holder_authority(holder_door):
    status, out = _amend(holder_door, "op-reg", dims={H: ["H2"]}, reason="H1 left")
    assert status == 201, out
    [rec] = _intake_calls(INTAKE_PATH)
    assert rec["dims"] == {H: ["H2"]} and rec["authority"] == {H: "holder"}
    assert out["amended"]["authority"] == {H: "holder"}


def test_amend_by_a_steward_removing_another_value_is_refused(holder_door):
    status, out = _amend(holder_door, "op-reg", dims={H: ["H1"]}, reason="x")
    assert (status, out["cause"]) == (400, f"value_not_stewarded: {H}"), out
    assert not _intake_calls(INTAKE_PATH)


def test_amend_by_a_central_role_records_central_authority(holder_door):
    status, out = _amend(holder_door, "sup", dims={H: ["H2"]}, reason="central")
    assert status == 201, out
    assert _intake_calls(INTAKE_PATH)[0]["authority"] == {H: "central"}


def test_amend_without_a_widening_carries_no_authority(holder_door):
    state["decl_rows"][0]["dims"] = json.dumps({H: ["H1"]})
    status, out = _amend(holder_door, "op-reg", dims={H: ["H1", "H2"]})
    assert status == 201, out
    assert "authority" not in _intake_calls(INTAKE_PATH)[0]
    assert "authority" not in out["amended"]


def test_declare_passes_stewards_a_first_removal_is_still_refused_for_a_steward(holder_door):
    # A first declaration has nothing stored to remove from, so a steward has no
    # holder authority to use; an empty first value is a central widening only.
    status, out = _declare_dims(holder_door, "op-reg", dims={H: []})
    assert (status, out["cause"]) == (400, f"value_not_stewarded: {H}"), out
    assert not _intake_calls(INTAKE_PATH)
    status, out = _declare_dims(holder_door, "op-reg", dims={H: ["H2"]})
    assert status == 201, out
    assert "authority" not in _intake_calls(INTAKE_PATH)[0]


def test_declare_by_a_central_role_records_central_authority(holder_door):
    status, out = _declare_dims(holder_door, "sup", dims={H: []})
    assert status == 201, out
    assert _intake_calls(INTAKE_PATH)[0]["authority"] == {H: "central"}


def test_the_decision_line_names_authority_and_no_value(holder_door, caplog):
    with caplog.at_level(logging.DEBUG):
        assert _amend(holder_door, "op-reg", dims={H: ["H2"]}, reason="H1 left")[0] == 201
        state["pep"]._amend_pending.clear()
        assert _declare_dims(holder_door, "sup", dims={H: []})[0] == 201
    lines = [r.getMessage() for r in caplog.records]
    assert any(f"widened={H} authority={H}:holder" in m for m in lines), lines
    assert any(f"widened={H} authority={H}:central" in m for m in lines), lines
    stewards_line = [m for m in lines if "stewards" in m.lower()]
    assert not stewards_line, stewards_line
    assert not [m for m in lines if re.search(r"\bH[12]\b", m)], lines


def test_a_decision_with_no_widening_names_no_authority(door, caplog):
    with caplog.at_level(logging.INFO):
        assert _declare_dims(door, "op-atl")[0] == 201
    lines = [r.getMessage() for r in caplog.records if "DECISION" in r.getMessage()]
    assert any("widened=- authority=-" in m for m in lines), lines


# --- holder-scoped widening: old-format answer, stored authority, refusal mapping --
def test_an_old_format_pdp_answer_still_lets_a_central_role_widen_at_both_doors(holder_door):
    """The PDP answer has no `stewards` member at all (an old policy bundle). The gateway reads
    it as no stewardship, and a role named in `widen_roles` widens at declare and at amend."""
    state.pop("stewards")
    pep = state["pep"]
    asked = pep.ask_topaz("sup")
    assert asked["stewards"] == {} and asked["role"] == "supervisor"
    status, out = _declare_dims(holder_door, "sup", dims={H: []})
    assert status == 201, out
    assert _intake_calls(INTAKE_PATH)[0]["authority"] == {H: "central"}
    pep._amend_pending.clear()
    status, out = _amend(holder_door, "sup", dims={H: ["H2"]}, reason="central")
    assert status == 201, out
    assert _intake_calls(INTAKE_PATH)[1]["authority"] == {H: "central"}
    assert out["amended"]["authority"] == {H: "central"}
    # With no stewards a holder-scoped role has nothing to remove, so it is refused as before.
    status, out = _amend(holder_door, "op-reg", dims={H: ["H1"]})
    assert (status, out["cause"]) == (400, f"value_not_stewarded: {H}"), out


def test_a_posted_authority_round_trips_through_the_wire_and_a_stored_row_carrying_it(holder_door):
    """Only the gateway's half of the round trip is testable without a database: the record it
    posts keeps `authority` through JSON, and an amend that reads a stored row carrying an
    `authority` member is not refused for it and does not carry the old one forward (authority
    describes the act, not the row)."""
    assert _amend(holder_door, "op-reg", dims={H: ["H2"]}, reason="H1 left")[0] == 201
    [posted] = _intake_calls(INTAKE_PATH)
    assert json.loads(json.dumps(posted))["authority"] == {H: "holder"}
    row = state["decl_rows"][0]
    row.update(dims=json.dumps(posted["dims"]), authority=json.dumps(posted["authority"]),
               declared_at=posted["declared_at"].replace("T", " ").replace("Z", "+00"))
    state["pep"]._amend_pending.clear()
    state["calls"].clear()
    status, out = _amend(holder_door, "op-reg", dims={H: ["H1", "H2"]}, reason="H1 joins")
    assert status == 201, out
    assert "authority" not in _intake_calls(INTAKE_PATH)[0]
    assert "authority" not in out["amended"]


def test_door_status_and_cause_map_value_not_stewarded(env):
    pep = env[0]
    from openddil_labels.door import DoorRefused, VALUE_NOT_STEWARDED
    policy = type("P", (), {"declaration": {H: {"values": ["H1"]}}})()
    refused = DoorRefused(VALUE_NOT_STEWARDED, H)
    assert pep._door_status(refused) == 400
    assert pep._door_cause(refused, {"p": policy}) == f"value_not_stewarded: {H}"
    # A dimension no held policy declares is never echoed.
    assert pep._door_cause(DoorRefused(VALUE_NOT_STEWARDED, CANARY), {"p": policy}) \
        == "value_not_stewarded"
    assert pep._door_cause(DoorRefused(VALUE_NOT_STEWARDED, None), {"p": policy}) \
        == "value_not_stewarded"
    # The one reason that is a 403 is still the role rule.
    assert pep._door_status(DoorRefused("role_not_named_for_dimension", H)) == 403
