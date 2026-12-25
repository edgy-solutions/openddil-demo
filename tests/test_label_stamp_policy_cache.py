"""The label stamp reads its policy once per TTL (dynamic-mappings/label-stamp.yaml), in a real stream.

The resource file is run as it is, `<binary> run -r dynamic-mappings/label-stamp.yaml <stream>`, on the
redpanda-connect binary named by OPENDDIL_BLOBL (skip, or fail under OPENDDIL_BLOBL_REQUIRED=1, as in
test_label_stamp_blobl.py). Three things are shown:

  1. the cached stamp gives the same provenance.label as the uncached program of test_label_stamp_blobl.py,
     record for record, and leaves no label_policy_loaded metadata on the output;
  2. a policy file that changes is picked up within the TTL;
  3. no policy file at first, then one: the later records are stamped.

Arrival times are written into the output by the test pipeline (the clock of the stream). Only the instant of
the file change is read in Python. No policy body, nation value or label body is printed by any assertion.
"""
import json
import os
import subprocess
import time

import pytest
import yaml

from test_label_stamp_blobl import STAMP, _chain_policy, _processor, _run

BLOBL = os.environ.get("OPENDDIL_BLOBL")
REQUIRED = os.environ.get("OPENDDIL_BLOBL_REQUIRED") == "1"
RUN_TIMEOUT = 60

NATIONS = ["ATL", "BDR"]
RELEASES = [["ATL", "BDR"], ["BDR"], []]
DIMS = ['{"data_rights_holder":["H1"]}', '{"data_rights_holder":["H1","H2"]}']


@pytest.fixture
def blobl():
    if not BLOBL:
        if REQUIRED:
            pytest.fail("OPENDDIL_BLOBL_REQUIRED=1 but OPENDDIL_BLOBL is not set")
        pytest.skip("set OPENDDIL_BLOBL to the redpanda-connect binary to execute the mapping")
    return BLOBL


def _fwd(p):
    return str(p).replace("\\", "/")


def _generate(count):
    """The input mapping: record i, and the metadata the earlier processors leave."""
    return (
        'let i = count("rec") - 1\n'
        'root = {"idx": $i, "asset": {"asset_id": "dis:1:1:" + $i.string()}, "provenance": {'
        f'"originator_nation": {json.dumps(NATIONS)}.index($i % {len(NATIONS)}), '
        f'"releasable_to": {json.dumps(RELEASES)}.index($i % {len(RELEASES)}), "edge_id": "edge-01"}}}}\n'
        f'meta label_dims = {json.dumps(DIMS)}.index($i % {len(DIMS)})\n'
        'meta label_source = "asset_declaration"\n'
        'meta label_declaration_id = "dis:1:1:" + $i.string()\n'
        'meta label_declared_under = "urn:oid:1.3.6.1.4.1.32473.2"\n')


def _docs(count):
    """The same records as plain documents for the uncached program, metadata in `meta`."""
    out = []
    for i in range(count):
        out.append({"idx": i, "asset": {"asset_id": f"dis:1:1:{i}"},
                    "provenance": {"originator_nation": NATIONS[i % len(NATIONS)],
                                   "releasable_to": RELEASES[i % len(RELEASES)], "edge_id": "edge-01"},
                    "meta": {"label_dims": DIMS[i % len(DIMS)], "label_source": "asset_declaration",
                             "label_declaration_id": f"dis:1:1:{i}",
                             "label_declared_under": "urn:oid:1.3.6.1.4.1.32473.2"}})
    return out


def _stream(tmp_path, count, interval, out):
    cfg = {"http": {"enabled": False}, "logger": {"level": "error"},
           "input": {"generate": {"mapping": _generate(count), "count": count, "interval": interval,
                                  "batch_size": 1}},
           "pipeline": {"threads": 1, "processors": [
               {"resource": "label_stamp"},
               # the test's own columns: the stream's clock at output, and every metadata key left behind
               {"mapping": 'root = this\nroot.arrived_ms = now().ts_unix_milli()\nroot.left_meta = @\n'}]},
           "output": {"file": {"path": _fwd(out), "codec": "lines"}}}
    path = tmp_path / "stream.yaml"
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8", newline="\n")
    return path


def _env(policy, ttl):
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPENDDIL_LABEL_POLICY")}
    env["OPENDDIL_LABEL_POLICY_FILE"] = _fwd(policy)
    env["OPENDDIL_LABEL_POLICY_TTL"] = ttl
    return env


def _cmd(bin_, stream):
    return [bin_, "run", "-r", _fwd(STAMP), _fwd(stream)]


def _records(out):
    return [json.loads(ln) for ln in out.read_text(encoding="utf-8").splitlines()]


def _write_policy(path, doc):
    """Write beside, then rename, so the stream never reads half a file."""
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    for _ in range(50):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # the stream has the file open for a moment (Windows)
            time.sleep(0.02)
    raise AssertionError("could not replace the policy file")


