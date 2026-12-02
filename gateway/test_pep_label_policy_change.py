"""Activating the second-dimension policy over rows keyed under the nation-only
policy (rulings 3 and 11).

The registry holds the nation-only lk1 vectors, keyed under policy id
`example:policy-1`. BEFORE: the switch is on and no policy is loaded (the
nation rule over the registry). AFTER: the second-dimension policy is loaded.
The required behaviour is that a nation-only viewer's admitted keys, and a
report filed under an admitted key, are the same in both phases.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from test_pep_label_dims import (  # noqa: F401 -- fixtures and rig helpers
    POLICY_JSON, SUBJECT, _call, _episode, env, rig, state)

LK1 = json.loads((Path(__file__).resolve().parent / "testdata" / "lk1.json").read_text())
ROWS = [{"label_key": v["label_key"], "label": json.dumps(v["label"])} for v in LK1]
ATL_KEY = next(v["label_key"] for v in LK1 if v["name"] == "atl_absent")
VIEWERS = {n: {"nation": [n]} for n in ("ATL", "BDR", "CRD")}

REASON = ("the switch-on condition from rulings 3 and 11: a second-dimension policy "
          "does not admit rows keyed under the nation-only policy, so it fails until "
          "both policies are held")


def _phase(env, monkeypatch, policy):
    monkeypatch.setattr(env, "LABEL_POLICY", policy)
    counts = {n: len(env._admitted_keys(v)) for n, v in VIEWERS.items()}
    env._reports_cache.clear()
    status, raw = _call(f"{state['base']}/reports/mine", SUBJECT["atl_no_holder"])
    assert status == 200
    reports = json.loads(raw)["reports"]
    [rep] = reports
    listed = [s["state"] for s in rep["states"]] != ["report withheld"]
    return counts, listed


def _run(env, monkeypatch):
    state["registry"] = [dict(r) for r in ROWS]
    state["episodes"] = [_episode("E-LK1", ATL_KEY, SUBJECT["atl_no_holder"])]
    before = _phase(env, monkeypatch, None)
    after = _phase(env, monkeypatch, env._load_label_policy(str(POLICY_JSON)))
    return before, after


def test_before_is_not_vacuous(env, monkeypatch):
    (counts, listed), _ = _run(env, monkeypatch)
    assert any(counts.values())
    assert listed


@pytest.mark.xfail(strict=True, reason=REASON)
def test_the_second_dimension_policy_keeps_nation_only_viewers_admitted(env, monkeypatch):
    before, after = _run(env, monkeypatch)
    assert after == before
    assert before[1] and after[1]
