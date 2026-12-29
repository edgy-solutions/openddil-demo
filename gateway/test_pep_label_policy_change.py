"""Activating the second-dimension policy over rows keyed under the nation-only
policy (rulings 3 and 11), with several policies held.

The registry holds the keyed nation-only lk1 vectors, moved from their own two
policy ids to two declared nation-only files' `urn:oid` ids (the loader accepts
no other kind of id). Two ids stay two, so no two vectors' keys are merged. The required behaviour is that a nation-only viewer's
admitted keys, and a report filed under an admitted key, are the same:
  NONE    no policy loaded: the nation rule over the registry, today's rule;
  BEFORE  all three policies held, a nation-only one active;
  AFTER   all three policies held, the second-dimension one active.
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

import pytest

from test_pep_label_dims import (  # noqa: F401 -- fixtures and rig helpers
    H1_KEY, POLICY_JSON, REL_KEY, SUBJECT, VIEWERS as CHAIN_VIEWERS, _call, _episode,
    _registry_rows, env, rig, state)

DATA = Path(__file__).resolve().parent / "testdata"
NATION_JSON = DATA / "policy-nation-only.json"
BEFORE, AFTER = DATA / "policy-set-before.json", DATA / "policy-set-after.json"
OTHER_JSON = DATA / "policy-nation-only-other.json"
NATION_ID = json.loads(NATION_JSON.read_text())["policy"]["id"]
OTHER_ID = json.loads(OTHER_JSON.read_text())["policy"]["id"]
SECOND_ID = json.loads(POLICY_JSON.read_text())["policy"]["id"]
OLD_ID = "example:policy-1"
MOVED = {OLD_ID: (NATION_ID, NATION_JSON), "example:policy-2": (OTHER_ID, OTHER_JSON)}

LK1 = [v for v in json.loads((DATA / "lk1.json").read_text()) if v.get("label_key")]
VIEWERS = {n: {"nation": [n]} for n in ("ATL", "BDR", "CRD")}
EXPECTED = {"ATL": 7, "BDR": 4, "CRD": 1}


def _moved(v) -> dict:
    """The vector's registry row under its nation-only file's id. The key is
    the sha256 of the vector's own canonical text with the id replaced."""
    new_id = MOVED[v["policy_id"]][0]
    assert v["canonical"].count(v["policy_id"]) == 1
    canon = v["canonical"].replace(v["policy_id"], new_id)
    body = {**v["label"], "policy": new_id}
    return {"label_key": "lk1:" + hashlib.sha256(canon.encode()).hexdigest(),
            "label": json.dumps(body)}


ROWS = [_moved(v) for v in LK1]
ATL_KEY = next(r["label_key"] for v, r in zip(LK1, ROWS) if v["name"] == "atl_absent")


def _hold(env, monkeypatch, index):
    monkeypatch.setattr(env, "LABEL_POLICY", None)
    monkeypatch.setattr(env, "LABEL_POLICIES",
                        None if index is None else env._load_label_policy_set(str(index)))


def _phase(env, monkeypatch, index):
    _hold(env, monkeypatch, index)
    counts = {n: len(env._admitted_keys(v)) for n, v in VIEWERS.items()}
    env._reports_cache.clear()
    status, raw = _call(f"{state['base']}/reports/mine", SUBJECT["atl_no_holder"])
    assert status == 200
    return counts, json.loads(raw)["reports"]


def test_the_moved_rows_key_as_the_store_would_key_them(env):
    from openddil_labels.stamp import Stamped, declared_from_row, stamp  # noqa: PLC0415

    assert {v["policy_id"] for v in LK1} == set(MOVED)
    by_name = {v["name"]: r for v, r in zip(LK1, ROWS)}
    absent = []
    for v, row in zip(LK1, ROWS):
        pol = env._load_label_policy(str(MOVED[v["policy_id"]][1]))
        n = v["label"]["dims"]["nation"]
        st = stamp(declared_from_row(n["author"], n["release"], None), pol, life=None)
        assert isinstance(st, Stamped)
        if n["release"] is None:
            # Ruled 9 December: the stamp compiles an absent release as [], as
            # the store reads it. A null-release row is still a valid label the
            # PEP admits, but it is no longer one the stamp writes.
            empty = stamp(declared_from_row(n["author"], [], None), pol, life=None)
            assert (st.label_key, st.body) == (empty.label_key, empty.body), v["name"]
            assert st.label_key != row["label_key"], v["name"]
            absent.append(v["name"])
            continue
        assert (st.label_key, st.body) == (row["label_key"], json.loads(row["label"])), v["name"]
    assert absent == ["atl_absent", "atl_absent_policy_2"]
    assert stamp(declared_from_row("ATL", None, None), env._load_label_policy(str(MOVED["example:policy-1"][1])),
                 life=None).label_key == by_name["atl_empty"]["label_key"]


