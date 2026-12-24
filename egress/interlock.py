"""interlock.py — the release interlock check (ADR-0052, section 2).

For a kind that releases physical work, `intake.decide_artifact` asks this
module, after its ordinary steps have passed, whether the asset's stored
state declares a conflict with the work. The per-variant rules are an
injected mapping. `check` reads no file and no database; the loader at the
end of this module (`load_rules`, `rules_from_env`) is the only code here that
touches the file system, and it reads the per-variant rule files only.
`python interlock.py <folder>` runs that loader on a folder and says whether
a start would load it.

A release is checked only when every task class it declares has a rule on the
asset's variant. One declared class with no rule refuses the whole release
with `interlock_no_rule`, whatever the stored state says: a class nobody
wrote a rule for is not a class with nothing to check.

What the check does not cover: a launch that was never recorded. The two
round states are counts of stored rows, so a count of zero reads as "no
round in flight" and "no round unresolved" although a round nobody recorded
would look the same. Every record that evaluated a round state says so in
`not_covered`.

The interlock is a software permissive that reports declared conflicts with
stored state; it is not a hazard control and must not be credited as one.
A pass is not a statement that the work is safe. A record that is missing,
stale or unreadable is "unknown", never "clear".

Apart from the loader, pure: no I/O, and no value is logged.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

import yaml

STATES = ("emitting", "launcher_raised", "round_in_flight", "round_unresolved")

REASON_INTERLOCK_CONFLICT = "interlock_conflict"
REASON_INTERLOCK_STATE_UNKNOWN = "interlock_state_unknown"
REASON_INTERLOCK_NO_RULE = "interlock_no_rule"
REPORTING = "reporting"

NOT_READ_DETAIL = "interlock_state_unknown: the asset's state was not read"

_TELEMETRY = "telemetry_latest_state"
_LAUNCH_SRC = "effector_launch.terminal_state"
_MUNITION_SRC = "munition_track.terminal_state"

ROUND_STATES = ("round_in_flight", "round_unresolved")
GAP_UNRECORDED_LAUNCH = "unrecorded_launch"
GAP_UNRECORDED_LAUNCH_MEANS = (
    "a launch that was never recorded cannot be seen: a count of zero stored rows "
    "reads as no round, and is not evidence that none was launched")


@dataclass(frozen=True)
class Rule:
    task_ref: str
    refuse_while: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.task_ref, str) or not self.task_ref:
            raise ValueError("Rule.task_ref must be a non-empty string")
        if not isinstance(self.refuse_while, (tuple, list)) or not self.refuse_while:
            raise ValueError("Rule.refuse_while must name at least one state")
        seen: set[str] = set()
        for name in self.refuse_while:
            if name not in STATES:
                raise ValueError(f"Rule.refuse_while names an unknown state {name!r}")
            if name in seen:
                raise ValueError(f"Rule.refuse_while repeats state {name!r}")
            seen.add(name)


@dataclass(frozen=True)
class AssetState:
    platform_variant: str | None
    reporting_status: str | None
    emitting: bool | None
    emitting_at: datetime | None
    launcher_raised: bool | None
    launcher_raised_at: datetime | None
    launches_in_flight: int
    launches_in_flight_at: datetime | None
    munitions_in_flight: int
    munitions_in_flight_at: datetime | None
    launches_unresolved: int
    launches_unresolved_at: datetime | None


@dataclass(frozen=True)
class InterlockResult:
    reason: str | None
    detail: str
    record: dict


def _fmt(when: datetime | None) -> str | None:
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _valid_task_refs(task_refs: object) -> list[str] | None:
    if (isinstance(task_refs, list) and task_refs
            and all(isinstance(t, str) and t for t in task_refs)):
        return list(task_refs)
    return None


def _record(
    asset_id: str | None, state: AssetState | None, now: datetime, *,
    unknown_because: str | None, task_refs: list[str],
    unmatched: list[str] | None = None, checked: list[dict] | None = None,
) -> dict:
    rounds = [c["state"] for c in checked or [] if c["state"] in ROUND_STATES]
    not_covered = [{"gap": GAP_UNRECORDED_LAUNCH, "states": rounds,
                    "means": GAP_UNRECORDED_LAUNCH_MEANS}] if rounds else []
    return {
        "asset_id": asset_id,
        "variant": (state.platform_variant or None) if state is not None else None,
        "reporting_status": (state.reporting_status or None) if state is not None else None,
        "read_at": _fmt(now),
        "unknown_because": unknown_because,
        "task_refs": task_refs,
        "unmatched_task_refs": unmatched or [],
        "checked_states": checked or [],
        "not_covered": not_covered,
    }


def not_read_record(asset_id: object, now: datetime) -> dict:
    """The record for a caller that never read the asset's state."""
    ident = asset_id if isinstance(asset_id, str) and asset_id else None
    return _record(ident, None, now, unknown_because="not_read", task_refs=[])


