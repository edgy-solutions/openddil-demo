"""The effector arm stamps provenance.label, on the real binary, with the store swapped out.

dis_effector runs declared_label (keyed by launcher_urn) and label_stamp, as the main arm does for
an Entity State record. The three resources are the files as written; only the sql_select is
replaced by a mapping that answers by asset id, and the releasability file and the policy file are
the test's own. Needs OPENDDIL_BLOBL (skipped otherwise, or a failure under OPENDDIL_BLOBL_REQUIRED=1).
The config goes in as a file, so this needs a Linux binary. No nation value and no label body is
printed by any assertion.
"""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
MAPS = ROOT / "dynamic-mappings"
FIX = Path(__file__).resolve().parent / "fixtures" / "labels"
BLOBL = os.environ.get("OPENDDIL_BLOBL")
REQUIRED = os.environ.get("OPENDDIL_BLOBL_REQUIRED") == "1"

# asset id -> the declaration row the swapped-out store answers with
ROWS = {"dis:1:1:1": {"originator_nation": "ATL", "releasable_json": '["BDR"]',
                      "dims_json": '{"data_rights_holder":["H1"]}',
                      "declared_under": "urn:oid:1.3.6.1.4.1.32473.2"}}
MOCK = f"let r = {json.dumps(ROWS)}.get(this.entity_id_urn)\nroot = if $r != null {{ [$r] }} else {{ [] }}"


def _doc(name):
    return yaml.safe_load((MAPS / name).read_text(encoding="utf-8"))


@pytest.fixture
def blobl():
    if not BLOBL:
        if REQUIRED:
            pytest.fail("OPENDDIL_BLOBL_REQUIRED=1 but OPENDDIL_BLOBL is not set")
        pytest.skip("set OPENDDIL_BLOBL to the redpanda-connect binary to run the pipeline")
    return BLOBL


def _fwd(p):
    return str(p).replace("\\", "/")


def _setup(tmp_path):
    rel = tmp_path / "releasability.yaml"
    rel.write_text(yaml.safe_dump({"default_originator_nation": "BDR", "assets": {}}),
                   encoding="utf-8", newline="\n")
    pol = tmp_path / "policy.yaml"
    pol.write_text((FIX / "policy-first-dimension.yaml").read_text(encoding="utf-8"),
                   encoding="utf-8", newline="\n")
    return rel, pol


def _stream(tmp_path, rel, records, pipeline):
    declared, stamp, eff = _doc("declared-label.yaml"), _doc("label-stamp.yaml"), _doc("dis-effector.yaml")
    steps = declared["processor_resources"][0]["branch"]["processors"][0]["try"]
    assert "sql_select" in steps[0]["cached"]["processors"][0], "the file's shape moved"
    steps[0]["cached"]["processors"] = [{"mapping": MOCK}]
    text = yaml.safe_dump(eff)
    # One read of the file (the other mention in dis-effector.yaml is a comment); both are swapped.
    raw = (MAPS / "dis-effector.yaml").read_text(encoding="utf-8")
    assert raw.count('file(path: "/ontology/releasability.yaml"') == 1, "the file read moved"
    eff = yaml.safe_load(text.replace("/ontology/releasability.yaml", _fwd(rel)))
    lines = [json.dumps(r) for r in records]
    cfg = {"http": {"enabled": False}, "logger": {"level": "none"},
           "cache_resources": declared["cache_resources"] + stamp["cache_resources"],
           "processor_resources": declared["processor_resources"] + stamp["processor_resources"]
           + eff["processor_resources"],
           "input": {"generate": {"count": len(lines), "interval": "50ms", "mapping":
                                  f"root = {json.dumps(lines)}.index(counter() - 1).parse_json()"}},
           "pipeline": {"threads": 1, "processors": pipeline + [{"mapping": 'root = this\n'
                        'root.is_dlq = meta("is_dlq")\nroot.dlq_reason = meta("dlq_reason")\nroot.is_effector = meta("is_effector")\n'}]},
           "output": {"stdout": {}}}
    path = tmp_path / "stream.yaml"
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8", newline="\n")
    return path


def _run(tmp_path, records, pipeline):
    rel, pol = _setup(tmp_path)
    path = _stream(tmp_path, rel, records, pipeline)
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPENDDIL_LABEL_POLICY")}
    env.update({"OPENDDIL_LABEL_POLICY_FILE": _fwd(pol), "PGUSER": "x", "PGPASSWORD": "x", "PGHOST": "x",
                "PGPORT": "5432", "PGDATABASE": "x", "PGSSLMODE": "disable"})
    r = subprocess.run([BLOBL, "run", _fwd(path)], text=True, encoding="utf-8", capture_output=True,
                       env=env, timeout=120)
    assert r.returncode == 0, r.stderr[:1000]
    return [json.loads(ln) for ln in r.stdout.splitlines() if ln.startswith("{")]


def _effector(pdu, launcher, **extra):
    return {"pdu_type": pdu, "event_urn": f"evt:{launcher}:{pdu}", "launcher_urn": launcher,
            "provenance": {"edge_id": "E1", "region_id": "R1"}, **extra}


def _track(asset):
    """What the main arm hands label_stamp for an Entity State record from the same asset: the nation
    pair on the record and the label metadata sim_dis_mapping leaves, ahead of the same label_stamp."""
    return {"entity_id_urn": asset, "pdu_type": "entity_state", "provenance": {"edge_id": "E1", "region_id": "R1"}}


def _label_of(rec):
    return (rec.get("provenance") or {}).get("label")


