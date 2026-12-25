"""The ASTERIX Bronze -> Silver mapper (asterix-mapper.yaml).

The static tests always run. They read the pipeline as YAML and check what the linter
does not: that every resource the pipeline names is defined in dynamic-mappings/, and
which topics and consumer group it uses.

The pipeline tests run the real pipeline's processors on the binary's unit-test runner,
with the protobuf step replaced by a pass-through (it needs the /proto tree the chart
mounts). The records are synthetic. OPENDDIL_BLOBL names the bento binary. Unset, these
tests skip, unless OPENDDIL_BLOBL_REQUIRED=1, which makes them fail.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
PIPELINE = ROOT / "asterix-mapper.yaml"
MAPPINGS = ROOT / "dynamic-mappings"
BLOBL = os.environ.get("OPENDDIL_BLOBL")
REQUIRED = os.environ.get("OPENDDIL_BLOBL_REQUIRED") == "1"

PROTOBUF_STEP = "/pipeline/processors/0/try/1/switch/0/processors/2"


def _doc():
    return yaml.safe_load(PIPELINE.read_text())


def _walk(node, found):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "resource" and isinstance(v, str):
                found.append(v)
            else:
                _walk(v, found)
    elif isinstance(node, list):
        for v in node:
            _walk(v, found)
    return found


def _labels():
    out = {}
    for f in sorted(MAPPINGS.glob("*.yaml")):
        for r in (yaml.safe_load(f.read_text()) or {}).get("processor_resources") or []:
            out[r["label"]] = f.name
    return out


def test_every_named_resource_is_defined_in_dynamic_mappings():
    named = _walk(_doc()["pipeline"], [])
    assert named == ["asterix_cat062_mapping"]
    labels = _labels()
    missing = [n for n in named if n not in labels]
    assert not missing, f"resources named by the pipeline but defined nowhere: {missing}"


def test_input_is_the_decoder_topic_with_its_own_group():
    kf = _doc()["input"]["kafka_franz"]
    assert kf["topics"] == ["ingress-asterix-raw"]
    assert kf["consumer_group"] == "asterix-mapper"
    assert kf["start_from_oldest"] is True


def test_the_protobuf_step_is_where_the_mock_points():
    step = _doc()["pipeline"]["processors"][0]["try"][1]["switch"][0]["processors"][2]
    assert step["protobuf"]["message"] == "openddil.telemetry.v1.EntityTelemetryEvent"
    assert step["protobuf"]["import_paths"] == ["/proto"]


def test_outputs_are_the_dlq_and_the_silver_topic():
    cases = _doc()["output"]["switch"]["cases"]
    assert [c["output"]["kafka_franz"]["topic"] for c in cases] == ["ingress-dlq", "raw-sensor-stream"]
    assert cases[0]["check"] == 'meta("is_dlq") == "true"'
    assert cases[1]["output"]["kafka_franz"]["key"] == '${! meta("asset_id") }'


# ---- the pipeline on the binary --------------------------------------------------------------------

def _bin():
    if not BLOBL:
        if REQUIRED:
            pytest.fail("OPENDDIL_BLOBL_REQUIRED=1 but OPENDDIL_BLOBL is not set")
        pytest.skip("set OPENDDIL_BLOBL to the bento binary to run the pipeline")
    return BLOBL


CAT062 = {"asterix_category": 62, "record_index": 0,
          "items": {"010": {"SAC": 1, "SIC": 2}, "040": {"TrkN": 3},
                    "105": {"Lat": 51.5, "Lon": -0.12}},
          "ingest": {"edge_id": "edge-a", "region_id": "region-a", "source_protocol": "EUROCONTROL-ASTERIX",
                     "decoder": "test", "received_at_ns": 1}}


def _case(name, content, check):
    return {"name": name, "target_processors": "/pipeline/processors",
            "mocks": {PROTOBUF_STEP: {"mapping": "root = this"}},
            "input_batch": [{"content": content}],
            "output_batches": [[{"bloblang": check}]]}


CASES = [
    _case("cat062 is mapped and keyed", json.dumps(CAT062),
          '!@.keys().contains("is_dlq") && @asset_id == "asterix:1/2:3" && this.asset.asset_id == "asterix:1/2:3"'),
    _case("cat048 goes to the dlq with its category", json.dumps({"asterix_category": 48, "items": {}}),
          '@is_dlq == "true" && @dlq_reason.contains("no mapping for ASTERIX category 48")'),
    _case("cat034 goes to the dlq with its category", json.dumps({"asterix_category": 34, "items": {}}),
          '@is_dlq == "true" && @dlq_reason.contains("no mapping for ASTERIX category 34")'),
    _case("a record with no category goes to the dlq", json.dumps({"items": {}}),
          '@is_dlq == "true" && @dlq_reason.contains("no mapping for ASTERIX category missing")'),
    _case("a record that is not json goes to the dlq", "not json",
          '@is_dlq == "true" && @dlq_stage == "asterix_mapping_or_protobuf_encode"'),
]


def _run_cases(tmp_path, cases):
    """Copy the real pipeline and mappings into tmp_path, add the cases, run the unit-test runner."""
    doc = _doc()
    doc["tests"] = cases
    (tmp_path / "asterix-mapper.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    shutil.copytree(MAPPINGS, tmp_path / "dynamic-mappings")
    # The resources flag belongs to the binary itself, so it goes before the subcommand. Given
    # after `test` it is refused with a usage message and exit status 0, and no case runs.
    return subprocess.run([_bin(), "-r", "dynamic-mappings/asterix-cat062-mapping.yaml",
                           "test", "./asterix-mapper.yaml"],
                          cwd=tmp_path, capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_pipeline_case(tmp_path, case):
    r = _run_cases(tmp_path, [case])
    assert r.returncode == 0, f"{case['name']}:\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}"
    # Exit status 0 alone is not enough: a refused command line also exits 0.
    assert "Test 'asterix-mapper.yaml' succeeded" in r.stdout, r.stdout[-2000:]


def test_the_runner_fails_a_wrong_expectation(tmp_path):
    """The runner is not passing everything: a case that expects cat048 to be mapped must fail."""
    bad = _case("cat048 mapped (wrong)", json.dumps({"asterix_category": 48, "items": {}}),
                '!@.keys().contains("is_dlq")')
    r = _run_cases(tmp_path, [bad])
    assert r.returncode != 0
    # The failure is this case's, not a file the runner could not load.
    assert "cat048 mapped (wrong)" in r.stdout + r.stderr, (r.stdout + r.stderr)[-2000:]
