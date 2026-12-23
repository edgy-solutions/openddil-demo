"""The site declaration door: POST and GET /declarations/site (ADR-0055 section 1a).

Reuses test_pep_arrivals.py's real local Topaz and intake servers. The store read
(`pep._follow_shape` for site_declaration) is a stub that honours the visibility term of the
where text, as a leaky store would not. Everything is synthetic: invented nations ATL and
BDR, invented ids, canary strings for what must never be logged or echoed.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import test_pep_arrivals as base
from test_pep_arrivals import (  # noqa: F401 -- fixtures and helpers
    ENT, _declare, _intake_calls, _req, env, pep_url, state)

DATA = Path(__file__).resolve().parent / "testdata"
AFTER, BEFORE = DATA / "policy-set-after.json", DATA / "policy-set-before.json"
POLICY_ID = json.loads((DATA / "policy-first-dimension.json").read_text())["policy"]["id"]
PATH = "/site-declarations"
H = "data_rights_holder"
CANARY = "CANARY-5C21-VALUE"
OLD_ID = "sd:tier-x:11111111-1111-4111-8111-111111111111"
PROJECTOR_SRC = Path(__file__).resolve().parents[2] / "projector-site" / "src"

COLUMNS = ("declaration_id", "kind", "scope_kind", "scope_id", "records", "match", "asset_id",
           "originator_nation", "releasable_to", "dims", "declared_under", "declared_by",
           "declared_at", "declared_role", "reason", "status", "supersedes", "edge_id",
           "region_id", "owning_tier")


def _row(**over):
    row = {c: None for c in COLUMNS}
    row.update(declaration_id=OLD_ID, kind="site", scope_kind="edge", scope_id="edge-a",
               records="{logistics}", originator_nation="ATL", releasable_to="{BDR}",
               declared_by="op-both", declared_at="2026-12-01 10:00:00.123456+00",
               declared_role="edge-operator", reason="stored reason", status="active",
               edge_id="edge-a", owning_tier="tier-x")
    row.update(over)
    return row


def _rule_row(**over):
    return _row(**{"kind": "rule", "records": "{entity}",
                   "match": json.dumps({"country": [225]}), **over})


def _to_row(rec):
    """The store row the projector writes for a record the door sent."""
    row = {c: None for c in COLUMNS}
    for k in ("declaration_id", "kind", "declared_by", "declared_role", "reason", "status",
              "supersedes", "edge_id", "region_id", "owning_tier", "asset_id", "declared_under"):
        row[k] = rec.get(k)
    row["declared_at"] = rec["declared_at"].replace("T", " ").replace("Z", "+00")
    if "scope" in rec:
        row.update(scope_kind=rec["scope"]["kind"], scope_id=rec["scope"]["id"],
                   records="{" + ",".join(rec["scope"]["records"]) + "}")
        lab = rec["labels"]
        row.update(originator_nation=lab["originator_nation"],
                   releasable_to="{" + ",".join(lab["releasable_to"]) + "}",
                   dims=json.dumps(lab["dims"]) if "dims" in lab else None)
    if "match" in rec:
        row["match"] = json.dumps(rec["match"])
    return row


def _site_shape(table, where, columns, default_key):
    """The site_declaration read, honouring the where text: the id, the tier, the rule and
    active terms, and the visibility term. Another table goes to the arrivals stub."""
    if table != "site_declaration":
        return base._fake_shape(table, where, columns, default_key)
    state["shape_reads"].append((table, where, columns))
    if state.get("electric_down"):
        raise state["electric_down"]
    rows = list(state["site_rows"])
    m = re.search(r"declaration_id = '((?:[^']|'')*)'", where)
    if m:
        rows = [r for r in rows if r["declaration_id"] == m.group(1).replace("''", "'")]
    m = re.search(r"owning_tier = '((?:[^']|'')*)'", where)
    if m:
        rows = [r for r in rows if r["owning_tier"] == m.group(1).replace("''", "'")]
    if "kind = 'rule'" in where:
        rows = [r for r in rows if r["kind"] == "rule"]
    if "status = 'active'" in where:
        rows = [r for r in rows if r["status"] == "active"]
    if "kind IN ('exemption') OR (" in where:
        pep = state["pep"]
        m = re.search(r"originator_nation IN \(([^)]*)\)", where)
        nations = re.findall(r"'([^']*)'", m.group(1)) if m else []
        rows = [r for r in rows if r["kind"] == "exemption" or (nations and pep.egress_view.is_visible(
            {"originator_nation": r.get("originator_nation"),
             "releasable_to": pep._pg_array(r.get("releasable_to"))}, nations))]
    return [dict(r) for r in rows]


@pytest.fixture
def site(env, pep_url, monkeypatch):
    pep, _base, intake = env
    state.update(pep=pep, site_rows=[], holds={})
    monkeypatch.setattr(pep, "SITE_DECLARATION_INTAKE_URL", intake + PATH)
    monkeypatch.setattr(pep, "SITE_DECLARE_ROLES", frozenset({"supervisor", "edge-operator"}))
    monkeypatch.setattr(pep, "_follow_shape", _site_shape)
    monkeypatch.setitem(ENT, "op-both", (["ATL", "BDR"], "edge-operator"))
    return pep_url


@pytest.fixture
def dsite(site, monkeypatch):
    pep = state["pep"]
    monkeypatch.setattr(pep, "ARRIVALS_DIMS", True)
    monkeypatch.setattr(pep, "DOOR_POLICIES", pep._load_label_policy_set(str(AFTER)))
    return site


def _body(kind="site", **over):
    if kind == "exemption":
        body = {"kind": "exemption", "asset_id": "dis:1:1:7", "reason": "stand down"}
    else:
        body = {"kind": kind, "scope": {"kind": "edge", "id": "edge-a",
                                         "records": ["entity"] if kind == "rule" else ["logistics"]},
                "labels": {"originator_nation": "ATL", "releasable_to": ["BDR"]},
                "reason": "initial"}
        if kind == "rule":
            body["match"] = {"country": [225]}
    body.update(over)
    return {k: v for k, v in body.items() if v is not ...}


def _post(url, subject="op-both", **body):
    return _req(url + "/declarations/site", subject, body)


def _raw(url, subject, data, ctype="application/json", headers=()):
    req = urllib.request.Request(url + "/declarations/site", data=data, method="POST")
    req.add_header("X-OpenDDIL-Subject", subject)
    if ctype:
        req.add_header("Content-Type", ctype)
    for k, v in headers:
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _sent():
    return _intake_calls(PATH)


def _decisions(caplog):
    return [json.loads(r.getMessage().split("DECISION ", 1)[1]) for r in caplog.records
            if r.getMessage().startswith("DECISION ")]


def _canonical(d: dict) -> str:  # a local copy of canonical() in migrate_site_declarations.py
    keep = {k: d.get(k) for k in ("kind", "scope", "match", "asset_id", "labels")}
    if isinstance(keep["labels"], dict):
        keep["labels"] = {k: v for k, v in keep["labels"].items() if k != "dims"}
    return json.dumps(keep, sort_keys=True, separators=(",", ":"))


# --- off by default -----------------------------------------------------------
def test_off_by_default_both_routes_answer_404(pep_url, env):
    assert env[0].SITE_DECLARATION_INTAKE_URL == ""
    for call in (lambda: _post(pep_url, "sup", **_body()),
                 lambda: _req(pep_url + "/declarations/site", "sup")):
        status, out = call()
        assert status == 404 and "not configured" in out.get("cause", "not configured")
    assert not state["calls"]


def test_off_with_no_edges_answers_404(site, monkeypatch, env):
    monkeypatch.setattr(env[0], "ARRIVALS_EDGES", frozenset())
    assert _post(site, "sup", **_body())[0] == 404
    assert _req(site + "/declarations/site", "sup")[0] == 404
    assert not state["calls"]


def test_off_changes_nothing_on_the_arrivals_routes(pep_url):
    assert _declare(pep_url, "op-atl")[0] == 201
    assert _req(pep_url + "/arrivals?edge_id=edge-a", "op-atl")[0] == 200
    assert not _sent()


# --- the pre-checks and the gate ----------------------------------------------
def test_pre_checks(site):
    assert _raw(site, "sup", b"{}", ctype="text/plain")[0] == 415
    assert _raw(site, "sup", b"{", )[0] == 400
    assert _raw(site, "sup", b"{}", headers=[("Origin", "http://elsewhere.example")])[0] == 403
    assert _raw(site, "sup", b" " * (state["pep"].MAX_ARRIVALS_BODY_BYTES + 1))[0] == 413
    assert _raw(site, "sup", b"[" * (state["pep"].MAX_ARRIVALS_BODY_BYTES - 1))[0] == 400
    assert not _sent()


def test_no_session_unknown_subject_and_role(site):
    assert _req(site + "/declarations/site", None, _body())[0] == 401
    assert _post(site, "nobody", **_body())[0] == 403
    status, out = _post(site, "obs-atl", **_body())
    assert status == 403 and out["cause"] == "role may not declare for a site"
    assert _req(site + "/declarations/site", "obs-atl")[0] == 403
    assert not _sent()


def test_default_role_is_supervisor_only(site, monkeypatch):
    pep = state["pep"]
    monkeypatch.setattr(pep, "SITE_DECLARE_ROLES", pep._parse_roles_csv("supervisor"))
    assert _post(site, "op-both", **_body())[0] == 403
    assert _post(site, "sup", **_body())[0] == 201


# --- body shape ---------------------------------------------------------------
@pytest.mark.parametrize("over,cause", [
    ({"declared_by": "x"}, "unknown field: declared_by"),
    ({"declared_at": "x"}, "unknown field: declared_at"),
    ({"declared_role": "x"}, "unknown field: declared_role"),
    ({"declared_under": "x"}, "unknown field: declared_under"),
    ({"owning_tier": "x"}, "unknown field: owning_tier"),
    ({"edge_id": "x"}, "unknown field: edge_id"),
    ({"region_id": None}, "unknown field: region_id"),
    ({"declaration_id": "x"}, "unknown field: declaration_id"),
    ({"status": "active"}, "unknown field: status"),
    ({"surprise": 1}, "unknown field: surprise"),
])
def test_server_set_and_unknown_fields_are_refused(site, over, cause):
    status, out = _post(site, "op-both", **_body(**over))
    assert (status, out["cause"]) == (400, cause)
    assert not _sent()


@pytest.mark.parametrize("body,cause", [
    (_body(kind="other"), "kind must be site, rule or exemption"),
    (_body(kind=...), "kind must be site, rule or exemption"),
    (_body(reason=...), "reason must be a non-empty string"),
    (_body(reason=""), "reason must be a non-empty string"),
    (_body(reason="   "), "reason must be a non-empty string"),
    (_body(reason=5), "reason must be a non-empty string"),
    (_body(reason="x" * 513), "reason must be at most 512 bytes"),
    (_body(reason="\u00e9" * 257), "reason must be at most 512 bytes"),
    (_body(scope=...), "scope must be an object"),
    (_body(scope={"kind": "edge", "id": "edge-a", "records": ["logistics"], "x": 1}),
     "unknown field in scope"),
    (_body(scope={"kind": "region", "id": "edge-a", "records": ["logistics"]}),
     "scope.kind is not one this declaration may use"),
    (_body(scope={"kind": "edge", "id": "", "records": ["logistics"]}),
     "scope.id must be a non-empty string"),
    (_body(scope={"kind": "edge", "id": "edge-a", "records": []}),
     "scope.records must be a non-empty list of distinct known records"),
    (_body(scope={"kind": "edge", "id": "edge-a", "records": ["logistics", "logistics"]}),
     "scope.records must be a non-empty list of distinct known records"),
    (_body(scope={"kind": "edge", "id": "edge-a", "records": ["telemetry"]}),
     "scope.records must be a non-empty list of distinct known records"),
    (_body(labels=...), "labels must be an object"),
    (_body(labels={"originator_nation": "ATL"}),
     "labels.releasable_to must be a list of distinct strings"),
    (_body(labels={"originator_nation": "ATL", "releasable_to": None}),
     "labels.releasable_to must be a list of distinct strings"),
    (_body(labels={"originator_nation": "ATL", "releasable_to": ["BDR", "BDR"]}),
     "labels.releasable_to must be a list of distinct strings"),
    (_body(labels={"originator_nation": "ATL", "releasable_to": ["ATL"]}),
     "labels.releasable_to must not include the originator nation"),
    (_body(labels={"originator_nation": "", "releasable_to": []}),
     "labels.originator_nation must be a non-empty string"),
    (_body(labels={"originator_nation": "ATL", "releasable_to": [], "extra": 1}),
     "unknown field in labels"),
    (_body(labels={"originator_nation": "ATL", "releasable_to": [], "dims": {}}),
     "unknown field in labels"),
    (_body(match={"country": [1]}), "match is not for a site declaration"),
    (_body(asset_id="dis:1:1:7"), "asset_id is only for an exemption"),
    (_body("rule", match=...), "match must be an object"),
    (_body("rule", match=[1]), "match must be an object"),
    (_body("rule", asset_id="dis:1:1:7"), "asset_id is only for an exemption"),
    (_body("rule", scope={"kind": "logistics-site", "id": "tier-x", "records": ["entity"]}),
     "scope.kind is not one this declaration may use"),
    (_body("rule", scope={"kind": "edge", "id": "edge-a", "records": ["entity", "logistics"]}),
     "scope.records of a rule must be [entity]"),
    (_body("exemption", asset_id=...), "asset_id must be a non-empty string"),
    (_body("exemption", asset_id=""), "asset_id must be a non-empty string"),
    (_body("exemption", scope={"kind": "edge", "id": "edge-a", "records": ["entity"]}),
     "scope is not for an exemption"),
    (_body("exemption", labels=None), "labels is not for an exemption"),
    (_body("exemption", match={"country": [1]}), "match is not for an exemption"),
    (_body(supersedes=7), "supersedes must be a non-empty string of at most 200 characters"),
    (_body(supersedes="x" * 201), "supersedes must be a non-empty string of at most 200 characters"),
])
def test_body_shape_refusals(site, body, cause):
    status, out = _post(site, "op-both", **body)
    assert (status, out["cause"]) == (400, cause), out
    assert not _sent()


def test_a_body_that_is_not_an_object_is_refused(site):
    status, out = _req(site + "/declarations/site", "op-both", [1])
    assert (status, out["cause"]) == (400, "body must be a JSON object")


def test_labels_dims_is_an_unknown_field_with_the_switch_off(site):
    status, out = _post(site, "sup", **_body("rule", labels={
        "originator_nation": "ATL", "releasable_to": [], "dims": {H: ["H1"]}}))
    assert (status, out["cause"]) == (400, "unknown field in labels")


@pytest.mark.parametrize("over,cause", [
    ({"status": "active"}, "status must be withdrawn"),
    ({"declaration_id": "x" * 201}, "declaration_id must be a non-empty string of at most 200 characters"),
    ({"declaration_id": ""}, "declaration_id must be a non-empty string of at most 200 characters"),
    ({"reason": ...}, "reason must be a non-empty string"),
    ({"reason": "x" * 513}, "reason must be at most 512 bytes"),
    ({"kind": "site"}, "unknown field: kind"),
    ({"declared_by": "x"}, "unknown field: declared_by"),
])
def test_withdraw_body_refusals(site, over, cause):
    state["site_rows"] = [_row()]
    body = {"declaration_id": OLD_ID, "status": "withdrawn", "reason": "r", **over}
    status, out = _post(site, "op-both", **{k: v for k, v in body.items() if v is not ...})
    assert (status, out["cause"]) == (400, cause), out
    assert not _sent()


def test_declaration_id_without_status_is_an_unknown_field(site):
    status, out = _post(site, "op-both", declaration_id=OLD_ID, reason="r")
    assert (status, out["cause"]) == (400, "unknown field: declaration_id")


# --- ownership, nations, match ------------------------------------------------
@pytest.mark.parametrize("scope", [
    {"kind": "edge", "id": "edge-z", "records": ["logistics"]},
    {"kind": "tier", "id": "tier-other", "records": ["logistics"]},
    {"kind": "logistics-site", "id": "tier-x", "records": ["logistics"]},
])
def test_scope_not_owned_is_404(site, scope):
    status, out = _post(site, "op-both", **_body(scope=scope))
    assert (status, out["cause"]) == (404, "scope not owned by this gateway")
    assert not _sent()


def test_scopes_owned_are_accepted(site, monkeypatch):
    pep = state["pep"]
    for scope in ({"kind": "edge", "id": "edge-a", "records": ["spares", "logistics"]},
                  {"kind": "tier", "id": "tier-x", "records": ["logistics"]}):
        assert _post(site, "op-both", **_body(scope=scope))[0] == 201, scope
    monkeypatch.setattr(pep, "ARRIVALS_OWNING_TIER", "root")
    scope = {"kind": "logistics-site", "id": "any-site", "records": ["logistics"]}
    assert _post(site, "op-both", **_body(scope=scope))[0] == 201
    assert _sent()[-1]["owning_tier"] == "root" and _sent()[-1]["declaration_id"].startswith("sd:root:")


def test_a_nation_outside_the_deployment_is_422_and_never_echoed(site):
    status, out = _post(site, "op-both", **_body(
        labels={"originator_nation": "ATL", "releasable_to": ["ZZ-" + CANARY]}))
    assert (status, out["cause"]) == (422, "nation is not a deployment nation")
    assert CANARY not in json.dumps(out) and not _sent()


def test_a_nation_the_subject_may_not_declare_is_403(site):
    for subject in ("op-atl", "op-bdr"):
        status, out = _post(site, subject, **_body())
        assert (status, out["cause"]) == (403, "a nation is not one this subject may declare")
    assert _post(site, "op-atl", **_body(
        labels={"originator_nation": "ATL", "releasable_to": []}))[0] == 201


@pytest.mark.parametrize("match", [
    {"ids": ["dis:1:1:1"]}, {"country": []}, {"country": [70000]}, {"marking": "("},
    {"geofence": {"south": 0, "west": 0, "north": float("nan"), "east": 1}},
    {"geofence": {"south": 0, "west": 0, "north": float("inf"), "east": 1}},
    {"geofence": {"south": 5, "west": 0, "north": 1, "east": 1}},
    {"country": [1], "marking": "x"}, {},
])
def test_a_match_the_sidecar_refuses_is_400_without_its_text(site, match):
    status, out = _post(site, "op-both", **_body("rule", match=match))
    assert status == 400 and out["cause"] in (
        "match is not one the sidecar accepts", "match must be an object")
    assert not _sent()


def test_match_forms_the_sidecar_accepts(site):
    for match in ({"country": [225]}, {"marking": "^AB.*"},
                  {"geofence": {"south": 0, "west": 1, "north": 2, "east": 3}}):
        assert _post(site, "op-both", **_body("rule", match=match))[0] == 201, match


# --- the record ---------------------------------------------------------------
SITE_KEYS = {"declaration_id", "kind", "scope", "labels", "declared_by", "declared_at",
             "declared_role", "reason", "status", "supersedes", "edge_id", "region_id",
             "owning_tier"}


def test_the_site_record_has_exactly_its_keys(site):
    before = datetime.datetime.now(datetime.timezone.utc)
    status, out = _post(site, "op-both", **_body())
    assert status == 201, out
    [rec] = _sent()
    assert set(rec) == SITE_KEYS and out["declared"] == rec
    assert out["superseded"] is None and out["reference"]
    assert re.fullmatch(r"sd:tier-x:[0-9a-f-]{36}", rec["declaration_id"])
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", rec["declared_at"])
    assert datetime.datetime.strptime(rec["declared_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(
        tzinfo=datetime.timezone.utc) >= before.replace(microsecond=0)
    assert (rec["declared_by"], rec["declared_role"], rec["status"], rec["reason"]) == (
        "op-both", "edge-operator", "active", "initial")
    assert rec["supersedes"] is None and rec["region_id"] is None
    assert rec["edge_id"] == "edge-a" and rec["owning_tier"] == "tier-x"
    assert rec["scope"] == {"kind": "edge", "id": "edge-a", "records": ["logistics"]}
    assert rec["labels"] == {"originator_nation": "ATL", "releasable_to": ["BDR"]}


def test_the_rule_record_has_exactly_its_keys(site):
    assert _post(site, "op-both", **_body("rule"))[0] == 201
    assert set(_sent()[0]) == SITE_KEYS | {"match"}
    assert _sent()[0]["match"] == {"country": [225]}


def test_the_exemption_record_has_exactly_its_keys(site):
    assert _post(site, "sup", **_body("exemption"))[0] == 201
    rec = _sent()[0]
    assert set(rec) == {"declaration_id", "kind", "asset_id", "declared_by", "declared_at",
                        "declared_role", "reason", "status", "supersedes", "edge_id",
                        "region_id", "owning_tier"}
    assert rec["asset_id"] == "dis:1:1:7"


def test_edge_id_is_the_scope_id_the_only_edge_or_the_tier(site, monkeypatch):
    pep = state["pep"]
    assert _post(site, "op-both", **_body(
        scope={"kind": "tier", "id": "tier-x", "records": ["logistics"]}))[0] == 201
    assert _sent()[-1]["edge_id"] == "edge-a"
    monkeypatch.setattr(pep, "ARRIVALS_EDGES", frozenset({"edge-a", "edge-b"}))
    assert _post(site, "op-both", **_body(
        scope={"kind": "tier", "id": "tier-x", "records": ["logistics"]}))[0] == 201
    assert _sent()[-1]["edge_id"] == "tier-x"
    assert _post(site, "op-both", **_body(
        scope={"kind": "edge", "id": "edge-b", "records": ["logistics"]}))[0] == 201
    assert _sent()[-1]["edge_id"] == "edge-b"
    assert _post(site, "sup", **_body("exemption"))[0] == 201
    assert _sent()[-1]["edge_id"] == "tier-x"


def test_releasable_to_may_be_empty_and_keeps_its_order(site):
    assert _post(site, "op-both", **_body(
        labels={"originator_nation": "ATL", "releasable_to": []}))[0] == 201
    assert _sent()[-1]["labels"]["releasable_to"] == []
    assert _post(site, "op-both", **_body(
        labels={"originator_nation": "BDR", "releasable_to": ["ATL"]}))[0] == 201


# A 4xx from this door means nothing was posted: the site migration script
# relies on it, so a 4xx from the intake must not pass through.
@pytest.mark.parametrize("intake", [400, 409, 422, 500])
def test_the_intake_refusing_the_record_is_502_and_nothing_else(site, intake):
    state["status"][PATH] = intake
    status, out = _post(site, "op-both", **_body())
    assert status == 502 and f"HTTP {intake}" in out["cause"]
    assert len(_sent()) == 1


def test_electric_down_is_502_on_supersede_withdraw_and_get(site):
    state["site_rows"] = [_row()]
    state["electric_down"] = state["pep"].ElectricUnavailable("down")
    assert _post(site, "op-both", **_body(supersedes=OLD_ID))[0] == 502
    assert _post(site, "op-both", declaration_id=OLD_ID, status="withdrawn", reason="r")[0] == 502
    assert _req(site + "/declarations/site", "sup")[0] == 502
    assert not _sent()


# --- supersede and withdraw ---------------------------------------------------
def test_supersede_posts_the_new_record_first_then_the_withdrawn_old(site):
    state["site_rows"] = [_row()]
    status, out = _post(site, "op-both", **_body(supersedes=OLD_ID, reason="newer"))
    assert status == 201 and out["superseded"] == OLD_ID, out
    new, old = _sent()
    assert new["supersedes"] == OLD_ID and new["status"] == "active"
    assert old["declaration_id"] == OLD_ID and old["status"] == "withdrawn"
    assert old["reason"] == f"superseded by {new['declaration_id']}"
    assert old["declared_by"] == "op-both" and old["declared_at"] > "2026-12-01"
    assert out["declared"] == new


def test_supersede_failure_modes(site):
    state["site_rows"] = [_row()]
    state["status"][PATH] = 500
    status, out = _post(site, "op-both", **_body(supersedes=OLD_ID))
    assert status == 502 and len(_sent()) == 1, out
    # The second post fails: the first is in, and the answer says so.
    state["status"].clear()
    state["calls"].clear()
    real = state["pep"]._post_json
    calls = []

    def second_fails(url, obj):
        calls.append(obj)
        if len(calls) == 2:
            raise urllib.error.HTTPError(url, 500, "x", {}, None)
        real(url, obj)

    state["pep"]._post_json = second_fails
    try:
        status, out = _post(site, "op-both", **_body(supersedes=OLD_ID))
    finally:
        state["pep"]._post_json = real
    assert status == 502 and out["declared"] is True and out["withdrawn"] is False
    assert out["cause"] == "declaration recorded; the superseded one is still active"
    assert out["declaration_id"] == calls[0]["declaration_id"] and out["reference"]
    assert len(_sent()) == 1


def test_a_retry_after_the_partial_failure_makes_a_third_record(site):
    """The 502 "declared but not withdrawn" answer leaves the old row active. Retrying the whole
    request is accepted and records another new declaration, so the old one has two successors
    (the answer's `declaration_id` is the first, which a client can use to withdraw it)."""
    state["site_rows"] = [_row()]
    real = state["pep"]._post_json
    calls = []

    def second_fails(url, obj):
        calls.append(obj)
        if len(calls) == 2:
            raise urllib.error.HTTPError(url, 500, "x", {}, None)
        real(url, obj)

    state["pep"]._post_json = second_fails
    try:
        status, first = _post(site, "op-both", **_body(supersedes=OLD_ID))
    finally:
        state["pep"]._post_json = real
    assert status == 502 and first["declared"] is True and first["withdrawn"] is False
    status, again = _post(site, "op-both", **_body(supersedes=OLD_ID))
    assert status == 201 and again["superseded"] == OLD_ID, again
    new_one, retried_new, retried_old = _sent()
    assert new_one["declaration_id"] == first["declaration_id"]
    assert retried_new["declaration_id"] == again["declared"]["declaration_id"]
    assert retried_new["declaration_id"] != new_one["declaration_id"]
    assert new_one["supersedes"] == retried_new["supersedes"] == OLD_ID
    assert retried_old["declaration_id"] == OLD_ID and retried_old["status"] == "withdrawn"


def test_known_gap_two_simultaneous_supersedes_of_one_row_both_succeed(site, monkeypatch):
    """KNOWN GAP: no lock covers the read-then-post, so two supervisors can supersede one row
    at once. It should let one through and refuse the other (409), or leave one successor.
    Today both read the active row, both answer 201 and the old row is withdrawn twice."""
    import threading
    state["site_rows"] = [_row()]
    gate = threading.Barrier(2, timeout=3)
    inner = _site_shape

    def gated(table, where, columns, default_key):
        rows = inner(table, where, columns, default_key)
        if table == "site_declaration" and "declaration_id = " in where:
            try:
                gate.wait()   # both requests have read the row before either posts
            except threading.BrokenBarrierError:
                pass
        return rows

    monkeypatch.setattr(state["pep"], "_follow_shape", gated)
    answers = []
    ts = [threading.Thread(target=lambda: answers.append(
        _post(site, "op-both", **_body(supersedes=OLD_ID, reason=f"r{i}")))) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert sorted(a[0] for a in answers) == [201, 201], answers
    sent = _sent()
    assert sum(1 for r in sent if r["declaration_id"] == OLD_ID and r["status"] == "withdrawn") == 2
    assert sum(1 for r in sent if r["supersedes"] == OLD_ID and r["status"] == "active") == 2


@pytest.mark.parametrize("row", [
    None, _row(status="withdrawn"), _row(owning_tier="tier-other"),
    _row(originator_nation="CRD"), _row(releasable_to="{CRD}"),
])
def test_supersede_and_withdraw_need_an_active_declaration_the_subject_may_see(site, row):
    state["site_rows"] = [] if row is None else [row]
    status, out = _post(site, "op-atl", **_body(
        labels={"originator_nation": "ATL", "releasable_to": []}, supersedes=OLD_ID))
    assert (status, out["cause"]) == (404, "declaration is not active at this tier")
    status, out = _post(site, "op-atl", declaration_id=OLD_ID, status="withdrawn", reason="r")
    assert (status, out["cause"]) == (404, "declaration is not active at this tier")
    assert not _sent()


def test_a_hidden_declaration_answers_like_an_absent_one(site):
    state["site_rows"] = [_row(originator_nation="BDR", releasable_to="{}")]
    hidden = _post(site, "op-atl", declaration_id=OLD_ID, status="withdrawn", reason="r")
    state["site_rows"] = []
    absent = _post(site, "op-atl", declaration_id=OLD_ID, status="withdrawn", reason="r")
    strip = lambda o: {k: v for k, v in o.items() if k != "reference"}  # noqa: E731
    assert hidden[0] == absent[0] == 404 and strip(hidden[1]) == strip(absent[1])


def test_a_visible_stored_nation_the_subject_may_not_declare_is_404(site):
    # visible through releasable_to, but BDR is not one op-atl may declare for
    state["site_rows"] = [_row(originator_nation="ATL", releasable_to="{BDR}")]
    assert _post(site, "op-atl", declaration_id=OLD_ID, status="withdrawn",
                 reason="r")[0] == 404


def test_withdraw_sends_the_stored_record_with_only_its_own_fields_changed(site):
    state["site_rows"] = [_row()]
    status, out = _post(site, "op-both", declaration_id=OLD_ID, status="withdrawn",
                        reason="no longer needed")
    assert status == 200 and out["withdrawn"] == OLD_ID and out["reference"], out
    [sent] = _sent()
    stored = _site_decode(_row())
    assert {k: v for k, v in sent.items() if k not in OWN} == {
        k: v for k, v in stored.items() if k not in OWN}
    assert sent["status"] == "withdrawn" and sent["reason"] == "no longer needed"
    assert sent["declared_by"] == "op-both" and sent["declared_role"] == "edge-operator"
    assert sent["declared_at"] > stored["declared_at"]
    assert set(sent) == set(stored)


OWN = {"declared_by", "declared_at", "declared_role", "reason", "status"}


def _site_decode(row):
    return state["pep"]._site_decode(row)[0]


@pytest.mark.parametrize("row", [
    _rule_row(),
    _row(kind="exemption", asset_id="dis:1:1:7", scope_kind=None, scope_id=None, records=None,
         originator_nation=None, releasable_to=None),
    _row(supersedes="sd:tier-x:older", region_id="reg-1"),
    _row(records="{entity,logistics}"),
])
def test_the_withdrawn_record_equals_the_stored_one_for_every_kind(site, row):
    state["site_rows"] = [row]
    assert _post(site, "sup", declaration_id=OLD_ID, status="withdrawn", reason="r")[0] == 200
    [sent] = _sent()
    stored = _site_decode(row)
    assert {k: v for k, v in sent.items() if k not in OWN} == {
        k: v for k, v in stored.items() if k not in OWN}
    assert set(sent) == set(stored)


def test_withdraw_refuses_a_declaration_newer_than_the_clock(site):
    state["site_rows"] = [_row(declared_at="2999-01-01 00:00:00+00")]
    status, out = _post(site, "op-both", declaration_id=OLD_ID, status="withdrawn", reason="r")
    assert (status, out["cause"]) == (409, "declaration is newer than this gateway's clock")
    status, out = _post(site, "op-both", **_body(supersedes=OLD_ID))
    assert (status, out["cause"]) == (409, "declaration is newer than this gateway's clock")
    assert not _sent()


@pytest.mark.parametrize("bad", [
    {"kind": "weird"}, {"declared_by": ""}, {"declared_at": "not a time"},
    {"records": "{telemetry}"}, {"releasable_to": None}, {"scope_kind": "galaxy"},
    {"match": json.dumps({"country": [1]})}, {"asset_id": "dis:1:1:7"},
    {"dims": json.dumps({H: ["H1"]})},
])
def test_a_stored_row_that_does_not_decode_is_409(site, bad):
    state["site_rows"] = [_row(**bad)]
    status, out = _post(site, "op-both", declaration_id=OLD_ID, status="withdrawn", reason="r")
    assert (status, out["cause"]) == (409, "stored declaration could not be read")
    assert not _sent()


def test_the_withdraw_does_not_depend_on_status_of_a_second_post(site):
    state["site_rows"] = [_row()]
    state["status"][PATH] = 500
    assert _post(site, "op-both", declaration_id=OLD_ID, status="withdrawn", reason="r")[0] == 502


def test_withdrawing_an_exemption_is_allowed_for_the_role(site, dsite):
    state["site_rows"] = [_row(kind="exemption", asset_id="dis:1:1:7", scope_kind=None,
                               scope_id=None, records=None, originator_nation=None,
                               releasable_to=None)]
    assert _post(dsite, "op-both", declaration_id=OLD_ID, status="withdrawn",
                 reason="r")[0] == 200


# --- the switch: dims off -----------------------------------------------------
def test_dims_off_a_superseded_declaration_with_dims_is_409(site):
    state["site_rows"] = [_rule_row(dims=json.dumps({H: ["H1"]}), declared_under=POLICY_ID)]
    msg = "the stored declaration has dims and this gateway does not judge them"
    status, out = _post(site, "sup", **_body("rule", supersedes=OLD_ID))
    assert (status, out["cause"]) == (409, msg)
    status, out = _post(site, "sup", declaration_id=OLD_ID, status="withdrawn", reason="r")
    assert (status, out["cause"]) == (409, msg)
    assert not _sent()


def test_dims_off_an_exemption_beside_a_rule_with_dims_is_409(site):
    state["site_rows"] = [_rule_row(dims=json.dumps({H: ["H1"]}), declared_under=POLICY_ID)]
    status, out = _post(site, "sup", **_body("exemption"))
    assert (status, out["cause"]) == (
        409, "the stored declaration has dims and this gateway does not judge them")
    assert not _sent()


def test_dims_off_an_exemption_beside_rules_without_dims_is_accepted(site):
    state["site_rows"] = [_rule_row()]
    assert _post(site, "sup", **_body("exemption"))[0] == 201


# --- dims on ------------------------------------------------------------------
def test_dims_on_every_create_is_judged(dsite):
    assert _post(dsite, "op-both", **_body())[0] == 201   # logistics only: no label body
    status, out = _post(dsite, "op-both", **_body("rule"))
    assert (status, out["cause"]) == (400, f"dimension_missing: {H}")
    assert not [c for c in _sent() if c["kind"] == "rule"]


def test_dims_on_a_rule_with_dims_carries_them_and_the_policy(dsite):
    status, out = _post(dsite, "op-both", **_body(
        "rule", labels={"originator_nation": "ATL", "releasable_to": ["BDR"],
                        "dims": {H: ["H2", "H1"]}}))
    assert status == 201, out
    [rec] = _sent()
    assert rec["labels"]["dims"] == {H: ["H1", "H2"]} and rec["declared_under"] == POLICY_ID


def test_without_dims_the_record_has_neither_dims_nor_declared_under(site, dsite, monkeypatch):
    pep = state["pep"]
    monkeypatch.setattr(pep, "DOOR_POLICIES", pep._load_label_policy_set(str(BEFORE)))
    assert _post(dsite, "op-both", **_body("rule"))[0] == 201
    [rec] = _sent()
    assert "dims" not in rec["labels"] and "declared_under" not in rec


def test_dims_not_loaded_is_503(dsite, monkeypatch):
    monkeypatch.setattr(state["pep"], "DOOR_POLICIES", None)
    assert _post(dsite, "op-both", **_body("rule"))[0] == 503
    assert not _sent()


@pytest.mark.parametrize("records", [["logistics"], ["spares"], ["entity", "logistics"],
                                     ["logistics", "spares"]])
def test_dims_not_carried_for_logistics_only_and_mixed_records(dsite, records):
    labels = {"originator_nation": "ATL", "releasable_to": ["BDR"], "dims": {H: ["H1"]}}
    status, out = _post(dsite, "sup", **_body(
        scope={"kind": "edge", "id": "edge-a", "records": records}, labels=labels))
    assert (status, out["cause"]) == (400, "dims_not_carried"), out
    assert not _sent()


def test_exemption_with_dims_is_an_unknown_field_and_never_carries_them(dsite):
    assert _post(dsite, "sup", **_body("exemption", labels={"dims": {}}))[0] == 400
    assert _post(dsite, "sup", **_body("exemption"))[0] == 201
    assert "labels" not in _sent()[0] and "declared_under" not in _sent()[0]


@pytest.mark.parametrize("dims,status,cause", [
    ({H: "H1"}, 400, "dims_malformed"),
    ({H: ["ZZ"]}, 422, f"value_out_of_vocabulary: {H}"),
    ({}, 400, f"dimension_missing: {H}"),
    ({H: ["H1"], CANARY: ["x"]}, 400, "dimension_undeclared"),
])
def test_dims_refusals_never_echo_a_value(dsite, dims, status, cause):
    got, out = _post(dsite, "sup", **_body("rule", labels={
        "originator_nation": "ATL", "releasable_to": ["BDR"], "dims": dims}))
    assert (got, out["cause"]) == (status, cause), out
    assert CANARY not in json.dumps(out) and not _sent()


def _rule_labels(dims):
    return {"originator_nation": "ATL", "releasable_to": ["BDR"], "dims": dims}


def _stored_rule(dims, **over):
    return _rule_row(dims=json.dumps(dims), declared_under=POLICY_ID, **over)


# the five role cases: a role the policy does not name is refused, one it names is accepted
def test_b6_adding_a_holder_is_open_to_a_declaring_role(dsite):
    state["site_rows"] = [_stored_rule({H: ["H1"]})]
    for subject in ("op-both", "sup"):
        state["calls"].clear()
        status, out = _post(dsite, subject, **_body(
            "rule", labels=_rule_labels({H: ["H1", "H2"]}), supersedes=OLD_ID))
        assert status == 201, out


@pytest.mark.parametrize("subject,want", [("op-both", 403), ("sup", 201)])
def test_b6_an_empty_list_needs_the_named_role(dsite, subject, want):
    status, out = _post(dsite, subject, **_body("rule", labels=_rule_labels({H: []})))
    assert status == want, out
    if want == 403:
        assert out["cause"] == f"role_not_named_for_dimension: {H}" and not _sent()
    else:
        assert _sent()[0]["labels"]["dims"] == {H: []}


@pytest.mark.parametrize("subject,want", [("op-both", 403), ("sup", 201)])
def test_b6_a_superseding_declaration_that_drops_a_value_needs_the_named_role(
        dsite, subject, want):
    state["site_rows"] = [_stored_rule({H: ["H1", "H2"]})]
    status, out = _post(dsite, subject, **_body(
        "rule", labels=_rule_labels({H: ["H2"]}), supersedes=OLD_ID))
    assert status == want, out
    assert len(_sent()) == (2 if want == 201 else 0)


@pytest.mark.parametrize("subject,want", [("op-both", 403), ("sup", 201)])
def test_b6_a_superseding_declaration_with_other_coverage_needs_the_named_role(
        dsite, subject, want):
    state["site_rows"] = [_stored_rule({H: ["H1"]})]
    status, out = _post(dsite, subject, **_body(
        "rule", labels=_rule_labels({H: ["H1"]}), supersedes=OLD_ID, match={"country": [226]}))
    assert status == want, out
    if want == 403:
        assert out["cause"] == f"role_not_named_for_dimension: {H}"


def test_b6_the_same_coverage_is_not_a_loss(dsite):
    state["site_rows"] = [_stored_rule({H: ["H1"]})]
    assert _post(dsite, "op-both", **_body(
        "rule", labels=_rule_labels({H: ["H1"]}), supersedes=OLD_ID, reason="again"))[0] == 201


@pytest.mark.parametrize("subject,want", [("op-both", 403), ("sup", 200)])
def test_b6_withdrawing_a_declaration_with_dims_needs_the_named_role(dsite, subject, want):
    state["site_rows"] = [_stored_rule({H: ["H1"]})]
    status, out = _post(dsite, subject, declaration_id=OLD_ID, status="withdrawn", reason="r")
    assert status == want, out
    if want == 403:
        assert out["cause"] == "role_not_named_for_dimension" and not _sent()


def test_b6_withdrawing_an_empty_restrictive_value_names_no_holder(dsite):
    state["site_rows"] = [_stored_rule({H: []})]
    assert _post(dsite, "op-both", declaration_id=OLD_ID, status="withdrawn",
                 reason="r")[0] == 200


def test_superseding_a_declaration_with_no_dims_by_logistics_one_is_allowed(dsite):
    state["site_rows"] = [_row()]
    assert _post(dsite, "op-both", **_body(supersedes=OLD_ID))[0] == 201


def test_supersede_loss_needs_the_role_even_when_the_new_one_carries_no_dims(dsite):
    # the old one is a rule with a holder; the new one is a logistics-only site declaration
    state["site_rows"] = [_stored_rule({H: ["H1"]})]
    body = _body(supersedes=OLD_ID)
    status, out = _post(dsite, "op-both", **body)
    assert (status, out["cause"]) == (403, f"role_not_named_for_dimension: {H}")
    assert _post(dsite, "sup", **body)[0] == 201


# an exemption takes the asset out of every rule at this tier
@pytest.mark.parametrize("subject,want", [("op-both", 403), ("sup", 201)])
def test_an_exemption_against_a_rule_holding_a_value_needs_the_named_role(
        dsite, subject, want):
    state["site_rows"] = [_stored_rule({H: ["H1"]})]
    status, out = _post(dsite, subject, **_body("exemption"))
    assert status == want, out
    if want == 403:
        assert out["cause"] == "role_not_named_for_dimension"
        assert not _sent()


def test_an_exemption_counts_a_rule_the_subject_cannot_see(dsite):
    state["site_rows"] = [_stored_rule({H: ["H1"]}, originator_nation="CRD",
                                       releasable_to="{}")]
    pep = state["pep"]
    assert _site_shape("site_declaration", pep._site_visibility(
        {"allowed_nations": ["ATL"]}) + " AND kind = 'rule'", None, "") == []
    status, out = _post(dsite, "op-atl", **_body("exemption"))
    assert (status, out["cause"]) == (403, "role_not_named_for_dimension")
    assert not _sent()
    read = [w for t, w, c in state["shape_reads"] if "kind = 'rule'" in w][-1]
    assert "originator_nation" not in read


def test_an_exemption_beside_rules_that_hold_no_value_is_open_to_the_role(dsite):
    state["site_rows"] = [_rule_row(), _stored_rule({H: []}, declaration_id="sd:tier-x:b")]
    assert _post(dsite, "op-atl", **_body("exemption"))[0] == 201


def test_an_exemption_ignores_rules_of_another_tier_and_withdrawn_ones(dsite):
    state["site_rows"] = [
        _stored_rule({H: ["H1"]}, owning_tier="tier-other"),
        _stored_rule({H: ["H1"]}, status="withdrawn", declaration_id="sd:tier-x:w")]
    assert _post(dsite, "op-atl", **_body("exemption"))[0] == 201


def test_an_exemption_with_an_unreadable_rule_is_409(dsite):
    state["site_rows"] = [_stored_rule({H: ["H1"]}, kind="rule", match=None)]
    status, out = _post(dsite, "sup", **_body("exemption"))
    assert (status, out["cause"]) == (409, "stored declaration could not be read")


# --- GET ----------------------------------------------------------------------
def test_get_gates_and_shape(site):
    assert _req(site + "/declarations/site", None)[0] == 401
    assert _req(site + "/declarations/site", "nobody")[0] == 403
    assert _req(site + "/declarations/site", "obs-atl")[0] == 403
    state["site_rows"] = [_row(declaration_id="sd:tier-x:b"), _rule_row(),
                          _row(declaration_id="sd:tier-x:a", status="withdrawn"),
                          _row(declaration_id="sd:tier-other:z", owning_tier="tier-other")]
    status, out = _req(site + "/declarations/site", "sup")
    assert status == 200
    assert set(out) == {"owning_tier", "root", "edges", "declarations"}
    assert out["owning_tier"] == "tier-x" and out["root"] is False and out["edges"] == ["edge-a"]
    ids = [d["declaration_id"] for d in out["declarations"]]
    assert ids == sorted(ids) and len(ids) == 3 and "sd:tier-other:z" not in ids
    by_id = {d["declaration_id"]: d for d in out["declarations"]}
    assert by_id["sd:tier-x:a"]["status"] == "withdrawn"
    assert by_id[OLD_ID]["match"] == {"country": [225]}
    assert "match" not in by_id["sd:tier-x:b"] and "asset_id" not in by_id["sd:tier-x:b"]
    assert by_id["sd:tier-x:b"]["declared_at"] == "2026-12-01 10:00:00.123456+00"
    assert by_id["sd:tier-x:b"]["labels"] == {"originator_nation": "ATL", "releasable_to": ["BDR"]}
    assert by_id["sd:tier-x:b"]["scope"]["records"] == ["logistics"]


def test_get_root_flag_and_edges(site, monkeypatch):
    pep = state["pep"]
    monkeypatch.setattr(pep, "ARRIVALS_OWNING_TIER", "root")
    monkeypatch.setattr(pep, "ARRIVALS_EDGES", frozenset({"edge-b", "edge-a"}))
    out = _req(site + "/declarations/site", "sup")[1]
    assert out["root"] is True and out["edges"] == ["edge-a", "edge-b"]


def test_get_lists_only_what_the_viewer_may_see_and_every_exemption(site):
    state["site_rows"] = [
        _row(declaration_id="sd:tier-x:seen"),
        _row(declaration_id="sd:tier-x:hidden", originator_nation="BDR", releasable_to="{}"),
        _row(declaration_id="sd:tier-x:ex", kind="exemption", asset_id="dis:1:1:7",
             scope_kind=None, scope_id=None, records=None, originator_nation=None,
             releasable_to=None)]
    ids = [d["declaration_id"] for d in _req(site + "/declarations/site", "op-atl")[1]["declarations"]]
    assert ids == ["sd:tier-x:ex", "sd:tier-x:seen"]
    ids = [d["declaration_id"] for d in _req(site + "/declarations/site", "op-bdr")[1]["declarations"]]
    assert ids == ["sd:tier-x:ex", "sd:tier-x:hidden", "sd:tier-x:seen"]


def test_get_never_uses_the_label_key_filter(site):
    _req(site + "/declarations/site", "sup")
    where = [w for t, w, c in state["shape_reads"] if t == "site_declaration"][-1]
    assert "label_key" not in where and "kind IN ('exemption') OR (" in where


def test_get_with_an_undecodable_row_is_502_not_skipped(site):
    state["site_rows"] = [_row(), _row(declaration_id="sd:tier-x:bad", kind="weird")]
    status, out = _req(site + "/declarations/site", "sup")
    assert status == 502 and out["cause"] == "stored declaration could not be read"


@pytest.mark.parametrize("body", [
    _body(), _body("rule"), _body("exemption"),
    _body(scope={"kind": "tier", "id": "tier-x", "records": ["spares", "logistics"]},
          labels={"originator_nation": "BDR", "releasable_to": ["ATL"]}),
])
def test_get_canonical_equals_the_post_body_canonical(site, body):
    status, out = _post(site, "sup", **body)
    assert status == 201, out
    state["site_rows"] = [_to_row(_sent()[-1])]
    [got] = _req(site + "/declarations/site", "sup")[1]["declarations"]
    assert _canonical(got) == _canonical(body)
    assert got == {**_sent()[-1], "declared_at": state["site_rows"][0]["declared_at"]}


def test_get_canonical_equals_with_dims_left_out(dsite):
    body = _body("rule", labels=_rule_labels({H: ["H1"]}))
    assert _post(dsite, "sup", **body)[0] == 201
    state["site_rows"] = [_to_row(_sent()[-1])]
    [got] = _req(dsite + "/declarations/site", "sup")[1]["declarations"]
    assert got["labels"]["dims"] == {H: ["H1"]} and got["declared_under"] == POLICY_ID
    assert _canonical(got) == _canonical(_body("rule"))


# --- who sees a declaration with the label key filter on ------------------------
CHAIN = json.loads((DATA / "first_dimension_chain.json").read_text(encoding="utf-8"))["cases"]
NOT_ACTIVE = "declaration is not active at this tier"


@pytest.fixture
def keyed(dsite, monkeypatch):
    """The door with dims on, and the key filter on over the same policy set."""
    pep = state["pep"]
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", True)
    monkeypatch.setattr(pep, "LABEL_POLICY", None)
    monkeypatch.setattr(pep, "LABEL_POLICIES", pep._load_label_policy_set(str(AFTER)))
    return dsite


def _four_rows():
    return [_row(declaration_id="sd:tier-x:bare"),
            _stored_rule({H: []}, declaration_id="sd:tier-x:empty"),
            _stored_rule({H: ["H1"]}, declaration_id="sd:tier-x:held"),
            _row(declaration_id="sd:tier-x:ex", kind="exemption", asset_id="dis:1:1:7",
                 scope_kind=None, scope_id=None, records=None, originator_nation=None,
                 releasable_to=None)]


def _ids(url, subject="sup"):
    status, out = _req(url + "/declarations/site", subject)
    assert status == 200, out
    return [d["declaration_id"].rsplit(":", 1)[1] for d in out["declarations"]]


def test_keyed_get_judges_each_row_on_its_own_labels(keyed):
    state["site_rows"] = _four_rows()
    assert _ids(keyed) == ["bare", "empty", "ex"]
    state["holds"] = {"sup": {H: ["H2"]}}
    assert _ids(keyed) == ["bare", "empty", "ex"]
    state["holds"] = {"sup": {H: ["H1"]}}
    assert _ids(keyed) == ["bare", "empty", "ex", "held"]


def test_the_switch_off_shows_the_row_and_sends_the_same_where(dsite, monkeypatch):
    state["site_rows"] = _four_rows()
    assert _ids(dsite) == ["bare", "empty", "ex", "held"]
    pep = state["pep"]
    off = state["shape_reads"][-1]
    assert off[1] == pep.compose(
        "owning_tier = 'tier-x'", "kind IN ('exemption') OR (" + pep.policy_predicate(["ATL", "BDR"]) + ")")
    monkeypatch.setattr(pep, "_judged_keys", None)  # and nothing is judged
    assert _ids(dsite) == ["bare", "empty", "ex", "held"]


def test_keyed_a_hold_does_not_open_another_nations_row(keyed):
    state["holds"] = {"op-atl": {H: ["H1"]}}
    state["site_rows"] = [_stored_rule({H: ["H1"]}, originator_nation="BDR", releasable_to="{}")]
    assert _ids(keyed, "op-atl") == []


def test_keyed_a_policy_this_gateway_does_not_hold_is_admitted_for_nobody(keyed):
    state["holds"] = {"sup": {H: ["H1"]}}
    state["site_rows"] = [_rule_row(dims=json.dumps({H: ["H1"]}), declared_under="urn:oid:1.3.6.1.4.1.32473.99")]
    assert _ids(keyed) == []


@pytest.mark.parametrize("dims", [{}, {H: ["H9"]}, {H: "H1"}, {H: ["H1"], "colour": ["x"]}])
def test_keyed_values_the_policy_does_not_accept_are_admitted_for_nobody(keyed, dims):
    state["holds"] = {"sup": {H: ["H1", "H9"], "colour": ["x"]}}
    state["site_rows"] = [_stored_rule(dims)]
    assert _ids(keyed) == []


def test_keyed_with_no_policy_loaded_only_rows_with_no_dims_are_shown(keyed, monkeypatch):
    monkeypatch.setattr(state["pep"], "LABEL_POLICIES", None)
    state["holds"] = {"sup": {H: ["H1"]}}
    state["site_rows"] = _four_rows()
    assert _ids(keyed) == ["bare", "ex"]


def test_keyed_with_one_policy_a_row_with_no_dims_is_judged_under_it(keyed, monkeypatch):
    pep = state["pep"]
    monkeypatch.setattr(pep, "LABEL_POLICIES", None)
    state["site_rows"] = _four_rows()
    monkeypatch.setattr(pep, "LABEL_POLICY", pep._load_label_policy(str(DATA / "policy-first-dimension.json")))
    assert _ids(keyed) == ["empty", "ex"]  # its second dimension has no value on the bare row
    monkeypatch.setattr(pep, "LABEL_POLICY", pep._load_label_policy(str(DATA / "policy-nation-only.json")))
    assert _ids(keyed) == ["bare", "ex"]


@pytest.mark.parametrize("case", CHAIN, ids=lambda c: c["name"])
def test_keyed_a_declaration_is_judged_by_the_key_a_record_with_its_labels_has(keyed, case):
    got = state["pep"]._site_entry({"originator_nation": case["originator_nation"],
                                    "releasable_to": case["releasable_to"],
                                    "dims": case["dims"]}, POLICY_ID)
    want = case["expect"]
    assert got == ((want["label_key"], want["body"]) if "label_key" in want else None)


def test_keyed_a_row_with_no_dims_has_the_nation_only_policys_key(keyed):
    pep = state["pep"]
    key, body = pep._site_entry({"originator_nation": "ATL", "releasable_to": ["BDR"]}, POLICY_ID)
    assert key.startswith("lk1:") and body["policy"] == pep.LABEL_POLICIES.no_body != POLICY_ID
    assert pep._site_entry({"originator_nation": "atl", "releasable_to": []}, None) is None


HIDDEN_WRITES = [lambda i: {"declaration_id": i, "status": "withdrawn", "reason": "r"},
                 lambda i: _body("rule", labels=_rule_labels({H: ["H1", "H2"]}), supersedes=i)]


@pytest.mark.parametrize("write", HIDDEN_WRITES, ids=["withdraw", "supersede"])
def test_keyed_a_hidden_row_reads_as_not_found_to_a_write(keyed, write):
    state["site_rows"] = [_stored_rule({H: ["H1"]})]
    status, hidden = _post(keyed, "sup", **write(OLD_ID))
    assert (status, hidden["cause"]) == (404, NOT_ACTIVE) and not _sent()
    state["site_rows"] = []
    status, absent = _post(keyed, "sup", **write(OLD_ID))
    assert status == 404
    for out in (hidden, absent):
        out.pop("reference", None)
    assert hidden == absent
    state["site_rows"] = [_stored_rule({H: ["H1"]})]
    state["holds"] = {"sup": {H: ["H1"]}}
    assert _post(keyed, "sup", **write(OLD_ID))[0] in (200, 201) and _sent()


def test_keyed_an_exemption_still_counts_a_rule_the_subject_cannot_see(keyed):
    state["site_rows"] = [_stored_rule({H: ["H1"]})]
    assert _ids(keyed, "op-atl") == []
    status, out = _post(keyed, "op-atl", **_body("exemption"))
    assert (status, out["cause"]) == (403, "role_not_named_for_dimension") and not _sent()


def test_keyed_no_value_is_logged(keyed, caplog):
    state["site_rows"] = [_rule_row(dims=json.dumps({H: ["H1"]}), declared_under="urn:oid:1.3.6.1.4.1.32473.99"),
                          _stored_rule({H: [CANARY]}, declaration_id="sd:tier-x:c")]
    with caplog.at_level(logging.DEBUG):
        assert _ids(keyed) == []
        _post(keyed, "sup", declaration_id=OLD_ID, status="withdrawn", reason="r")
    assert CANARY not in caplog.text and "H1" not in caplog.text


# --- nothing private in a log line or a decision ------------------------------
def test_no_canary_in_any_log_line_or_answer(dsite, caplog):
    canary_nation, canary_match = "NATION-" + CANARY, "^MATCH-" + CANARY
    reason = "REASON " + CANARY
    answers = []
    with caplog.at_level(logging.DEBUG):
        bodies = [
            _body(reason=reason),
            _body("rule", reason=reason, match={"marking": canary_match},
                  labels=_rule_labels({H: [CANARY]})),
            _body("rule", reason=reason, match={"marking": "(" + CANARY}),
            _body("rule", reason=reason, labels=_rule_labels({CANARY: ["x"]})),
            _body("rule", reason=reason, labels={"originator_nation": canary_nation,
                                                 "releasable_to": []}),
            _body(labels={"originator_nation": "ATL", "releasable_to": [canary_nation]},
                  reason=reason),
            _body("rule", reason=reason, labels=_rule_labels({H: []}), match={"marking": canary_match}),
            _body("rule", reason=reason, labels=_rule_labels({H: ["H1"]}),
                  match={"marking": canary_match}, extra=CANARY),
            _body("rule", reason=reason, scope={"kind": "edge", "id": "edge-a",
                                                "records": [CANARY]}),
            _body("rule", reason=reason, labels={"originator_nation": "ATL", "releasable_to": [],
                                                 CANARY: 1}),
            _body("exemption", reason=reason, asset_id=...),
        ]
        for subject in ("op-both", "sup", "op-atl"):
            for b in bodies:
                answers.append(_post(dsite, subject, **b))
        state["site_rows"] = [_stored_rule({H: ["H1", "H2"]}, reason=reason,
                                           match=json.dumps({"marking": canary_match}))]
        answers.append(_post(dsite, "op-both", declaration_id=OLD_ID, status="withdrawn",
                             reason=reason))
        answers.append(_post(dsite, "op-both", **_body("exemption", reason=reason)))
        state["electric_down"] = state["pep"].ElectricUnavailable(CANARY)
        answers.append(_post(dsite, "op-both", **_body(supersedes=OLD_ID, reason=reason)))
    text = "\n".join(r.getMessage() for r in caplog.records) + json.dumps([a for a in answers if a[0] >= 400])
    assert any(a[0] == 201 for a in answers)   # an accepted answer echoes its own record
    for canary in (CANARY, canary_nation, canary_match, reason):
        assert canary not in text, canary
    assert any("SITE DECLARATION REFUSED" in r.getMessage() for r in caplog.records)


def test_a_refusal_records_a_denied_decision_and_an_accept_an_allowed_one(site, caplog):
    with caplog.at_level(logging.INFO):
        assert _post(site, "op-both", **_body(kind="other"))[0] == 400
        assert _post(site, "op-both", **_body())[0] == 201
        state["site_rows"] = [_row()]
        assert _post(site, "op-both", declaration_id=OLD_ID, status="withdrawn",
                     reason="r")[0] == 200
    lines = _decisions(caplog)
    assert any(not d["allowed"] and d["resource"] == "declaration:site" for d in lines), lines
    assert any(d["allowed"] and d["reason"].startswith("declared; id=sd:tier-x:")
               and d["reason"].endswith(" kind=site supersedes=-") for d in lines), lines
    assert any(d["reason"] == f"withdrawn; id={OLD_ID} kind=site" for d in lines), lines


def test_the_decision_line_names_policy_dimensions_and_widened(dsite, caplog):
    with caplog.at_level(logging.INFO):
        assert _post(dsite, "sup", **_body("rule", labels=_rule_labels({H: []})))[0] == 201
    lines = [d["reason"] for d in _decisions(caplog)]
    assert any(f"declared_under={POLICY_ID} dims={H} widened={H}" in m for m in lines), lines


def test_a_partial_supersede_failure_is_an_allowed_decision_that_says_so(site, caplog):
    state["site_rows"] = [_row()]
    real = state["pep"]._post_json
    n = []

    def second_fails(url, obj):
        n.append(1)
        if len(n) == 2:
            raise OSError("down")
        real(url, obj)

    state["pep"]._post_json = second_fails
    try:
        with caplog.at_level(logging.INFO):
            assert _post(site, "op-both", **_body(supersedes=OLD_ID))[0] == 502
    finally:
        state["pep"]._post_json = real
    assert any(d["allowed"] and "the superseded one is still active" in d["reason"]
               for d in _decisions(caplog)), _decisions(caplog)


# --- the projector accepts every record the door sends ------------------------
PROJECTOR_CHECK = """
import json, sys
sys.path.insert(0, sys.argv[1])
from handlers import site_declaration as h
out = []
for rec in json.load(sys.stdin):
    try:
        out.append(h.handle(rec["declaration_id"], rec) is not None)
    except Exception as exc:
        out.append(False)
print(json.dumps(out))
"""


def test_the_projector_handler_accepts_every_record_the_door_sends(dsite):
    if not (PROJECTOR_SRC / "handlers" / "site_declaration.py").is_file():
        pytest.skip("wt/projector-site is not beside this worktree: check by hand")
    state["site_rows"] = [_stored_rule({H: ["H1", "H2"]}),
                          _row(declaration_id="sd:tier-x:plain")]
    pep = state["pep"]
    posts = [
        _body(), _body(scope={"kind": "edge", "id": "edge-a", "records": ["spares", "logistics"]},
                       labels={"originator_nation": "ATL", "releasable_to": []}),
        _body("rule", labels=_rule_labels({H: ["H1"]})),
        _body("rule", labels=_rule_labels({H: []}), match={"geofence": {
            "south": 0, "west": 1, "north": 2, "east": 3}}),
        _body("exemption"),
    ]
    for body in posts:
        status, out = _post(dsite, "sup", **body)
        if status != 201:
            assert status == 400 and out["cause"] == "dims_not_carried", (body, out)
    # a supersede (new record and withdrawn old) and a plain withdraw
    assert _post(dsite, "sup", **_body("rule", labels=_rule_labels({H: ["H1"]}),
                                       supersedes=OLD_ID))[0] == 201
    state["site_rows"] = [_row()]
    assert _post(dsite, "sup", declaration_id=OLD_ID, status="withdrawn", reason="r")[0] == 200
    recs = _sent()
    assert len(recs) >= 6 and {r["kind"] for r in recs} == {"site", "rule", "exemption"}
    assert {r["status"] for r in recs} == {"active", "withdrawn"}
    env_vars = {k: v for k, v in os.environ.items()}
    proc = subprocess.run([sys.executable, "-I", "-c", PROJECTOR_CHECK, str(PROJECTOR_SRC)],
                          input=json.dumps(recs), capture_output=True, text=True, env=env_vars,
                          cwd=str(PROJECTOR_SRC))
    if proc.returncode != 0 and "No module" in proc.stderr:
        pytest.skip("the projector handler is not importable here: check by hand")
    assert proc.returncode == 0, proc.stderr[-400:]
    assert json.loads(proc.stdout) == [True] * len(recs)
    assert pep is not None