def test_no_keyed_vector_has_a_null_author():
    # The library needs a string author; the no-policy nation rule does not.
    # No lk1 key has a null author, so no lk1 row changes hands between them.
    assert all(isinstance(v["label"]["dims"]["nation"]["author"], str) for v in LK1)


def test_activation_keeps_every_nation_only_viewer_and_report(env, monkeypatch):
    state["registry"] = [dict(r) for r in ROWS]
    state["episodes"] = [_episode("E-LK1", ATL_KEY, SUBJECT["atl_no_holder"])]
    none = _phase(env, monkeypatch, None)
    before = _phase(env, monkeypatch, BEFORE)
    after = _phase(env, monkeypatch, AFTER)
    assert none[0] == before[0] == after[0] == EXPECTED
    assert none[1] == before[1] == after[1]
    [rep] = after[1]
    assert [s["state"] for s in rep["states"]] != ["report withheld"]


def test_one_loaded_file_still_hides_the_old_rows(env, monkeypatch):
    # Why several must be held: the single-file variable alone, unchanged.
    state["registry"] = [dict(r) for r in ROWS]
    monkeypatch.setattr(env, "LABEL_POLICIES", None)
    monkeypatch.setattr(env, "LABEL_POLICY", env._load_label_policy(str(POLICY_JSON)))
    assert {n: len(env._admitted_keys(v)) for n, v in VIEWERS.items()} == {
        "ATL": 0, "BDR": 0, "CRD": 0}


@pytest.mark.parametrize("index", [BEFORE, AFTER])
def test_the_h1_red_case_still_refuses_with_all_held(env, monkeypatch, index):
    # Each body is decided under its own policy, active or not.
    state["registry"] = _registry_rows() + [dict(r) for r in ROWS]
    _hold(env, monkeypatch, index)
    without = env._admitted_keys(CHAIN_VIEWERS["atl_no_holder"]["viewer"])
    assert H1_KEY not in without and REL_KEY in without and ATL_KEY in without
    with_h1 = [v["viewer"] for v in CHAIN_VIEWERS.values()
               if v["viewer"]["nation"] == ["ATL"] and "H1" in v["viewer"].get("data_rights_holder", [])]
    assert with_h1
    for viewer in with_h1:
        keys = env._admitted_keys(viewer)
        # The hold adds H1 rows and takes away none of the nation-only ones.
        assert H1_KEY in keys and ATL_KEY in keys
    state["episodes"] = [_episode("E-H1", H1_KEY, SUBJECT["atl_no_holder"])]
    env._reports_cache.clear()
    status, raw = _call(f"{state['base']}/reports/mine", SUBJECT["atl_no_holder"])
    [rep] = json.loads(raw)["reports"]
    assert status == 200 and [s["state"] for s in rep["states"]] == ["report withheld"]


def test_a_body_under_a_policy_not_held_is_admitted_for_nobody(env, monkeypatch):
    state["registry"] = [{"label_key": v["label_key"], "label": json.dumps(v["label"])}
                         for v in LK1]
    _hold(env, monkeypatch, AFTER)
    assert all(env._admitted_keys(v) == [] for v in VIEWERS.values())


# ---- one dimension name typed differently in two held policies ------------------
def _write_set(tmp_path, docs, active=0, no_body=0):
    names = []
    for i, doc in enumerate(docs):
        names.append(f"p{i}.json")
        (tmp_path / names[-1]).write_text(json.dumps(doc))
    index = tmp_path / "set.json"
    index.write_text(json.dumps({"policy_set": {
        "active": names[active], "no_body": names[no_body], "files": names}}))
    return index


