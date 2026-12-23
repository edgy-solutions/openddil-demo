"""The label stamp (dynamic-mappings/label-stamp.yaml) against the contracts golden vectors.

The Bloblang maps are pure ports of the contracts label library. Every vector the
library publishes (tests/fixtures/labels, byte-exact copies, hashes in SOURCE.md) is
run through the maps extracted from the YAML itself, never a copy, and must give the
same key, the same body, or the same refusal and dimension.

OPENDDIL_BLOBL names the redpanda-connect binary. Unset, the tests that run Bloblang
skip, unless OPENDDIL_BLOBL_REQUIRED=1, which makes them fail (CI sets both, so a
missing binary cannot read as a pass). The static test at the end always runs.
"""
import base64
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
STAMP = ROOT / "dynamic-mappings" / "label-stamp.yaml"
FIX = Path(__file__).resolve().parent / "fixtures" / "labels"
BLOBL = os.environ.get("OPENDDIL_BLOBL")
REQUIRED = os.environ.get("OPENDDIL_BLOBL_REQUIRED") == "1"
MARK = "# ---- the processor"
TEST_ONLY = "policy-hierarchical-test.yaml"  # written here, not copied from contracts; not in SOURCE.md
TIME_FMT_NOW = "now()"
FIXED_NOW = '"2026-12-02T04:00:00Z"'


@pytest.fixture
def blobl():
    if not BLOBL:
        if REQUIRED:
            pytest.fail("OPENDDIL_BLOBL_REQUIRED=1 but OPENDDIL_BLOBL is not set")
        pytest.skip("set OPENDDIL_BLOBL to the redpanda-connect binary to execute the mapping")
    return BLOBL


def _resource():
    """The loader text and the stamp text, with the structure of the file asserted exactly."""
    doc = yaml.safe_load(STAMP.read_text(encoding="utf-8"))
    assert doc["cache_resources"] == [
        {"label": "label_policy_cache", "memory": {"default_ttl": "${OPENDDIL_LABEL_POLICY_TTL:10s}"}}]
    res = doc["processor_resources"]
    assert [r["label"] for r in res] == ["label_stamp"]
    assert set(res[0]) == {"label", "for_each"}
    branch, stamp = res[0]["for_each"]
    assert set(branch) == {"branch"} and set(stamp) == {"mapping"}
    b = branch["branch"]
    assert b["request_map"] == 'root = ""'
    assert b["result_map"] == "meta label_policy_loaded = this"
    (cached,) = b["processors"]
    assert set(cached) == {"cached"}
    assert cached["cached"]["cache"] == "label_policy_cache" and cached["cached"]["key"] == "label-policy"
    (loader,) = cached["cached"]["processors"]
    assert set(loader) == {"mapping"}
    return loader["mapping"], stamp["mapping"]


def _loader():
    return _resource()[0]


def _mapping():
    """The stamp mapping."""
    return _resource()[1]


def _maps():
    """The two maps (and their helpers), everything before the processor body."""
    text = _mapping()
    assert text.count(MARK) == 1
    return text[: text.index(MARK)]


def _run(bin_, mapping, docs, cwd):
    """One blobl call, one JSON document per line in, one result line per document out."""
    r = subprocess.run([bin_, "blobl", mapping], input="\n".join(json.dumps(d) for d in docs),
                       text=True, encoding="utf-8", capture_output=True, cwd=cwd, timeout=120)
    assert r.returncode == 0 and not r.stderr.strip(), r.stderr[:2000]
    out = [json.loads(ln) for ln in r.stdout.splitlines()]
    assert len(out) == len(docs), f"{len(out)} results for {len(docs)} inputs: {r.stderr[:500]}"
    return out


def _compile(bin_, docs, cwd):
    return _run(bin_, _maps() + '\nroot = this.apply("label_compile")\n', docs, cwd)


def _stamp(bin_, docs, cwd):
    return _run(bin_, _maps() + '\nroot = this.apply("label_stamp")\n', docs, cwd)


def _load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _same(got, key, body, no_key, dimension, name):
    if key is not None:
        assert got.get("key") == key and got.get("body") == body, f"{name}: {json.dumps(got)[:300]}"
        assert "no_key" not in got, name
    else:
        assert "key" not in got, f"{name}: keyed where the library gives no key: {json.dumps(got)[:300]}"
        assert got.get("no_key") == no_key and got.get("dimension") == dimension, \
            f"{name}: {json.dumps(got)[:300]}"


# ----------------------------------------------------------------------------- 6a


def test_every_lk2_vector(blobl, tmp_path):
    data = _load("lk2.json")
    vectors = data["vectors"]
    assert len(vectors) == 47
    docs = []
    for v in vectors:
        decl = None if v["declaration"] is None else data["declarations"][v["declaration"]]
        docs.append({"declaration": decl, "dims": v["dims"], "life": v["life"]})
    for v, got in zip(vectors, _compile(blobl, docs, tmp_path)):
        _same(got, v["label_key"], v["label"], v["no_key"], v["no_key_dimension"], v["name"])


# ----------------------------------------------------------------------------- 6b


def _legacy_nation_dimension():
    return _load("lk2.json")["declarations"]["legacy_nation_only"]["dimensions"][0]


