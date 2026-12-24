"""The PEP's row filter, with the label-key switch OFF, is byte-for-byte the
filter it was before the switch existed (DESIGN-2026-11-06 s2, s5 check 3).

`testdata/where_clauses_switch_off.json` was generated once from the code as
it stood before `row_filter` was added, by driving each of the six
`policy_predicate` call sites through its route with a fake Electric / fake
`_follow_shape` that records the `where` it was given. It is never
regenerated. Every route is driven for the nation lists [], [ATL],
[ATL, BDR] and [BDR, ATL]; where the route refuses before it builds a filter
(a subject with no nations), the golden records `null` and the status.

Everything here is synthetic: invented nations ATL, BDR and invented ids.

Run:  python -m pytest -q   (from gateway/)
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
GOLDEN = HERE / "testdata" / "where_clauses_switch_off.json"

NATION_LISTS = {
    "empty": [],
    "atl": ["ATL"],
    "atl_bdr": ["ATL", "BDR"],
    "bdr_atl": ["BDR", "ATL"],
}
# subject -> (nations, role). Every subject is known to the PDP; an empty
# nation list is "known, entitled to nothing" (allow false).
ENT = {f"s-{k}": (v, "supervisor") for k, v in NATION_LISTS.items()}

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
    """Records the query of every GET and answers an empty, up-to-date shape."""

    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query,
                                  keep_blank_values=True)
        state["electric_seen"].append({k: v for k, v in q.items()})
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
def rig():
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


# ---- the rows the fake shape read returns ---------------------------------
OBSERVED = {"asset_id": "dis:1:1:7", "edge_id": "edge-a", "platform_variant": "SENTRY",
            "region_id": "reg-1", "kinematics": '{"position": {"lat": 1.5, "lon": 2.5}}',
            "last_sample_at": "2026-10-15T12:00:00Z"}
FIELDING_ROW = {"serial": "SN-1", "platform_variant": "SENTRY", "unit": "u1",
                "originator_nation": "ATL", "releasable_to": "{BDR}",
                "due_by": "2999-01-01 00:00:00+00", "fielded_to": "edge-a"}

REPORT_ROWS = {
    "asset_cm_state": [
        {"asset_id": "asset-a", "edge_id": "edge-t", "region_id": None,
         "originator_nation": "ATL", "releasable_to": "{}",
         "manual_discrepancies": json.dumps([{
             "discrepancy_id": "E-OPEN", "detected_at_ns": 1_800_000_000_000_000_000,
             "component": "c1", "fault_code": "F-1", "sources": []}])},
    ],
    "failure_episodes": [
        {"episode_id": "E-ATL", "detected_at": "2026-11-01 10:00:00+00",
         "asset_id": "asset-a", "component": "c1", "fault_code": "F-1",
         "cleared_at": "2026-11-01 11:00:00+00", "cleared_by": "x", "resolution": "r",
         "sources": "[]", "originator_nation": "ATL", "releasable_to": "{}",
         "edge_id": "edge-t", "region_id": None},
        {"episode_id": "E-BDR", "detected_at": "2026-11-01 10:00:00+00",
         "asset_id": "asset-b", "component": "c1", "fault_code": "F-1",
         "cleared_at": "2026-11-01 11:00:00+00", "cleared_by": "x", "resolution": "r",
         "sources": "[]", "originator_nation": "BDR", "releasable_to": "{ATL}",
         "edge_id": "edge-t", "region_id": None},
        {"episode_id": "E-NULL", "detected_at": "2026-11-01 10:00:00+00",
         "asset_id": "asset-c", "component": "c1", "fault_code": "F-1",
         "cleared_at": "2026-11-01 11:00:00+00", "cleared_by": "x", "resolution": "r",
         "sources": "[]", "originator_nation": None, "releasable_to": "{BDR}",
         "edge_id": "edge-t", "region_id": None},
    ],
}


def _fake_shape(table, where, columns, default_key):
    state["shape_reads"].append({"table": table, "where": where, "columns": columns})
    if table == "label_registry":
        if state.get("registry_error"):
            raise sys.modules["pep"].ElectricUnavailable("registry down")
        return [dict(r) for r in state["registry"]]
    rows = (state.get("report_rows") or REPORT_ROWS).get(table)
    if rows is not None:
        return [dict(r) for r in rows]
    if table == "telemetry_latest_state":
        return [dict(OBSERVED)]
    if table == "asset_fielding":
        return [dict(FIELDING_ROW)]
    return []


@pytest.fixture
def pep_url(rig, monkeypatch, tmp_path):
    pep, base = rig
    state.update(shape_reads=[], electric_seen=[], released=[], registry=[],
                 registry_error=False, report_rows=None, base=base)
    monkeypatch.setattr(pep, "_label_registry_cache", None)
    monkeypatch.setattr(pep, "_label_registry_failures", 0)
    monkeypatch.setattr(pep, "_label_registry_next_try", 0.0)
    monkeypatch.setattr(pep, "LABEL_REGISTRY_REFRESH_S", 0.0)
    monkeypatch.setattr(pep, "LABEL_REGISTRY_MAX_STALE_S", 0.0)
    rel = tmp_path / "releasability.yaml"
    rel.write_text("# c\nnations:\n  ATL:\n    name: Atlantia\n  BDR:\n    name: Borduria\n"
                   "default_originator_nation: null\nassets: {}\n")
    bdir = tmp_path / "baselines"
    bdir.mkdir()
    monkeypatch.setattr(pep, "_follow_shape", _fake_shape)
    monkeypatch.setattr(pep, "ARRIVALS_INTAKE_URL", "http://127.0.0.1:1/asset-declarations")
    monkeypatch.setattr(pep, "ARRIVALS_EDGES", frozenset({"edge-a"}))
    monkeypatch.setattr(pep, "ARRIVALS_UNITS", [{"id": "u1", "name": "Unit One"}])
    monkeypatch.setattr(pep, "ARRIVALS_OWNING_TIER", "tier-x")
    monkeypatch.setattr(pep, "RELEASABILITY_FILE", str(rel))
    monkeypatch.setattr(pep, "BASELINES_DIRS", str(bdir))
    monkeypatch.setattr(pep, "FAULT_CATALOG", {"variants": {}})
    monkeypatch.setattr(pep, "element_release",
                        lambda principal, view: state["released"].append(list(view)))
    # The golden was taken before the existence switch existed. With hiding
    # on, GET /arrivals first reads the caller's own declarations, a read
    # this file does not test; hiding off keeps the route as the golden
    # recorded it. The switch's own rule is tested in test_pep_arrivals.py.
    monkeypatch.setattr(pep, "ASSET_EXISTENCE_HIDDEN", False)
    pep._reports_cache.clear()
    pep.REPORTS_CACHE_S = 0.0
    return base


def _call(url, subject, body=None, method=None, want_body=False):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"))
    req.add_header("X-OpenDDIL-Subject", subject)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return (r.status, raw) if want_body else r.status
    except urllib.error.HTTPError as e:
        raw = e.read()
        return (e.code, raw) if want_body else e.code


def _wheres(reads, tables=None):
    return [{"table": r["table"], "where": r["where"], "columns": r["columns"]}
            for r in reads if tables is None or r["table"] in tables]


def collect_switch_off(pep, base) -> dict:
    """Every site, every nation list: the where-clause(s) the route built."""
    out: dict = {}

    def run(site, label, fn):
        state["shape_reads"].clear()
        state["electric_seen"].clear()
        state["released"].clear()
        out.setdefault(site, {})[label] = fn()

    for label, nations in NATION_LISTS.items():
        subj = f"s-{label}"

        # site 1 (read_visible_row): GET /cm/fault-codes, reads telemetry
        for asset in ("dis:1:1:7", "a'b"):
            q = urllib.parse.quote(asset)
            run(f"read_visible_row[asset={asset}]", label, lambda q=q: {
                "status": _call(f"{base}/cm/fault-codes?asset_id={q}", subj),
                "reads": _wheres(state["shape_reads"])})

        # site 2: GET /arrivals
        run("arrivals_get", label, lambda: {
            "status": _call(f"{base}/arrivals?edge_id=edge-a", subj),
            "reads": _wheres(state["shape_reads"], {"asset_fielding"})})

        # site 3: GET /arrivals/summary
        run("arrivals_summary", label, lambda: {
            "status": _call(f"{base}/arrivals/summary", subj),
            "reads": _wheres(state["shape_reads"], {"asset_fielding"})})

        # site 4: POST /arrivals/declare, source expect-confirm. The nation
        # the subject declares is ATL, which an empty-nations subject lacks.
        body = {"asset_id": "dis:1:1:7", "edge_id": "edge-a", "serial": None,
                "unit": "u1", "originator_nation": "ATL", "releasable_to": ["BDR"],
                "baseline_id": None, "source": "expect-confirm",
                "confirm_serial": "SN-1"}
        run("arrivals_declare_expect_confirm", label, lambda: {
            "status": _call(f"{base}/arrivals/declare", subj, body),
            "reads": _wheres(state["shape_reads"], {"asset_fielding"})})

        # site 5: DELETE /v1/shape on the element table; the view it names
        # is (table, where, columns).
        cw = urllib.parse.quote("asset_id = 'dis:1:1:7' AND depth <= 1")
        run("element_delete", label, lambda: {
            "status": _call(f"{base}/v1/shape?table=asset_element_state&where={cw}"
                            f"&columns=asset_id", subj, method="DELETE"),
            "views": [list(v) for v in state["released"]]})

        # site 6: GET /v1/shape on a nation-class table, with no client where
        # and with one (an OR, to show the parenthesising).
        for tag, cwhere in (("no_client_where", None),
                            ("client_where_or", "asset_id = 'x' OR asset_id = 'y'")):
            qs = "table=telemetry_latest_state&offset=-1"
            if cwhere:
                qs += "&where=" + urllib.parse.quote(cwhere)
            run(f"shape_proxy[{tag}]", label, lambda qs=qs: {
                "status": _call(f"{base}/v1/shape?{qs}", subj),
                "upstream": [{k: v for k, v in q.items() if k in ("table", "where", "subset__where")}
                             for q in state["electric_seen"]]})

    # The reports routes: columns and where per table, and who is listed.
    out["_REPORT_COLUMNS"] = pep._REPORT_COLUMNS
    for tier in ("hub", "edge-t"):
        pep.PEP_TIER = tier
        for route in ("/reports/tier", "/reports/mine"):
            for label in NATION_LISTS:
                pep._reports_cache.clear()
                state["shape_reads"].clear()
                status, raw = _call(f"{base}{route}", f"s-{label}", want_body=True)
                try:
                    listed = sorted(r["episode_id"] for r in json.loads(raw)["reports"])
                except (ValueError, KeyError):
                    listed = None
                out.setdefault(f"reports[{tier}][{route}]", {})[label] = {
                    "status": status, "reads": _wheres(state["shape_reads"]),
                    "listed": listed}
    return out


def render(obj) -> str:
    return json.dumps(obj, indent=2, sort_keys=True) + "\n"


# ---- check 3: switch off, every site and the reports columns ---------------
def test_check3_switch_off_where_clauses_match_the_golden(pep_url, rig):
    pep, base = rig
    saved = pep.PEP_TIER
    try:
        got = render(collect_switch_off(pep, pep_url))
    finally:
        pep.PEP_TIER = saved
    assert got.encode() == GOLDEN.read_bytes()


# ---- the switch ON ---------------------------------------------------------
VECTORS_FILE = HERE / "testdata" / "lk1.json"


def _vectors() -> list[dict]:
    return json.loads(VECTORS_FILE.read_text())


def _registry_rows(as_string=True) -> list[dict]:
    rows, seen = [], set()
    for v in _vectors():
        if v["label_key"] is None or v["label_key"] in seen:
            continue
        seen.add(v["label_key"])
        rows.append({"label_key": v["label_key"],
                     "label": json.dumps(v["label"]) if as_string else v["label"]})
    return rows


@pytest.fixture
def on(pep_url, rig, monkeypatch):
    pep, _ = rig
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", True)
    state["registry"] = _registry_rows()
    return pep


def _predicate_admits(originator, releasable, nations) -> bool:
    """policy_predicate's rule, evaluated in Python."""
    return ((originator is not None and originator in nations)
            or (releasable is not None and bool(set(releasable) & set(nations))))