def _with_level(pid, dim_type):
    doc = json.loads(NATION_JSON.read_text())
    doc["policy"]["id"] = pid
    doc["policy"]["dimensions"].append(
        {"name": "level", "type": dim_type, "author": False,
         "vocabulary": ["L1", "L2", "L3"], "owner": "level-steward",
         "widen_roles": ["supervisor"]})
    return doc


def test_one_name_typed_differently_is_decided_by_each_policys_own_type(
        env, monkeypatch, tmp_path, caplog):
    from openddil_labels.stamp import Stamped, declared_from_row, stamp  # noqa: PLC0415

    hier, perm = _with_level(NATION_ID + "1", "hierarchical"), _with_level(NATION_ID + "2", "permissive")
    _hold(env, monkeypatch, _write_set(
        tmp_path, [json.loads(NATION_JSON.read_text()), hier, perm]))
    held = env.LABEL_POLICIES.policies
    rows = {}
    for name, doc, value in (("hier", hier, "L2"), ("perm", perm, ["L1", "L2"])):
        st = stamp(declared_from_row("ATL", [], {"level": value}), held[doc["policy"]["id"]], life=None)
        assert isinstance(st, Stamped), (name, st)
        rows[name] = st.label_key
        state["registry"].append({"label_key": st.label_key, "label": json.dumps(st.body)})
    state["registry"] = state["registry"][-2:]

    def keys(levels):
        viewer = env._viewer({"allowed_nations": ["ATL"], "holds": {"level": levels}})
        return {n for n, k in rows.items() if k in env._admitted_keys(viewer)}

    assert keys(["L1"]) == {"perm"}          # below L2, but holds L1
    assert keys(["L3"]) == {"hier"}          # dominates L2, holds neither value
    dropped = env._hold_dropped.get("level", 0)
    with caplog.at_level(logging.WARNING, logger=env.log.name):
        # Two levels: nothing under the hierarchical one, all of it under the other.
        assert keys(["L1", "L3"]) == {"perm"}
    assert env._hold_dropped["level"] == dropped + 1
    assert all(v not in r.getMessage() for r in caplog.records for v in ("L1", "L3"))


# ---- the index, one case per start refusal ---------------------------------------
def _nation_doc(**over):
    doc = json.loads(NATION_JSON.read_text())
    doc["policy"].update(over)
    return doc


def _index(tmp_path, raw):
    (tmp_path / "a.json").write_text(NATION_JSON.read_text())
    (tmp_path / "b.json").write_text(POLICY_JSON.read_text())
    p = tmp_path / "set.json"
    p.write_text(raw if isinstance(raw, str) else json.dumps(raw))
    return str(p)


def _ps(**over):
    return {"policy_set": {"active": "b.json", "no_body": "a.json",
                           "files": ["a.json", "b.json"], **over}}


def test_the_set_names_its_active_and_no_body_ids(env, tmp_path):
    held = env._load_label_policy_set(_index(tmp_path, _ps()))
    assert set(held.policies) == {NATION_ID, SECOND_ID}
    assert (held.active, held.no_body) == (SECOND_ID, NATION_ID)


def test_active_and_no_body_may_be_one_file(env, tmp_path):
    held = env._load_label_policy_set(_index(tmp_path, _ps(active="a.json", files=["a.json"])))
    assert (held.active, held.no_body, len(held.policies)) == (NATION_ID, NATION_ID, 1)