def _run_with_change(bin_, tmp_path, policy, ttl, count, change, wait_s=2.5):
    """Start the stream, call change() wait_s after the first record leaves, return (records, change time ms)."""
    out = tmp_path / "out.jsonl"
    stream = _stream(tmp_path, count, "50ms", out)
    p = subprocess.Popen(_cmd(bin_, stream), env=_env(policy, ttl), cwd=tmp_path,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        t_end = time.time() + RUN_TIMEOUT
        while not (out.exists() and out.read_text(encoding="utf-8").strip()):
            assert p.poll() is None, "the stream stopped before its first record"
            assert time.time() < t_end, "no record within the timeout"
            time.sleep(0.02)
        time.sleep(wait_s)
        change()
        changed_ms = time.time() * 1000
        _, err = p.communicate(timeout=RUN_TIMEOUT)
    finally:
        if p.poll() is None:
            p.kill()
            p.communicate(timeout=10)
    assert p.returncode == 0 and not err.strip(), err[:1000]
    recs = _records(out)
    assert len(recs) == count
    return recs, changed_ms


def _label(rec):
    return rec.get("provenance", {}).get("label")


def test_cached_stamp_gives_the_same_labels_as_no_cache(blobl, tmp_path):
    n = 200
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump(_chain_policy()), encoding="utf-8", newline="\n")
    out = tmp_path / "out.jsonl"
    stream = _stream(tmp_path, n, "", out)
    r = subprocess.run(_cmd(blobl, stream), env=_env(policy, "10s"), cwd=tmp_path, capture_output=True,
                       text=True, encoding="utf-8", timeout=RUN_TIMEOUT)
    assert r.returncode == 0 and not r.stderr.strip(), r.stderr[:1000]
    got = sorted(_records(out), key=lambda x: x["idx"])
    assert [g["idx"] for g in got] == list(range(n))
    want = _run(blobl, _processor(policy_path=policy), _docs(n), tmp_path)
    for g, w in zip(got, want):
        assert _label(g) is not None and _label(g) == _label(w), f"record {g['idx']}: the labels differ"
    assert len({_label(g)["key"] for g in got}) > 1, "the records must carry more than one label"
    assert any(_label(g)["key"].startswith("lk2:") for g in got)
    for g in got:
        assert "label_policy_loaded" not in g["left_meta"], f"record {g['idx']} carries the loader's metadata"
        assert "label_policy_loaded" not in json.dumps(g["provenance"])


def test_a_changed_policy_is_picked_up_within_the_ttl(blobl, tmp_path):
    doc = _chain_policy()
    old_id = doc["policy"]["id"]
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    new_doc = json.loads(json.dumps(doc))
    new_doc["policy"]["id"] = old_id + ".9"
    recs, swap_ms = _run_with_change(blobl, tmp_path, policy, "1s", 120, lambda: _write_policy(policy, new_doc))
    ids = [_label(r)["policy"] for r in recs]
    assert set(ids) == {old_id, new_doc["policy"]["id"]}, "both policies must be seen"
    keys = [_label(r)["key"] for r in recs]
    assert len(set(keys)) > 1
    t = [r["arrived_ms"] for r in recs]
    before = [i for i, x in enumerate(t) if x < swap_ms]
    assert len(before) >= 20 and all(ids[i] == old_id for i in before), "before the swap: the old policy"
    # bench_ttl.py: no old key later than swap + TTL + 100 ms (the spec's 2.5 s bound is looser; this one is kept)
    late_old = [i for i, x in enumerate(t) if x > swap_ms + 1100 and ids[i] == old_id]
    assert not late_old, f"{len(late_old)} records stamped with the old policy more than 1.1 s after the swap"
    assert any(x > swap_ms + 1500 and ids[i] != old_id for i, x in enumerate(t)), "no record picked up the change"
    first_new = next(i for i, k in enumerate(ids) if k != old_id)
    assert all(k != old_id for k in ids[first_new:]), "an old policy after a new one"
    print(f"observed lag after the swap: {(t[first_new] - swap_ms) / 1000:.2f} s")


def test_no_policy_then_a_policy(blobl, tmp_path):
    policy = tmp_path / "policy.yaml"
    assert not policy.exists()
    recs, made_ms = _run_with_change(blobl, tmp_path, policy, "1s", 120,
                                     lambda: _write_policy(policy, _chain_policy()))
    t = [r["arrived_ms"] for r in recs]
    stamped = [_label(r) is not None for r in recs]
    before = [i for i, x in enumerate(t) if x < made_ms]
    assert len(before) >= 20 and not any(stamped[i] for i in before), "before the file: records leave unchanged"
    for r in recs:  # unchanged: the record is what the input made, plus the test's two columns
        if _label(r) is None:
            assert set(r["provenance"]) == {"originator_nation", "releasable_to", "edge_id"}
    late_bare = [i for i, x in enumerate(t) if x > made_ms + 1100 and not stamped[i]]
    assert not late_bare, f"{len(late_bare)} records unstamped more than 1.1 s after the file appeared"
    assert any(x > made_ms + 1500 and stamped[i] for i, x in enumerate(t)), "no record was stamped"