def test_every_lk1_vector(blobl, tmp_path):
    vectors = _load("lk1.json")
    assert len(vectors) == 18
    nation = _legacy_nation_dimension()
    docs = [{"declaration": {"policy_id": v["policy_id"], "dimensions": [nation]},
             "dims": {"nation": {"author": v["originator_nation"], "release": v["releasable_to"]}},
             "life": None} for v in vectors]
    for v, got in zip(vectors, _compile(blobl, docs, tmp_path)):
        if v["label_key"]:
            _same(got, v["label_key"], v["label"], None, None, v["name"])
        else:
            _unkeyed(got, v["name"])


def _unkeyed(got, name):
    assert "key" not in got and got.get("no_key"), f"{name}: {json.dumps(got)[:300]}"


# ----------------------------------------------------------------------------- 6c


def _chain_policy():
    return yaml.safe_load((FIX / "policy-first-dimension.yaml").read_text(encoding="utf-8"))


def test_first_dimension_chain(blobl, tmp_path):
    cases = _load("first_dimension_chain.json")["cases"]
    pol = _chain_policy()
    docs = [{"policy": pol, "originator_nation": c["originator_nation"], "releasable_to": c["releasable_to"],
             "dims": c["dims"], "life": None} for c in cases]
    for c, got in zip(cases, _stamp(blobl, docs, tmp_path)):
        e = c["expect"]
        _same(got, e.get("label_key"), e.get("body"), e.get("no_key"), e.get("dimension"), c["name"])


# ----------------------------------------------------------------------------- 6c2
# Branches the golden vectors do not reach. Expected values come from the contracts
# library's `stamp` / `compile_label` (lib/python, commit fbab484) for the same input,
# computed once and pasted here.

HIER_KEY_Q2 = "lk2:81e391e2d39f007a081fe66339590d0e0bed1ff0c9a99e616a321bbd313f135c"
DUP_SET_KEY = "lk2:fcbd6aa1014e5c09018e2071c9237181cdfd1079b47891100777867094ac1e93"


def test_author_outside_the_vocabulary_gets_no_key(blobl, tmp_path):
    """An invented nation code (DDD) is not in the policy's vocabulary, under both key paths."""
    one = _nation_only_policy("urn:oid:1.3.6.1.4.1.32473.2")
    two = _chain_policy()
    docs = [{"policy": p, "originator_nation": "DDD", "releasable_to": None, "dims": d, "life": None}
            for p, d in ((one, None), (two, {"data_rights_holder": ["H1"]}))]
    for got in _stamp(blobl, docs, tmp_path):
        assert got == {"no_key": "value_out_of_vocabulary", "dimension": "nation"}, json.dumps(got)


def test_hierarchical_dimension_vocabulary(blobl, tmp_path):
    pol = yaml.safe_load((FIX / "policy-hierarchical-test.yaml").read_text(encoding="utf-8"))
    docs = [{"policy": pol, "originator_nation": "ATL", "releasable_to": ["BDR"], "dims": {"tier": t}, "life": None}
            for t in ("Q2", "Q9")]
    inside, outside = _stamp(blobl, docs, tmp_path)
    assert inside["key"] == HIER_KEY_Q2, json.dumps(inside)[:300]
    assert inside["body"]["dims"]["tier"] == "Q2"
    assert outside == {"no_key": "value_out_of_vocabulary", "dimension": "tier"}, json.dumps(outside)


def test_a_repeated_value_in_a_set_dimension_is_one_value(blobl, tmp_path):
    """lk2 sorts and de-duplicates a set dimension: [H2, H1, H2] keys as [H1, H2]."""
    pol = _chain_policy()["policy"]
    decl = {"policy_id": pol["id"], "dimensions": [
        {"name": d["name"], "type": d["type"], "has_author": d["author"], "vocabulary": d["vocabulary"]}
        for d in pol["dimensions"]]}
    dims = {"nation": {"author": "ATL", "release": None}, "data_rights_holder": ["H2", "H1", "H2"]}
    (got,) = _compile(blobl, [{"declaration": decl, "dims": dims, "life": None}], tmp_path)
    assert got["key"] == DUP_SET_KEY, json.dumps(got)[:300]
    assert got["body"]["dims"]["data_rights_holder"] == ["H1", "H2"]


# ----------------------------------------------------------------------------- 6d


def _nation_only_policy(policy_id):
    """A policy document with only the nation dimension."""
    return {"policy": {"id": policy_id, "policy_identifier": "nation only", "exports_4774": False,
                       "review_period": None, "supersedes": None, "declared_by": "nation-steward",
                       "declared_at": "2026-12-02T04:10:00Z", "reason": "test",
                       "dimensions": [{"name": "nation", "type": "permissive", "author": True,
                                       "vocabulary": ["ATL", "BDR", "CRD"], "owner": "nation-steward"}]}}


def _urn_copy(policy_id):
    """The vectors' ids are example:policy-N; their urn:oid copy is urn:oid:1.3.6.1.4.1.32473.N."""
    if policy_id.startswith("urn:oid:"):
        return policy_id
    return "urn:oid:1.3.6.1.4.1.32473." + policy_id.rsplit("-", 1)[1]


