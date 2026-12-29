"""declaration-intake.yaml: the second path, /site-declarations (ADR-0055 section 1a).

The mappings are taken out of the YAML itself, never a copy, with the request path metadata
replaced by a literal, and run through `redpanda-connect blobl`. OPENDDIL_BLOBL names the
binary. Unset, the tests that run a mapping skip, unless OPENDDIL_BLOBL_REQUIRED=1, which
makes them fail. The static tests always run.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
INTAKE = ROOT / "declaration-intake.yaml"
BLOBL = os.environ.get("OPENDDIL_BLOBL")
REQUIRED = os.environ.get("OPENDDIL_BLOBL_REQUIRED") == "1"
CANARY = "CANARY-VALUE-5C21"
META = "@http_server_request_path"

COMMON = {"declaration_id": "sd:root:0001", "declared_by": "sup",
          "declared_at": "2026-12-02T04:00:00.123456Z", "declared_role": "supervisor",
          "reason": "initial", "status": "active", "supersedes": None, "edge_id": "edge-a",
          "region_id": None, "owning_tier": "root"}
SITE = {**COMMON, "kind": "site",
        "scope": {"kind": "edge", "id": "edge-a", "records": ["logistics"]},
        "labels": {"originator_nation": "ATL", "releasable_to": ["BDR"]}}
RULE = {**COMMON, "kind": "rule",
        "scope": {"kind": "tier", "id": "root", "records": ["entity"]},
        "match": {"country": [225]},
        "labels": {"originator_nation": "ATL", "releasable_to": []}}
EXEMPT = {**COMMON, "kind": "exemption", "asset_id": "dis:1:1:7"}
DIMS = {"data_rights_holder": ["H1"], "tier": "T1"}


def _steps():
    doc = yaml.safe_load(INTAKE.read_text(encoding="utf-8"))
    return [s["mapping"] for s in doc["pipeline"]["processors"][0]["try"]]


def _site_mapping():
    [m] = [m for m in _steps() if "$need" in m]
    return m.replace(META, '"/site-declarations"')


def _asset_mapping(path):
    [m] = [m for m in _steps() if "required" in m]
    return m.replace(META, f'"{path}"')


@pytest.fixture
def blobl():
    if not BLOBL:
        if REQUIRED:
            pytest.fail("OPENDDIL_BLOBL_REQUIRED=1 but OPENDDIL_BLOBL is not set")
        pytest.skip("set OPENDDIL_BLOBL to the redpanda-connect binary to execute the mapping")
    return BLOBL


def _run(bin_, mapping, rec, tmp_path):
    r = subprocess.run([bin_, "blobl", mapping], input=json.dumps(rec), text=True,
                       encoding="utf-8", capture_output=True, cwd=tmp_path, timeout=120)
    if r.stdout.strip():
        return "ok", json.loads(r.stdout)
    assert r.stderr.strip(), "neither a result nor an error"
    return "refused", r.stderr


def _mk(base, over):
    rec = {**base, **over}
    return {k: v for k, v in rec.items() if v is not ...}


def _ok(blobl, tmp_path, base, **over):
    rec = _mk(base, over)
    verdict, out = _run(blobl, _site_mapping(), rec, tmp_path)
    assert verdict == "ok", out
    assert out == rec
    return out


def _refused(blobl, tmp_path, needle, base, **over):
    verdict, out = _run(blobl, _site_mapping(), _mk(base, over), tmp_path)
    assert verdict == "refused", out
    assert needle in out, out
    assert CANARY not in out, out


@pytest.mark.parametrize("rec", [SITE, RULE, EXEMPT])
def test_each_kind_passes_unchanged(blobl, tmp_path, rec):
    _ok(blobl, tmp_path, rec)


def test_a_withdrawn_record_and_a_superseding_one_pass(blobl, tmp_path):
    _ok(blobl, tmp_path, SITE, status="withdrawn", reason="superseded by sd:root:0002")
    _ok(blobl, tmp_path, RULE, supersedes="sd:root:0000", region_id="reg-1")


def test_dims_with_declared_under_pass(blobl, tmp_path):
    _ok(blobl, tmp_path, RULE, labels={**RULE["labels"], "dims": DIMS}, declared_under="urn:p:1")
    _ok(blobl, tmp_path, RULE, labels={**RULE["labels"], "dims": {}}, declared_under="urn:p:1")


@pytest.mark.parametrize("name", ["declaration_id", "declared_by", "declared_at",
                                  "declared_role", "reason", "edge_id", "owning_tier"])
@pytest.mark.parametrize("bad", [..., None, "", 5])
def test_every_string_field_is_needed(blobl, tmp_path, name, bad):
    _refused(blobl, tmp_path, "string field missing or empty: " + name, SITE, **{name: bad})


@pytest.mark.parametrize("over,needle", [
    ({"kind": "other"}, "kind must be site, rule or exemption"),
    ({"kind": ...}, "kind must be site, rule or exemption"),
    ({"status": "gone"}, "status must be active or withdrawn"),
    ({"status": ...}, "status must be active or withdrawn"),
    ({"supersedes": 5}, "supersedes must be a string or null"),
    ({"region_id": 5}, "region_id must be a string or null"),
    ({"asset_id": "dis:1:1:7"}, "asset_id is only for kind exemption"),
    ({"scope": ...}, "scope must be an object"),
    ({"scope": {"kind": "region", "id": "x", "records": ["entity"]}},
     "scope.kind must be edge, tier or logistics-site"),
    ({"scope": {"kind": "edge", "id": "", "records": ["entity"]}},
     "scope.id must be a non-empty string"),
    ({"scope": {"kind": "edge", "id": "x", "records": []}}, "scope.records must be a non-empty"),
    ({"scope": {"kind": "edge", "id": "x", "records": ["telemetry"]}},
     "scope.records must be a non-empty"),
    ({"labels": ...}, "labels must be an object"),
    ({"labels": {"originator_nation": "", "releasable_to": []}},
     "labels.originator_nation must be a non-empty string"),
    ({"labels": {"originator_nation": "ATL"}}, "labels.releasable_to must be a list of strings"),
    ({"labels": {"originator_nation": "ATL", "releasable_to": [1]}},
     "labels.releasable_to must be a list of strings"),
    ({"labels": {"originator_nation": "ATL", "releasable_to": ["ATL"]}},
     "labels.releasable_to must not include the originator nation"),
    ({"match": {"country": [1]}}, "a site declaration carries no match"),
])
def test_site_shape_refusals_never_carry_a_value(blobl, tmp_path, over, needle):
    _refused(blobl, tmp_path, needle, SITE, **over)


@pytest.mark.parametrize("over", [{"match": ...}, {"match": {}}, {"match": [1]}, {"match": "x"}])
def test_a_rule_needs_a_match_object(blobl, tmp_path, over):
    _refused(blobl, tmp_path, "a rule needs a match object", RULE, **over)


@pytest.mark.parametrize("over,needle", [
    ({"asset_id": ...}, "asset_id must be a non-empty string for kind exemption"),
    ({"asset_id": ""}, "asset_id must be a non-empty string for kind exemption"),
    ({"scope": SITE["scope"]}, "an exemption carries no scope, labels, match or declared_under"),
    ({"labels": SITE["labels"]}, "an exemption carries no scope, labels, match or declared_under"),
    ({"match": {"country": [1]}}, "an exemption carries no scope, labels, match or declared_under"),
    ({"declared_under": "p"}, "an exemption carries no scope, labels, match or declared_under"),
])
def test_exemption_refusals(blobl, tmp_path, over, needle):
    _refused(blobl, tmp_path, needle, EXEMPT, **over)


@pytest.mark.parametrize("dims,needle", [
    ("x", "dims must be an object"),
    ({"nation": ["ATL"]}, "dims must not carry the key nation"),
    ({"h": [CANARY, 5]}, "each dims value must be a string or a list of strings"),
    ({"h": {"a": CANARY}}, "each dims value must be a string or a list of strings"),
])
def test_dims_refusals_never_carry_a_value(blobl, tmp_path, dims, needle):
    _refused(blobl, tmp_path, needle, RULE, labels={**RULE["labels"], "dims": dims},
             declared_under="p")


@pytest.mark.parametrize("under", [..., None, "", 5])
def test_dims_need_declared_under(blobl, tmp_path, under):
    _refused(blobl, tmp_path, "declared_under must be a non-empty string when dims is present",
             RULE, labels={**RULE["labels"], "dims": DIMS}, declared_under=under)


def test_declared_under_without_dims_is_refused(blobl, tmp_path):
    _refused(blobl, tmp_path, "declared_under is only for a record with dims", RULE,
             declared_under="p")


def test_the_asset_mapping_passes_a_site_record_through_on_its_path(blobl, tmp_path):
    rec = {**SITE, "reason": CANARY}
    verdict, out = _run(blobl, _asset_mapping("/site-declarations"), rec, tmp_path)
    assert verdict == "ok" and out == rec


@pytest.mark.parametrize("rec", [SITE, {}, {"asset_id": 5}])
def test_the_asset_mapping_still_judges_an_asset_path_record(blobl, tmp_path, rec):
    verdict, out = _run(blobl, _asset_mapping("/asset-declarations"), rec, tmp_path)
    assert verdict == "refused" and "required string field missing or empty" in out
    assert CANARY not in out


def test_the_site_mapping_leaves_an_asset_path_record_alone(blobl, tmp_path):
    asset = {"asset_id": "dis:1:1:7", "anything": [1]}
    mapping = _site_text().replace(META, '"/asset-declarations"')
    verdict, out = _run(blobl, mapping, asset, tmp_path)
    assert verdict == "ok" and out == asset


# --- static: the input, the output, the key ----------------------------------
def test_static_one_input_two_paths_and_a_404_for_any_other():
    doc = yaml.safe_load(INTAKE.read_text(encoding="utf-8"))
    http = doc["input"]["http_server"]
    assert http["address"] == "0.0.0.0:4198" and http["allowed_verbs"] == ["POST"]
    assert http["path"] == "/{kind:(?:asset|site)}-declarations"
    assert "broker" not in doc["input"]


def test_static_the_output_routes_by_path_and_keys_by_declaration_id():
    doc = yaml.safe_load(INTAKE.read_text(encoding="utf-8"))
    cases = doc["output"]["switch"]["cases"]
    topics = {}
    for case in cases:
        out = case["output"]
        if "kafka_franz" in out:
            topics[case.get("check", "default")] = out["kafka_franz"]["topic"]
            assert out["kafka_franz"]["key"] == '${! meta("kafka_key") }'
    assert topics == {'meta("http_server_request_path") == "/site-declarations"':
                      "site-declarations", "default": "asset-declarations"}
    assert cases[0]["check"] == 'meta("reject_reason") != null'
    site = _site_text()
    assert "meta kafka_key = this.declaration_id" in site
    assert "meta kafka_key = this.asset_id" in _asset_text()


def _site_text():
    [m] = [m for m in _steps() if "$need" in m]
    return m


def _asset_text():
    [m] = [m for m in _steps() if "required" in m]
    return m


def test_static_no_error_text_names_a_value():
    for m in (_site_text(), _asset_text()):
        for line in m.splitlines():
            if "throw(" in line:
                assert "this." not in line.split("throw(", 1)[1], line
