"""The start refuses an artifact kind whose schema leaves an object open.

A field the kind does not name is refused only where its schema closes the
object the field sits in, and the kind schemas come from a folder supplied at
deploy time. So the intake's start reads each entry's artifact kind and stops,
naming the entry, the kind and each open object, unless every object either
sets `additionalProperties` (or `unevaluatedProperties`) to false or writes
`"additionalProperties": true` to say it is open on purpose. The kind an
entry answers is another service's record and is not checked.

Pure tests: no container and no port. The start is run up to its first
broker call, which is replaced by a stand-in.
"""
from __future__ import annotations

import asyncio
import copy
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import intake  # noqa: E402

TESTDATA = HERE / "testdata"
FIXTURE = json.loads((TESTDATA / "WorkRelease.schema.json").read_text(encoding="utf-8"))
ANSWERED = {  # open on purpose: it is the answered record, not the artifact
    "type": "object",
    "x-openddil": {"key": "/ident", "label": "/audience"},
    "properties": {"ident": {"type": "string"}, "audience": {"type": "object"}},
}


class _ReachedTheBroker(Exception):
    pass


def _start(tmp_path, monkeypatch, schema) -> int:
    kinds = tmp_path / "kinds"
    kinds.mkdir()
    (kinds / "WorkRelease.schema.json").write_text(json.dumps(schema), encoding="utf-8")
    (kinds / "EventR.schema.json").write_text(json.dumps(ANSWERED), encoding="utf-8")
    config = tmp_path / "intake.json"
    config.write_text(json.dumps([{
        "name": "releases",
        "source_destination": "system:relay-a",
        "kind": "WorkRelease",
        "poll": {"url": "http://stand-in/artifacts", "interval_s": 5.0, "items_pointer": "/items"},
        "answers": {"topic": "answers-topic", "kind": "EventR",
                    "ref_pointer": "/answers_event", "id_pointer": "/ident"},
        "approvers": {"array_pointer": "/approval_chain", "subject_field": "subject"},
        "onward_topic": "work-releases",
        "on_behalf_of_pointer": "/on_behalf_of",
    }]), encoding="utf-8")
    monkeypatch.setattr(intake, "CONFIG_PATH", str(config))
    monkeypatch.setattr(intake, "KINDS_DIR", kinds)
    monkeypatch.setenv("POSTGRES_DSN", "postgres://stand-in/none")

    def _no_broker(*_a, **_k):
        raise _ReachedTheBroker

    monkeypatch.setattr(intake, "require_topics", _no_broker)
    try:
        return asyncio.run(intake._main_async())
    except _ReachedTheBroker:
        return -1


def _opened(schema, *path):
    """A copy of `schema` with the object at `path` left open."""
    out = copy.deepcopy(schema)
    node = out
    for key in path:
        node = node[key]
    node.pop("additionalProperties", None)
    return out


def test_the_fixture_kind_passes_the_check_and_the_start_goes_on(tmp_path, monkeypatch):
    # -1: the start passed every kind check and reached its first broker call.
    assert _start(tmp_path, monkeypatch, FIXTURE) == -1


@pytest.mark.parametrize("path, pointer", [
    pytest.param((), "/", id="the-release"),
    pytest.param(("properties", "approval_chain", "items"),
                 "/properties/approval_chain/items", id="a-chain-entry"),
    pytest.param(("properties", "label"), "/properties/label", id="the-label-not-said-open"),
])
def test_the_start_refuses_an_artifact_kind_with_an_open_object(
        tmp_path, monkeypatch, caplog, path, pointer):
    assert _start(tmp_path, monkeypatch, _opened(FIXTURE, *path)) == 2
    fatal = [r.getMessage() for r in caplog.records if r.getMessage().startswith("FATAL")]
    assert len(fatal) == 1
    assert "entry 'releases'" in fatal[0]
    assert "kind 'WorkRelease'" in fatal[0]
    assert f"1 object(s) open to fields it does not name, at {pointer};" in fatal[0]


def test_the_refusal_names_every_open_object(tmp_path, monkeypatch, caplog):
    schema = _opened(_opened(FIXTURE), "properties", "approval_chain", "items")
    assert _start(tmp_path, monkeypatch, schema) == 2
    assert "2 object(s) open to fields it does not name, at /, " \
           "/properties/approval_chain/items;" in caplog.text


def test_a_closed_object_inside_an_open_one_is_not_named():
    from kinds import open_objects
    schema = {"type": "object", "properties": {
        "inner": {"type": "object", "additionalProperties": False}}}
    assert open_objects(schema) == ["/"]


@pytest.mark.parametrize("schema, found", [
    pytest.param({"type": "object", "unevaluatedProperties": False}, [], id="unevaluated-false"),
    pytest.param({"type": "object", "additionalProperties": True}, [], id="said-open"),
    pytest.param({"type": "object", "additionalProperties": {"type": "string"}}, ["/"],
                 id="limited-not-closed"),
    pytest.param({"type": ["object", "null"]}, ["/"], id="object-or-null"),
    pytest.param({"properties": {"a": {"type": "string"}}}, ["/"], id="no-type-but-properties"),
    pytest.param({"type": "object", "additionalProperties": False,
                  "$defs": {"x/y": {"type": "object"}}}, ["/$defs/x~1y"], id="defs-escaped"),
    pytest.param({"type": "object", "additionalProperties": False,
                  "properties": {"a": {"type": "array", "prefixItems": [{"type": "object"}]}}},
                 ["/properties/a/prefixItems/0"], id="prefix-items"),
    pytest.param({"type": "object", "additionalProperties": False,
                  "allOf": [{"properties": {"b": {"type": "object"}}}]},
                 ["/allOf/0", "/allOf/0/properties/b"], id="all-of"),
    pytest.param({"type": "object", "additionalProperties": False,
                  "properties": {"properties": {"type": "string"}}}, [],
                 id="a-field-named-properties"),
])
def test_open_objects(schema, found):
    from kinds import open_objects
    assert open_objects(schema) == found
