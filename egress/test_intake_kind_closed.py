"""The start refuses an artifact kind whose schema leaves an object open.

A field the kind does not name is refused only where its schema closes the
object the field sits in, and the kind schemas come from a folder supplied at
deploy time. So the intake's start reads each entry's artifact kind and stops,
naming the entry, the kind and each open object, unless every object either
sets `additionalProperties` (or `unevaluatedProperties`) to false or writes
`"additionalProperties": true` to say it is open on purpose. The kind an
entry answers is another service's record and is not checked.

A schema with no type (nor enum, const, a reference or an applicator)
accepts any object, so it counts as an object; so does a subschema written
as `true`, wherever it stands. One written as `false` accepts nothing and is
closed. The older tuple form of
`items` is walked entry by entry. A reference outside the file names a schema
the start does not hold, so the start stops on it, naming the pointer.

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
    # A schema with no type accepts any object.
    pytest.param({"type": "object", "additionalProperties": False,
                  "properties": {"a": {}}}, ["/properties/a"], id="no-type-empty"),
    pytest.param({"type": "object", "additionalProperties": False,
                  "properties": {"a": {"description": "free"}}}, ["/properties/a"],
                 id="no-type-description-only"),
    pytest.param({"type": "object", "additionalProperties": False,
                  "properties": {"a": {}, "b": {"additionalProperties": True}}},
                 ["/properties/a"], id="no-type-said-open"),
    pytest.param({"type": "object", "additionalProperties": False, "properties": {
        "a": {"enum": [1, 2]}, "b": {"const": "x"}, "c": {"$ref": "#/$defs/d"},
        "e": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
        "$defs": {"d": {"type": "string"}}}, [], id="no-type-but-limited"),
    pytest.param({"type": "object", "additionalProperties": False, "properties": {
        "a": {"type": "array", "items": {"anyOf": [{"type": "string"}, {}]}}}},
        ["/properties/a/items/anyOf/1"], id="no-type-in-an-applicator"),
    pytest.param({"type": "object", "additionalProperties": False, "properties": {
        "a": {"if": {"type": "string"}, "then": {"type": "string", "minLength": 1},
              "else": {"type": "integer"}}}}, [], id="no-type-but-conditional"),
    # The older tuple form of items, and the schema for items past the tuple.
    pytest.param({"type": "object", "additionalProperties": False, "properties": {
        "a": {"type": "array", "items": [{"type": "string"}, {"type": "object"}]}}},
        ["/properties/a/items/1"], id="tuple-items"),
    pytest.param({"type": "array", "items": [{"type": "string"}],
                  "additionalItems": {"type": "object"}}, ["/additionalItems"],
                 id="additional-items"),
    # A subschema written as true accepts any object, as {} does.
    pytest.param(True, ["/"], id="true-the-root"),
    pytest.param({"type": "object", "additionalProperties": False,
                  "properties": {"a": True}}, ["/properties/a"], id="true-a-property"),
    pytest.param({"type": "object", "additionalProperties": False,
                  "patternProperties": {"^x-": True}}, ["/patternProperties/^x-"],
                 id="true-a-pattern-property"),
    pytest.param({"type": "object", "additionalProperties": False, "properties": {
        "a": {"type": "array", "items": True}}}, ["/properties/a/items"], id="true-items"),
    pytest.param({"type": "object", "additionalProperties": False, "properties": {
        "a": {"type": "array", "prefixItems": [{"type": "string"}, True], "items": False}}},
        ["/properties/a/prefixItems/1"], id="true-a-prefix-item"),
    pytest.param({"type": "object", "additionalProperties": False, "properties": {
        "a": {"type": "array", "items": [{"type": "string"}, True]}}},
        ["/properties/a/items/1"], id="true-a-tuple-item"),
    pytest.param({"type": "array", "items": [{"type": "string"}], "additionalItems": True},
                 ["/additionalItems"], id="true-additional-items"),
    pytest.param({"type": "object", "additionalProperties": False, "properties": {
        "a": {"anyOf": [{"type": "string"}, True]}}}, ["/properties/a/anyOf/1"],
        id="true-in-any-of"),
    pytest.param({"type": "object", "additionalProperties": False, "properties": {
        "a": {"oneOf": [True, {"type": "null"}]}}}, ["/properties/a/oneOf/0"],
        id="true-in-one-of"),
    pytest.param({"type": "object", "additionalProperties": False, "allOf": [True]},
                 ["/allOf/0"], id="true-in-all-of"),
    pytest.param({"type": "object", "additionalProperties": False, "properties": {
        "a": {"if": {"type": "string"}, "then": {"type": "string"}, "else": True}}},
        ["/properties/a/else"], id="true-a-conditional-branch"),
    pytest.param({"type": "object", "additionalProperties": False,
                  "properties": {"a": {"$ref": "#/$defs/d"}}, "$defs": {"d": True}},
                 ["/$defs/d"], id="true-in-defs"),
    # The parent's own written word is read on the parent, and covers the
    # parent only.
    pytest.param({"type": "object", "additionalProperties": True,
                  "properties": {"a": True}}, ["/properties/a"],
                 id="true-a-property-of-a-said-open-object"),
    pytest.param({"type": "object", "unevaluatedProperties": True},
                 ["/", "/unevaluatedProperties"], id="true-unevaluated-is-not-the-written-word"),
    # A subschema written as false accepts nothing, so it is closed.
    pytest.param(False, [], id="false-the-root"),
    pytest.param({"type": "object", "additionalProperties": False, "properties": {
        "a": False, "b": {"type": "array", "prefixItems": [False], "items": False},
        "c": {"anyOf": [{"type": "string"}, False]}}, "$defs": {"d": False}}, [],
        id="false-in-each-place"),
])
def test_open_objects(schema, found):
    from kinds import open_objects
    assert open_objects(schema) == found


@pytest.mark.parametrize("schema, found", [
    pytest.param({"$ref": "Other.schema.json"}, ["/"], id="the-root"),
    pytest.param({"type": "object", "properties": {
        "a": {"$ref": "https://schemas.example/x.json#/y"}}}, ["/properties/a"], id="a-url"),
    pytest.param({"type": "object", "$defs": {"d": {"$ref": "other.json"}}},
                 ["/$defs/d"], id="inside-defs"),
    pytest.param({"type": "array", "items": {"$dynamicRef": "other.json#meta"}},
                 ["/items"], id="dynamic-ref"),
    pytest.param({"type": "object", "properties": {"a": {"$ref": "#/$defs/d"}},
                  "$defs": {"d": {"type": "string"}}}, [], id="inside-the-file"),
])
def test_outside_references(schema, found):
    from kinds import outside_references
    assert outside_references(schema) == found


def _with_property(schema, name, value):
    out = copy.deepcopy(schema)
    out["properties"][name] = value
    return out


def test_the_start_refuses_a_property_with_no_type(tmp_path, monkeypatch, caplog):
    schema = _with_property(FIXTURE, "note", {"description": "free text"})
    assert _start(tmp_path, monkeypatch, schema) == 2
    assert "1 object(s) open to fields it does not name, at /properties/note;" in caplog.text


def test_a_property_with_no_type_said_open_lets_the_start_go_on(tmp_path, monkeypatch):
    schema = _with_property(FIXTURE, "note", {"additionalProperties": True})
    assert _start(tmp_path, monkeypatch, schema) == -1


def test_the_start_refuses_a_property_written_as_true(tmp_path, monkeypatch, caplog):
    schema = _with_property(FIXTURE, "note", True)
    assert _start(tmp_path, monkeypatch, schema) == 2
    assert "1 object(s) open to fields it does not name, at /properties/note;" in caplog.text


def test_a_property_written_as_false_lets_the_start_go_on(tmp_path, monkeypatch):
    schema = _with_property(FIXTURE, "note", False)
    assert _start(tmp_path, monkeypatch, schema) == -1


@pytest.mark.parametrize("ref", ["Other.schema.json", "https://schemas.example/x.json#/y"])
def test_the_start_refuses_a_reference_outside_the_file(tmp_path, monkeypatch, caplog, ref):
    schema = _with_property(FIXTURE, "extra", {"$ref": ref})
    assert _start(tmp_path, monkeypatch, schema) == 2
    fatal = [r.getMessage() for r in caplog.records if r.getMessage().startswith("FATAL")]
    assert fatal == [
        "FATAL: entry 'releases': kind 'WorkRelease' refers outside its file at "
        "/properties/extra; the start cannot check what it does not hold, so the "
        "referenced schema must be written into the file"]


def test_a_reference_inside_the_file_lets_the_start_go_on(tmp_path, monkeypatch):
    schema = _with_property(FIXTURE, "extra", {"$ref": "#/properties/label"})
    assert _start(tmp_path, monkeypatch, schema) == -1


def test_the_tuple_form_never_reaches_the_check(tmp_path, monkeypatch):
    # Pins today's behaviour: the loader holds every kind to Draft 2020-12,
    # where items is one schema, so a tuple stops the start before the open
    # check, with an error naming the file rather than an exit code.
    schema = _with_property(FIXTURE, "pair", {"type": "array", "items": [{"type": "object"}]})
    with pytest.raises(ValueError, match="not a valid Draft 2020-12 schema"):
        _start(tmp_path, monkeypatch, schema)


def test_an_open_answered_kind_does_not_stop_the_start(tmp_path, monkeypatch, caplog):
    # Pins a known gap: the kind an entry answers is not checked, so an open
    # answered kind lets the start go on. Its fields are another service's.
    from kinds import open_objects
    assert open_objects(ANSWERED) == ["/", "/properties/audience"]
    assert _start(tmp_path, monkeypatch, FIXTURE) == -1
    assert "FATAL" not in caplog.text
