"""GET /region/fleet-summary, /region/top-factors, /region/wear-trends.

Topaz is a real local server; the Electric shape reads are stubbed at
`pep._follow_shape`. Everything here is synthetic: invented nations ATL and
BDR, invented ids, class keys built from the test registry.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
NATION_ONLY = HERE / "testdata" / "policy-nation-only.json"

ENT = {"viewer-atl": (["ATL"], "observer"),
       "viewer-bdr": (["BDR"], "observer"),
       "viewer-none": ([], "observer")}
state: dict = {}

ROUTES = {
    "/region/fleet-summary": "region_fleet_summary",
    "/region/top-factors": "region_top_factors",
    "/region/wear-trends": "region_wear_trends",
}
CANARY = "ROW-CANARY-5C1E"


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


def _serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture(scope="module")
def env():
    topaz = _serve(FakeTopaz)
    os.environ["OPENDDIL_ELECTRIC_URL"] = "http://127.0.0.1:1"
    os.environ["OPENDDIL_TOPAZ_URL"] = f"http://127.0.0.1:{topaz.server_port}"
    os.environ.pop("OPENDDIL_OIDC_ISSUER", None)
    sys.path.insert(0, str(HERE))
    sys.modules.pop("pep", None)
    import pep  # noqa: PLC0415

    pep.AUTH_MODE = "header"
    pep_srv = _serve(pep.Pep)
    yield pep, f"http://127.0.0.1:{pep_srv.server_port}"
    for s in (topaz, pep_srv):
        s.shutdown()


def _fake_shape(table, where, columns, default_key):
    if table == "label_registry":
        return [dict(r) for r in state["registry"]]
    state["reads"].append((table, where, columns))
    if state.get("electric_down"):
        raise state["electric_down"]
    # Like the store: only the columns asked for come back.
    return [{k: v for k, v in r.items() if k in columns}
            for r in state["rows"].get(table, [])]


@pytest.fixture
def rig(env, monkeypatch):
    pep, base = env
    state.update(reads=[], rows={}, registry=[], electric_down=None, records=[])
    monkeypatch.setattr(pep, "_follow_shape", _fake_shape)
    monkeypatch.setattr(pep, "_label_registry_cache", None)
    monkeypatch.setattr(pep, "_label_registry_failures", 0)
    monkeypatch.setattr(pep, "_label_registry_next_try", 0.0)
    monkeypatch.setattr(pep, "LABEL_REGISTRY_REFRESH_S", 0.0)
    monkeypatch.setattr(pep, "LABEL_REGISTRY_MAX_STALE_S", 0.0)
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", False)
    monkeypatch.setattr(pep, "LABEL_POLICY", None)
    monkeypatch.setattr(pep, "LABEL_POLICIES", None)
    monkeypatch.setattr(pep, "record_decision",
                        lambda **f: state["records"].append(f))
    return pep, base


def _key_filter_on(pep, monkeypatch):
    """Key filter on, a registry holding one ATL class and one BDR class.
    Returns (atl_key, bdr_key)."""
    from openddil_labels import rollup  # noqa: PLC0415

    policy = pep._load_label_policy(str(NATION_ONLY))
    monkeypatch.setattr(pep, "LABEL_POLICY", policy)
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", True)
    keys = {}
    for nation in ("ATL", "BDR"):
        label = {"nation": {"rollup": True, "release": [nation]}}
        key, body = rollup.class_key(label, policy.declaration)
        state["registry"].append({"label_key": key, "label": json.dumps(body)})
        keys[nation] = key
    return keys["ATL"], keys["BDR"]


def _get(base, path, subject="viewer-atl", method="GET"):
    req = urllib.request.Request(base + path, method=method,
                                 data=b"" if method == "POST" else None)
    if subject:
        req.add_header("X-OpenDDIL-Subject", subject)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _rows(table, key):
    base = {"region_id": "r2", "releasability_class": CANARY, "label_key": key,
            "observed_at": "2026-02-01T00:00:00Z"}
    if table == "region_fleet_summary":
        good = [dict(base, nominal="3", asset_count="3"),
                dict(base, region_id="r1", nominal=1, asset_count=1)]
        bad = dict(base, nominal="x" + CANARY)
    elif table == "region_top_factors":
        good = [dict(base, factors=json.dumps([{"factor_id": "f1", "count": 2}])),
                dict(base, region_id="r1", factors=[{"factor_id": "f1", "count": 1}])]
        bad = dict(base, factors=CANARY)
    else:
        comp = {"component_id": "c1", "unit": "h", "mean_rul_remaining": 10,
                "asset_count": 1}
        good = [dict(base, components=json.dumps([comp])),
                dict(base, region_id="r1", components=[comp])]
        bad = dict(base, components=CANARY)
    return good, bad


# ---- the refusals --------------------------------------------------------------
@pytest.mark.parametrize("path", ROUTES)
def test_no_subject_is_401_and_nothing_is_read(rig, path):
    _pep, base = rig
    state["rows"][ROUTES[path]] = [{"region_id": CANARY}]
    status, body = _get(base, path, subject=None)
    assert status == 401
    assert state["reads"] == []
    assert CANARY.encode() not in body


@pytest.mark.parametrize("path", ROUTES)
def test_pdp_unavailable_is_503_and_nothing_is_read(rig, monkeypatch, path):
    pep, base = rig

    def down(subject):
        raise pep.AuthzUnavailable("topaz down")

    monkeypatch.setattr(pep, "ask_topaz", down)
    state["rows"][ROUTES[path]] = [{"region_id": CANARY}]
    status, body = _get(base, path)
    assert status == 503
    assert state["reads"] == []
    assert CANARY.encode() not in body


@pytest.mark.parametrize("subject", ["nobody", "viewer-none"])
@pytest.mark.parametrize("path", ROUTES)
def test_a_subject_with_no_allow_is_refused_and_nothing_is_read(rig, path, subject):
    _pep, base = rig
    state["rows"][ROUTES[path]] = [{"region_id": CANARY}]
    status, body = _get(base, path, subject=subject)
    assert status == 403
    assert state["reads"] == []
    assert CANARY.encode() not in body
    assert [r["outcome"] for r in state["records"]] == ["deny"]


@pytest.mark.parametrize("path", ROUTES)
def test_electric_unavailable_is_502_with_no_row_data(rig, path):
    pep, base = rig
    state["electric_down"] = pep.ElectricUnavailable("down")
    state["rows"][ROUTES[path]] = [{"region_id": CANARY}]
    status, body = _get(base, path)
    assert status == 502
    assert len(state["reads"]) == 1
    assert CANARY.encode() not in body
    assert not [r for r in state["records"] if r["outcome"] == "allow"]


# ---- the filter and the columns --------------------------------------------------
@pytest.mark.parametrize("path", ROUTES)
def test_where_is_the_row_filter_with_the_key_filter_off(rig, path):
    pep, base = rig
    table = ROUTES[path]
    status, _ = _get(base, path + "?where=true&table=other&columns=x")
    assert status == 200
    (read_table, where, columns), = state["reads"]
    assert read_table == table
    assert where == pep.compose(None, pep.row_filter({"nation": ["ATL"]}, table))
    assert where == pep.policy_predicate(["ATL"])
    # no label column is named with the key filter off: a store without the
    # label columns must still serve this read
    assert "label_key" not in columns and "region_id" in columns
    assert "releasability_class" in columns   # the second half of the primary key
    assert set(columns) <= {"region_id", "releasability_class",
                            "observed_at", "nominal", "degraded", "critical",
                            "non_operational", "destroyed", "deactivated", "removed",
                            "asset_count", "factors", "components"}


@pytest.mark.parametrize("path", ROUTES)
def test_where_is_the_row_filter_with_the_key_filter_on(rig, monkeypatch, path):
    pep, base = rig
    table = ROUTES[path]
    atl_key, bdr_key = _key_filter_on(pep, monkeypatch)
    for subject, nation, own, other in (("viewer-atl", "ATL", atl_key, bdr_key),
                                        ("viewer-bdr", "BDR", bdr_key, atl_key)):
        state["reads"].clear()
        status, _ = _get(base, path, subject=subject)
        assert status == 200
        (_t, where, columns), = state["reads"]
        assert where == pep.compose(None, pep.row_filter({"nation": [nation]}, table))
        assert own in where and other not in where
        assert "label_key" in columns and "releasability_class" in columns
        assert columns.count("label_key") == 1


def test_columns_per_table(rig):
    pep, base = rig
    seen = {}
    for path, table in ROUTES.items():
        _get(base, path)
    for table, _w, columns in state["reads"]:
        seen[table] = columns
    assert "nominal" in seen["region_fleet_summary"] and "factors" not in seen["region_fleet_summary"]
    assert "factors" in seen["region_top_factors"] and "components" not in seen["region_top_factors"]
    assert "components" in seen["region_wear_trends"]
    for columns in seen.values():
        assert columns[:2] == ["region_id", "releasability_class"]
        assert "label_key" not in columns and "label" not in columns


# ---- the body ---------------------------------------------------------------------
@pytest.mark.parametrize("path", ROUTES)
def test_body_is_combined_sorted_and_counts_a_left_out_row(rig, path):
    _pep, base = rig
    table = ROUTES[path]
    good, bad = _rows(table, "lk2:keyvalue-1")
    state["rows"][table] = [good[0], bad, good[1]]
    status, raw = _get(base, path)
    assert status == 200
    body = json.loads(raw)
    assert list(body) == ["regions", "rows_left_out"]
    assert body["rows_left_out"] == 1
    assert [r["region_id"] for r in body["regions"]] == ["r1", "r2"]
    # the bad row (region r2) is out whole; its siblings still count
    r2 = body["regions"][1]
    assert r2["partial_count"] == 1
    if table == "region_fleet_summary":
        assert r2["nominal"] == 3 and body["regions"][0]["nominal"] == 1
    assert CANARY.encode() not in raw
    assert b"label_key" not in raw and b"keyvalue-1" not in raw


def test_two_keyed_rows_of_a_region_are_added_and_not_lossy(rig, monkeypatch):
    pep, base = rig
    _key_filter_on(pep, monkeypatch)
    row = {"region_id": "r1", "observed_at": "2026-02-01T00:00:00Z",
           "factors": [{"factor_id": "f", "count": 2}]}
    state["rows"]["region_top_factors"] = [dict(row, label_key="k1"),
                                           dict(row, label_key="k2")]
    _status, raw = _get(base, "/region/top-factors")
    region = json.loads(raw)["regions"][0]
    assert region["factors"][0]["count"] == 4 and region["merged_lossy"] is False
    state["rows"]["region_top_factors"][1]["label_key"] = None
    _status, raw = _get(base, "/region/top-factors")
    assert json.loads(raw)["regions"][0]["merged_lossy"] is True


def test_with_the_key_filter_off_no_key_is_read_and_a_merge_is_lossy(rig):
    """The key column is not asked for, so two rows of one region count as
    keyless whatever the store holds: added, and marked lossy."""
    _pep, base = rig
    row = {"region_id": "r1", "observed_at": "2026-02-01T00:00:00Z",
           "factors": [{"factor_id": "f", "count": 2}]}
    state["rows"]["region_top_factors"] = [dict(row, label_key="k1"),
                                           dict(row, label_key="k2")]
    status, raw = _get(base, "/region/top-factors")
    assert status == 200
    region = json.loads(raw)["regions"][0]
    assert region["factors"][0]["count"] == 4 and region["partial_count"] == 2
    assert region["merged_lossy"] is True
    state["rows"]["region_top_factors"] = [dict(row, label_key="k1")]
    _status, raw = _get(base, "/region/top-factors")
    assert json.loads(raw)["regions"][0]["merged_lossy"] is False


# ---- the decision record and the log -------------------------------------------------
@pytest.mark.parametrize("key_filter", [False, True])
@pytest.mark.parametrize("path", ROUTES)
def test_decision_record_and_no_class_key_anywhere(rig, monkeypatch, caplog, path, key_filter):
    pep, base = rig
    table = ROUTES[path]
    registry_keys = ()
    if key_filter:
        registry_keys = _key_filter_on(pep, monkeypatch)
    row_key = "lk2:rowkey-" + CANARY
    good, bad = _rows(table, row_key)
    state["rows"][table] = [good[0], bad, good[1]]
    with caplog.at_level(logging.DEBUG):
        status, raw = _get(base, path)
    assert status == 200
    (rec,) = state["records"]
    expected = {"outcome": "allow", "subject": "viewer-atl", "resource": path,
                "policy_version": "p1", "corpus_version": "c1",
                "allowed_nations": ["ATL"], "table": table,
                "rows_read": 3, "regions": 2, "rows_left_out": 1}
    for k, v in expected.items():
        assert rec[k] == v, k
    assert rec["decision_id"]
    (_t, where, _c), = state["reads"]
    if key_filter:
        assert rec["predicate"] == pep.compose(None, pep._class_where_logged(where))
        assert "<admitted class keys>" in rec["predicate"]
        assert rec["filter"] == "class_key_or_predicate"
        assert rec["admitted_class_keys"] == 1
    else:
        assert rec["predicate"] == where
        assert rec["filter"] == "predicate"
    texts = [json.dumps(rec, sort_keys=True), raw.decode(), caplog.text]
    for text in texts:
        for k in (*registry_keys, row_key):
            assert k not in text
    # the one log line for the left-out row: route, count, shape words only
    lines = [r.getMessage() for r in caplog.records if "left rows out" in r.getMessage()]
    assert len(lines) == 1
    assert path in lines[0] and "rows_left_out=1" in lines[0]
    assert CANARY not in caplog.text


@pytest.mark.parametrize("path", ROUTES)
def test_no_log_line_and_no_left_out_when_all_rows_read(rig, caplog, path):
    _pep, base = rig
    table = ROUTES[path]
    good, _bad = _rows(table, None)
    state["rows"][table] = good
    with caplog.at_level(logging.DEBUG):
        status, raw = _get(base, path)
    assert status == 200 and json.loads(raw)["rows_left_out"] == 0
    assert "left rows out" not in caplog.text


# ---- paths and methods ------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/region/other", "/region/", "/region", "/region/fleet-summary/x"])
def test_other_region_paths_are_still_unknown(rig, path):
    _pep, base = rig
    status, body = _get(base, path)
    assert status == 404 and b"unknown path" in body
    assert state["reads"] == []


@pytest.mark.parametrize("path", ROUTES)
def test_post_is_not_served_as_a_read(rig, path):
    _pep, base = rig
    status, body = _get(base, path, method="POST")
    assert status == 404 and b"unknown path" in body
    assert state["reads"] == []
