"""What the exercise service's link steps do when nothing is configured: no
EXERCISE_LINK_CONTROL_* variable set, and the shipped docker-compose.yml.

Run:  py -3 -m pytest exercise/test_control_defaults.py -q
"""
from __future__ import annotations

import types
import urllib.request
from pathlib import Path

import pytest
import yaml

import control
from test_control import FakeToken, LINK_SEQ, _seq_file, _serve, tok_state

COMPOSE = Path(__file__).resolve().parent.parent / "docker-compose.yml"
PREFIXES = ("EXERCISE_LINK_CONTROL_", "OPENDDIL_WAN_CONTROL_")
FIELDS = ("pep_url", "token_url", "client_id", "client_secret_file", "subject")


# 6 -----------------------------------------------------------------------

def test_empty_env_gives_an_empty_link_control_and_no_token_request(monkeypatch):
    tok = _serve(FakeToken)
    tok_state.update(forms=[], status=200)
    try:
        def no_network(*a, **kw):
            raise AssertionError("a token request was made")
        monkeypatch.setattr(urllib.request, "urlopen", no_network)
        # The token fetch sends through the credentialed opener, not urlopen.
        for name in ("_CREDENTIALED_OPENER", "_PLAIN_OPENER"):
            monkeypatch.setattr(control, name, types.SimpleNamespace(open=no_network))
        lc = control.LinkControl.from_env({})
        assert all(getattr(lc, f) == "" for f in FIELDS)
        assert lc.mode() is None
        assert lc.url_prefix() == ""
        with pytest.raises(control.LinkControlError, match="not configured"):
            lc.headers("supervisor.1")
    finally:
        tok.shutdown()
    assert tok_state["forms"] == []


# 7 -----------------------------------------------------------------------

NO_LINK_SEQ = {"cycle": {"label": "Cycle", "description": "wait, then arm", "steps": [
    {"wait_s": 2},
    {"method": "POST", "url": "http://dis-sim-radar-control:8097/posture/arm",
     "body": {"a": 1}, "name": "arm"}]}}


def test_sequences_without_a_link_step_load_as_with_no_link_control(tmp_path):
    f = _seq_file(tmp_path, NO_LINK_SEQ)
    empty = control.load_sequences(f, control.LinkControl.from_env({}))
    assert empty == control.load_sequences(f, None)
    assert empty == control.load_sequences(f)
    assert empty["cycle"]["steps"][0] == {"wait_s": 2}


def test_a_link_step_is_refused_naming_the_variable_to_set(tmp_path):
    with pytest.raises(control.AdapterConfigError) as exc:
        control.load_sequences(_seq_file(tmp_path, LINK_SEQ),
                               control.LinkControl.from_env({}))
    msg = str(exc.value)
    assert "EXERCISE_LINK_CONTROL_PEP_URL" in msg
    assert "'displace'" in msg and "step 0" in msg


# 8 -----------------------------------------------------------------------

def _walk(node, path=()):
    if isinstance(node, dict):
        for k, v in node.items():
            yield (*path, str(k)), v
            yield from _walk(v, (*path, str(k)))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield (*path, str(i)), v
            yield from _walk(v, (*path, str(i)))


def test_shipped_compose_sets_no_link_control_variable():
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert doc["services"]
    offenders = []
    for path, value in _walk(doc):
        if path[-1].startswith(PREFIXES):          # mapping form: KEY: value
            if value not in (None, ""):
                offenders.append(".".join(path))
        elif isinstance(value, str) and value.startswith(PREFIXES):  # KEY=value
            if value.partition("=")[2] != "":
                offenders.append(".".join(path[:-1]))
    assert offenders == []