def test_nation_only_policy_keeps_the_lk1_key(blobl, tmp_path):
    """ADR-0055 s4.5, must not change: a nation-only policy stamps the lk1 key and body.

    This compares against the Python vectors (lk1.json: the canonical string, key and
    body the library produced), not against a copy of the algorithm: the expected key
    for the urn:oid copy of an id is the sha256 of the vector's own canonical string
    with that id swapped in, and the body is the vector's body with the id swapped in.
    Under the vector's own (legacy) id the stamp must equal the vector byte for byte.

    One exception, ruled 9 December: the stamp compiles an absent release (None) as
    [], the one form the wire can carry. For the two vectors with an absent release
    the expected stamp is the vector's canonical with its "~" release field emptied,
    and its body with release []. That is the key of the vector's [] counterpart.
    """
    vectors = [v for v in _load("lk1.json") if v["label_key"]]
    assert len(vectors) >= 9
    absent = [v["name"] for v in vectors if v["releasable_to"] is None]
    assert absent == ["atl_absent", "atl_absent_policy_2"], absent
    docs, expect = [], []
    for v in vectors:
        canonical, label = v["canonical"], v["label"]
        if v["releasable_to"] is None:
            assert canonical.endswith("|~") and label["dims"]["nation"]["release"] is None
            canonical = canonical[:-1]
            label = dict(label, dims=dict(label["dims"], nation=dict(label["dims"]["nation"], release=[])))
        for pid in (v["policy_id"], _urn_copy(v["policy_id"])):
            docs.append({"policy": _nation_only_policy(pid), "originator_nation": v["originator_nation"],
                         "releasable_to": v["releasable_to"], "dims": None, "life": None})
            canon = canonical.replace("|" + v["policy_id"] + "|", "|" + pid + "|", 1)
            key = "lk1:" + hashlib.sha256(canon.encode("utf-8")).hexdigest()
            if pid == v["policy_id"]:
                if v["releasable_to"] is not None:
                    assert canon == v["canonical"] and key == v["label_key"]
                expect.append((v["name"], key, label))
            else:
                assert canon != canonical
                expect.append((v["name"] + " (urn:oid copy)", key, dict(label, policy=pid)))
    empty = next(v for v in vectors if v["name"] == "atl_empty")
    assert expect[[e[0] for e in expect].index("atl_absent")][1] == empty["label_key"]
    got_all = _stamp(blobl, docs, tmp_path)
    assert len(got_all) == len(expect)
    for (name, key, body), got in zip(expect, got_all):
        assert got.get("key") == key and got.get("body") == body, f"{name}: {json.dumps(got)[:300]}"
        assert key.startswith("lk1:") and body["v"] == 1


# ----------------------------------------------------------------------------- 6e


def test_fixture_hashes_match_source_md():
    if not BLOBL:
        if REQUIRED:
            pytest.fail("OPENDDIL_BLOBL_REQUIRED=1 but OPENDDIL_BLOBL is not set")
        pytest.skip("set OPENDDIL_BLOBL to the redpanda-connect binary to execute the mapping")
    listed = {}
    for ln in (FIX / "SOURCE.md").read_text(encoding="utf-8").splitlines():
        m = re.match(r"- (\S+): .*contracts commit (?:9855f2a|a62be92), sha256 ([0-9a-f]{64})$", ln)
        if m:
            listed[m.group(1)] = m.group(2)
    on_disk = sorted(p.name for p in FIX.iterdir() if p.name not in ("SOURCE.md", TEST_ONLY))
    assert sorted(listed) == on_disk == ["combine.json", "first_dimension_chain.json", "lk1.json", "lk2.json",
                                         "policy-combine-test.yaml", "policy-first-dimension.yaml"]
    for name, digest in listed.items():
        assert hashlib.sha256((FIX / name).read_bytes()).hexdigest() == digest, name


# ----------------------------------------------------------------------------- 6f


def _processor(policy_path="", policy_set="", loaded=None):
    """The whole mapping as one blobl program: meta reads become fields of the input's
    `meta` object, meta writes land in `out_meta`, the two policy variables are the
    test's, and the one now() is a fixed time."""
    loader, text = _resource()
    assert text.count("@label_policy_loaded") == 1
    # loaded: a Bloblang literal standing in for the loader's metadata, to test a missing or odd result.
    text = text.replace("@label_policy_loaded", 'null.apply("label_policy_load")' if loaded is None else loaded)
    text = "map label_policy_load {\n" + loader + "\n}\n\n" + text
    assert text.count(TIME_FMT_NOW) == 1, "the clock is read in exactly one place"
    text = text.replace(TIME_FMT_NOW, FIXED_NOW)
    for var, value in (("FILE", policy_path), ("SET", policy_set)):
        ref = '"${OPENDDIL_LABEL_POLICY_' + var + ':}"'
        assert text.count(ref) == 2, "once in the loader, once in the stamp"
        text = text.replace(ref, json.dumps(str(value).replace("\\", "/")))
    for name in ("label_dims", "label_source", "label_declaration_id", "label_declared_under",
                 "label_site_dims", "label_site_declaration_id", "label_site_declared_under"):
        assert f'meta("{name}")' in text
        text = text.replace(f'meta("{name}")', f"this.meta.{name}")
    text, n = re.subn(r"^( *)meta (label_[a-z_]+) = deleted\(\)\n", "", text, flags=re.M)
    assert n == 8   # the four asset inputs, the three site inputs and the policy loader's result
    text, n = re.subn(r"^( *)meta (label_no_key[a-z_]*) = ", r"\1root.out_meta.\2 = ", text, flags=re.M)
    assert n == 2
    assert "meta " not in re.sub(r"#.*", "", text).replace("this.meta.", "").replace("out_meta", ""), \
        "an unswapped meta read or write"
    return text


