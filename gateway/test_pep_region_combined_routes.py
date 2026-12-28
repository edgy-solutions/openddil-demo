"""GET /region/fleet-summary, /region/top-factors, /region/wear-trends.

Topaz is a real local server; the Electric shape reads are stubbed at
`pep._follow_shape`. Everything here is synthetic: invented nations ATL and
BDR, invented ids, class keys built from the test registry.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
NATION_ONLY = HERE / "testdata" / "policy-nation-only.json"
TWO_DIM = HERE / "testdata" / "policy-first-dimension.json"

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


# ---- a stand-in for the store's reading of the row filter ----------------------
# Only the clause shapes row_filter builds are understood. Any other text is
# an assertion failure, so a changed clause cannot pass by admitting every row.
_NATION_RULE = re.compile(
    r"\(originator_nation IS NOT NULL AND originator_nation IN \((?P<lst>[^()]*)\)\)"
    r" OR \(releasable_to IS NOT NULL AND releasable_to && ARRAY\[(?P<arr>[^\[\]]*)\]::text\[\]\)")
_KEYS_OR_NATION = re.compile(
    r"\(\(label_key IN \((?P<keys>[^()]*)\)\) OR \(label_key IS NULL AND \((?P<nation>.*)\)\)\)")
_KEYLESS_NATION = re.compile(r"\(label_key IS NULL AND \((?P<nation>.*)\)\)")


def _quoted(text):
    return re.findall(r"'([^']*)'", text)


def _nation_rule_admits(clause, row):
    if clause == "false":
        return False
    m = _NATION_RULE.fullmatch(clause)
    assert m, f"a nation rule this stand-in does not read: {clause}"
    nations = _quoted(m["lst"])
    assert nations and nations == _quoted(m["arr"])
    origin, releasable = row.get("originator_nation"), row.get("releasable_to")
    return ((origin is not None and origin in nations)
            or (releasable is not None and bool(set(releasable) & set(nations))))


def _where_admits(where, row):
    key = row.get("label_key")
    m = _KEYS_OR_NATION.fullmatch(where)
    if m:
        keys = _quoted(m["keys"])
        assert keys
        return ((key is not None and key in keys)
                or (key is None and _nation_rule_admits(m["nation"], row)))
    m = _KEYLESS_NATION.fullmatch(where)
    if m:
        return key is None and _nation_rule_admits(m["nation"], row)
    return _nation_rule_admits(where, row)


def _fake_shape(table, where, columns, default_key):
    if table == "label_registry":
        if state.get("registry_down"):
            raise state["registry_down"]
        return [dict(r) for r in state["registry"]]
    state["reads"].append((table, where, columns))
    if state.get("electric_down"):
        raise state["electric_down"]
    rows = state["rows"].get(table, [])
    if state.get("apply_where"):
        # The filter is read against the whole stored row, as the store does.
        rows = [r for r in rows if _where_admits(where, r)]
    # Like the store: only the columns asked for come back.
    return [{k: v for k, v in r.items() if k in columns} for r in rows]


@pytest.fixture
def rig(env, monkeypatch):
    pep, base = env
    state.update(reads=[], rows={}, registry=[], electric_down=None, records=[],
                 registry_down=None, apply_where=False)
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
        # every count column, as the store returns a row
        zeros = dict.fromkeys(("degraded", "critical", "non_operational",
                               "destroyed", "deactivated", "removed"), 0)
        good = [dict(base, **zeros, nominal="3", asset_count="3"),
                dict(base, **zeros, region_id="r1", nominal=1, asset_count=1)]
        bad = dict(base, **zeros, nominal="x" + CANARY, asset_count=1)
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
    if table == "region_top_factors":
        # every top-factors answer says its counts may come from cut lists
        assert list(body) == ["regions", "rows_left_out", "factors_may_be_cut"]
        assert body["factors_may_be_cut"] is True
    else:
        assert list(body) == ["regions", "rows_left_out"]
    assert body["rows_left_out"] == 1
    assert [r["region_id"] for r in body["regions"]] == ["r1", "r2"]
    # the bad row (region r2) is out whole; its siblings still count, and the
    # region says it lost a row
    r1, r2 = body["regions"]
    assert r2["partial_count"] == 1 and r2["rows_left_out"] == 1
    assert r1["partial_count"] == 1 and r1["rows_left_out"] == 0
    assert "merged_lossy" in r1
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


@pytest.mark.parametrize("path", ROUTES)
def test_a_region_whose_rows_were_all_left_out_is_still_in_the_body(rig, path):
    _pep, base = rig
    table = ROUTES[path]
    good, bad = _rows(table, None)
    state["rows"][table] = [dict(bad, region_id="r9"), good[1]]
    status, raw = _get(base, path)
    assert status == 200
    body = json.loads(raw)
    assert [r["region_id"] for r in body["regions"]] == ["r1", "r9"]
    r9 = body["regions"][1]
    assert r9["partial_count"] == 0 and r9["rows_left_out"] == 1
    data = [v for k, v in r9.items()
            if k not in ("region_id", "partial_count", "rows_left_out", "merged_lossy")]
    assert data and all(v is None for v in data)
    assert CANARY.encode() not in raw


def test_a_null_fleet_count_is_left_out_and_never_served_as_zero(rig):
    _pep, base = rig
    good, _bad = _rows("region_fleet_summary", None)
    state["rows"]["region_fleet_summary"] = [dict(good[1], destroyed=None, nominal=50)]
    status, raw = _get(base, "/region/fleet-summary")
    body = json.loads(raw)
    assert status == 200 and body["rows_left_out"] == 1
    (r1,) = body["regions"]
    assert r1["destroyed"] is None and r1["nominal"] is None
    assert r1["rows_left_out"] == 1


def test_fleet_entries_carry_the_lossy_mark(rig):
    _pep, base = rig
    good, _bad = _rows("region_fleet_summary", None)
    state["rows"]["region_fleet_summary"] = [good[1], dict(good[1], nominal=2)]
    _status, raw = _get(base, "/region/fleet-summary")
    (r1,) = json.loads(raw)["regions"]
    assert r1["nominal"] == 3 and r1["merged_lossy"] is True


# ---- the read applies the filter: a row outside the viewer's admission is absent ----
def _class_rows(table, atl_key, bdr_key):
    """Five rows that differ only in who may read them. The value 1 marks a
    row the ATL viewer may read, 100 and up one it may not."""
    def row(region, key, origin, n):
        r = {"region_id": region, "releasability_class": f"class-{n}-{key or origin}",
             "label_key": key, "originator_nation": origin, "releasable_to": None,
             "observed_at": "2026-02-01T00:00:00Z"}
        if table == "region_fleet_summary":
            r.update(dict.fromkeys(("degraded", "critical", "non_operational",
                                    "destroyed", "deactivated", "removed"), 0),
                     nominal=n, asset_count=n)
        elif table == "region_top_factors":
            r["factors"] = [{"factor_id": "f1", "count": n}]
        else:
            r["components"] = [{"component_id": "c1", "unit": "h",
                                "mean_rul_remaining": n, "asset_count": 1}]
        return r
    return [row("r1", atl_key, "ATL", 1),
            row("r1", bdr_key, "BDR", 100),
            row("r1", None, "ATL", 1),
            row("r1", None, "BDR", 1000),
            row("r2", bdr_key, "BDR", 10000)]


def _r1_value(table, region):
    if table == "region_fleet_summary":
        return region["nominal"]
    if table == "region_top_factors":
        return region["factors"][0]["count"]
    return region["components"][0]["mean_rul_remaining"]


@pytest.mark.parametrize("path", ROUTES)
def test_key_filter_on_a_row_of_another_class_is_absent(rig, monkeypatch, path):
    pep, base = rig
    table = ROUTES[path]
    atl_key, bdr_key = _key_filter_on(pep, monkeypatch)
    state["apply_where"] = True
    state["rows"][table] = _class_rows(table, atl_key, bdr_key)
    status, raw = _get(base, path, subject="viewer-atl")
    assert status == 200
    body = json.loads(raw)
    # r2 holds only a BDR class row: the region is not in the answer at all
    assert [r["region_id"] for r in body["regions"]] == ["r1"]
    (r1,) = body["regions"]
    assert r1["partial_count"] == 2 and r1["rows_left_out"] == 0
    # the keyed ATL row and the keyless ATL row, and nothing of the three others
    assert _r1_value(table, r1) == (1 if table == "region_wear_trends" else 2)
    assert body["rows_left_out"] == 0
    (rec,) = state["records"]
    assert rec["rows_read"] == 2 and rec["regions"] == 1
    # the other viewer gets the other three rows, and both of its regions
    state["records"].clear()
    _status, raw = _get(base, path, subject="viewer-bdr")
    assert [(r["region_id"], r["partial_count"]) for r in json.loads(raw)["regions"]] == [
        ("r1", 2), ("r2", 1)]


@pytest.mark.parametrize("path", ROUTES)
def test_key_filter_off_a_row_of_another_nation_is_absent(rig, path):
    _pep, base = rig
    table = ROUTES[path]
    state["apply_where"] = True
    state["rows"][table] = _class_rows(table, None, None)
    status, raw = _get(base, path, subject="viewer-atl")
    assert status == 200
    (r1,) = json.loads(raw)["regions"]
    assert r1["region_id"] == "r1" and r1["partial_count"] == 2
    assert _r1_value(table, r1) == (1 if table == "region_wear_trends" else 2)


@pytest.mark.parametrize("registry", ["empty", "unavailable"])
@pytest.mark.parametrize("path", ROUTES)
def test_key_filter_on_with_no_registry_no_keyed_row_is_read(rig, monkeypatch, path, registry):
    """The switch is on and the registry holds nothing, or cannot be read: no
    class key is admitted, so no keyed row is read, whoever it belongs to. A
    keyless row is still read by the nation rule."""
    pep, base = rig
    table = ROUTES[path]
    atl_key, bdr_key = _key_filter_on(pep, monkeypatch)
    if registry == "empty":
        state["registry"].clear()
    else:
        state["registry_down"] = pep.ElectricUnavailable("registry down")
    state["apply_where"] = True
    state["rows"][table] = _class_rows(table, atl_key, bdr_key)
    status, raw = _get(base, path, subject="viewer-atl")
    assert status == 200
    (_t, where, _c), = state["reads"]
    assert "label_key IN" not in where and where.startswith("(label_key IS NULL AND (")
    (r1,) = json.loads(raw)["regions"]
    assert r1["region_id"] == "r1" and r1["partial_count"] == 1
    assert _r1_value(table, r1) == 1
    (rec,) = state["records"]
    assert rec["rows_read"] == 1


def test_the_stand_in_refuses_a_clause_it_does_not_read():
    with pytest.raises(AssertionError):
        _where_admits("true", {"label_key": None, "originator_nation": "ATL"})
    with pytest.raises(AssertionError):
        _where_admits("(label_key IS NULL AND (true))", {"label_key": None})



# ---- a row the nation rule admits and the label rule does not -------------------------
def _nation_admitted_class_row(pep, monkeypatch, table, case):
    """One keyed region row whose nation columns admit the ATL viewer and whose
    class key does not. "holder": a two-dimension policy, a class released to
    ATL for holder H1 only, read by an ATL viewer who holds no holder value.
    "release": a nation-only policy, a class released to BDR only, on a row
    whose own nation columns name ATL."""
    from openddil_labels import rollup  # noqa: PLC0415

    if case == "holder":
        policy = pep._load_label_policy(str(TWO_DIM))
        label = {"nation": {"rollup": True, "release": ["ATL"]},
                 "data_rights_holder": ["H1"]}
    else:
        policy = pep._load_label_policy(str(NATION_ONLY))
        label = {"nation": {"rollup": True, "release": ["BDR"]}}
    monkeypatch.setattr(pep, "LABEL_POLICY", policy)
    key, body = rollup.class_key(label, policy.declaration)
    state["registry"].append({"label_key": key, "label": json.dumps(body)})
    row = dict(_class_rows(table, key, None)[0], region_id="r3",
               originator_nation="ATL", releasable_to=["ATL"])
    return key, row


@pytest.mark.parametrize("case", ["holder", "release"])
@pytest.mark.parametrize("path", ROUTES)
def test_a_row_the_nation_rule_admits_and_the_label_rule_does_not_gives_no_row(
        rig, monkeypatch, path, case):
    """The region class rows are read by the label rule (the class key), not
    by the nation rule. A keyed row whose nation columns admit the viewer, of
    a class the viewer is not admitted to, gives that viewer no rollup row."""
    pep, base = rig
    table = ROUTES[path]
    key, row = _nation_admitted_class_row(pep, monkeypatch, table, case)
    state["apply_where"] = True
    state["rows"][table] = [row]
    # the nation rule admits the row: with the key filter off it is read
    assert _nation_rule_admits(pep.policy_predicate(["ATL"]), row)
    status, raw = _get(base, path, subject="viewer-atl")
    assert status == 200
    assert [r["region_id"] for r in json.loads(raw)["regions"]] == ["r3"]
    # the label rule does not: with the key filter on it is not
    state["reads"].clear()
    state["records"].clear()
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", True)
    assert key not in pep._admitted_class_keys({"nation": ["ATL"]})
    status, raw = _get(base, path, subject="viewer-atl")
    assert status == 200
    body = json.loads(raw)
    assert body["regions"] == [] and body["rows_left_out"] == 0
    (_t, where, _c), = state["reads"]
    assert not _where_admits(where, row)
    (rec,) = state["records"]
    assert rec["rows_read"] == 0 and rec["regions"] == 0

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
