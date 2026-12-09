"""Tests for egress/manifest.py and the EgressManifest schema (spec piece 3).

Pure: no broker, no database. Needs openddil_kinds / openddil_labels on
PYTHONPATH (the image copies them to /proto) for the closure check.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import eligibility  # noqa: E402
import manifest  # noqa: E402
from canonical import canonical_bytes, sha256_hex  # noqa: E402
from openddil_kinds.closure import check_kind  # noqa: E402

SCHEMA_PATH = Path(__file__).parent / "system-kinds" / "EgressManifest.schema.json"
LABEL = {"originator_nation": "ATL", "releasable_to": ["BDR"]}
NOW = "2026-12-09T10:00:00Z"


def _record(n, **over):
    body = {"id": f"e{n}", "n": n}
    body.update(over)
    return body


def _row(seq, record, label_key="lk1:" + "a" * 64):
    return {
        "seq": seq, "key": record["id"], "kind": "Status", "kind_version": "b" * 64,
        "label_key": label_key, "sha256": sha256_hex(record), "label": LABEL,
    }


def _body(seq, prev, rows, *, heartbeat=False):
    return manifest.build_body(
        route="r1", destination="dest-a", seq=seq, prev_sha256=prev, emitted_at=NOW,
        rows=rows, label=LABEL, heartbeat=heartbeat)


def _stream(*batches):
    """Chained manifest bytes for each batch (a list of records), and the
    records as a far side would receive them: (key, value) pairs."""
    manifests, records, prev, seq, rec_seq = [], [], manifest.ZERO_SHA, 1, 1
    for batch in batches:
        rows = []
        for rec in batch:
            rows.append(_row(rec_seq, rec))
            records.append((rec["id"].encode(), json.dumps(rec).encode()))
            rec_seq += 1
        raw = canonical_bytes(_body(seq, prev, rows, heartbeat=not rows))
        manifests.append(raw)
        prev, seq = hashlib.sha256(raw).hexdigest(), seq + 1
    return manifests, records


def _kinds(findings):
    return sorted(f.kind for f in findings)


# --- builder -------------------------------------------------------------------

def test_build_body_lists_entries_by_seq_with_first_and_last():
    recs = [_record(1), _record(2), _record(3)]
    body = _body(4, "c" * 64, [_row(3, recs[2]), _row(1, recs[0]), _row(2, recs[1])])
    assert [e["seq"] for e in body["entries"]] == [1, 2, 3]
    assert (body["count"], body["first_seq"], body["last_seq"]) == (3, 1, 3)
    assert body["key"] == "r1:4" and body["heartbeat"] is False
    assert body["label"] == LABEL and body["manifest_version"] == "1"
    assert set(body["entries"][0]) == {"seq", "kind", "kind_sha256", "key", "label_key", "sha256"}


def test_build_body_heartbeat_has_no_entries_and_no_first_or_last():
    body = _body(1, manifest.ZERO_SHA, [], heartbeat=True)
    assert body["count"] == 0 and body["entries"] == [] and body["heartbeat"] is True
    assert "first_seq" not in body and "last_seq" not in body


def test_label_from_declared_reads_author_and_release_in_the_gates_shape():
    declared = {"policy": "pol-a", "v": 1,
                "dims": {"nation": {"author": "ATL", "release": ["BDR", "ATL"]}}}
    assert manifest.label_from_declared(declared) == {
        "originator_nation": "ATL", "releasable_to": ["ATL", "BDR"]}


def test_label_from_declared_with_no_release_is_releasable_to_nobody_beyond_the_author():
    declared = {"policy": "pol-a", "v": 1, "dims": {"nation": {"author": "ATL", "release": None}}}
    assert manifest.label_from_declared(declared)["releasable_to"] == []


def test_check_shape_passes_a_built_body_and_refuses_each_inconsistency():
    good = _body(1, manifest.ZERO_SHA, [_row(1, _record(1))])
    assert manifest.check_shape(good) is None
    for mutate in (
        lambda b: b.pop("first_seq"),
        lambda b: b.update(count=2),
        lambda b: b.update(heartbeat=True),
        lambda b: b.update(last_seq=9),
    ):
        bad = copy.deepcopy(good)
        mutate(bad)
        assert manifest.check_shape(bad) is not None
    hb = _body(1, manifest.ZERO_SHA, [], heartbeat=True)
    assert manifest.check_shape(hb) is None
    hb["first_seq"] = 1
    assert manifest.check_shape(hb) is not None


# --- verify --------------------------------------------------------------------

def test_verify_passes_a_clean_stream():
    manifests, records = _stream([_record(1), _record(2)], [_record(3)], [])
    assert manifest.verify(manifests, records) == []


def test_verify_catches_a_missing_manifest_by_seq_gap():
    manifests, records = _stream([_record(1)], [_record(2)], [_record(3)])
    findings = manifest.verify([manifests[0], manifests[2]], records)
    assert _kinds(findings) == ["manifest_missing"]
    assert "gap" in findings[0].detail


def test_verify_catches_a_missing_manifest_by_prev_sha256_mismatch():
    manifests, records = _stream([_record(1)], [_record(2)])
    second = json.loads(manifests[1])
    second["prev_sha256"] = "f" * 64
    findings = manifest.verify([manifests[0], canonical_bytes(second)], records)
    assert _kinds(findings) == ["manifest_missing"]
    assert "prev_sha256" in findings[0].detail


def test_verify_catches_a_listed_record_that_was_not_received():
    manifests, records = _stream([_record(1), _record(2)])
    findings = manifest.verify(manifests, records[:1])
    assert _kinds(findings) == ["record_missing"]
    assert "e2" in findings[0].detail


def test_verify_catches_a_received_record_no_manifest_lists_once_a_later_manifest_closed_past_it():
    manifests, records = _stream([_record(1)], [_record(2)])
    stray = (b"stray", json.dumps(_record(9, id="stray")).encode())
    findings = manifest.verify(manifests, [records[0], stray, records[1]])
    assert _kinds(findings) == ["record_unlisted"]


def test_verify_does_not_flag_an_unlisted_record_before_any_later_manifest_closed():
    manifests, records = _stream([_record(1)])
    late = (b"late", json.dumps(_record(2, id="late")).encode())
    assert manifest.verify(manifests, records + [late]) == []


def test_verify_catches_a_record_whose_sha256_does_not_match():
    manifests, records = _stream([_record(1), _record(2)])
    key, _ = records[1]
    tampered = (key, json.dumps(_record(2, tampered=True)).encode())
    findings = manifest.verify(manifests, [records[0], tampered])
    assert _kinds(findings) == ["record_sha_mismatch"]


def test_verify_accepts_a_record_received_twice_and_a_manifest_received_twice():
    manifests, records = _stream([_record(1)], [_record(2)])
    assert manifest.verify(manifests + [manifests[0]], records + [records[0]]) == []


def test_verify_hashes_the_canonical_form_not_the_wire_bytes():
    manifests, records = _stream([_record(1)])
    key, _ = records[0]
    reordered = (key, b'{"n": 1,   "id": "e1"}')
    assert manifest.verify(manifests, [(key, reordered[1])]) == []


# --- the schema ----------------------------------------------------------------

def _schema():
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def test_the_schema_passes_check_kind_as_eligible():
    report = check_kind(_schema())
    assert report["load_refusals"] == []
    assert report["qualifies_eligible"] is True
    assert report["closure"] == "enforce" and report["eligible_declared"] is True
    assert eligibility.kind_eligibility(_schema()) == (True, [])


def test_the_schema_fails_check_kind_with_one_free_text_field_added():
    schema = _schema()
    schema["properties"]["note"] = {"type": "string", "x-free-text": True, "maxLength": 200}
    report = check_kind(schema)
    assert report["qualifies_eligible"] is False
    assert "eligible_free_text" in report["load_refusals"]


def test_the_schema_declares_key_and_label_pointers_in_the_x_openddil_block():
    block = _schema()["x-openddil"]
    assert block["key"] == "/key" and block["label"] == "/label"


def test_the_schema_accepts_a_built_body_and_refuses_an_extra_property():
    import kinds
    validate = kinds.validator_for(_schema())
    body = _body(1, manifest.ZERO_SHA, [_row(1, _record(1))])
    assert validate(body) is None
    body["extra"] = "x"
    assert validate(body) is not None