def _policy_file(tmp_path, doc, name="policy.yaml"):
    p = tmp_path / name
    p.write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    return p


def _record(nation="ATL", release=None, **meta):
    prov = {"edge_id": "E1", "region_id": "R1"}
    if nation is not None:
        prov["originator_nation"] = nation
    if release is not None:
        prov["releasable_to"] = release
    return {"asset": {"asset_id": "dis:1:1:7"}, "provenance": prov, "meta": meta}


def _chain(name):
    return next(c for c in _load("first_dimension_chain.json")["cases"] if c["name"] == name)


DECLARED = dict(label_source="asset_declaration", label_declaration_id="dis:1:1:7",
                label_declared_under="urn:oid:1.3.6.1.4.1.32473.2")


def _refused(got, rec, reason, dimension=""):
    """A refusal is written on the record, as a key with an empty body, and nothing else is."""
    assert got["provenance"] == dict(rec["provenance"], label={"key": "refused:" + reason, "body": ""}), \
        json.dumps(got)[:300]
    assert got["out_meta"] == {"label_no_key": reason, "label_no_key_dimension": dimension}


def _decode(label):
    return json.loads(base64.b64decode(label["body"]).decode("utf-8"))


def test_processor_stamps_a_declaration_with_dims(blobl, tmp_path):
    pol = _policy_file(tmp_path, _chain_policy())
    want = _chain("h1_only")["expect"]
    rec = _record(label_dims=json.dumps({"data_rights_holder": ["H1"]}), **DECLARED)
    (got,) = _run(blobl, _processor(pol), [rec], tmp_path)
    label = got["provenance"]["label"]
    assert label["key"] == want["label_key"]
    assert _decode(label) == want["body"]
    assert label["policy"] == want["body"]["policy"] and label["v"] == 2
    assert got["provenance"]["label_source"] == "asset_declaration"
    assert got["provenance"]["label_declaration_id"] == "dis:1:1:7"
    assert got["provenance"]["label_declared_under"] == "urn:oid:1.3.6.1.4.1.32473.2"
    assert got["provenance"]["originator_nation"] == "ATL" and "out_meta" not in got
    # the rest of the record is untouched
    assert got["asset"] == rec["asset"] and got["provenance"]["edge_id"] == "E1"


def test_processor_refuses_a_declaration_without_dims(blobl, tmp_path):
    pol = _policy_file(tmp_path, _chain_policy())
    rec = _record(**DECLARED)
    (got,) = _run(blobl, _processor(pol), [rec], tmp_path)
    _refused(got, rec, "dimension_missing", "data_rights_holder")


def test_processor_file_row_under_two_dimensions_is_refused(blobl, tmp_path):
    pol = _policy_file(tmp_path, _chain_policy())
    rec = _record(label_source="file_row", label_declaration_id="dis:1:1:7")
    (got,) = _run(blobl, _processor(pol), [rec], tmp_path)
    _refused(got, rec, "dimension_missing", "data_rights_holder")


def test_processor_file_row_under_a_nation_only_policy_gets_the_lk1_label(blobl, tmp_path):
    v = next(v for v in _load("lk1.json") if v["name"] == "atl_bdr")
    pid = "urn:oid:1.3.6.1.4.1.32473.1"
    pol = _policy_file(tmp_path, _nation_only_policy(pid))
    rec = _record("ATL", ["BDR"], label_source="file_row", label_declaration_id="dis:1:1:7")
    (got,) = _run(blobl, _processor(pol), [rec], tmp_path)
    label = got["provenance"]["label"]
    canon = v["canonical"].replace("|" + v["policy_id"] + "|", "|" + pid + "|", 1)
    assert label["key"] == "lk1:" + hashlib.sha256(canon.encode("utf-8")).hexdigest()
    assert _decode(label) == dict(v["label"], policy=pid)
    assert label["v"] == 1
    assert got["provenance"]["label_source"] == "file_row"
    assert got["provenance"]["label_declaration_id"] == "dis:1:1:7"
    assert got["provenance"]["label_declared_under"] == ""


def test_processor_without_a_policy_file_changes_nothing(blobl, tmp_path):
    rec = _record("ATL", ["BDR"], **DECLARED)
    (got,) = _run(blobl, _processor(tmp_path / "absent.yaml"), [rec], tmp_path)
    assert got["provenance"] == rec["provenance"]
    assert "out_meta" not in got


def test_processor_with_no_policy_variable_and_no_policy_file_changes_nothing(blobl, tmp_path):
    """Neither policy variable set and nothing at the default path: how a deployment with no
    policy runs today. Every record leaves as it came, unlabelled, whatever it carries."""
    assert not Path("/labels/policy.yaml").exists(), "this test needs the default policy path to be absent"
    recs = [
        _record("ATL", ["BDR"], **DECLARED),
        _record("ATL"),
        _record(nation=None),
        _record("BDR", ["ATL"], label_dims=json.dumps({"data_rights_holder": ["H1"]}), **DECLARED),
        _record("ATL", label_dims="not json"),
    ]
    got = _run(blobl, _processor(), recs, tmp_path)
    for g, r in zip(got, recs):
        assert g["provenance"] == r["provenance"]
        assert "label" not in g["provenance"]
        assert "out_meta" not in g
        assert {k: v for k, v in g.items() if k != "meta"} == {k: v for k, v in r.items() if k != "meta"}


