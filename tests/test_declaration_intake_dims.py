"""declaration-intake.yaml: the shape rules for source amend-dims, reason, dims and declared_under.

The validation mapping is taken out of the YAML itself, never a copy, and run through
`redpanda-connect blobl`. OPENDDIL_BLOBL names the binary. Unset, the tests that run the
mapping skip, unless OPENDDIL_BLOBL_REQUIRED=1, which makes them fail. The static test at the
end always runs.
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

BASE = {"asset_id": "dis:1:1:7", "serial": "SN-1", "unit": "u1", "originator_nation": "ATL",
        "releasable_to": ["BDR"], "baseline_id": None, "declared_by": "op-atl",
        "declared_at": "2026-12-02T04:00:00Z", "source": "declare", "edge_id": "edge-a",
        "region_id": "reg-1", "owning_tier": "root"}
DIMS = {"data_rights_holder": ["H1"], "tier": "T1"}


def _mapping():
    doc = yaml.safe_load(INTAKE.read_text(encoding="utf-8"))
    steps = doc["pipeline"]["processors"][0]["try"]
    [m] = [s["mapping"] for s in steps if "required" in s.get("mapping", "")]
    return m


@pytest.fixture
def blobl():
    if not BLOBL:
        if REQUIRED:
            pytest.fail("OPENDDIL_BLOBL_REQUIRED=1 but OPENDDIL_BLOBL is not set")
        pytest.skip("set OPENDDIL_BLOBL to the redpanda-connect binary to execute the mapping")
    return BLOBL


def _run(bin_, rec, tmp_path):
    """('ok', record) or ('refused', error text)."""
    r = subprocess.run([bin_, "blobl", _mapping()], input=json.dumps(rec), text=True,
                       encoding="utf-8", capture_output=True, cwd=tmp_path, timeout=120)
    if r.stdout.strip():
        return "ok", json.loads(r.stdout)
    assert r.stderr.strip(), "neither a result nor an error"
    return "refused", r.stderr


def _ok(blobl, tmp_path, **over):
    rec = {**BASE, **over}
    rec = {k: v for k, v in rec.items() if v is not ...}
    verdict, out = _run(blobl, rec, tmp_path)
    assert verdict == "ok", out
    assert out == rec
    return out


def _refused(blobl, tmp_path, needle, **over):
    rec = {**BASE, **over}
    rec = {k: v for k, v in rec.items() if v is not ...}
    verdict, out = _run(blobl, rec, tmp_path)
    assert verdict == "refused", out
    assert needle in out, out
    assert CANARY not in out, out
    return out


def test_a_record_without_the_new_members_passes_unchanged(blobl, tmp_path):
    _ok(blobl, tmp_path)
    _ok(blobl, tmp_path, source="expect-confirm")
    _ok(blobl, tmp_path, reason=None, dims=None, declared_under=None)


def test_amend_dims_with_dims_passes(blobl, tmp_path):
    _ok(blobl, tmp_path, source="amend-dims", reason="rights corrected", dims=DIMS,
        declared_under="urn:policy:1")
    _ok(blobl, tmp_path, source="amend-dims", reason="cleared", dims={}, declared_under="p")


def test_declare_with_dims_passes(blobl, tmp_path):
    _ok(blobl, tmp_path, dims=DIMS, declared_under="urn:policy:1")
    _ok(blobl, tmp_path, source="expect-confirm", dims={"tier": ["T1", "T2"]}, declared_under="p")


@pytest.mark.parametrize("reason", [..., None, "", 5, ["x"]])
def test_amend_dims_needs_a_reason(blobl, tmp_path, reason):
    _refused(blobl, tmp_path, "reason must be a non-empty string", source="amend-dims",
             reason=reason, dims=DIMS, declared_under="p")


@pytest.mark.parametrize("source", ["declare", "expect-confirm"])
def test_reason_is_refused_for_other_sources(blobl, tmp_path, source):
    _refused(blobl, tmp_path, "reason is only for source amend-dims", source=source,
             reason="why")
    _refused(blobl, tmp_path, "reason is only for source amend-dims", source=source,
             reason="")


def test_an_unknown_source_is_refused(blobl, tmp_path):
    _refused(blobl, tmp_path, "source must be declare, expect-confirm or amend-dims",
             source="amend")


@pytest.mark.parametrize("dims", ["x", 5, ["a"], True])
def test_dims_must_be_an_object(blobl, tmp_path, dims):
    _refused(blobl, tmp_path, "dims must be an object", dims=dims, declared_under="p")


def test_dims_must_not_carry_nation(blobl, tmp_path):
    _refused(blobl, tmp_path, "must not carry the key nation",
             dims={"nation": ["ATL"], "tier": "T1"}, declared_under="p")


@pytest.mark.parametrize("value", [5, True, None, {"a": "b"}, ["ok", 5], [["x"]], [None]])
def test_each_dims_value_is_a_string_or_a_list_of_strings(blobl, tmp_path, value):
    _refused(blobl, tmp_path, "each dims value must be a string or a list of strings",
             dims={"tier": "T1", "other": value}, declared_under="p")


@pytest.mark.parametrize("under", [..., None, "", 7])
def test_dims_need_declared_under(blobl, tmp_path, under):
    _refused(blobl, tmp_path, "declared_under must be a non-empty string", dims=DIMS,
             declared_under=under)


@pytest.mark.parametrize("dims", [..., None])
def test_declared_under_without_dims_is_refused(blobl, tmp_path, dims):
    _refused(blobl, tmp_path, "declared_under is only for a record with dims", dims=dims,
             declared_under="p")
    _refused(blobl, tmp_path, "declared_under is only for a record with dims", dims=dims,
             declared_under="")


def test_no_error_text_carries_a_value(blobl, tmp_path):
    for over in (
        {"dims": {"tier": CANARY, "x": 5}, "declared_under": CANARY},
        {"dims": {"nation": CANARY}, "declared_under": CANARY},
        {"dims": CANARY, "declared_under": CANARY},
        {"dims": None, "declared_under": CANARY},
        {"source": "declare", "reason": CANARY},
        {"source": "amend-dims", "reason": 3, "dims": {CANARY: [CANARY, 1]}, "declared_under": CANARY},
    ):
        verdict, out = _run(blobl, {**BASE, **over}, tmp_path)
        assert verdict == "refused", over
        assert CANARY not in out, over


def test_the_yaml_names_the_new_source_and_members():
    text = INTAKE.read_text(encoding="utf-8")
    assert "amend-dims" in text and "declared_under" in text and "dims" in text
    assert text.count("\r") == 0