def test_vectors_file_is_the_one_the_design_names():
    import hashlib  # noqa: PLC0415

    assert hashlib.sha256(VECTORS_FILE.read_bytes()).hexdigest().startswith("f7d8075fb8fd674b")


# ---- check 4 ---------------------------------------------------------------
def test_check4_zero_registry_rows_is_false(on):
    state["registry"] = []
    assert on.row_filter({"nation": ["ATL"]}) == "false"


class _Clock:
    """A fake `time.monotonic` as pep sees it; every other `time` name passes through."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def clock(on, monkeypatch):
    c = _Clock()
    monkeypatch.setattr(on, "time", c)
    monkeypatch.setattr(on, "LABEL_REGISTRY_REFRESH_S", 1.0)
    monkeypatch.setattr(on, "LABEL_REGISTRY_MAX_STALE_S", 10.0)
    return c


def _registry_reads():
    return [r["table"] for r in state["shape_reads"]].count("label_registry")


def test_check4_registry_never_read_is_false(on, clock):
    state["registry_error"] = True
    assert on.row_filter({"nation": ["ATL"]}) == "false"
    state["registry_error"] = False
    clock.now += 1.0                                  # past the 0.5 s backoff
    assert on.row_filter({"nation": ["ATL"]}).startswith("label_key IN (")   # a later read heals it


def test_below_the_refresh_interval_makes_no_read(on, clock):
    on.row_filter({"nation": ["ATL"]})
    clock.now += 0.9
    on.row_filter({"nation": ["ATL"]})
    assert _registry_reads() == 1


def test_at_the_refresh_interval_reads_and_serves_the_new_rows(on, clock):
    assert on.row_filter({"nation": ["ATL"]}).startswith("label_key IN (")
    state["registry"] = []
    clock.now += 1.0
    assert on.row_filter({"nation": ["ATL"]}) == "false"          # the new (empty) rows are served
    assert _registry_reads() == 2


def test_failed_refresh_below_the_ttl_serves_the_earlier_keys_and_backs_off(on, clock, caplog):
    first = on.row_filter({"nation": ["ATL"]})
    state["registry_error"] = True
    clock.now += 6.0
    with caplog.at_level("WARNING", logger="pep"):
        assert on.row_filter({"nation": ["ATL"]}) == first
    assert any("refresh failed (attempt 1), serving the last copy until it expires in 4.0 s"
               in r.getMessage() for r in caplog.records)
    reads = _registry_reads()
    clock.now += 0.4                                  # inside the 0.5 s backoff
    assert on.row_filter({"nation": ["ATL"]}) == first
    assert _registry_reads() == reads


def test_failed_refresh_at_the_ttl_denies(on, clock, caplog):
    on.row_filter({"nation": ["ATL"]})
    state["registry_error"] = True
    clock.now += 10.0
    with caplog.at_level("ERROR", logger="pep"):
        assert on.row_filter({"nation": ["ATL"]}) == "false"
        assert on.admitted_key_count({"nation": ["ATL"]}) == 0
    assert any("read failed (attempt 1), denying labelled reads" in r.getMessage()
               for r in caplog.records)


def test_past_the_ttl_inside_a_backoff_makes_no_read_and_denies(on, clock):
    on.row_filter({"nation": ["ATL"]})
    state["registry_error"] = True
    clock.now += 10.0
    assert on.row_filter({"nation": ["ATL"]}) == "false"
    reads = _registry_reads()
    clock.now += 0.4
    assert on.row_filter({"nation": ["ATL"]}) == "false"
    assert _registry_reads() == reads


def test_backoff_delays_double_and_cap_at_30(on, clock):
    state["registry_error"] = True
    delays = []
    for _ in range(9):
        on.row_filter({"nation": ["ATL"]})
        delays.append(on._label_registry_next_try - clock.now)
        clock.now = on._label_registry_next_try
    assert delays == [0.5, 1, 2, 4, 8, 16, 30, 30, 30]


def test_success_after_failures_resets_the_backoff_and_logs(on, clock, caplog):
    on.row_filter({"nation": ["ATL"]})
    state["registry_error"] = True
    clock.now += 6.0
    on.row_filter({"nation": ["ATL"]})
    clock.now = on._label_registry_next_try
    on.row_filter({"nation": ["ATL"]})
    assert on._label_registry_failures == 2
    state["registry_error"] = False
    state["registry"] = []
    clock.now = on._label_registry_next_try
    with caplog.at_level("INFO", logger="pep"):
        assert on.row_filter({"nation": ["ATL"]}) == "false"      # the new rows are served
    assert on._label_registry_failures == 0 and on._label_registry_next_try == 0.0
    assert any("label registry read succeeded after 2 failed attempts" in r.getMessage()
               for r in caplog.records)


def test_never_read_failure_is_false_and_the_backoff_holds(on, clock):
    state["registry_error"] = True
    assert on.row_filter({"nation": ["ATL"]}) == "false"
    reads = _registry_reads()
    clock.now += 0.4
    assert on.row_filter({"nation": ["ATL"]}) == "false"
    assert _registry_reads() == reads


def test_check4_ttl_serves_the_cache(on, monkeypatch):
    monkeypatch.setattr(on, "LABEL_REGISTRY_REFRESH_S", 300.0)
    monkeypatch.setattr(on, "LABEL_REGISTRY_MAX_STALE_S", 600.0)
    on.row_filter({"nation": ["ATL"]})
    on.row_filter({"nation": ["ATL", "BDR"]})
    assert [r["table"] for r in state["shape_reads"]].count("label_registry") == 1
    read = next(r for r in state["shape_reads"] if r["table"] == "label_registry")
    assert read["where"] == "true" and read["columns"] == ["label_key", "label"]


def test_check4_nation_order_does_not_change_the_text(on):
    a, b = on.row_filter({"nation": ["ATL", "BDR"]}), on.row_filter({"nation": ["BDR", "ATL"]})
    assert a == b
    keys = [k.strip("'") for k in a[len("label_key IN ("):-1].split(", ")]
    assert keys == sorted(set(keys)) and len(keys) >= 3


def test_check4_empty_nations_and_no_admitted_keys_are_false(on):
    assert on.row_filter({"nation": []}) == "false"
    assert on.row_filter({"nation": ["CYR"]}) == "false"
    assert on.admitted_key_count({"nation": ["CYR"]}) == 0


def test_check4_body_may_arrive_as_a_string_or_a_dict(on):
    state["registry"] = _registry_rows(as_string=False)
    as_dict = on.row_filter({"nation": ["ATL"]})
    on._label_registry_cache = None
    on._label_registry_failures = 0
    on._label_registry_next_try = 0.0
    state["registry"] = _registry_rows(as_string=True)
    assert on.row_filter({"nation": ["ATL"]}) == as_dict


def _body(author, release):
    return json.dumps({"dims": {"nation": {"author": author, "release": release}}})


def test_check4_a_body_of_the_wrong_shape_is_not_admitted(on):
    state["registry"] = [
        {"label_key": "k-1", "label": "not json"},
        {"label_key": "k-2", "label": json.dumps({"dims": {}})},
        {"label_key": "k-3", "label": _body(7, None)},
        {"label_key": "k-4", "label": _body("ATL", "ATL")},
        {"label_key": "k-5", "label": _body("ATL", [1])},
        {"label_key": "k-6", "label": json.dumps([1])},
        {"label_key": None, "label": _body("ATL", None)}]
    assert on.row_filter({"nation": ["ATL"]}) == "false"


def test_check4_empty_author_admits_nothing_by_itself(on):
    state["registry"] = [{"label_key": "k-e", "label": _body("", None)}]
    assert on.row_filter({"nation": [""]}) == "false"
    assert on.row_filter({"nation": ["ATL"]}) == "false"


NATION_SETS = [[], ["ATL"], ["BDR"], ["ATL", "BDR"], ["CYR"]]

# Vectors that carry no key, on which the NULL-safe predicate nevertheless
# admits the row through releasable_to while the key rule admits nothing. The
# first is Finding 5's class (no usable originator). The others are not: see
# the reason against each.
NO_KEY_ADMITTED_BY_PREDICATE = {
    "empty_originator_bdr": "finding 5: empty originator, admitted through releasable_to",
    "no_policy": "no policy id: no key, yet the predicate admits ATL and BDR",
    # Not Finding 5's class either: a release list with a malformed member
    # (null, lower case, empty string) gets no key, while the row's ATL
    # originator still passes the predicate for an ATL viewer.
    "release_has_none": "malformed release member: no key, admitted by originator",
    "release_lowercase": "malformed release member: no key, admitted by originator",
    "release_empty_string": "malformed release member: no key, admitted by originator",
}


def test_check4_truth_table_against_the_vectors(on):
    differ = set()
    for v in _vectors():
        for nations in NATION_SETS:
            by_predicate = _predicate_admits(v["originator_nation"], v["releasable_to"],
                                             nations)
            if v["label_key"] is None:
                if by_predicate:   # no key, so the key rule admits nothing here
                    differ.add(v["name"])
                continue
            by_key = v["label_key"] in on._admitted_keys({"nation": nations})
            assert by_key == by_predicate, (v["name"], nations)
    assert differ == set(NO_KEY_ADMITTED_BY_PREDICATE), differ


# ---- check 5 ---------------------------------------------------------------
def test_check5_policy_predicate_has_two_named_callers():
    """row_filter is the caller for every labelled read. _site_visibility is the
    one exception: site_declaration has no label_key column, so the key filter
    cannot serve it. A third caller is a read that skips the key filter. The
    exception itself is held to its one table, and each of its callers passes
    what it read through _site_admitted, which judges each row with the key
    filter on."""
    src = (HERE / "pep.py").read_text(encoding="utf-8")
    lines = [ln for ln in src.splitlines() if "policy_predicate(" in ln]
    assert len(lines) == 3, lines
    assert lines[0].startswith("def policy_predicate(")
    for line, caller in zip(lines[1:], ("row_filter", "_site_visibility")):
        body = src[src.index(f"def {caller}("):]
        assert line in body[:body.index("\n\n\n")], caller
    tables, calls = set(), 0
    for fn in ast.walk(ast.parse(src)):
        if not isinstance(fn, ast.FunctionDef):
            continue
        used = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name) and n.func.id == "_site_visibility"]
        if used:
            calls += len(used)
            assert [n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                    and n.func.id == "_site_admitted"], fn.name
            tables |= {n.args[0].value for n in ast.walk(fn) if isinstance(n, ast.Call)
                       and isinstance(n.func, ast.Name) and n.func.id == "_follow_shape"}
    assert (tables, calls) == ({"site_declaration"}, 2)


# ---- the decision line -----------------------------------------------------
def _proxy_decision_lines(caplog, subject="s-atl_bdr"):
    with caplog.at_level("INFO", logger="pep.decision"):
        url = f"{state['base']}/v1/shape?table=telemetry_latest_state&offset=-1"
        assert _call(url, subject) == 200
    raw = [r.getMessage() for r in caplog.records]
    out = [json.loads(m.split("DECISION ", 1)[1]) for m in raw if "DECISION " in m]
    return [d for d in out if d.get("resource") == "telemetry_latest_state"
            and d.get("outcome") == "allow"], raw


def test_decision_line_switch_off(pep_url, caplog):
    lines, _raw = _proxy_decision_lines(caplog)
    assert lines and all(d["filter"] == "predicate" and "admitted_keys" not in d
                         for d in lines)


def test_decision_line_switch_on(on, caplog):
    lines, raw = _proxy_decision_lines(caplog)
    assert lines
    d = lines[-1]
    assert d["filter"] == "key" and isinstance(d["admitted_keys"], int)
    assert d["admitted_keys"] == on.admitted_key_count({"nation": ["ATL", "BDR"]}) > 0
    assert not any("lk1:" in m for m in raw)
    assert "label_key IN (<admitted keys>)" in d["predicate"]
    # and the upstream request did carry the real filter
    sent = state["electric_seen"][-1]["where"][0]
    assert sent.startswith("label_key IN ('lk1:")


# ---- the reports routes, switch on -----------------------------------------
def _key(name):
    return next(v["label_key"] for v in _vectors() if v["name"] == name)


def _report_rows_with_keys():
    rows = json.loads(json.dumps(REPORT_ROWS))
    rows["asset_cm_state"][0]["label_key"] = _key("atl_absent")
    keys = {"E-ATL": _key("atl_absent"), "E-BDR": _key("bdr_atl"), "E-NULL": None}
    for r in rows["failure_episodes"]:
        r["label_key"] = keys[r["episode_id"]]
    rows["failure_episodes"].append(dict(
        rows["failure_episodes"][0], episode_id="E-UNKNOWN-KEY", label_key="lk1:" + "0" * 64))
    return rows


def test_reports_tier_lists_only_admitted_keys(on, monkeypatch):
    state["report_rows"] = _report_rows_with_keys()
    monkeypatch.setattr(on, "PEP_TIER", "hub")
    status, raw = _call(f"{state['base']}/reports/tier", "s-atl", want_body=True)
    assert status == 200
    listed = sorted(r["episode_id"] for r in json.loads(raw)["reports"])
    # Admitted: atl_absent, and bdr_atl (released to ATL). Not listed: a NULL
    # key, and a key the registry does not hold.
    assert listed == ["E-ATL", "E-BDR", "E-OPEN"]
    cols = {r["table"]: r["columns"] for r in state["shape_reads"]
            if r["table"] != "label_registry"}
    assert cols and all(c[-1] == "label_key" for c in cols.values())
    assert on._REPORT_COLUMNS["failure_episodes"][-1] != "label_key"   # base lists unmoved


def test_reports_tier_with_no_registry_lists_nothing(on, monkeypatch):
    state["report_rows"] = _report_rows_with_keys()
    state["registry_error"] = True
    monkeypatch.setattr(on, "PEP_TIER", "hub")
    status, raw = _call(f"{state['base']}/reports/tier", "s-atl", want_body=True)
    assert status == 200 and json.loads(raw)["reports"] == []


def test_reports_tier_past_expiry_with_a_failing_refresh_lists_nothing(on, clock, monkeypatch):
    state["report_rows"] = _report_rows_with_keys()
    on.row_filter({"nation": ["ATL"]})                            # cache filled
    state["registry_error"] = True
    clock.now += 10.0
    monkeypatch.setattr(on, "PEP_TIER", "hub")
    status, raw = _call(f"{state['base']}/reports/tier", "s-atl", want_body=True)
    assert status == 200 and json.loads(raw)["reports"] == []


def _import_pep(**env_vars):
    here = Path(__file__).resolve().parent
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPENDDIL_LABEL_REGISTRY_")}
    env.update(env_vars)
    return subprocess.run([sys.executable, "-c",
                           "import pep; print(pep.LABEL_REGISTRY_REFRESH_S, "
                           "pep.LABEL_REGISTRY_MAX_STALE_S)"],
                          cwd=here, env=env, capture_output=True, text=True, timeout=60)


def test_registry_defaults_are_2_5_and_5():
    r = _import_pep()
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["2.5", "5.0"]


@pytest.mark.parametrize("refresh,max_stale", [("0", "5"), ("-1", "5"), ("5", "5"), ("6", "5")])
def test_registry_settings_refused_at_import(refresh, max_stale):
    r = _import_pep(OPENDDIL_LABEL_REGISTRY_REFRESH_S=refresh,
                    OPENDDIL_LABEL_REGISTRY_MAX_STALE_S=max_stale)
    assert r.returncode != 0
    assert "ValueError" in r.stderr
    assert "OPENDDIL_LABEL_REGISTRY_REFRESH_S" in r.stderr
    assert "OPENDDIL_LABEL_REGISTRY_MAX_STALE_S" in r.stderr
    assert f"({refresh})" in r.stderr or f"{refresh}" in r.stderr


def test_refresh_and_max_stale_are_independent(on, clock):
    on.row_filter({"nation": ["ATL"]})
    state["registry_error"] = True
    clock.now += 1.0                                  # at refresh: a read, which fails
    assert on.row_filter({"nation": ["ATL"]}).startswith("label_key IN (")   # copy served, below max
    assert _registry_reads() == 2
    clock.now += 8.9                                  # age 9.9, still below max
    assert on.row_filter({"nation": ["ATL"]}).startswith("label_key IN (")
    clock.now += 0.1                                  # age 10.0, at max
    assert on.row_filter({"nation": ["ATL"]}) == "false"


# ---- region class tables: class key, or the nation rule for a keyless row ----
REGION = ("region_fleet_summary", "region_top_factors", "region_wear_trends")
NATION_WHERE = ("(originator_nation IS NOT NULL AND originator_nation IN ('ATL', 'BDR')) "
                "OR (releasable_to IS NOT NULL AND releasable_to && ARRAY['ATL', 'BDR']::text[])")
NULL_RULE = "(label_key IS NULL AND (" + NATION_WHERE + "))"
POLICY_ID = "urn:oid:1.3.6.1.4.1.32473.1"


def _class_row(*release):
    """A registry row for the class of `release` under the nation-only policy."""
    from openddil_labels import rollup  # noqa: PLC0415

    decl = _nation_only_policy().declaration
    key, body = rollup.class_key({"nation": {"rollup": True, "release": list(release)}}, decl)
    return {"label_key": key, "label": json.dumps(body)}, key


def _nation_only_policy():
    import pep  # noqa: PLC0415

    return pep._load_label_policy(str(HERE / "testdata" / "policy-nation-only.json"))


def _shape_read(caplog, table, subject="s-atl_bdr", client_where=None):
    """One shape read through the route: (status, the where sent upstream, the
    allow decision line)."""
    q = {"table": table, "offset": "-1"}
    if client_where:
        q["where"] = client_where
    state["electric_seen"].clear()
    caplog.clear()
    with caplog.at_level("INFO", logger="pep.decision"):
        status = _call(f"{state['base']}/v1/shape?{urllib.parse.urlencode(q)}", subject)
    lines = [json.loads(r.getMessage().split("DECISION ", 1)[1])
             for r in caplog.records if "DECISION " in r.getMessage()]
    lines = [d for d in lines if d.get("resource") == table and d.get("outcome") == "allow"]
    sent = state["electric_seen"][-1]["where"][0] if state["electric_seen"] else None
    return status, sent, (lines[-1] if lines else None)


def test_the_region_class_list_is_the_three_tables(rig):
    pep, _ = rig
    assert pep.REGION_CLASS_TABLES == frozenset(REGION)
    assert not hasattr(pep, "NATION_RULE_TABLES")


def test_nation_where_is_what_policy_predicate_builds(rig):
    pep, _ = rig
    assert pep.policy_predicate(["ATL", "BDR"]) == NATION_WHERE


@pytest.mark.parametrize("table", REGION + ("asset_registry",))
def test_switch_off_all_four_use_the_nation_rule(pep_url, caplog, table):
    status, sent, d = _shape_read(caplog, table)
    assert status == 200
    assert sent == NATION_WHERE
    assert d["filter"] == "predicate" and "admitted_keys" not in d
    assert d["predicate"] == NATION_WHERE


@pytest.mark.parametrize("table", REGION)
def test_region_table_switch_on_no_class_key_is_the_nation_fallback_only(on, caplog, table):
    status, sent, d = _shape_read(caplog, table)
    assert status == 200
    assert sent == NULL_RULE
    assert d["filter"] == "class_key_or_predicate" and d["admitted_class_keys"] == 0
    assert "admitted_keys" not in d


@pytest.mark.parametrize("table", REGION)
def test_region_table_switch_on_reads_the_admitted_class_key(on, caplog, table):
    atl, atl_key = _class_row("ATL")
    bdr, bdr_key = _class_row("BDR")
    cyr, cyr_key = _class_row("CRD")
    state["registry"] = [atl, bdr, cyr]
    status, sent, d = _shape_read(caplog, table, subject="s-atl")
    assert status == 200
    assert sent == f"((label_key IN ('{atl_key}')) OR (label_key IS NULL AND (" \
        "(originator_nation IS NOT NULL AND originator_nation IN ('ATL')) "\
        "OR (releasable_to IS NOT NULL AND releasable_to && ARRAY['ATL']::text[]))))"
    assert bdr_key not in sent and cyr_key not in sent
    assert d["filter"] == "class_key_or_predicate" and d["admitted_class_keys"] == 1


@pytest.mark.parametrize("table", REGION)
def test_region_table_decision_line_and_logs_never_carry_a_key(on, caplog, table):
    row, key = _class_row("ATL")
    state["registry"] = [row]
    status, sent, d = _shape_read(caplog, table, subject="s-atl")
    assert status == 200 and key in sent
    assert "lk2:" not in d["predicate"] and "<admitted class keys>" in d["predicate"]
    assert "label_key IS NULL AND" in d["predicate"]
    assert key not in json.dumps(d)
    assert key not in caplog.text


def test_region_table_client_where_keeps_precedence(on, caplog):
    row, key = _class_row("ATL", "BDR")
    state["registry"] = [row]
    status, sent, d = _shape_read(caplog, "region_fleet_summary",
                                  client_where="region_id = 'reg-1'")
    assert status == 200
    assert sent == (f"(region_id = 'reg-1') AND (((label_key IN ('{key}')) OR {NULL_RULE}))")
    assert d["predicate"] == ("(region_id = 'reg-1') AND (((label_key IN (<admitted class keys>)) "
                              "OR (label_key IS NULL AND (" + NATION_WHERE + "))))")
    assert key not in d["predicate"]


def test_region_table_registry_unavailable_is_the_nation_fallback_only(on, caplog):
    state["registry_error"] = True
    on._label_registry_cache = None
    status, sent, d = _shape_read(caplog, "region_fleet_summary")
    assert status == 200 and sent == NULL_RULE
    assert d["admitted_class_keys"] == 0
    # No key was admitted, so the logged clause is the clause sent: it must
    # not claim a key list that the query does not have.
    assert d["predicate"] == NULL_RULE
    status, sent, _d = _shape_read(caplog, "telemetry_latest_state")
    assert status == 200 and sent == "false"


def test_asset_registry_is_read_by_the_per_asset_key_filter(on, caplog):
    status, sent, d = _shape_read(caplog, "asset_registry")
    assert status == 200
    assert sent.startswith("label_key IN ('lk1:")
    assert d["filter"] == "key" and d["admitted_keys"] > 0
    assert "label_key IN (<admitted keys>)" in d["predicate"]
    assert sent == on.row_filter({"nation": ["ATL", "BDR"]})


def test_a_keyed_table_switch_on_still_filters_by_key(on, caplog):
    status, sent, d = _shape_read(caplog, "telemetry_latest_state")
    assert status == 200
    assert sent.startswith("label_key IN ('lk1:")
    assert d["filter"] == "key" and d["admitted_keys"] > 0
    assert "label_key IN (<admitted keys>)" in d["predicate"]


def test_region_table_switch_on_still_refuses_a_viewer_with_no_nation(on, caplog):
    status, sent, _d = _shape_read(caplog, "region_fleet_summary", subject="s-empty")
    assert status == 403 and sent is None


def test_row_filter_by_table(on):
    v = {"nation": ["ATL", "BDR"]}
    for table in REGION:
        assert on.row_filter(v, table) == NULL_RULE
    for table in ("telemetry_latest_state", "asset_registry", None):
        got = on.row_filter(v) if table is None else on.row_filter(v, table)
        assert got.startswith("label_key IN (")


# ---- the region class clause is one parenthesised group ----------------------------------
def _one_group(clause):
    """True when the first `(` closes at the last character (quotes respected)."""
    if not clause.startswith("("):
        return False
    depth, quote = 0, False
    for i, ch in enumerate(clause):
        if ch == "'":
            quote = not quote
        elif not quote and ch == "(":
            depth += 1
        elif not quote and ch == ")":
            depth -= 1
            if depth == 0:
                return i == len(clause) - 1
    return False


@pytest.mark.parametrize("table", REGION)
def test_region_class_clause_is_one_balanced_group(on, table):
    row, key = _class_row("ATL")
    state["registry"] = [row]
    import pep  # noqa: PLC0415

    clause = pep.row_filter({"nation": ["ATL"]}, table)
    assert key in clause and _one_group(clause)
    assert clause.startswith("((label_key IN (") and " OR (label_key IS NULL AND (" in clause
    assert not _one_group("(a) OR (b)")   # the helper tells the old form apart


@pytest.mark.parametrize("table", REGION)
def test_region_class_clause_sent_alone_as_subset_where_is_wrapped(on, table):
    row, key = _class_row("ATL")
    state["registry"] = [row]
    state["electric_seen"].clear()
    q = {"table": table, "offset": "-1", "subset__limit": "5"}
    status = _call(f"{state['base']}/v1/shape?{urllib.parse.urlencode(q)}", "s-atl")
    assert status == 200
    sent = state["electric_seen"][-1]
    assert sent["subset__where"] == sent["where"]
    clause = sent["subset__where"][0]
    assert key in clause and _one_group(clause)


@pytest.mark.parametrize("table", REGION)
def test_region_class_clause_logged_form_names_no_key_and_is_one_group(on, table):
    row, key = _class_row("ATL")
    state["registry"] = [row]
    import pep  # noqa: PLC0415

    clause = pep.row_filter({"nation": ["ATL"]}, table)
    logged = pep._class_where_logged(clause)
    assert key not in logged and "<admitted class keys>" in logged
    assert "label_key IS NULL AND" in logged
    assert logged.startswith("((label_key IN (") and _one_group(logged)
