"""The gateway reads the region class tables by class key.

A region class row carries the lk2 key of its class label, the rollup form
(each has_author permissive dimension is {"rollup": true, "release": [...]},
no author). `_admitted_class_keys` judges the registry entries with the
vendored `rollup.admits_class`; `_admitted_keys` never returns a class key.
Everything here is synthetic: nations ATL, BDR, CRD and holders H1, H2.

Run:  python -m pytest -q   (from gateway/)
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
NATION_ONLY = HERE / "testdata" / "policy-nation-only.json"
TWO_DIM = HERE / "testdata" / "policy-first-dimension.json"
OTHER = HERE / "testdata" / "policy-nation-only-other.json"


@pytest.fixture(scope="module")
def pep_mod():
    os.environ.setdefault("OPENDDIL_ELECTRIC_URL", "http://127.0.0.1:1")
    os.environ.setdefault("OPENDDIL_TOPAZ_URL", "http://127.0.0.1:1")
    os.environ.pop("OPENDDIL_OIDC_ISSUER", None)
    sys.path.insert(0, str(HERE))
    sys.modules.pop("pep", None)
    import pep  # noqa: PLC0415

    return pep


@pytest.fixture
def env(pep_mod, monkeypatch):
    pep = pep_mod
    reg = {"rows": [], "error": False}

    def fake_shape(table, where, columns, default_key):
        assert table == "label_registry"
        if reg["error"]:
            raise pep.ElectricUnavailable("registry down")
        return [dict(r) for r in reg["rows"]]

    monkeypatch.setattr(pep, "_label_registry_cache", None)
    monkeypatch.setattr(pep, "_label_registry_failures", 0)
    monkeypatch.setattr(pep, "_label_registry_next_try", 0.0)
    monkeypatch.setattr(pep, "LABEL_REGISTRY_REFRESH_S", 0.0)
    monkeypatch.setattr(pep, "LABEL_REGISTRY_MAX_STALE_S", 0.0)
    monkeypatch.setattr(pep, "_follow_shape", fake_shape)
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", True)
    monkeypatch.setattr(pep, "LABEL_POLICY", None)
    monkeypatch.setattr(pep, "LABEL_POLICIES", None)
    pep.reg = reg
    yield pep
    del pep.reg


def _hold(env, monkeypatch, path):
    policy = env._load_label_policy(str(path))
    monkeypatch.setattr(env, "LABEL_POLICY", policy)
    return policy


def _class(policy, nation_release, holders=None):
    """(key, row) of a class entry built with rollup.class_key."""
    from openddil_labels import rollup  # noqa: PLC0415

    label = {"nation": {"rollup": True, "release": list(nation_release)}}
    if holders is not None:
        label["data_rights_holder"] = list(holders)
    key, body = rollup.class_key(label, policy.declaration)
    return key, {"label_key": key, "label": json.dumps(body)}


def _asset_row(env, policy, author, release):
    """(key, row) of a per-asset (author) entry, lk1 under a nation-only policy."""
    from openddil_labels.lk1 import compile_lk1  # noqa: PLC0415

    key, body = compile_lk1(policy.policy_id, author, release)
    return key, {"label_key": key, "label": json.dumps(body)}


ATL = {"nation": ["ATL"]}
BDR = {"nation": ["BDR"]}
ATL_NO_HOLDER = {"nation": ["ATL"], "data_rights_holder": []}
ATL_H1 = {"nation": ["ATL"], "data_rights_holder": ["H1"]}


# ---- nation-only policy ------------------------------------------------------
def test_atl_viewer_gets_the_atl_class_and_not_the_bdr_one(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    atl_key, atl = _class(p, ["ATL"])
    bdr_key, bdr = _class(p, ["BDR"])
    env.reg["rows"] = [atl, bdr]
    assert env._admitted_class_keys(ATL) == [atl_key]
    assert env._admitted_class_keys(BDR) == [bdr_key]
    clause = env.row_filter(ATL, "region_fleet_summary")
    assert f"label_key IN ('{atl_key}')" in clause and bdr_key not in clause
    assert "(label_key IS NULL AND (" + env.policy_predicate(["ATL"]) + "))" in clause


def test_a_class_releasing_to_two_nations_is_admitted_to_either(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    key, row = _class(p, ["ATL", "BDR"])
    env.reg["rows"] = [row]
    assert env._admitted_class_keys(ATL) == [key] == env._admitted_class_keys(BDR)
    assert env._admitted_class_keys({"nation": ["CRD"]}) == []


def test_keys_are_sorted_and_distinct(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    k1, r1 = _class(p, ["ATL"])
    k2, r2 = _class(p, ["ATL", "BDR"])
    env.reg["rows"] = [r2, r1, dict(r1)]
    assert env._admitted_class_keys(ATL) == sorted({k1, k2})


# ---- two dimensions: the design's 1010 case --------------------------------------
def test_two_dimension_policy_has_two_classes_for_atl(env, monkeypatch):
    p = _hold(env, monkeypatch, TWO_DIM)
    k_none, r_none = _class(p, ["ATL"], [])
    k_h1, r_h1 = _class(p, ["ATL"], ["H1"])
    assert k_none != k_h1
    env.reg["rows"] = [r_none, r_h1]
    assert env._admitted_class_keys(ATL_NO_HOLDER) == [k_none]
    assert env._admitted_class_keys(ATL_H1) == sorted([k_none, k_h1])
    assert env._admitted_class_keys(ATL) == [k_none]


# ---- entries that are not admitted ------------------------------------------------
def test_a_stored_key_that_differs_from_class_key_is_not_admitted(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    atl_key, atl = _class(p, ["ATL"])
    bdr_key, _ = _class(p, ["BDR"])
    env.reg["rows"] = [{"label_key": bdr_key, "label": atl["label"]}]
    assert env._admitted_class_keys(ATL) == []
    assert env._admitted_class_keys(BDR) == []
    env.reg["rows"] = [{"label_key": "lk2:" + "0" * 64, "label": atl["label"]}]
    assert env._admitted_class_keys(ATL) == []


def test_an_entry_naming_a_policy_that_is_not_held_is_not_admitted(env, monkeypatch):
    other = env._load_label_policy(str(OTHER))
    _key, row = _class(other, ["ATL"])
    _hold(env, monkeypatch, NATION_ONLY)
    assert json.loads(row["label"])["policy"] != env._held_policies().popitem()[0]
    env.reg["rows"] = [row]
    assert env._admitted_class_keys(ATL) == []


def test_a_per_asset_body_is_never_a_class_key(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    key, row = _asset_row(env, p, "ATL", ["BDR"])
    env.reg["rows"] = [row]
    assert env._admitted_keys(ATL) == [key]
    assert env._admitted_class_keys(ATL) == []
    assert env._admitted_class_keys(BDR) == []


def test_a_malformed_entry_is_skipped_not_raised(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    key, row = _class(p, ["ATL"])
    pid = p.policy_id
    env.reg["rows"] = [
        {"label_key": "lk2:x", "label": json.dumps({"policy": pid, "v": 2, "dims": "no"})},
        {"label_key": "lk2:y", "label": json.dumps({"policy": 7, "v": 2, "dims": {}})},
        {"label_key": "lk2:z", "label": json.dumps({"v": 2})},
        row,
    ]
    assert env._admitted_class_keys(ATL) == [key]


# ---- a rollup body is never an asset key -------------------------------------------
@pytest.mark.parametrize("held", [None, NATION_ONLY, TWO_DIM])
def test_a_rollup_body_is_never_returned_by_admitted_keys(env, monkeypatch, held):
    if held is None:
        p = env._load_label_policy(str(NATION_ONLY))
        key, row = _class(p, ["ATL"])
    else:
        p = _hold(env, monkeypatch, held)
        key, row = _class(p, ["ATL"], None if held == NATION_ONLY else [])
    env.reg["rows"] = [row]
    assert env._admitted_keys(ATL) == []
    assert env._admitted_keys({"nation": ["ATL", "BDR"]}) == []


# ---- nation mode (no held policy) ----------------------------------------------------
def test_without_a_policy_only_the_nation_rollup_form_is_admitted(env):
    p = env._load_label_policy(str(NATION_ONLY))
    k_atl, atl = _class(p, ["ATL"])
    k_bdr, bdr = _class(p, ["BDR"])
    # Two dimensions: not exactly {"nation": ...}.
    two = env._load_label_policy(str(TWO_DIM))
    _k2, two_row = _class(two, ["ATL"], [])
    # A per-asset body.
    _ka, asset = _asset_row(env, p, "ATL", ["BDR"])
    env.reg["rows"] = [atl, bdr, two_row, asset]
    assert env._held_policies() is None
    assert env._admitted_class_keys(ATL) == [k_atl]
    assert env._admitted_class_keys({"nation": ["ATL", "BDR"]}) == sorted([k_atl, k_bdr])
    assert env._admitted_class_keys({"nation": []}) == []


# ---- the registry is unavailable -------------------------------------------------------
def test_registry_unavailable_gives_no_class_keys_and_only_the_nation_fallback(env, monkeypatch):
    _hold(env, monkeypatch, NATION_ONLY)
    env.reg["error"] = True
    assert env._admitted_class_keys(ATL) == []
    fallback = "(label_key IS NULL AND (" + env.policy_predicate(["ATL"]) + "))"
    assert env.row_filter(ATL, "region_wear_trends") == fallback
    assert env.row_filter(ATL, "asset_registry") == "false"
    assert env.row_filter(ATL, "telemetry_latest_state") == "false"


# ---- composition and the switch ----------------------------------------------------------
def test_a_client_where_composed_in_front_keeps_precedence(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    key, row = _class(p, ["ATL"])
    env.reg["rows"] = [row]
    pred = env.policy_predicate(["ATL"])
    got = env.compose("region_id = 'reg-1'", env.row_filter(ATL, "region_top_factors"))
    assert got == (f"(region_id = 'reg-1') AND (((label_key IN ('{key}')) OR "
                   f"(label_key IS NULL AND ({pred}))))")


def test_the_in_list_quotes_like_the_asset_filter(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    key, row = _class(p, ["ATL"])
    env.reg["rows"] = [row]
    assert env.row_filter(ATL, "region_fleet_summary").startswith(
        "((label_key IN (" + env._sql_str(key) + ")) OR ")


@pytest.mark.parametrize("table", ["region_fleet_summary", "region_top_factors",
                                   "region_wear_trends", "asset_registry"])
def test_switch_off_every_table_uses_the_nation_predicate(env, monkeypatch, table):
    monkeypatch.setattr(env, "LABEL_KEY_FILTER", False)
    assert env.row_filter(ATL, table) == env.policy_predicate(["ATL"])


def test_asset_registry_is_filtered_by_the_per_asset_keys(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    key, row = _asset_row(env, p, "ATL", [])
    env.reg["rows"] = [row]
    assert env.row_filter(ATL, "asset_registry") == f"label_key IN ('{key}')"
    assert env._key_fields(ATL) == {"admitted_keys": 1}


def test_shape_filter_fields_for_a_region_table(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    _k, row = _class(p, ["ATL"])
    env.reg["rows"] = [row]
    assert env._shape_filter_fields("region_fleet_summary", ATL) == {
        "filter": "class_key_or_predicate", "admitted_class_keys": 1}
    assert env._shape_filter_fields("asset_registry", ATL) == {"admitted_keys": 0}


def test_read_visible_row_works_for_the_region_tables_and_the_registry(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    key, row = _class(p, ["ATL"])
    akey, arow = _asset_row(env, p, "ATL", [])
    env.reg["rows"] = [row, arow]
    seen = []

    def fake_follow(table, where, columns, default_key):
        if table == "label_registry":
            return [dict(r) for r in env.reg["rows"]]
        seen.append((table, where))
        return [{"asset_id": "a1"}]

    monkeypatch.setattr(env, "_follow_shape", fake_follow)
    for table in ("region_fleet_summary", "region_top_factors", "region_wear_trends",
                  "asset_registry"):
        assert env.read_visible_row(table, "a1", ATL) == {"asset_id": "a1"}
    by_table = dict(seen)
    for table in ("region_fleet_summary", "region_top_factors", "region_wear_trends"):
        assert f"label_key IN ('{key}')" in by_table[table]
        assert by_table[table].startswith("(asset_id = 'a1') AND (")
    assert by_table["asset_registry"] == f"(asset_id = 'a1') AND (label_key IN ('{akey}'))" \
        or f"label_key IN ('{akey}')" in by_table["asset_registry"]


# ---- mixed key and null-key rows; held policies; registry rows with no key --------------
# The filters are SQL text and are checked as text: nothing here runs them against rows.
def _null_branch(env, nations):
    return "(label_key IS NULL AND (" + env.policy_predicate(nations) + "))"


def test_a_viewer_not_admitted_to_a_class_still_reaches_null_key_rows_by_nation(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    k_atl, atl = _class(p, ["ATL"])
    k_bdr, bdr = _class(p, ["BDR"])
    env.reg["rows"] = [atl, bdr]
    for table in ("region_fleet_summary", "region_top_factors", "region_wear_trends"):
        clause = env.row_filter(BDR, table)
        # a keyed BDR row matches the key list, a keyed ATL row of the same region does not,
        # and a null-key row is left to the nation rule
        assert clause == f"((label_key IN ('{k_bdr}')) OR {_null_branch(env, ['BDR'])})"
        assert k_atl not in clause


def test_a_viewer_with_no_admitted_class_gets_only_the_null_key_nation_branch(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    _k, row = _class(p, ["ATL"])
    env.reg["rows"] = [row]
    clause = env.row_filter({"nation": ["CRD"]}, "region_fleet_summary")
    assert clause == _null_branch(env, ["CRD"])
    assert "label_key IN" not in clause


def test_held_policies_keep_the_null_key_nation_fallback(env, monkeypatch):
    p = _hold(env, monkeypatch, TWO_DIM)
    assert env._held_policies() is not None
    _k, h1_only = _class(p, ["ATL"], ["H1"])
    env.reg["rows"] = [h1_only]
    # the held policy's class admission refuses this viewer every class ...
    assert env._admitted_class_keys(ATL_NO_HOLDER) == []
    # ... and the fallback still admits null-key rows by nation, which class admission would not
    assert env.row_filter(ATL_NO_HOLDER, "region_wear_trends") == _null_branch(env, ["ATL"])


def test_held_policies_with_an_admitted_class_carry_both_branches(env, monkeypatch):
    p = _hold(env, monkeypatch, TWO_DIM)
    k_h1, h1 = _class(p, ["ATL"], ["H1"])
    k_none, none = _class(p, ["ATL"], [])
    env.reg["rows"] = [h1, none]
    assert env.row_filter(ATL_NO_HOLDER, "region_top_factors") == (
        f"((label_key IN ('{k_none}')) OR {_null_branch(env, ['ATL'])})")
    both = env.row_filter(ATL_H1, "region_top_factors")
    assert f"'{k_h1}'" in both and f"'{k_none}'" in both and both.endswith(_null_branch(env, ["ATL"]) + ")")


def test_asset_registry_has_no_null_key_branch_so_a_null_key_row_never_matches(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    key, row = _asset_row(env, p, "ATL", [])
    env.reg["rows"] = [row]
    clause = env.row_filter(ATL, "asset_registry")
    assert clause == f"label_key IN ('{key}')"
    assert "IS NULL" not in clause and env.policy_predicate(["ATL"]) not in clause


def test_asset_registry_with_no_admitted_key_matches_nothing(env, monkeypatch):
    _hold(env, monkeypatch, NATION_ONLY)
    env.reg["rows"] = []
    assert env.row_filter(ATL, "asset_registry") == "false"
    assert env.row_filter({"nation": ["BDR"]}, "asset_registry") == "false"


def test_asset_registry_read_by_id_composes_the_key_filter_without_a_null_branch(env, monkeypatch):
    p = _hold(env, monkeypatch, NATION_ONLY)
    key, row = _asset_row(env, p, "ATL", [])
    env.reg["rows"] = [row]
    seen = []

    def fake_follow(table, where, columns, default_key):
        if table == "label_registry":
            return [dict(r) for r in env.reg["rows"]]
        seen.append(where)
        return []

    monkeypatch.setattr(env, "_follow_shape", fake_follow)
    assert env.read_visible_row("asset_registry", "a1", ATL) is None
    assert seen and "IS NULL" not in seen[-1] and f"label_key IN ('{key}')" in seen[-1]