def _telemetry_state(name: str, value: bool | None, at: datetime | None) -> dict:
    entry: dict[str, Any] = {
        "state": name, "value": value, "source": f"{_TELEMETRY}.{name}",
        "observed_at": _fmt(at), "result": "clear", "why": None,
    }
    # A stored safety state never expires, so it is shown only with its
    # stored time. A value with no time beside it is not shown, true or
    # false: it reads as not reported, and the record keeps no value.
    if value is None:
        entry["result"] = "unknown"
        entry["why"] = "never observed"
    elif at is None:
        entry["value"] = None
        entry["result"] = "unknown"
        entry["why"] = "stored with no time, value not shown"
    elif value is True:
        entry["result"] = "conflict"
    return entry


def _round_state(name: str, state: AssetState, now: datetime) -> dict:
    if name == "round_in_flight":
        counts = [(state.launches_in_flight, state.launches_in_flight_at, _LAUNCH_SRC),
                  (state.munitions_in_flight, state.munitions_in_flight_at, _MUNITION_SRC)]
    else:
        counts = [(state.launches_unresolved, state.launches_unresolved_at, _LAUNCH_SRC)]
    open_ = [c for c in counts if _count_ok(c[0]) and c[0] > 0]
    if name == "round_in_flight":
        used = open_ if len(open_) == 1 else counts
        source = " and ".join(c[2] for c in used)
    else:
        source = _LAUNCH_SRC
    entry: dict[str, Any] = {
        "state": name, "value": None, "source": source,
        "observed_at": None, "result": "unknown", "why": "count unreadable",
    }
    if not open_ and any(not _count_ok(c[0]) for c in counts):
        return entry
    if open_:
        times = [c[1] for c in open_ if c[1] is not None]
        entry.update(
            value=True, result="conflict", why=None,
            observed_at=_fmt(max(times, key=_as_utc)) if times else None)
    else:
        entry.update(value=False, result="clear", why=None, observed_at=_fmt(now))
    return entry


def _count_ok(n: object) -> bool:
    return isinstance(n, int) and not isinstance(n, bool) and n >= 0


def _as_utc(when: datetime) -> datetime:
    return when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when


def _evaluate(name: str, state: AssetState, now: datetime) -> dict:
    if name == "emitting":
        return _telemetry_state(name, state.emitting, state.emitting_at)
    if name == "launcher_raised":
        return _telemetry_state(name, state.launcher_raised, state.launcher_raised_at)
    return _round_state(name, state, now)


def _age(at: datetime, now: datetime) -> str:
    seconds = int((_as_utc(now) - _as_utc(at)).total_seconds())
    if seconds < 0:
        return f"{-seconds} s after the read"
    return f"{seconds} s before the read"


def _stale_clause(name: str, value: bool | None, at: datetime | None, now: datetime) -> str:
    """One stored telemetry state of a stale record, with its stored time
    and its age at the read. A value with no time beside it is not shown."""
    if value is None:
        return f"{name} never observed"
    if at is None:
        return f"{name} stored with no time, value not shown"
    shown = "true" if value is True else "false"
    return f"{name}={shown} (observed {_fmt(at)}, {_age(at, now)})"