def test_a_fire_record_from_a_declared_asset_carries_the_track_label(blobl, tmp_path):
    out = _run(tmp_path, [_effector("fire", "dis:1:1:1")], [{"resource": "dis_effector"}])
    assert len(out) == 1 and out[0]["is_effector"] == "true"
    eff = _label_of(out[0])
    assert eff and eff["key"] and not eff["key"].startswith("refused:")
    # the main arm: declared_label, sim_dis_mapping's nation pair and metadata, label_stamp
    track = _run(tmp_path, [_track("dis:1:1:1")], [
        {"resource": "declared_label"},
        {"mapping": 'root = this\nroot.provenance.originator_nation = meta("declared_originator")\n'
                    'root.provenance.releasable_to = meta("declared_releasable").parse_json()\n'
                    'meta label_source = "asset_declaration"\nmeta label_declaration_id = this.entity_id_urn\n'
                    'meta label_declared_under = meta("declared_under")\nmeta label_dims = meta("declared_dims")\n'},
        {"resource": "label_stamp"}])
    assert _label_of(track[0])["key"] == eff["key"]
    assert _label_of(track[0])["policy"] == eff["policy"]


def test_a_resupply_record_is_stamped_the_same_way(blobl, tmp_path):
    out = _run(tmp_path, [_effector("fire", "dis:1:1:1"), _effector("resupply_received", "dis:1:1:1"),
                          _effector("detonation", "dis:1:1:1")], [{"resource": "dis_effector"}])
    keys = {r["pdu_type"]: _label_of(r)["key"] for r in out}
    assert set(keys) == {"fire", "resupply_received", "detonation"}
    assert len(set(keys.values())) == 1 and not next(iter(keys.values())).startswith("refused:")


def test_an_undeclared_asset_leaves_with_the_refused_key_the_main_arm_gives(blobl, tmp_path):
    # no declaration row, no file row: the file default supplies the nation, no dimensions come with it
    out = _run(tmp_path, [_effector("fire", "dis:9:9:9")], [{"resource": "dis_effector"}])
    eff = _label_of(out[0])
    assert eff and eff["key"] == "refused:dimension_missing"
    track = _run(tmp_path, [_track("dis:9:9:9")], [
        {"resource": "declared_label"},
        {"mapping": 'root = this\nroot.provenance.originator_nation = "BDR"\nroot.provenance.releasable_to = []\n'
                    'meta label_source = "file_default"\n'},
        {"resource": "label_stamp"}])
    assert _label_of(track[0])["key"] == eff["key"]


def test_the_main_arm_lookup_is_still_keyed_by_the_records_own_entity(blobl, tmp_path):
    out = _run(tmp_path, [_track("dis:1:1:1")], [
        {"resource": "declared_label"},
        {"mapping": 'root = {"orig": meta("declared_originator"), "rel": meta("declared_releasable")}\n'}])
    assert (out[0]["orig"], out[0]["rel"]) == ("ATL", '["BDR"]')


def test_the_request_map_picks_the_launcher_only_for_effector_pdus():
    text = (MAPS / "declared-label.yaml").read_text(encoding="utf-8")
    m = re.search(r"let asset = if \[(.*?)\]\.contains\(this\.pdu_type\.or\(\"\"\)\) \{ this\.launcher_urn \} "
                  r"else \{ this\.entity_id_urn \}", text)
    assert m and set(re.findall(r'"(\w+)"', m.group(1))) == {"fire", "detonation", "resupply_received"}


def test_the_effector_arm_runs_the_lookup_and_the_stamp_in_order():
    steps = _doc("dis-effector.yaml")["processor_resources"][0]["switch"][1]["processors"]
    names = [s.get("resource") or ("mapping" if "mapping" in s else next(iter(s))) for s in steps]
    assert names == ["metric", "declared_label", "mapping", "label_stamp"]



@pytest.mark.parametrize("pdu", ["fire", "detonation", "resupply_received"])
def test_an_effector_record_with_a_null_launcher_goes_to_the_dlq_unlabelled(blobl, tmp_path, pdu):
    # launcher_urn present but null: the malformed arm takes it before the lookup or the stamp run, so
    # it is dead-lettered with its reason, is not flagged as an effector record, and carries no label.
    rec = _effector(pdu, None)
    assert rec["launcher_urn"] is None
    out = _run(tmp_path, [rec], [{"resource": "dis_effector"}])
    assert len(out) == 1 and out[0]["pdu_type"] == pdu
    assert out[0]["is_dlq"] == "true" and out[0]["is_effector"] is None
    assert out[0]["dlq_reason"] == "effector record missing event_urn or launcher_urn"
    assert _label_of(out[0]) is None
    assert "originator_nation" not in out[0]["provenance"]


def test_an_effector_record_with_an_empty_launcher_is_handled_like_the_null_one(blobl, tmp_path):
    null = _effector("fire", None)
    empty = _effector("fire", "")
    assert empty["launcher_urn"] == ""
    a, b = (_run(tmp_path, [r], [{"resource": "dis_effector"}])[0] for r in (null, empty))
    assert b["is_dlq"] == "true" and b["is_effector"] is None
    assert b["dlq_reason"] == "effector record missing event_urn or launcher_urn"
    assert _label_of(b) is None
    assert (a["is_dlq"], a["dlq_reason"], _label_of(a)) == (b["is_dlq"], b["dlq_reason"], _label_of(b))


def test_an_effector_record_with_no_launcher_field_is_handled_like_the_null_one(blobl, tmp_path):
    null = _effector("fire", None)
    absent = {k: v for k, v in null.items() if k != "launcher_urn"}
    a, b = (_run(tmp_path, [r], [{"resource": "dis_effector"}])[0] for r in (null, absent))
    assert (a["is_dlq"], a["dlq_reason"], _label_of(a)) == (b["is_dlq"], b["dlq_reason"], _label_of(b))
