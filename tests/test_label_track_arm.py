"""The munition track arm stamps no label and no nation, on the real binary.

A track record names the munition, not the asset that launched it, and a munition is never declared.
Any label this arm gave would be a default. The projector gives a track row its launch row's label
and nation, and withholds the row until that launch row arrives. So this arm must hand on a record
with neither, whatever the record carried in and whatever the releasability file's default is.

The first two tests read the file only. The last needs OPENDDIL_BLOBL (skipped otherwise, or a
failure under OPENDDIL_BLOBL_REQUIRED=1). No nation value and no label body is printed by any
assertion.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
ARM = ROOT / "dynamic-mappings" / "dis-munition-track.yaml"
BLOBL = os.environ.get("OPENDDIL_BLOBL")
REQUIRED = os.environ.get("OPENDDIL_BLOBL_REQUIRED") == "1"

# What a track record may carry under provenance when it leaves this arm.
PROVENANCE_KEYS = {"edge_id", "region_id"}


def _resource():
    doc = yaml.safe_load(ARM.read_text(encoding="utf-8"))
    (res,) = doc["processor_resources"]
    assert res["label"] == "dis_munition_track"
    return res


def _mapping():
    (step,) = [p["mapping"] for p in _resource()["processors"] if "mapping" in p]
    # Comments say what the arm does not do; only the code lines count here.
    return "\n".join(ln for ln in step.splitlines() if not ln.strip().startswith("#"))


def test_the_track_arm_runs_no_label_lookup_and_no_stamp():
    used = [p["resource"] for p in _resource()["processors"] if "resource" in p]
    assert "declared_label" not in used
    assert "label_stamp" not in used


def test_the_track_arm_writes_no_nation_pair_and_no_label():
    code = _mapping()
    for name in ("originator_nation", "releasable_to", "provenance.label", "label_key", "releasability"):
        assert name not in code, f"the track arm now mentions {name}"
    # The record is built from an empty object, so nothing rides through unlisted.
    assert "} else { {} }" in code
    assert "root = this" not in code


@pytest.fixture
def blobl():
    if not BLOBL:
        if REQUIRED:
            pytest.fail("OPENDDIL_BLOBL_REQUIRED=1 but OPENDDIL_BLOBL is not set")
        pytest.skip("set OPENDDIL_BLOBL to the redpanda-connect binary to run the pipeline")
    return BLOBL


def _run(tmp_path, records):
    doc = yaml.safe_load(ARM.read_text(encoding="utf-8"))
    lines = [json.dumps(r) for r in records]
    cfg = {"http": {"enabled": False}, "logger": {"level": "none"},
           "processor_resources": doc["processor_resources"],
           "input": {"generate": {"count": len(lines), "interval": "50ms", "mapping":
                                  f"root = {json.dumps(lines)}.index(counter() - 1).parse_json()"}},
           "pipeline": {"threads": 1, "processors": [
               {"resource": "dis_munition_track"},
               {"mapping": 'root = this\nroot.is_munition_track = meta("is_munition_track")\n'}]},
           "output": {"stdout": {}}}
    path = tmp_path / "stream.yaml"
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8", newline="\n")
    r = subprocess.run([BLOBL, "run", str(path).replace("\\", "/")], text=True, encoding="utf-8",
                       capture_output=True, timeout=120)
    assert r.returncode == 0, r.stderr[:1000]
    return [json.loads(ln) for ln in r.stdout.splitlines() if ln.startswith("{")]


def _entity_state(urn, **extra):
    return {"entity_id_urn": urn, "pdu_type": "entity_state",
            "dis_entity_type": {"kind": 2, "domain": 2, "country": 0, "category": 1,
                                "subcategory": 1, "specific": 0, "extra": 0},
            "location_ecef": {"x": 1.0, "y": 2.0, "z": 3.0},
            "linear_velocity_ecef": {"x": 0.0, "y": 0.0, "z": 0.0},
            "force_id": 1, "marking": "M1", "ingest_timestamp": "2026-01-01T00:00:00Z",
            "origin_node": {"edge_id": "E1", "region_id": "R1"}, **extra}


def test_a_track_record_leaves_with_no_nation_and_no_label(blobl, tmp_path):
    """Even when the record came in carrying a nation pair, a stamp and a label body."""
    bare = _entity_state("dis:1:1:900")
    loaded = _entity_state(
        "dis:1:1:901",
        provenance={"originator_nation": "ATL", "releasable_to": ["BDR"], "stamped_nation": "ATL",
                    "label": {"v": 1}, "label_key": "lk2:x"})
    out = _run(tmp_path, [bare, loaded])
    assert [r["munition_urn"] for r in out] == ["dis:1:1:900", "dis:1:1:901"]
    for rec in out:
        assert rec["is_munition_track"] == "true"
        assert set(rec["provenance"]) == PROVENANCE_KEYS
        assert "label" not in rec and "label_key" not in rec
        assert "originator_nation" not in rec and "releasable_to" not in rec
