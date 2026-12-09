"""Unit tests for egress/eligibility.py: ADR-0061 Decision 5, per-kind eligibility.

Needs the openddil_kinds and openddil_labels packages on PYTHONPATH (the
image copies them to /proto). Fixture schemas are inline; no broker.
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import eligibility  # noqa: E402

ELIGIBLE = {
    "x-closure": "enforce",
    "x-cross-domain": "eligible",
    "type": "object",
    "additionalProperties": False,
    "required": ["asset_id"],
    "properties": {
        "asset_id": {"type": "string", "pattern": "^[a-z0-9:]{1,40}$"},
        "count": {"type": "integer"},
    },
}


def test_an_eligible_schema_is_eligible_with_no_reasons():
    assert eligibility.kind_eligibility(ELIGIBLE) == (True, [])


def test_a_free_text_string_with_no_max_length_is_not_eligible():
    schema = copy.deepcopy(ELIGIBLE)
    schema["properties"]["note"] = {"type": "string", "x-free-text": True}
    ok, reasons = eligibility.kind_eligibility(schema)
    assert not ok
    assert "eligible_free_text" in reasons


def test_a_schema_without_x_cross_domain_is_not_eligible():
    schema = copy.deepcopy(ELIGIBLE)
    del schema["x-cross-domain"]
    ok, reasons = eligibility.kind_eligibility(schema)
    assert not ok
    assert "not_declared_eligible" in reasons


def test_a_report_mode_schema_is_not_eligible():
    schema = copy.deepcopy(ELIGIBLE)
    schema["x-closure"] = "report"
    ok, reasons = eligibility.kind_eligibility(schema)
    assert not ok
    assert "not_enforce" in reasons


def test_no_schema_means_the_kind_is_undeclared():
    assert eligibility.kind_eligibility(None) == (False, ["kind_undeclared"])


def test_the_reason_list_never_carries_schema_contents():
    schema = copy.deepcopy(ELIGIBLE)
    schema["properties"]["secret_field_name"] = {"type": "string"}
    ok, reasons = eligibility.kind_eligibility(schema)
    assert not ok
    assert "secret_field_name" not in json.dumps(reasons)


def test_the_per_decision_callable_reads_the_mapping_every_time():
    schemas = {"KindA": copy.deepcopy(ELIGIBLE)}
    eligible = eligibility.eligibility_for(schemas)
    assert eligible("KindA") is True
    assert eligible("KindZ") is False  # undeclared
    schemas["KindA"]["x-cross-domain"] = "nope"
    assert eligible("KindA") is False


def test_load_raw_schemas_reads_json_files_by_kind_name(tmp_path):
    (tmp_path / "KindA.schema.json").write_text(json.dumps(ELIGIBLE))
    (tmp_path / "notes.txt").write_text("ignored")
    assert eligibility.load_raw_schemas(tmp_path) == {"KindA": ELIGIBLE}
    assert eligibility.load_raw_schemas(tmp_path / "missing") == {}