@pytest.mark.parametrize("raw,code", [
    ("{", "json_malformed"),
    ('{"policy_set": {"active": "a.json", "active": "b.json"}}', "duplicate_key"),
    ([], "policy_set_malformed"),
    ({"policy_set": {}}, "policy_set_malformed"),
    ({**_ps(), "extra": 1}, "policy_set_malformed"),
    (_ps(extra=1), "policy_set_malformed"),
    (_ps(files=[]), "policy_set_files_malformed"),
    (_ps(files="a.json"), "policy_set_files_malformed"),
    (_ps(files=["a.json", 3]), "policy_set_files_malformed"),
    (_ps(files=["a.json", "a.json"]), "policy_set_files_malformed"),
    (_ps(files=["a.json", "../b.json"]), "policy_set_files_malformed"),
    (_ps(files=["a.json", "..\\b.json"]), "policy_set_files_malformed"),
    (_ps(files=["a.json", ".."]), "policy_set_files_malformed"),
    (_ps(active="c.json"), "policy_set_active_not_in_files"),
    (_ps(active=None), "policy_set_active_not_in_files"),
    (_ps(active=["b.json"]), "policy_set_active_not_in_files"),
    (_ps(no_body="c.json"), "policy_set_no_body_not_in_files"),
    (_ps(files=["a.json", "b.json", "gone.json"]), "policy_set.files[2]: file_unreadable"),
    (_ps(no_body="b.json"), "policy_set_no_body_not_nation_only"),
])
def test_a_bad_index_is_refused(env, tmp_path, raw, code):
    with pytest.raises(env.LabelPolicyError) as exc:
        env._load_label_policy_set(_index(tmp_path, raw))
    assert str(exc.value) == code


def test_a_missing_index_is_refused(env, tmp_path):
    with pytest.raises(env.LabelPolicyError, match="^file_unreadable$"):
        env._load_label_policy_set(str(tmp_path / "none.json"))


def test_a_listed_file_the_loader_refuses_refuses_the_set(env, tmp_path):
    index = _write_set(tmp_path, [_nation_doc(), _nation_doc(id=OLD_ID)])
    with pytest.raises(env.LabelPolicyError) as exc:
        env._load_label_policy_set(str(index))
    assert str(exc.value) == "policy_set.files[1]: policy.id: policy_id_not_urn_oid"


def test_two_files_declaring_one_id_are_refused(env, tmp_path):
    index = _write_set(tmp_path, [_nation_doc(), _nation_doc(reason="again")])
    with pytest.raises(env.LabelPolicyError, match="^policy_set_duplicate_policy_id$"):
        env._load_label_policy_set(str(index))


# ---- main(): start, refusal, switch off ------------------------------------------
def _start(env, monkeypatch, *, index="", file="", switch=True):
    served = []
    monkeypatch.setattr(env, "LABEL_POLICY", None)
    monkeypatch.setattr(env, "LABEL_POLICIES", None)
    monkeypatch.setattr(env, "LABEL_POLICY_SET", str(index))
    monkeypatch.setattr(env, "LABEL_POLICY_FILE", str(file))
    monkeypatch.setattr(env, "LABEL_KEY_FILTER", switch)
    return served


def test_start_refuses_when_both_variables_are_set(env, monkeypatch, caplog):
    _start(env, monkeypatch, index=AFTER, file=POLICY_JSON)
    with caplog.at_level(logging.ERROR, logger=env.log.name), pytest.raises(SystemExit) as exc:
        env._load_label_policy_at_start()
    assert exc.value.code == 2 and env.LABEL_POLICY is None and env.LABEL_POLICIES is None
    assert any("both_policy_variables_set" in r.getMessage() for r in caplog.records)


def test_start_refuses_a_bad_set(env, monkeypatch, tmp_path):
    _start(env, monkeypatch, index=_index(tmp_path, _ps(files=["a.json", "b.json", "gone.json"])))
    with pytest.raises(SystemExit) as exc:
        env._load_label_policy_at_start()
    assert exc.value.code == 2 and env.LABEL_POLICIES is None


def test_start_loads_the_set(env, monkeypatch):
    _start(env, monkeypatch, index=AFTER)
    env._load_label_policy_at_start()
    assert set(env.LABEL_POLICIES.policies) == {NATION_ID, OTHER_ID, SECOND_ID}
    assert env.LABEL_POLICY is None


def test_switch_off_ignores_the_set(env, monkeypatch, tmp_path, caplog):
    _start(env, monkeypatch, index=tmp_path / "none.json", switch=False)
    with caplog.at_level(logging.INFO, logger=env.log.name):
        env._load_label_policy_at_start()
    assert env.LABEL_POLICIES is None
    assert any("OPENDDIL_LABEL_POLICY_SET is set and ignored" in r.getMessage()
               for r in caplog.records)