def test_processor_life_rides_in_the_body_not_the_key(blobl, tmp_path):
    doc = _chain_policy()
    doc["policy"].update(exports_4774=True, review_period="P30D")
    pol = _policy_file(tmp_path, doc)
    want = _chain("h1_only")["expect"]
    rec = _record(label_dims=json.dumps({"data_rights_holder": ["H1"]}), **DECLARED)
    (got,) = _run(blobl, _processor(pol), [rec], tmp_path)
    label = got["provenance"]["label"]
    assert _decode(label)["life"] == {"CreationDateTime": "2026-12-02T04:00:00Z",
                                      "ReviewDateTime": "2027-01-01T04:00:00Z"}
    assert label["key"] == want["label_key"], "the key equals the key without life"
    assert {k: v for k, v in _decode(label).items() if k != "life"} == want["body"]


def test_processor_unreadable_review_period_is_refused(blobl, tmp_path):
    doc = _chain_policy()
    doc["policy"].update(exports_4774=True, review_period="soon")
    pol = _policy_file(tmp_path, doc)
    rec = _record(label_dims=json.dumps({"data_rights_holder": ["H1"]}), **DECLARED)
    (got,) = _run(blobl, _processor(pol), [rec], tmp_path)
    _refused(got, rec, "life_malformed")


def test_processor_record_with_no_originator_is_refused_under_a_policy(blobl, tmp_path):
    """A record nobody labelled is not left to be keyed from its columns once a policy is mounted."""
    pol = _policy_file(tmp_path, _nation_only_policy("urn:oid:1.3.6.1.4.1.32473.1"))
    rec = _record(nation=None)
    (got,) = _run(blobl, _processor(pol), [rec], tmp_path)
    _refused(got, rec, "dimension_missing", "nation")


@pytest.mark.parametrize("text", ["policy: [", "", "just a string", "policy: {id: x}"])
def test_processor_policy_file_that_is_not_a_policy_is_refused(blobl, tmp_path, text):
    """A file that is there and cannot be read is not "no policy"."""
    (tmp_path / "policy.yaml").write_text(text, encoding="utf-8", newline="\n")
    rec = _record("ATL", ["BDR"], **DECLARED)
    (got,) = _run(blobl, _processor(tmp_path / "policy.yaml"), [rec], tmp_path)
    _refused(got, rec, "no_policy")


@pytest.mark.parametrize("loaded", ["null", '"x"', '{"pol": null}', '{"raw": "yes", "pol": null}'])
def test_processor_without_a_loader_result_refuses_every_record(blobl, tmp_path, loaded):
    """No loader metadata (a failed branch) is never read as "no policy", so no record passes unlabelled."""
    p = _policy_file(tmp_path, _chain_policy())
    rec = _record("ATL", ["BDR"], **DECLARED)
    (got,) = _run(blobl, _processor(p, loaded=loaded), [rec], tmp_path)
    _refused(got, rec, "no_policy")


def test_policy_set_without_a_loader_result_refuses_every_record(blobl, tmp_path):
    index = _policy_set(tmp_path, "nation-only.json")
    rec = _record("ATL", ["BDR"], **DECLARED)
    (got,) = _run(blobl, _processor(policy_set=index, loaded="null"), [rec], tmp_path)
    _refused(got, rec, "policy_set_unreadable")


# ---------------------------------------------------------------------------- 6f2
# Several held policies: the index, and the active file only.

NATION_ONLY_ID = "urn:oid:1.3.6.1.4.1.32473.1"
SECOND_ID = "urn:oid:1.3.6.1.4.1.32473.2"


def _policy_set(tmp_path, active, files=("nation-only.json", "second.json"), write=("nation-only.json", "second.json")):
    """The index and its files, as JSON, the way the PEP mounts them."""
    docs = {"nation-only.json": _nation_only_policy(NATION_ONLY_ID), "second.json": _chain_policy()}
    for name in write:
        (tmp_path / name).write_text(json.dumps(docs[name]), encoding="utf-8", newline="\n")
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"policy_set": {"active": active, "no_body": "nation-only.json",
                                                "files": list(files)}}), encoding="utf-8", newline="\n")
    return index


def test_policy_set_only_the_active_policy_is_ever_stamped(blobl, tmp_path):
    """The same record under the same two files: the id, the key form and the format version follow `active`."""
    rec = _record(label_dims=json.dumps({"data_rights_holder": ["H1"]}), **DECLARED)
    plain = _record("ATL", None, label_source="file_row")
    (got, bare) = _run(blobl, _processor(policy_set=_policy_set(tmp_path, "second.json")), [rec, plain], tmp_path)
    want = _chain("h1_only")["expect"]
    assert got["provenance"]["label"]["key"] == want["label_key"]
    assert _decode(got["provenance"]["label"]) == want["body"]
    assert got["provenance"]["label"]["policy"] == SECOND_ID
    _refused(bare, plain, "dimension_missing", "data_rights_holder")

    (got, bare) = _run(blobl, _processor(policy_set=_policy_set(tmp_path, "nation-only.json")), [rec, plain], tmp_path)
    _refused(got, rec, "dimension_undeclared", "data_rights_holder")
    label = bare["provenance"]["label"]
    assert label["policy"] == NATION_ONLY_ID and label["v"] == 1 and label["key"].startswith("lk1:")