def _unknown(because: str, detail: str, asset_id: str | None,
             state: AssetState | None, task_refs: list[str], now: datetime) -> InterlockResult:
    return InterlockResult(
        REASON_INTERLOCK_STATE_UNKNOWN, detail,
        _record(asset_id, state, now, unknown_because=because, task_refs=task_refs))


def check(
    rules: Mapping[str, Sequence[Rule]], state: AssetState | None,
    asset_id: object, task_refs: object, *, now: datetime,
) -> InterlockResult:
    """Compare the asset's stored state with the variant's rules for the
    artifact's declared task classes. See the module doc: a pass is not a
    statement that the work is safe."""
    ident = asset_id if isinstance(asset_id, str) and asset_id else None
    refs = _valid_task_refs(task_refs)
    good_refs = refs or []

    if ident is None:
        return _unknown("no_asset", "interlock_state_unknown: the artifact names no asset",
                        None, state, good_refs, now)
    if refs is None:
        return _unknown(
            "no_task_refs", "interlock_state_unknown: the artifact declares no task class",
            ident, state, [], now)
    if state is None:
        return _unknown(
            "never_observed",
            "interlock_state_unknown: the asset was never observed "
            "(no telemetry_latest_state row)", ident, state, refs, now)
    if state.reporting_status != REPORTING:
        shown = state.reporting_status if state.reporting_status is not None else "null"
        stored = "; ".join((
            _stale_clause("emitting", state.emitting, state.emitting_at, now),
            _stale_clause("launcher_raised", state.launcher_raised,
                          state.launcher_raised_at, now)))
        return _unknown(
            "stale",
            "interlock_state_unknown: the stored record is stale "
            f"(telemetry_latest_state.reporting_status={shown}); "
            f"stored values, not used: {stored}", ident, state, refs, now)
    variant = state.platform_variant
    if not variant:
        return _unknown(
            "variant_not_recorded",
            "interlock_state_unknown: the asset's variant is not recorded",
            ident, state, refs, now)
    variant_rules = rules.get(variant) if variant in rules else None
    if not variant_rules:
        return _unknown(
            "no_rules", f"interlock_state_unknown: no rules for variant {variant}",
            ident, state, refs, now)

    to_check: set[str] = set()
    unmatched: list[str] = []
    for ref in refs:
        matched = [r for r in variant_rules if r.task_ref == ref]
        if not matched:
            unmatched.append(ref)
        for rule in matched:
            to_check.update(rule.refuse_while)

    checked = [_evaluate(name, state, now) for name in STATES if name in to_check]
    record = _record(ident, state, now, unknown_because=None, task_refs=refs,
                     unmatched=unmatched, checked=checked)
    conflicts = [c for c in checked if c["result"] == "conflict"]
    unknowns = [c for c in checked if c["result"] == "unknown"]
    conflict_clauses = "; ".join(
        f"{c['state']}=true ({c['source']}, observed {c['observed_at'] or 'time unknown'})"
        for c in conflicts)
    unknown_names = ", ".join(f"{u['state']} ({u['why']})" for u in unknowns)

    if unmatched:
        # The detail gives counts only: the class names are the artifact's own
        # text and are in the record's `unmatched_task_refs`.
        detail = (
            f"{REASON_INTERLOCK_NO_RULE}: variant {variant} has no rule for "
            f"{len(unmatched)} of the {len(refs)} declared task classes "
            "(named in unmatched_task_refs); a release is refused unless every "
            "declared task class has a rule")
        if conflicts:
            detail += f"; on the classes with a rule: {conflict_clauses}"
        if unknowns:
            detail += f"; unknown: {unknown_names}"
        return InterlockResult(REASON_INTERLOCK_NO_RULE, detail, record)

    if conflicts:
        detail = f"{REASON_INTERLOCK_CONFLICT}: {conflict_clauses}"
        if unknowns:
            detail += f"; unknown: {unknown_names}"
        return InterlockResult(REASON_INTERLOCK_CONFLICT, detail, record)
    if unknowns:
        clauses = "; ".join(f"{u['state']} ({u['why']}; {u['source']})" for u in unknowns)
        return InterlockResult(
            REASON_INTERLOCK_STATE_UNKNOWN,
            f"{REASON_INTERLOCK_STATE_UNKNOWN}: {clauses}", record)
    return InterlockResult(
        None, f"no declared conflict at {_fmt(now)}; not a statement that the work is safe",
        record)


