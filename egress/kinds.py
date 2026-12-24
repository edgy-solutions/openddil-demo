"""kinds.py — the registry of declared record shapes (ADR-0043; declarations, ADR-0046).

A "kind" is a name and a JSON Schema: `<Kind>.schema.json` on disk, nothing
more. This module owns the `jsonschema` import so `gate.py` can stay
stdlib-only — see the Dockerfile comment on why the decision path must not
grow a dependency it does not need to run.

A schema that is not valid Draft 2020-12 stops startup rather than being
skipped: a kind registry that silently drops a broken schema is a registry
that is lying about what it validates, and the failure has to name the file
so the fix is immediate rather than a search.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Mapping

import jsonschema

SCHEMA_SUFFIX = ".schema.json"


def validator_for(schema: Mapping) -> Callable[[Mapping], str | None]:
    """A callable that checks a record against `schema`.

    Returns `None` when the record is valid, or the first validation
    error's message otherwise. `x-openddil` (or any other key the schema
    carries outside the JSON Schema vocabulary) is simply never consulted by
    `iter_errors` — left alone, not stripped.
    """
    validator = jsonschema.Draft202012Validator(schema)

    def validate(record: Mapping) -> str | None:
        error = next(iter(sorted(validator.iter_errors(record), key=str)), None)
        return None if error is None else error.message

    return validate


def load_kinds(directory: str | Path) -> dict[str, Callable[[Mapping], str | None]]:
    """Load every `<Kind>.schema.json` file in `directory`.

    Returns a dict of kind name -> validator. A file that is not a valid
    Draft 2020-12 schema raises, naming the file — this is a startup check,
    not a per-record one.
    """
    directory = Path(directory)
    validators: dict[str, Callable[[Mapping], str | None]] = {}
    for path in sorted(directory.glob(f"*{SCHEMA_SUFFIX}")):
        kind = path.name[: -len(SCHEMA_SUFFIX)]
        try:
            schema = json.loads(path.read_text())
            jsonschema.Draft202012Validator.check_schema(schema)
        except Exception as exc:  # noqa: BLE001 — re-raised naming the file
            raise ValueError(f"{path}: not a valid Draft 2020-12 schema: {exc}") from exc
        validators[kind] = validator_for(schema)
    return validators


# --- closed artifact kinds ----------------------------------------------------
# A field the schema does not name is refused only where the schema closes
# the object it sits in. The kind schemas come from a folder supplied at
# deploy time, so the start checks that every object of an artifact kind
# either closes its fields or says, in writing, that it is open.

_SUBSCHEMA_MAPS = ("properties", "patternProperties", "$defs", "definitions",
                   "dependentSchemas")
_SUBSCHEMA_ONE = ("additionalProperties", "unevaluatedProperties", "items",
                  "additionalItems", "contains", "not", "if", "then", "else",
                  "unevaluatedItems", "propertyNames")
_SUBSCHEMA_LISTS = ("allOf", "anyOf", "oneOf", "prefixItems", "items")
# A schema with none of these, and no `type`, places no limit on the type of
# its value, so it accepts any object. The applicators are left out because
# each of their own subschemas is walked.
_TYPE_LIMITS = ("type", "enum", "const", "$ref", "$dynamicRef", "allOf", "anyOf", "oneOf",
                "then", "else")
_REFS = ("$ref", "$dynamicRef")


def _escape(name: str) -> str:
    return name.replace("~", "~0").replace("/", "~1")


def _is_object_schema(node: Mapping) -> bool:
    kind = node.get("type")
    return (kind == "object" or (isinstance(kind, list) and "object" in kind)
            or "properties" in node or "required" in node
            or not any(key in node for key in _TYPE_LIMITS))


def _subschemas(schema: object) -> Iterator[tuple[Mapping, str]]:
    """Each subschema of `schema` that is an object, with its JSON pointer
    (the root's is ""). An `items` list, the older tuple form, is walked
    entry by entry. A subschema written as `true` accepts any value, as `{}`
    does, and is given as `{}`; one written as `false` accepts none and is
    not given. `"additionalProperties": true` is not given either: it is the
    parent saying it is open on purpose, and `open_objects` reads it there."""

    def walk(node: object, where: str) -> Iterator[tuple[Mapping, str]]:
        if node is True:
            node = {}
        if not isinstance(node, Mapping):
            return
        yield node, where
        for key in _SUBSCHEMA_MAPS:
            children = node.get(key)
            if isinstance(children, Mapping):
                for name, child in children.items():
                    yield from walk(child, f"{where}/{key}/{_escape(str(name))}")
        for key in _SUBSCHEMA_ONE:
            if key in node and not (key == "additionalProperties" and node[key] is True):
                yield from walk(node[key], f"{where}/{key}")
        for key in _SUBSCHEMA_LISTS:
            children = node.get(key)
            if isinstance(children, list):
                for i, child in enumerate(children):
                    yield from walk(child, f"{where}/{key}/{i}")

    yield from walk(schema, "")


def open_objects(schema: object) -> list[str]:
    """The JSON pointers, inside `schema`, of each object schema that leaves
    its fields open: it sets neither `additionalProperties` nor
    `unevaluatedProperties` to false, and does not write
    `"additionalProperties": true` to say it is open on purpose. A schema
    with no `type` (nor `enum`, `const`, a reference or an applicator)
    accepts any object, and counts; so does one written as `true`."""
    found: list[str] = []
    for node, where in _subschemas(schema):
        if _is_object_schema(node):
            closed = (node.get("additionalProperties") is False
                      or node.get("unevaluatedProperties") is False)
            declared_open = node.get("additionalProperties") is True
            if not closed and not declared_open:
                found.append(where or "/")
    return found


def outside_references(schema: object) -> list[str]:
    """The JSON pointers, inside `schema`, of each subschema whose `$ref` or
    `$dynamicRef` points outside the file: any reference that does not start
    with `#`. What it points to is not in the file, so `open_objects` cannot
    check it."""
    return [where or "/" for node, where in _subschemas(schema)
            if any(isinstance(node.get(key), str) and not node[key].startswith("#")
                   for key in _REFS)]


def open_objects_in_kind(directory: str | Path, kind: str) -> list[str]:
    """`open_objects` of `<kind>.schema.json` in `directory`."""
    return open_objects(_read_kind(directory, kind))


def outside_references_in_kind(directory: str | Path, kind: str) -> list[str]:
    """`outside_references` of `<kind>.schema.json` in `directory`."""
    return outside_references(_read_kind(directory, kind))


def _read_kind(directory: str | Path, kind: str) -> object:
    path = Path(directory) / f"{kind}{SCHEMA_SUFFIX}"
    return json.loads(path.read_text(encoding="utf-8"))


# --- declarations (ADR-0046, the assembler pass) -----------------------------
# A kind's schema says what shape a record must be; its `x-openddil` block
# says WHERE each field the assembler and the gate care about actually sits
# in that shape, as RFC 6901 pointers (`pointer.py`). Neither gate.py nor
# assembler.py has a hard-coded idea of what a kind's own fields are called —
# that is the whole point of making this declarative rather than another
# per-kind branch in the code.

@dataclass(frozen=True)
class EpisodeDecl:
    """Where the three fields that key an episode live in the record."""

    asset: str
    component: str
    fault_code: str


@dataclass(frozen=True)
class Declarations:
    """One kind's `x-openddil` block, parsed. `key` and `label` are the
    only pointers every kind must declare — a kind the assembler never
    builds (hand-authored, or filled some other way) still needs a `key`
    for de-duplication and a `label` for the gate to enforce against. The
    rest are optional because not every kind carries every one of them; a
    kind the assembler builds needs `owning_tier` and `episode` as well,
    which the assembler's own config check enforces."""

    key: str
    label: str
    owning_tier: str | None = None
    episode: EpisodeDecl | None = None
    observed_at: str | None = None
    sources: str | None = None
    picture: str | None = None
    provenance: str | None = None
    # Where the record says what opened the episode (ADR-0046 §1) — one of
    # the trigger `kind` values the assembler module declares, never a
    # free string the schema would have to vocabulary-check on its own.
    trigger: str | None = None
    # Where the record carries the id of the EPISODE (one per occurrence),
    # distinct from `key`, which then names one EVENT. Absent = the legacy
    # behaviour: `key` carries the episode id and every event of an episode
    # shares it.
    episode_id: str | None = None
    # ADR-0058 3.2 "Case -> action": where an ARTIFACT's body carries the id
    # of its case. The pane joins an intake action to a case only by reading
    # this pointer, never by the intake key's prefix. Absent = the kind's
    # records are not joinable to a case, and the pane says so.
    case_ref: str | None = None
    # ADR-0058 3.2 "Action -> completion" (amended 2026-11-14): where a
    # COMPLETION record's body names the release record it completes; the
    # value is that release record's intake `key`. PROVISIONAL NAME: this
    # pointer's name and the completion body's fields wait on iagent's
    # completion contract. Absent on every kind until that contract merges.
    completes_ref: str | None = None


def _require_pointer(block: Mapping, name: str) -> str:
    value = block[name]
    if not isinstance(value, str):
        raise TypeError(f"{name!r} must be a JSON pointer string, got {value!r}")
    return value


def _optional_pointer(block: Mapping, name: str) -> str | None:
    """Like `_require_pointer`, but `name` absent from `block` is not an
    error — it just means this kind does not declare that pointer. Present
    and not a string is still refused, same as a required pointer."""
    if name not in block:
        return None
    return _require_pointer(block, name)


def load_declarations(directory: str | Path) -> dict[str, "Declarations"]:
    """Load every kind's `x-openddil` declarations block.

    One file read per kind, independent of `load_kinds` — this function
    only ever looks at the `x-openddil` key, never at the JSON Schema
    vocabulary around it. A schema with no `x-openddil` block has no
    declarations and is absent from the result (the gate then reads the
    label where it always has). A block missing `key` or `label`, an
    `episode` missing any of `{asset,component,fault_code}`, or a pointer
    that is not a string, raises naming the file: this is a startup check,
    and a kind the gate or assembler cannot actually use must not be
    allowed to load silently and fail later on the first record.
    """
    directory = Path(directory)
    out: dict[str, Declarations] = {}
    for path in sorted(directory.glob(f"*{SCHEMA_SUFFIX}")):
        kind = path.name[: -len(SCHEMA_SUFFIX)]
        try:
            schema = json.loads(path.read_text())
            if "x-openddil" not in schema:
                continue
            block = schema["x-openddil"]
            if not isinstance(block, Mapping):
                raise TypeError("'x-openddil' must be a JSON object")
            episode = None
            if "episode" in block:
                episode_block = block["episode"]
                if not isinstance(episode_block, Mapping):
                    raise TypeError("'x-openddil.episode' must be a JSON object")
                episode = EpisodeDecl(
                    asset=_require_pointer(episode_block, "asset"),
                    component=_require_pointer(episode_block, "component"),
                    fault_code=_require_pointer(episode_block, "fault_code"),
                )
            declarations = Declarations(
                key=_require_pointer(block, "key"),
                label=_require_pointer(block, "label"),
                owning_tier=(_require_pointer(block, "owning_tier")
                             if "owning_tier" in block else None),
                episode=episode,
                observed_at=block.get("observed_at"),
                sources=block.get("sources"),
                picture=block.get("picture"),
                provenance=_optional_pointer(block, "provenance"),
                trigger=_optional_pointer(block, "trigger"),
                episode_id=_optional_pointer(block, "episode_id"),
                case_ref=_optional_pointer(block, "case_ref"),
                completes_ref=_optional_pointer(block, "completes_ref"),
            )
        except Exception as exc:  # noqa: BLE001 — re-raised naming the file
            raise ValueError(
                f"{path}: malformed 'x-openddil' declarations block: {exc}"
            ) from exc
        out[kind] = declarations
    return out