def test_policy_set_stamps_what_the_single_file_stamps(blobl, tmp_path):
    rec = _record(label_dims=json.dumps({"data_rights_holder": ["H1"]}), **DECLARED)
    index = _policy_set(tmp_path, "second.json")
    (by_set,) = _run(blobl, _processor(policy_set=index), [rec], tmp_path)
    (by_file,) = _run(blobl, _processor(tmp_path / "second.json"), [rec], tmp_path)
    assert by_set == by_file and by_set["provenance"]["label"]["key"].startswith("lk2:")


def test_policy_set_reads_the_active_file_only(blobl, tmp_path):
    """A listed file that is missing but not active is the PEP's refusal to make, not the stamp's."""
    index = _policy_set(tmp_path, "nation-only.json", write=("nation-only.json",))
    (got,) = _run(blobl, _processor(policy_set=index), [_record("ATL", None)], tmp_path)
    assert got["provenance"]["label"]["policy"] == NATION_ONLY_ID


def _unreadable_sets(tmp_path):
    """Every way the set can be named and not be usable."""
    def put(name, text):
        (tmp_path / name).write_text(text, encoding="utf-8", newline="\n")
        return tmp_path / name
    good = {"active": "second.json", "no_body": "nation-only.json", "files": ["nation-only.json", "second.json"]}
    _policy_set(tmp_path, "second.json")
    (tmp_path / "sub").mkdir()
    put("sub/second.json", json.dumps(_chain_policy()))
    put("torn.json", '{"policy": ')
    return {
        "missing index": tmp_path / "absent.json",
        "index not json": put("i1.json", "{"),
        "index not a set": put("i2.json", "[]"),
        "no policy_set": put("i3.json", json.dumps(good)),
        "no active": put("i4.json", json.dumps({"policy_set": {k: v for k, v in good.items() if k != "active"}})),
        "active not listed": put("i5.json", json.dumps({"policy_set": dict(good, files=["nation-only.json"])})),
        "active file missing": put("i6.json", json.dumps({"policy_set": dict(good, active="gone.json",
                                                                             files=["gone.json"])})),
        "active has a path": put("i7.json", json.dumps({"policy_set": dict(good, active="sub/second.json",
                                                                           files=["sub/second.json"])})),
        "active file torn": put("i8.json", json.dumps({"policy_set": dict(good, active="torn.json",
                                                                          files=["torn.json"])})),
        "active is an index": put("i9.json", json.dumps({"policy_set": dict(good, active="i9.json",
                                                                            files=["i9.json"])})),
    }


def test_policy_set_that_cannot_be_read_refuses_every_record(blobl, tmp_path):
    recs = [_record("ATL", ["BDR"], label_source="file_row"),
            _record(label_dims=json.dumps({"data_rights_holder": ["H1"]}), **DECLARED)]
    cases = _unreadable_sets(tmp_path)
    assert len(cases) == 10
    for name, index in cases.items():
        for rec, got in zip(recs, _run(blobl, _processor(policy_set=index), recs, tmp_path)):
            assert got["provenance"].get("label", {}).get("key") == "refused:policy_set_unreadable", name
            _refused(got, rec, "policy_set_unreadable")


def test_policy_set_and_policy_file_together_are_refused(blobl, tmp_path):
    """The PEP refuses to start on both. The stamp cannot, so it refuses each record."""
    index = _policy_set(tmp_path, "second.json")
    rec = _record(label_dims=json.dumps({"data_rights_holder": ["H1"]}), **DECLARED)
    (got,) = _run(blobl, _processor(tmp_path / "second.json", index), [rec], tmp_path)
    _refused(got, rec, "policy_set_unreadable")


# ----------------------------------------------------------------------------- 6g


def test_label_stamp_follows_sim_dis_mapping_in_every_pipeline():
    """Static, always runs. The stamp reads what sim_dis_mapping leaves, so it comes right after."""
    seen = 0
    for p in sorted(ROOT.glob("*.y*ml")):
        lines = [ln.strip() for ln in p.read_text(encoding="utf-8").splitlines()]
        idx = [i for i, ln in enumerate(lines) if re.fullmatch(r'- resource: "?sim_dis_mapping"?', ln)]
        for i in idx:
            seen += 1
            nxt = next(ln for ln in lines[i + 1:] if ln and not ln.startswith("#"))
            assert re.fullmatch(r'- resource: "?label_stamp"?', nxt), f"{p.name}: {nxt!r} follows sim_dis_mapping"
    assert seen >= 1, "no pipeline lists sim_dis_mapping"


# ----------------------------------------------------------------------------- 6g
# The two-declaration path (label_site_dims present): contracts commit a62be92,
# stamp.declared_from_two_rows + admission.high_water, 22 golden vectors.

SITE = dict(label_site_declaration_id="dis:site:9", label_site_declared_under="urn:oid:1.3.6.1.4.1.32473.3")


def _combine_vectors():
    return json.loads((FIX / "combine.json").read_text(encoding="utf-8"))


def _combine_policy(name):
    return yaml.safe_load((FIX / name).read_text(encoding="utf-8"))