# ---------------------------------------------------------------------------
# The rule loader. One file per variant, `<variant>.yaml`, in a folder named
# by the deployment. No error message carries a value read from a file.
#
# For whoever keeps the folder:
#
#   - The folder is read once, when the intake starts. All files load or the
#     intake does not start.
#   - Every visible name in it must be a rule file, `<variant>.yaml`, whose
#     `variant` equals the file's name. One stray visible file or folder (a
#     note, an editor's backup, a copy named `variant-a.yaml.bak`) stops the
#     start. Names that begin with a dot are skipped.
#   - A task class may be written once per variant. A second rule for the same
#     `task_ref` in one file is refused, not joined to the first.
#   - Check the folder before a start, with the intake's own image and from the
#     folder this module is in:
#
#         python interlock.py <folder>
#
#     It reads the folder exactly as the start does, changes nothing, prints
#     one line, and exits 0 when the start would load the folder and 1 when
#     the start would stop, naming the file and what is wrong with it.

VARIANT_NAME = re.compile(r"^[A-Za-z0-9][-._A-Za-z0-9]*$")


class RulesError(ValueError):
    """A rule folder or file that cannot be used. The message names the file and the shape of what
    is wrong, never a value read from the file."""


class _KeyRepeats(Exception):
    pass


class _MergeKey(Exception):
    pass


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses a repeated key and a merge key."""

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            seen: set = set()
            for key_node, _value_node in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    raise _MergeKey()
                key = self.construct_object(key_node, deep=True)
                try:
                    hash(key)
                except TypeError:
                    continue  # the base class refuses it
                if key in seen:
                    raise _KeyRepeats()
                seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _type(x: object) -> str:
    return type(x).__name__


def _parse_rule(name: str, i: int, raw: object) -> Rule:
    where = f"{name}: rule {i}: "
    if not isinstance(raw, dict):
        raise RulesError(f"{where}is a {_type(raw)}, not a mapping")
    if "task_ref" not in raw:
        raise RulesError(f"{where}'task_ref' is missing")
    if "refuse_while" not in raw:
        raise RulesError(f"{where}'refuse_while' is missing")
    if len(raw) > 2:
        raise RulesError(f"{where}{len(raw) - 2} unexpected key(s)")
    task_ref = raw["task_ref"]
    if not isinstance(task_ref, str) or not task_ref:
        raise RulesError(f"{where}'task_ref' is not a non-empty string")
    if not task_ref.strip():
        # The chart refuses the same at render; a folder mounted another way
        # gets the same answer here.
        raise RulesError(f"{where}'task_ref' is whitespace only")
    states = raw["refuse_while"]
    if not isinstance(states, list) or not states:
        raise RulesError(f"{where}'refuse_while' is not a non-empty list")
    seen: set[str] = set()
    for j, item in enumerate(states):
        if not isinstance(item, str) or item not in STATES:
            raise RulesError(
                f"{where}refuse_while[{j}] is not one of {', '.join(STATES)}")
        if item in seen:
            raise RulesError(f"{where}refuse_while[{j}] repeats an earlier entry")
        seen.add(item)
    try:
        return Rule(task_ref, tuple(states))
    except ValueError:
        raise RulesError(f"{name}: rule {i}: is not a valid rule") from None


def _load_file(directory: str | os.PathLike, name: str) -> tuple[str, tuple[Rule, ...]]:
    stem = name[: -len(".yaml")]
    try:
        with open(os.path.join(directory, name), "rb") as fh:
            data = fh.read()
    except OSError as exc:
        raise RulesError(f"{name}: cannot be read ({type(exc).__name__})") from None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise RulesError(f"{name}: is not UTF-8") from None
    try:
        doc = yaml.load(text, Loader=_StrictLoader)  # noqa: S506 — a SafeLoader subclass
    except _KeyRepeats:
        raise RulesError(f"{name}: a key repeats in a mapping") from None
    except _MergeKey:
        raise RulesError(f"{name}: merge keys are not allowed") from None
    except yaml.YAMLError:
        raise RulesError(f"{name}: is not valid YAML") from None
    if not isinstance(doc, dict):
        raise RulesError(f"{name}: the document is a {_type(doc)}, not a mapping")
    for key in ("variant", "rules"):
        if key not in doc:
            raise RulesError(f"{name}: '{key}' is missing")
    if len(doc) > 2:
        raise RulesError(f"{name}: {len(doc) - 2} unexpected top-level key(s)")
    variant = doc["variant"]
    if not isinstance(variant, str):
        raise RulesError(f"{name}: 'variant' is a {_type(variant)}, not a string")
    if variant != stem:
        raise RulesError(f"{name}: 'variant' does not match the file name")
    rules = doc["rules"]
    if not isinstance(rules, list):
        raise RulesError(f"{name}: 'rules' is a {_type(rules)}, not a list")
    parsed = tuple(_parse_rule(name, i, raw) for i, raw in enumerate(rules))
    first: dict[str, int] = {}
    for i, rule in enumerate(parsed):
        if rule.task_ref in first:
            raise RulesError(
                f"{name}: rule {i}: 'task_ref' repeats rule {first[rule.task_ref]}'s")
        first[rule.task_ref] = i
    return stem, parsed


def load_rules(directory: str | os.PathLike) -> dict[str, tuple[Rule, ...]]:
    """Read every `<variant>.yaml` in the folder. All files load or none do. A folder that
    holds no rule file is refused: a folder was named, so rules were meant to be in it."""
    if not os.path.isdir(directory):
        raise RulesError("interlock rules folder is not a directory")
    try:
        names = sorted(os.listdir(directory))
    except OSError as exc:
        raise RulesError(
            f"interlock rules folder cannot be listed ({type(exc).__name__})") from None
    loaded: dict[str, tuple[Rule, ...]] = {}
    for name in names:
        if name.startswith("."):
            continue
        if (os.path.isdir(os.path.join(directory, name)) or not name.endswith(".yaml")
                or not VARIANT_NAME.match(name[: -len(".yaml")])):
            raise RulesError(f"{name}: not a rule file (expected <variant>.yaml)")
        variant, rules = _load_file(directory, name)
        loaded[variant] = rules
    if not loaded:
        raise RulesError(
            f"interlock rules folder {os.fspath(directory)} holds no rule file "
            "(expected <variant>.yaml)")
    return loaded


def rules_from_env(value: str | None) -> dict[str, tuple[Rule, ...]]:
    """`None` or an empty value means no rules; anything else is a folder."""
    if value is None or value == "":
        return {}
    return load_rules(value)


CHECK_USAGE = "usage: python interlock.py <folder>"


def check_folder(argv: Sequence[str]) -> tuple[int, str]:
    """The folder check an operator runs before a start: the exit status and the one line to
    print. It calls the loader the start calls and nothing else."""
    if len(argv) != 1 or not argv[0]:
        return 2, CHECK_USAGE
    try:
        rules = load_rules(argv[0])
    except RulesError as exc:
        return 1, f"interlock rules refused: {exc}"
    return 0, (f"interlock rules ok: {len(rules)} variant(s), "
               f"{sum(len(v) for v in rules.values())} rule(s)")


if __name__ == "__main__":
    import sys
    _status, _line = check_folder(sys.argv[1:])
    print(_line)
    raise SystemExit(_status)