def test_every_combine_vector(blobl, tmp_path):
    vectors = _combine_vectors()
    assert len(vectors) == 22
    docs = [{"policy": _combine_policy(v["policy"]), "originator_nation": v["originator_nation"],
             "releasable_to": v["releasable_to"], "dims": v["asset_dims"], "site_dims": v["site_dims"],
             "life": None} for v in vectors]
    for v, got in zip(vectors, _stamp(blobl, docs, tmp_path)):
        e = v["expect"]
        _same(got, e.get("key"), e.get("body"), e.get("no_key"), e.get("dimension"), v["name"])


def test_an_asset_naming_fewer_holders_than_its_site_cannot_drop_the_sites_holder(blobl, tmp_path):
    by_name = {v["name"]: v for v in _combine_vectors()}
    docs = []
    for name in ("ruled_asset_subset", "ruled_asset_empty"):
        v = by_name[name]
        assert len(v["asset_dims"]["data_rights_holder"]) < len(v["site_dims"]["data_rights_holder"])
        docs.append({"policy": _combine_policy(v["policy"]), "originator_nation": v["originator_nation"],
                     "releasable_to": v["releasable_to"], "dims": v["asset_dims"],
                     "site_dims": v["site_dims"], "life": None})
    for name, got in zip(("ruled_asset_subset", "ruled_asset_empty"), _stamp(blobl, docs, tmp_path)):
        v = by_name[name]
        assert got["key"] == v["expect"]["key"] and got["body"] == v["expect"]["body"], name
        for holder in v["site_dims"]["data_rights_holder"]:
            assert holder in got["body"]["dims"]["data_rights_holder"], name


def _two(blobl, tmp_path, asset, site, meta=None):
    pol = _policy_file(tmp_path, _chain_policy())
    m = dict(DECLARED, **SITE)
    if asset is not None:
        m["label_dims"] = json.dumps(asset)
    else:
        m.pop("label_source"), m.pop("label_declaration_id"), m.pop("label_declared_under")
    if site is not None:
        m["label_site_dims"] = json.dumps(site)
    m.update(meta or {})
    rec = _record(**m)
    (got,) = _run(blobl, _processor(pol), [rec], tmp_path)
    return rec, got


def test_processor_cites_both_declarations_asset_first(blobl, tmp_path):
    _, got = _two(blobl, tmp_path, {"data_rights_holder": ["H2"]}, {"data_rights_holder": ["H1", "H2"]})
    prov = got["provenance"]
    assert _decode(prov["label"])["dims"]["data_rights_holder"] == ["H1", "H2"]
    assert prov["label_source"] == "asset_declaration,site_declaration"
    assert prov["label_declaration_id"] == "dis:1:1:7,dis:site:9"
    assert prov["label_declared_under"] == "urn:oid:1.3.6.1.4.1.32473.2,urn:oid:1.3.6.1.4.1.32473.3"
    assert "out_meta" not in got


def test_processor_with_label_source_unset_cites_no_leading_comma(blobl, tmp_path):
    pol = _policy_file(tmp_path, _chain_policy())
    m = dict(DECLARED, **SITE, label_dims=json.dumps({"data_rights_holder": ["H2"]}),
             label_site_dims=json.dumps({"data_rights_holder": ["H1", "H2"]}))
    del m["label_source"]
    (got,) = _run(blobl, _processor(pol), [_record(**m)], tmp_path)
    prov = got["provenance"]
    assert _decode(prov["label"])["dims"]["data_rights_holder"] == ["H1", "H2"]
    assert prov["label_source"] == "site_declaration"
    assert prov["label_declaration_id"] == "dis:1:1:7,dis:site:9"
    assert prov["label_declared_under"] == "urn:oid:1.3.6.1.4.1.32473.2,urn:oid:1.3.6.1.4.1.32473.3"
    for field in ("label_source", "label_declaration_id", "label_declared_under"):
        assert not prov[field].startswith(",")


def test_processor_with_the_asset_citation_wholly_unset_cites_the_site_alone(blobl, tmp_path):
    pol = _policy_file(tmp_path, _chain_policy())
    m = dict(SITE, label_dims=json.dumps({"data_rights_holder": ["H2"]}),
             label_site_dims=json.dumps({"data_rights_holder": ["H1", "H2"]}))
    (got,) = _run(blobl, _processor(pol), [_record(**m)], tmp_path)
    prov = got["provenance"]
    assert prov["label_source"] == "site_declaration"
    assert prov["label_declaration_id"] == "dis:site:9"
    assert prov["label_declared_under"] == "urn:oid:1.3.6.1.4.1.32473.3"


def _cite_both(blobl, tmp_path, asset_meta, site_meta, asset_dims=None):
    pol = _policy_file(tmp_path, _chain_policy())
    m = dict(asset_meta, **site_meta, label_dims=json.dumps(asset_dims or {"data_rights_holder": ["H2"]}),
             label_site_dims=json.dumps({"data_rights_holder": ["H1", "H2"]}))
    (got,) = _run(blobl, _processor(pol), [_record(**m)], tmp_path)
    return got


def test_processor_with_the_site_declaration_id_unset_cites_the_asset_alone(blobl, tmp_path):
    site = dict(SITE)
    del site["label_site_declaration_id"]
    prov = _cite_both(blobl, tmp_path, DECLARED, site)["provenance"]
    assert prov["label_declaration_id"] == "dis:1:1:7"
    assert prov["label_source"] == "asset_declaration,site_declaration"
    assert prov["label_declared_under"] == "urn:oid:1.3.6.1.4.1.32473.2,urn:oid:1.3.6.1.4.1.32473.3"
    assert not prov["label_declaration_id"].endswith(",")


def test_processor_with_the_site_declared_under_unset_cites_the_asset_alone(blobl, tmp_path):
    site = dict(SITE)
    del site["label_site_declared_under"]
    prov = _cite_both(blobl, tmp_path, DECLARED, site)["provenance"]
    assert prov["label_declared_under"] == "urn:oid:1.3.6.1.4.1.32473.2"
    assert prov["label_source"] == "asset_declaration,site_declaration"
    assert prov["label_declaration_id"] == "dis:1:1:7,dis:site:9"
    assert not prov["label_declared_under"].endswith(",")


def test_processor_refuses_a_nation_inside_the_asset_dims(blobl, tmp_path):
    pol = _policy_file(tmp_path, _chain_policy())
    rec = _record(**DECLARED, label_dims=json.dumps({"nation": ["ATL"], "data_rights_holder": ["H1"]}))
    (got,) = _run(blobl, _processor(pol), [rec], tmp_path)
    _refused(got, rec, "dimension_undeclared", "nation")


def test_processor_cites_the_site_alone_when_only_the_site_supplied_dims(blobl, tmp_path):
    _, got = _two(blobl, tmp_path, None, {"data_rights_holder": ["H1"]})
    prov = got["provenance"]
    assert prov["label"]["key"] == _chain("h1_only")["expect"]["label_key"]
    assert prov["label_source"] == "site_declaration"
    assert prov["label_declaration_id"] == "dis:site:9"
    assert prov["label_declared_under"] == "urn:oid:1.3.6.1.4.1.32473.3"


def test_processor_without_site_dims_cites_as_today_and_drops_the_site_keys(blobl, tmp_path):
    _, got = _two(blobl, tmp_path, {"data_rights_holder": ["H1"]}, None)
    prov = got["provenance"]
    assert prov["label_source"] == "asset_declaration" and prov["label_declaration_id"] == "dis:1:1:7"
    assert prov["label_declared_under"] == "urn:oid:1.3.6.1.4.1.32473.2"
    assert prov["label"]["key"] == _chain("h1_only")["expect"]["label_key"]
    assert "out_meta" not in got


def test_processor_a_refusal_cites_both_declarations_too(blobl, tmp_path):
    rec, got = _two(blobl, tmp_path, {"data_rights_holder": ["H1"]}, {"data_rights_holder": ["H9"]})
    prov = got["provenance"]
    assert prov["label"] == {"key": "refused:value_out_of_vocabulary", "body": ""}
    assert got["out_meta"] == {"label_no_key": "value_out_of_vocabulary",
                               "label_no_key_dimension": "data_rights_holder"}
    assert prov["label_source"] == "asset_declaration,site_declaration"
    assert prov["label_declaration_id"] == "dis:1:1:7,dis:site:9"


def test_processor_site_dims_that_are_not_json_are_refused(blobl, tmp_path):
    rec, got = _two(blobl, tmp_path, {"data_rights_holder": ["H1"]}, None, {"label_site_dims": "{not json"})
    assert got["provenance"]["label"] == {"key": "refused:dims_malformed", "body": ""}
    assert got["out_meta"] == {"label_no_key": "dims_malformed", "label_no_key_dimension": ""}


def test_processor_refuses_a_nation_inside_the_site_dims(blobl, tmp_path):
    rec, got = _two(blobl, tmp_path, {"data_rights_holder": ["H1"]},
                    {"nation": ["ATL"], "data_rights_holder": ["H1"]})
    assert got["provenance"]["label"] == {"key": "refused:dimension_undeclared", "body": ""}
    assert got["out_meta"] == {"label_no_key": "dimension_undeclared", "label_no_key_dimension": "nation"}
    assert got["provenance"]["label_source"] == "asset_declaration,site_declaration"
    assert got["provenance"]["originator_nation"] == "ATL"


def test_processor_refuses_a_nation_inside_the_asset_dims_when_the_site_is_present(blobl, tmp_path):
    rec, got = _two(blobl, tmp_path, {"nation": ["ATL"], "data_rights_holder": ["H1"]},
                    {"data_rights_holder": ["H1"]})
    assert got["provenance"]["label"] == {"key": "refused:dimension_undeclared", "body": ""}
    assert got["out_meta"] == {"label_no_key": "dimension_undeclared", "label_no_key_dimension": "nation"}
    assert got["provenance"]["label_source"] == "asset_declaration,site_declaration"


def test_processor_with_both_citations_wholly_unset_cites_the_empty_string(blobl, tmp_path):
    prov = _cite_both(blobl, tmp_path, {}, {})["provenance"]
    assert prov["label_declaration_id"] == ""
    assert prov["label_declared_under"] == ""
    assert prov["label_source"] == "site_declaration"  # the source's site half is a literal, so it is never empty


def test_processor_a_refusal_with_the_asset_citation_unset_has_no_leading_comma(blobl, tmp_path):
    got = _cite_both(blobl, tmp_path, {}, SITE, asset_dims={"data_rights_holder": ["H9"]})
    prov = got["provenance"]
    assert prov["label"] == {"key": "refused:value_out_of_vocabulary", "body": ""}
    assert prov["label_source"] == "site_declaration"
    assert prov["label_declaration_id"] == "dis:site:9"
    assert prov["label_declared_under"] == "urn:oid:1.3.6.1.4.1.32473.3"
