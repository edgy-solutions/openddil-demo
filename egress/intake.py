"""intake.py — generic artifact intake (ADR-0046 v2 §5, §6).

A destination with intake returns artifacts of a declared kind; this
process polls them. Every artifact is decided against ONE rule, in this
exact order:

  1. `schema_invalid` if the artifact fails its own kind's schema.
  2. unchanged-by-hash skip: the same (kind, key) with the same
     `body_sha256` already in `intake_records` is not re-decided and
     nothing is re-logged or re-published — only a CHANGED body is a
     revision. The skip does NOT apply to a provisional refusal (step 3):
     that one is re-decided every poll regardless of hash, until it
     resolves.
  3. the record it answers must be known (`answered_record_unknown`), or
     not yet decidable if this process has not caught up with the answers
     topic yet (deferred, not refused, retried next poll). Once caught
     up, an unknown answered record is refused, but that refusal is
     *provisional*: stored and logged like any refusal, yet re-decided
     every poll — through this same step and on through steps 4-7 — until
     the record arrives or `answers.provisional_timeout_s` passes, at
     which point it becomes final. A stored row with no `provisional` key
     counts as provisional, so a refusal already on disk before this rule
     existed still resolves by this same path (ADR-0046 v2 §5, amendment
     2026-10-05);
  4. its label must equal that answered record's label (`label_mismatch`);
  5. every approver subject must resolve and be entitled to the label, by
     the SAME predicate the read path applies (`approver_unresolved`,
     `approver_unentitled`, `approvers_missing`);
  6. `on_behalf_of`, when configured and present, is trusted only from a
     source destination whose own gate answer carries
     `trust_on_behalf_of: true`, and is then resolved and entitled exactly
     like an approver (`on_behalf_of_untrusted`, plus the approver
     reasons);
  7. otherwise admit.

After step 6 and before the admit, an entry that carries an `interlock`
block (and only such an entry) also has the asset's stored state compared
with per-variant rules (`interlock.py`, ADR-0052 section 2; the rule files
are read at startup from the folder named by
`OPENDDIL_EGRESS_INTERLOCKS_DIR`, and a folder that is named but holds no
rule file stops the start): a declared
conflict is refused `interlock_conflict`, a state that cannot be read is
refused `interlock_state_unknown`, and a declared task class with no rule on
the asset's variant is refused `interlock_no_rule`. There is no generic
deny: an entry without the block is decided exactly as before. An admit is
not a statement that the work is safe.

The asset's state is read only for an artifact that has passed steps 1 to 6,
so an artifact those steps refuse never reads the database. A read that
fails is not a decision: nothing is stored and nothing is admitted, the
artifact is counted `not_yet_checked`, and the next poll tries it again.

NO CODE NAMES A SPECIFIC DESTINATION, KIND, FIELD OR ENDPOINT. Every one of
those comes from `OPENDDIL_EGRESS_INTAKE_CONFIG` and from a kind's own
`x-openddil` declarations block (`kinds.py`) — the same discipline
`assembler.py` and `routes.py` already follow, for the same reason: a
second place that knows a destination's name is a second place that can
drift from the first.

PURE DECISION, INJECTED I/O. `decide_artifact` below takes an already-
fetched artifact, an already-looked-up `existing_sha256`, an in-memory
`AnsweredMap`, and a `gate_for` callable in place of a live PDP call — the
same injection seam `assembler.handle_cm_state_message` gives `read_asset`
and `produce`, and `routes.run_once` gives the consumer/producer/PDP.
`run_poll` is the one layer up: one HTTP fetch, one artifact loop, one
store, one producer — still entirely injectable, still with no Kafka,
Postgres or urllib import of its own. Everything below the "process
wiring" banner is the real runner and is not exercised by the unit tests,
the same split `assembler.py` and `main.py` use.

`AuthzUnavailable` IS NOT A REFUSAL. An artifact whose approver or
on_behalf_of lookup hits a PDP outage gets no decision and no store write
at all — `gate.py`'s own rule, repeated here rather than reinvented.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import signal as signal_module
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

import delivery
import pointer
from client_credentials import ClientCredentials, parse_auth
from gate import (
    AuthzUnavailable, EgressGate, Label, ask_topaz, extract_label_at,
    load_registry_versions, new_decision_id,
)
from startup import require_columns, require_tables, require_topics, store_dsn_from_env
from interlock import (
    NOT_READ_DETAIL, REASON_INTERLOCK_CONFLICT, REASON_INTERLOCK_NO_RULE,  # noqa: F401
    REASON_INTERLOCK_STATE_UNKNOWN,  # noqa: F401
    AssetState, Rule, RulesError, check as interlock_check, not_read_record,
    rules_from_env,
)
from kinds import Declarations

log = logging.getLogger("egress.intake")


# --- reasons ------------------------------------------------------------
# Distinct operational events, same discipline as gate.py's REASON_* — see
# its module docstring on why a refusal without a reason is just a drop
# with better manners.

REASON_SCHEMA_INVALID = "schema_invalid"
REASON_LABEL_MISMATCH = "label_mismatch"
REASON_ANSWERED_RECORD_UNKNOWN = "answered_record_unknown"
REASON_APPROVERS_MISSING = "approvers_missing"
REASON_APPROVER_UNRESOLVED = "approver_unresolved"
REASON_APPROVER_UNENTITLED = "approver_unentitled"
REASON_ON_BEHALF_OF_UNTRUSTED = "on_behalf_of_untrusted"
# REASON_INTERLOCK_CONFLICT, REASON_INTERLOCK_STATE_UNKNOWN and
# REASON_INTERLOCK_NO_RULE (imported above from interlock.py) sit beside
# these, so every reason is found here.
ADMIT = "admit"

# What `decide_artifact` returns besides an actual decision — neither is
# loggable or storable, and both mean "try this artifact again next poll".
DECIDED = "decided"
SKIPPED_UNCHANGED = "skipped_unchanged"
DEFERRED = "deferred"
# Steps 1 to 6 have passed and the release interlock needs the asset's stored
# state: the caller reads it and calls the outcome's `resume`. Not a decision.
STATE_WANTED = "state_wanted"

# Counter names for an artifact whose state read failed. It is not decided,
# not stored and not admitted; the words in the log line are "not yet checked".
NOT_YET_CHECKED = "not_yet_checked"
NOT_YET_CHECKED_LAST_POLL = "not_yet_checked_last_poll"


def canonical_sha256(obj: Any) -> str:
    """SHA-256 over the canonical JSON encoding (sorted keys, compact) —
    the same two choices (`sort_keys=True`, `separators=(",", ":")`) every
    other content hash in this codebase makes, so two processes hashing the
    same artifact always agree."""
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# --- configuration --------------------------------------------------------

CASE_ID_PLACEHOLDER = "{case_id}"


class IntakeConfigError(ValueError):
    """The intake config file failed to load. The message names the
    entry — the same convention `AssemblerConfigError`/`RouteError` use."""


@dataclass(frozen=True)
class PollSpec:
    """Exactly one of `url` (one list URL per poll) or `case_url_template`
    (one GET per open case per poll) is set; config validation enforces it.

    Per-case mode: `case_url_template` contains `{case_id}`;
    `cases_from_route` names the egress route whose delivered ledger rows
    are the open cases; cases first recorded longer than `case_window_s`
    ago are not polled; at most `max_cases_per_tick` are fetched per tick.
    In that mode each 200 body IS one artifact (`items_pointer` "" )."""

    url: str | None
    interval_s: float
    items_pointer: str  # "" = the response body itself is the list
    auth: ClientCredentials | None = None
    case_url_template: str | None = None
    cases_from_route: str | None = None
    case_window_s: float = 86400.0
    max_cases_per_tick: int = 50


@dataclass(frozen=True)
class AnswersSpec:
    topic: str
    kind: str
    ref_pointer: str  # in the artifact: which answered record it answers
    id_pointer: str   # in the answered record: its own id
    # How long a refusal for an unknown answered record stays provisional
    # before becoming final — see `decide_artifact`'s step 3. Defaulted here
    # (not just at config-parse time) so a caller that builds an
    # `AnswersSpec` directly, as every existing test does, keeps today's
    # 900s without having to name the field.
    provisional_timeout_s: int = 900


@dataclass(frozen=True)
class ApproversSpec:
    array_pointer: str
    subject_field: str


@dataclass(frozen=True)
class InterlockSpec:
    asset_pointer: str       # in the artifact: the asset the work would run on
    task_refs_pointer: str   # in the artifact: the declared task classes


@dataclass(frozen=True)
class IntakeEntry:
    name: str
    source_destination: str
    kind: str
    poll: PollSpec
    answers: AnswersSpec
    approvers: ApproversSpec
    onward_topic: str
    on_behalf_of_pointer: str | None = None
    interlock: InterlockSpec | None = None


def _entry_label(entry: object, index: int) -> str:
    if isinstance(entry, Mapping) and entry.get("name") is not None:
        return repr(entry["name"])
    return f"entry #{index}"


def _load_config_document(path: str | os.PathLike) -> Any:
    """JSON or YAML, by file extension — the assembler's own config is
    JSON-only (`load_assembler_config`'s `json.loads`); this loader is
    intake's own, since the spec asks this one entry point to take either.
    A `.yaml`/`.yml` path with PyYAML not installed is a config error
    naming the reason, not a confusing JSON parse failure on YAML text."""
    text = Path(path).read_text(encoding="utf-8")
    suffix = Path(path).suffix.lower()
    if suffix in (".yaml", ".yml"):
        try:
            import yaml  # noqa: PLC0415
        except ImportError as exc:
            raise IntakeConfigError(
                f"{path}: a .yaml/.yml config requires PyYAML, which is not installed"
            ) from exc
        return yaml.safe_load(text)
    return json.loads(text)


def load_intake_config(
    path: str | os.PathLike,
    declarations: Mapping[str, Declarations],
) -> list[IntakeEntry]:
    """Load `OPENDDIL_EGRESS_INTAKE_CONFIG`. A bad file raises
    `IntakeConfigError` naming the entry — the caller (`_main_async`) turns
    that into exit code 2 rather than starting with an entry it cannot
    run, exactly as `load_assembler_config` does for the assembler."""
    raw = _load_config_document(path)
    if not isinstance(raw, list):
        raise IntakeConfigError(f"{path}: must be a JSON or YAML list of entries")

    seen: set[str] = set()
    entries: list[IntakeEntry] = []
    for index, entry in enumerate(raw):
        label = _entry_label(entry, index)
        if not isinstance(entry, Mapping):
            raise IntakeConfigError(f"{label}: entry must be an object")

        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise IntakeConfigError(f"{label}: 'name' must be a non-empty string")
        if name in seen:
            raise IntakeConfigError(f"{label}: duplicate name")
        seen.add(name)

        source_destination = entry.get("source_destination")
        if not isinstance(source_destination, str) or not source_destination:
            raise IntakeConfigError(f"{label}: 'source_destination' must be a non-empty string")

        kind = entry.get("kind")
        decl = declarations.get(kind) if isinstance(kind, str) else None
        if decl is None:
            raise IntakeConfigError(f"{label}: kind {kind!r} is not declared")
        if not decl.owning_tier:
            raise IntakeConfigError(
                f"{label}: kind {kind!r} does not declare x-openddil.owning_tier")

        poll_raw = entry.get("poll")
        if not isinstance(poll_raw, Mapping):
            raise IntakeConfigError(f"{label}: 'poll' must be an object")
        url = poll_raw.get("url")
        case_url_template = poll_raw.get("case_url_template")
        if url is not None and case_url_template is not None:
            raise IntakeConfigError(
                f"{label}: set exactly one of 'poll.url' and 'poll.case_url_template', not both")
        if url is None and case_url_template is None:
            raise IntakeConfigError(
                f"{label}: set one of 'poll.url' or 'poll.case_url_template'; neither is set")
        cases_from_route: str | None = None
        case_window_s = 86400.0
        max_cases_per_tick = 50
        if case_url_template is None:
            if not isinstance(url, str) or not url:
                raise IntakeConfigError(f"{label}: 'poll.url' must be a non-empty string")
        else:
            if not isinstance(case_url_template, str) or CASE_ID_PLACEHOLDER not in case_url_template:
                raise IntakeConfigError(
                    f"{label}: 'poll.case_url_template' must be a string containing "
                    f"{CASE_ID_PLACEHOLDER}")
            cases_from_route = poll_raw.get("cases_from_route")
            if not isinstance(cases_from_route, str) or not cases_from_route:
                raise IntakeConfigError(
                    f"{label}: 'poll.cases_from_route' must be a non-empty string "
                    "when 'poll.case_url_template' is set")
            case_window_s = poll_raw.get("case_window_s", 86400)
            if (not isinstance(case_window_s, (int, float)) or isinstance(case_window_s, bool)
                    or case_window_s <= 0):
                raise IntakeConfigError(f"{label}: 'poll.case_window_s' must be a positive number")
            case_window_s = float(case_window_s)
            max_cases_per_tick = poll_raw.get("max_cases_per_tick", 50)
            if (not isinstance(max_cases_per_tick, int) or isinstance(max_cases_per_tick, bool)
                    or max_cases_per_tick <= 0):
                raise IntakeConfigError(f"{label}: 'poll.max_cases_per_tick' must be an int > 0")
        interval_s = poll_raw.get("interval_s")
        if (not isinstance(interval_s, (int, float)) or isinstance(interval_s, bool)
                or interval_s <= 0):
            raise IntakeConfigError(f"{label}: 'poll.interval_s' must be a positive number")
        items_pointer = poll_raw.get("items_pointer")
        if not isinstance(items_pointer, str):
            raise IntakeConfigError(
                f"{label}: 'poll.items_pointer' must be a string ('' for the whole body)")
        try:
            poll_auth = parse_auth(poll_raw.get("auth"), f"{label}: poll")
        except ValueError as exc:
            raise IntakeConfigError(str(exc)) from exc

        answers_raw = entry.get("answers")
        if not isinstance(answers_raw, Mapping):
            raise IntakeConfigError(f"{label}: 'answers' must be an object")
        answers_topic = answers_raw.get("topic")
        if not isinstance(answers_topic, str) or not answers_topic:
            raise IntakeConfigError(f"{label}: 'answers.topic' must be a non-empty string")
        answers_kind = answers_raw.get("kind")
        answers_decl = declarations.get(answers_kind) if isinstance(answers_kind, str) else None
        if answers_decl is None:
            raise IntakeConfigError(f"{label}: answers.kind {answers_kind!r} is not declared")
        ref_pointer = answers_raw.get("ref_pointer")
        if not isinstance(ref_pointer, str) or not ref_pointer:
            raise IntakeConfigError(f"{label}: 'answers.ref_pointer' must be a non-empty string")
        id_pointer = answers_raw.get("id_pointer")
        if not isinstance(id_pointer, str) or not id_pointer:
            raise IntakeConfigError(f"{label}: 'answers.id_pointer' must be a non-empty string")
        provisional_timeout_s = answers_raw.get("provisional_timeout_s", 900)
        if (not isinstance(provisional_timeout_s, int)
                or isinstance(provisional_timeout_s, bool)
                or provisional_timeout_s <= 0):
            raise IntakeConfigError(
                f"{label}: 'answers.provisional_timeout_s' must be an int > 0")

        approvers_raw = entry.get("approvers")
        if not isinstance(approvers_raw, Mapping):
            raise IntakeConfigError(f"{label}: 'approvers' must be an object")
        array_pointer = approvers_raw.get("array_pointer")
        if not isinstance(array_pointer, str) or not array_pointer:
            raise IntakeConfigError(f"{label}: 'approvers.array_pointer' must be a non-empty string")
        subject_field = approvers_raw.get("subject_field")
        if not isinstance(subject_field, str) or not subject_field:
            raise IntakeConfigError(f"{label}: 'approvers.subject_field' must be a non-empty string")

        on_behalf_of_pointer = entry.get("on_behalf_of_pointer")
        if on_behalf_of_pointer is not None and (
                not isinstance(on_behalf_of_pointer, str) or not on_behalf_of_pointer):
            raise IntakeConfigError(
                f"{label}: 'on_behalf_of_pointer' must be a non-empty string when present")

        interlock_spec: InterlockSpec | None = None
        interlock_raw = entry.get("interlock")
        if interlock_raw is not None:
            if not isinstance(interlock_raw, Mapping):
                raise IntakeConfigError(f"{label}: 'interlock' must be an object")
            asset_pointer = interlock_raw.get("asset_pointer")
            if not isinstance(asset_pointer, str) or not asset_pointer:
                raise IntakeConfigError(
                    f"{label}: 'interlock.asset_pointer' must be a non-empty string")
            task_refs_pointer = interlock_raw.get("task_refs_pointer")
            if not isinstance(task_refs_pointer, str) or not task_refs_pointer:
                raise IntakeConfigError(
                    f"{label}: 'interlock.task_refs_pointer' must be a non-empty string")
            interlock_spec = InterlockSpec(
                asset_pointer=asset_pointer, task_refs_pointer=task_refs_pointer)

        onward_topic = entry.get("onward_topic")
        if not isinstance(onward_topic, str) or not onward_topic:
            raise IntakeConfigError(f"{label}: 'onward_topic' must be a non-empty string")

        entries.append(IntakeEntry(
            name=name, source_destination=source_destination, kind=kind,
            poll=PollSpec(url=url, interval_s=float(interval_s), items_pointer=items_pointer,
                          auth=poll_auth, case_url_template=case_url_template,
                          cases_from_route=cases_from_route, case_window_s=case_window_s,
                          max_cases_per_tick=max_cases_per_tick),
            answers=AnswersSpec(topic=answers_topic, kind=answers_kind,
                                 ref_pointer=ref_pointer, id_pointer=id_pointer,
                                 provisional_timeout_s=provisional_timeout_s),
            approvers=ApproversSpec(array_pointer=array_pointer, subject_field=subject_field),
            onward_topic=onward_topic, on_behalf_of_pointer=on_behalf_of_pointer,
            interlock=interlock_spec,
        ))
    return entries


# --- the answered map -------------------------------------------------------

class AnsweredMap:
    """`id -> Label` for one entry's answers topic, latest record wins.

    Fed by the process wiring's consumer drain, read by `decide_artifact` —
    deliberately this simple (two methods, one flag) so a test can
    construct one directly and `.put()` into it instead of needing a
    separate fake class."""

    def __init__(self) -> None:
        self._by_id: dict[str, Label] = {}
        self.caught_up = False

    def put(self, id_value: str, label: Label) -> None:
        self._by_id[id_value] = label

    def get(self, id_value: str) -> Label | None:
        return self._by_id.get(id_value)


# --- the decision ------------------------------------------------------------

@dataclass(frozen=True)
class IntakeDecision:
    """One decision about one artifact. Logged (`INTAKE_DECISION`) and
    stored (`intake_records.decision`) whatever the outcome — the same
    "nothing is dropped silently" rule `gate.Decision` follows."""

    decision_id: str
    allowed: bool
    reason: str
    key: str
    kind: str
    source_destination: str
    answered_id: str | None
    approvers: tuple[str, ...]
    on_behalf_of: str | None
    policy_version: str = "unknown"
    corpus_version: str = "unknown"
    # "probe" for the four reasons decided before any gate is asked
    # (`schema_invalid`, `answered_record_unknown`, `label_mismatch`,
    # `approvers_missing`) — citing the versions this process's own probe
    # last loaded (at start, refreshed by `refresh_versions`); "decision"
    # once a gate has actually answered (every other reason, admit included).
    # Never "unknown" — see `decide_artifact`.
    versions_from: str = "decision"
    detail: str = ""
    # A refusal for an unknown answered record that may still resolve once
    # the record arrives (see `decide_artifact`'s step 3 and `is_provisional`
    # below). False for every other reason, and for a final refusal of this
    # same reason once its timeout has passed.
    provisional: bool = False
    provisional_since: str | None = None  # ISO-8601 UTC
    # The interlock's record (ADR-0052), present only when the entry carries
    # an `interlock` block and the check ran.
    interlock: Mapping[str, Any] | None = None

    def as_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "decision_id": self.decision_id,
            "allowed": self.allowed,
            "reason": self.reason,
            "key": self.key,
            "kind": self.kind,
            "source_destination": self.source_destination,
            "answered_id": self.answered_id,
            "approvers": list(self.approvers),
            "on_behalf_of": self.on_behalf_of,
            "policy_version": self.policy_version,
            "corpus_version": self.corpus_version,
            "versions_from": self.versions_from,
            "detail": self.detail,
            "provisional": self.provisional,
            "provisional_since": self.provisional_since,
        }
        if self.interlock is not None:
            out["interlock"] = dict(self.interlock)
        return out


def is_provisional(decision: Mapping) -> bool:
    """True iff `decision` is a still-open provisional refusal for an
    unknown answered record. A stored row from before this rule existed has
    no `provisional` key at all — it counts as provisional too, so a
    refusal already sitting in `intake_records` resolves by the same path
    (`run_poll`'s re-decide branch) instead of being stuck final forever."""
    return (decision.get("reason") == REASON_ANSWERED_RECORD_UNKNOWN
            and decision.get("provisional") is not False)


@dataclass(frozen=True)
class Outcome:
    """What `decide_artifact` returns. `status` is one of `DECIDED` (a real
    `decision` is attached, `label`/`owning_tier` are set for the store),
    `SKIPPED_UNCHANGED` or `DEFERRED` (neither logs nor stores anything —
    the caller just moves on), or `STATE_WANTED` (`asset_id` names the asset
    whose stored state the caller reads, and `resume(state)` finishes the
    decision without asking any gate again)."""

    status: str
    key: str
    body_sha256: str | None = None
    label: Label | None = None
    owning_tier: str | None = None
    decision: IntakeDecision | None = None
    asset_id: str | None = None
    resume: "Callable[[AssetState | None], Outcome] | None" = None


def decide_artifact(
    entry: IntakeEntry,
    decl: Declarations,
    validator: Callable[[Mapping[str, Any]], str | None],
    artifact: Mapping[str, Any],
    *,
    existing_sha256: str | None,
    answered: AnsweredMap,
    gate_for: Callable[[str], EgressGate],
    startup_versions: Mapping[str, str] | None = None,
    now: datetime | None = None,
    provisional_since: datetime | None = None,
    interlock_rules: Mapping[str, Sequence[Rule]] | None = None,
    asset_state: "AssetState | None" = None,
    asset_state_read: bool = False,
    state_on_request: bool = False,
) -> Outcome:
    """Decide one artifact, per the governing text's seven steps.

    After step 6 an entry with an `interlock` block also runs the release
    interlock (`interlock.check`) against `interlock_rules` and `asset_state`;
    `asset_state_read=False` there means the caller never read the state and
    is refused `interlock_state_unknown`. An entry without the block is
    unchanged: there is no generic deny. An admit is not a statement that the
    work is safe.

    With `state_on_request=True` the caller has not read the state and will
    read it only if asked: once steps 1 to 6 have passed, an artifact that
    names an asset comes back `STATE_WANTED` with the asset's id and a
    `resume`. Nothing is decided until `resume` is called with what was read.

    `gate_for` stands in for `EgressGate.for_destination` — it may raise
    `AuthzUnavailable`, which this function deliberately does NOT catch:
    that is "no decision at all", and the caller (`run_poll`) is the one
    place that turns it into "store nothing, retry next poll" without
    confusing it for a refusal.

    `startup_versions` is the versions from this process's own probe
    (`{"policy_version": ..., "corpus_version": ...}`: loaded at start and
    refreshed by `refresh_versions`, hence `versions_from="probe"`) — cited by a
    decision made before any gate in this call is asked (`schema_invalid`,
    `answered_record_unknown`, `label_mismatch`, `approvers_missing`).
    Omitted (as every existing caller before this parameter existed still
    does) falls back to the literal "unknown" default, unchanged.

    `now`/`provisional_since` govern step 3's provisional-refusal rule (see
    the module docstring). `now=None` keeps the pre-existing behaviour
    exactly: a plain, non-provisional refusal when the answered record is
    unknown. With `now` given, `provisional_since or now` is the moment the
    refusal has been standing since; still within
    `entry.answers.provisional_timeout_s` of it, the refusal is
    provisional, otherwise it is final.
    """
    raw_key = pointer.get(artifact, decl.key, default=None)
    key = raw_key if isinstance(raw_key, str) and raw_key else ""
    body_sha256 = canonical_sha256(artifact)

    if existing_sha256 is not None and existing_sha256 == body_sha256:
        return Outcome(status=SKIPPED_UNCHANGED, key=key, body_sha256=body_sha256)

    label = extract_label_at(artifact, decl.label)
    owning_tier: str | None = None
    if decl.owning_tier:
        raw_tier = pointer.get(artifact, decl.owning_tier, default=None)
        owning_tier = raw_tier if isinstance(raw_tier, str) and raw_tier else None

    versions = {
        "policy_version": (startup_versions or {}).get("policy_version", "unknown"),
        "corpus_version": (startup_versions or {}).get("corpus_version", "unknown"),
        "versions_from": "probe",
    }

    def _note_versions(g: EgressGate) -> None:
        versions["policy_version"] = g.policy_version
        versions["corpus_version"] = g.corpus_version
        versions["versions_from"] = "decision"

    def _decided(
        allowed: bool, reason: str, *, detail: str = "",
        answered_id: str | None = None, approvers: tuple[str, ...] = (),
        on_behalf_of: str | None = None,
        provisional: bool = False, provisional_since_iso: str | None = None,
        interlock: Mapping[str, Any] | None = None,
    ) -> Outcome:
        decision = IntakeDecision(
            decision_id=new_decision_id(), allowed=allowed, reason=reason,
            key=key, kind=entry.kind, source_destination=entry.source_destination,
            answered_id=answered_id, approvers=approvers, on_behalf_of=on_behalf_of,
            policy_version=versions["policy_version"], corpus_version=versions["corpus_version"],
            versions_from=versions["versions_from"],
            detail=detail, provisional=provisional, provisional_since=provisional_since_iso,
            interlock=interlock,
        )
        return Outcome(
            status=DECIDED, key=key, body_sha256=body_sha256, label=label,
            owning_tier=owning_tier, decision=decision,
        )

    # Step 1 — schema.
    schema_error = validator(artifact)
    if schema_error is not None:
        return _decided(False, REASON_SCHEMA_INVALID, detail=schema_error[:300])

    # Step 3 — the record this artifact answers.
    raw_ref = pointer.get(artifact, entry.answers.ref_pointer, default=None)
    answered_id = raw_ref if isinstance(raw_ref, str) and raw_ref else None
    answered_label = answered.get(answered_id) if answered_id is not None else None
    if answered_label is None:
        if not answered.caught_up:
            return Outcome(status=DEFERRED, key=key, body_sha256=body_sha256)
        if now is None:
            # Back-compat: no `now` means no provisional tracking at all —
            # today's plain refusal, unchanged.
            return _decided(
                False, REASON_ANSWERED_RECORD_UNKNOWN, answered_id=answered_id,
                detail=f"no answered record for id {answered_id!r}",
            )
        since = provisional_since or now
        timeout = timedelta(seconds=entry.answers.provisional_timeout_s)
        if now - since < timeout:
            return _decided(
                False, REASON_ANSWERED_RECORD_UNKNOWN, answered_id=answered_id,
                detail=(
                    f"no answered record for id {answered_id!r}; "
                    f"provisional until {(since + timeout).isoformat()}"
                ),
                provisional=True, provisional_since_iso=since.isoformat(),
            )
        return _decided(
            False, REASON_ANSWERED_RECORD_UNKNOWN, answered_id=answered_id,
            detail=(
                f"no answered record for id {answered_id!r} after "
                f"{entry.answers.provisional_timeout_s}s; final"
            ),
            provisional=False, provisional_since_iso=since.isoformat(),
        )

    # Approver subjects, extracted here (ahead of steps 4-5 that use them) so
    # a `label_mismatch` refusal below can list them as found, same as every
    # later reason does — it resolves none of them, it just names them.
    raw_approvers = pointer.get(artifact, entry.approvers.array_pointer, default=[])
    subjects: list[str] = []
    if isinstance(raw_approvers, list):
        for item in raw_approvers:
            if isinstance(item, Mapping):
                subject = item.get(entry.approvers.subject_field)
                if isinstance(subject, str) and subject:
                    subjects.append(subject)

    # Step 4 — label equality.
    if (label.originator_nation != answered_label.originator_nation
            or sorted(label.releasable_to) != sorted(answered_label.releasable_to)):
        return _decided(
            False, REASON_LABEL_MISMATCH, answered_id=answered_id,
            approvers=tuple(subjects),
            detail="artifact label does not match the answered record's label",
        )

    # Step 5 — approvers.
    if not subjects:
        return _decided(
            False, REASON_APPROVERS_MISSING, answered_id=answered_id,
            detail="no approver subjects declared",
        )

    label_dict = {
        "originator_nation": label.originator_nation,
        "releasable_to": list(label.releasable_to),
    }

    for subject in subjects:
        approver_gate = gate_for(subject)
        _note_versions(approver_gate)
        if not approver_gate.destination_known:
            return _decided(
                False, REASON_APPROVER_UNRESOLVED, answered_id=answered_id,
                approvers=tuple(subjects),
                detail=f"approver {subject!r} is not in the entitlements corpus",
            )
        if not approver_gate.decide(label_dict, key=key).allowed:
            return _decided(
                False, REASON_APPROVER_UNENTITLED, answered_id=answered_id,
                approvers=tuple(subjects),
                detail=f"approver {subject!r} is not entitled to this label",
            )

    # Step 6 — on_behalf_of, only when configured and present.
    on_behalf_of_value: str | None = None
    if entry.on_behalf_of_pointer:
        raw_obo = pointer.get(artifact, entry.on_behalf_of_pointer, default=None)
        if isinstance(raw_obo, str) and raw_obo:
            on_behalf_of_value = raw_obo
            source_gate = gate_for(entry.source_destination)
            _note_versions(source_gate)
            if not source_gate.trust_on_behalf_of:
                return _decided(
                    False, REASON_ON_BEHALF_OF_UNTRUSTED, answered_id=answered_id,
                    approvers=tuple(subjects), on_behalf_of=on_behalf_of_value,
                    detail=f"source {entry.source_destination!r} is not trusted for on_behalf_of",
                )
            obo_gate = gate_for(on_behalf_of_value)
            _note_versions(obo_gate)
            if not obo_gate.destination_known:
                return _decided(
                    False, REASON_APPROVER_UNRESOLVED, answered_id=answered_id,
                    approvers=tuple(subjects), on_behalf_of=on_behalf_of_value,
                    detail=f"on_behalf_of subject {on_behalf_of_value!r} is not in the "
                           "entitlements corpus",
                )
            if not obo_gate.decide(label_dict, key=key).allowed:
                return _decided(
                    False, REASON_APPROVER_UNENTITLED, answered_id=answered_id,
                    approvers=tuple(subjects), on_behalf_of=on_behalf_of_value,
                    detail=f"on_behalf_of subject {on_behalf_of_value!r} is not entitled to "
                           "this label",
                )

    # After step 6 — the release interlock, only for an entry that carries the
    # block. A refusal here is never the first reason found: every step above
    # has already passed.
    if entry.interlock is not None:
        asset_value = pointer.get(artifact, entry.interlock.asset_pointer, default=None)
        when = now or datetime.now(timezone.utc)
        refs_value = pointer.get(artifact, entry.interlock.task_refs_pointer, default=None)

        def _checked(state: "AssetState | None") -> Outcome:
            result = interlock_check(
                interlock_rules or {}, state, asset_value, refs_value, now=when)
            return _decided(
                result.reason is None, result.reason or ADMIT, answered_id=answered_id,
                approvers=tuple(subjects), on_behalf_of=on_behalf_of_value,
                detail=result.detail, interlock=result.record,
            )

        if state_on_request and not asset_state_read:
            if isinstance(asset_value, str) and asset_value:
                return Outcome(
                    status=STATE_WANTED, key=key, body_sha256=body_sha256,
                    asset_id=asset_value, resume=_checked)
            # No asset is named, so there is nothing to read: the check says so.
            return _checked(None)
        if not asset_state_read:
            return _decided(
                False, REASON_INTERLOCK_STATE_UNKNOWN, answered_id=answered_id,
                approvers=tuple(subjects), on_behalf_of=on_behalf_of_value,
                detail=NOT_READ_DETAIL,
                interlock=not_read_record(asset_value, when),
            )
        return _checked(asset_state)

    # Step 7 — otherwise admit.
    return _decided(
        True, ADMIT, answered_id=answered_id, approvers=tuple(subjects),
        on_behalf_of=on_behalf_of_value,
    )


# --- one poll -----------------------------------------------------------

async def run_poll(
    entry: IntakeEntry,
    decl: Declarations,
    validator: Callable[[Mapping[str, Any]], str | None],
    *,
    fetch: Callable[[str, str | None], Any],
    store: "IntakeStore",
    answered: AnsweredMap,
    gate_for: Callable[[str], EgressGate],
    produce: Callable[[str, bytes, bytes], None],
    counters: dict[str, int],
    now: datetime,
    startup_versions: Mapping[str, str] | None = None,
    fetch_case: Callable[[str, str | None], tuple[int, Any]] | None = None,
    interlock_rules: Mapping[str, Sequence[Rule]] | None = None,
) -> None:
    """One poll of `entry.poll.url`, decided and stored artifact by
    artifact. Entirely injected (`fetch`/`store`/`gate_for`/`produce`) —
    this is the layer the delivery-failure, authz-outage and HTTP-failure
    tests exercise directly, no real HTTP/Kafka/Postgres involved.

    When `entry.poll.auth` is configured and its `token()` returns `None`,
    this poll is skipped entirely -- not fetched, not decided -- and
    counted as `no_credential`, logged once without the secret. This is
    neither a refusal (no artifact was looked at) nor a decision; the next
    poll tries again.

    `startup_versions` passes straight through to `decide_artifact` — see
    its docstring.

    An entry with `poll.case_url_template` polls per case instead: see
    `_run_case_poll`. `fetch_case` is that mode's injected fetch."""
    if entry.poll.case_url_template is not None:
        await _run_case_poll(
            entry, decl, validator, fetch_case=fetch_case, store=store, answered=answered,
            gate_for=gate_for, produce=produce, counters=counters, now=now,
            startup_versions=startup_versions, interlock_rules=interlock_rules)
        return

    token: str | None = None
    if entry.poll.auth is not None:
        token = entry.poll.auth.token()
        if token is None:
            counters["no_credential"] = counters.get("no_credential", 0) + 1
            log.warning(
                "intake poll skipped entry=%s url=%s: no_credential",
                entry.name, entry.poll.url,
            )
            return

    try:
        payload = fetch(entry.poll.url, token)
    except Exception as exc:  # noqa: BLE001 — a poll failure is a WARNING, never fatal
        log.warning("intake poll failed entry=%s url=%s: %s", entry.name, entry.poll.url, exc)
        return

    items = pointer.get(payload, entry.poll.items_pointer, default=None)
    if not isinstance(items, list):
        log.warning(
            "intake entry=%s: items_pointer %r did not resolve to a list",
            entry.name, entry.poll.items_pointer,
        )
        return

    if entry.interlock is not None:
        counters[NOT_YET_CHECKED_LAST_POLL] = 0
    for artifact in items:
        await _process_artifact(
            entry, decl, validator, artifact, store=store, answered=answered,
            gate_for=gate_for, produce=produce, counters=counters, now=now,
            startup_versions=startup_versions, interlock_rules=interlock_rules)


async def _process_artifact(
    entry: IntakeEntry,
    decl: Declarations,
    validator: Callable[[Mapping[str, Any]], str | None],
    artifact: Any,
    *,
    store: "IntakeStore",
    answered: AnsweredMap,
    gate_for: Callable[[str], EgressGate],
    produce: Callable[[str, bytes, bytes], None],
    counters: dict[str, int],
    now: datetime,
    startup_versions: Mapping[str, str] | None = None,
    interlock_rules: Mapping[str, Sequence[Rule]] | None = None,
) -> None:
    """Decide, deliver and store one fetched artifact. The one path both
    poll modes feed: a list item and a per-case body are decided and stored
    identically."""
    counters["polled"] = counters.get("polled", 0) + 1
    if not isinstance(artifact, Mapping):
        log.warning("intake entry=%s: artifact is not a JSON object, skipped", entry.name)
        return

    raw_key = pointer.get(artifact, decl.key, default=None)
    existing: ExistingRecord | None = None
    if isinstance(raw_key, str) and raw_key:
        existing = await store.get_existing(entry.kind, raw_key)

    body_sha256 = canonical_sha256(artifact)
    same_sha = existing is not None and existing.body_sha256 == body_sha256

    # A held provisional refusal is re-decided every poll regardless of
    # hash (module docstring, step 2) — everything else (no row, a
    # changed body, or a same-sha row that is NOT a provisional
    # refusal) goes through `decide_artifact` exactly as before.
    resolving_provisional = same_sha and existing is not None and is_provisional(existing.decision)

    if same_sha and not resolving_provisional:
        counters["skipped_unchanged"] = counters.get("skipped_unchanged", 0) + 1
        return

    decide_provisional_since: datetime | None = None
    if resolving_provisional:
        assert existing is not None
        raw_since = existing.decision.get("provisional_since")
        if isinstance(raw_since, str) and raw_since:
            try:
                decide_provisional_since = datetime.fromisoformat(raw_since)
            except ValueError:
                decide_provisional_since = existing.decided_at
        else:
            decide_provisional_since = existing.decided_at

    try:
        outcome = decide_artifact(
            entry, decl, validator, artifact,
            existing_sha256=None, answered=answered, gate_for=gate_for,
            startup_versions=startup_versions,
            now=now, provisional_since=decide_provisional_since,
            interlock_rules=interlock_rules, state_on_request=True,
        )
    except AuthzUnavailable as exc:
        log.warning("intake entry=%s: authz unavailable, not decided: %s", entry.name, exc)
        counters["authz_unavailable"] = counters.get("authz_unavailable", 0) + 1
        return

    if outcome.status == STATE_WANTED:
        # The asset's stored state is read here and nowhere earlier: only an
        # artifact that passed steps 1 to 6 reaches this line. A read that
        # fails is not a refusal and is never stored as one, because a stored
        # refusal is final for an unchanged body. The artifact is left as it
        # was (not decided, not delivered, not stored), counted, and tried
        # again on the next poll. The log line gives the error's type only.
        assert outcome.asset_id is not None and outcome.resume is not None
        try:
            asset_state = await store.read_asset_state(outcome.asset_id)
        except Exception as exc:  # noqa: BLE001 — any failed read waits, none is a decision
            log.warning(
                "intake entry=%s: the asset's state was not read (%s); the release is "
                "not yet checked, not admitted, and is tried again next poll",
                entry.name, type(exc).__name__)
            counters[NOT_YET_CHECKED] = counters.get(NOT_YET_CHECKED, 0) + 1
            counters[NOT_YET_CHECKED_LAST_POLL] = counters.get(NOT_YET_CHECKED_LAST_POLL, 0) + 1
            return
        outcome = outcome.resume(asset_state)

    if outcome.status == SKIPPED_UNCHANGED:
        counters["skipped_unchanged"] = counters.get("skipped_unchanged", 0) + 1
        return
    if outcome.status == DEFERRED:
        counters["deferred"] = counters.get("deferred", 0) + 1
        return

    decision = outcome.decision
    assert decision is not None  # DECIDED always carries one

    if resolving_provisional and is_provisional(decision.as_json()):
        # Still unknown, still within its timeout: held, not re-logged,
        # not re-stored — the stored row already says `provisional`.
        counters["held_provisional"] = counters.get("held_provisional", 0) + 1
        return

    log.info("INTAKE_DECISION %s", json.dumps(decision.as_json(), sort_keys=True))
    counters["decided"] = counters.get("decided", 0) + 1

    if decision.allowed:
        body_bytes = json.dumps(artifact, separators=(",", ":")).encode("utf-8")
        try:
            # produces: @config:OPENDDIL_EGRESS_INTAKE_CONFIG.onward_topic
            produce(entry.onward_topic, body_bytes, outcome.key.encode("utf-8"))
        except delivery.DeliveryFailed as exc:
            log.warning(
                "intake entry=%s: delivery failed, not stored: %s", entry.name, exc)
            counters["delivery_failed"] = counters.get("delivery_failed", 0) + 1
            return
        counters["admitted"] = counters.get("admitted", 0) + 1
    else:
        prefix = "provisional" if decision.provisional else "refused"
        counter_key = f"{prefix}:{decision.reason}"
        counters[counter_key] = counters.get(counter_key, 0) + 1

    if resolving_provisional:
        counters["resolved_provisional"] = counters.get("resolved_provisional", 0) + 1

    await store.upsert(
        kind=entry.kind, key=outcome.key,
        originator_nation=outcome.label.originator_nation if outcome.label else None,
        releasable_to=list(outcome.label.releasable_to) if outcome.label else [],
        owning_tier=outcome.owning_tier or "",
        body=dict(artifact), body_sha256=outcome.body_sha256 or "",
        decision=decision.as_json(), decided_at=now,
    )


def _case_is_final(decisions: Any) -> bool:
    """A case is settled when some stored intake row answering it is final:
    admitted, or refused non-provisionally (the `is_provisional` notion; a
    legacy row without the key counts as provisional there, so it is not
    final here either)."""
    for decision in decisions or ():
        if not isinstance(decision, Mapping):
            continue
        if decision.get("allowed") is True or not is_provisional(decision):
            return True
    return False


# Per-entry position in the oldest-first open-case list, so successive ticks
# walk the whole list when it is longer than `max_cases_per_tick`.
_CASE_CURSORS: dict[str, int] = {}
# Per-entry case ids that answered HTTP 403, final for this process (not
# persisted: after a restart a forbidden case is fetched and logged once more).
_CASE_FORBIDDEN: dict[str, set[str]] = {}


async def _run_case_poll(
    entry: IntakeEntry,
    decl: Declarations,
    validator: Callable[[Mapping[str, Any]], str | None],
    *,
    fetch_case: Callable[[str, str | None], tuple[int, Any]] | None,
    store: "IntakeStore",
    answered: AnsweredMap,
    gate_for: Callable[[str], EgressGate],
    produce: Callable[[str, bytes, bytes], None],
    counters: dict[str, int],
    now: datetime,
    startup_versions: Mapping[str, str] | None = None,
    interlock_rules: Mapping[str, Sequence[Rule]] | None = None,
) -> None:
    """One per-case tick: GET `case_url_template` once per open case, under
    the same token and `no_credential` skip as the list mode.

    Open = a delivered ledger row of `cases_from_route`, with a case id,
    first recorded inside `case_window_s`, that has no FINAL intake row for
    this entry's kind answering it. At most `max_cases_per_tick`, taken
    round-robin from the oldest-first list (oldest first on the first tick);
    the rest are counted in `cases_deferred`. A 404 means no action
    yet (`case_no_action`, quiet); a 403 is final for this process: the case
    id is remembered per entry, counted in `case_forbidden`, never fetched
    again, and named once in a single WARNING for the tick (it is not a
    `case_fetch_failed`); a 200 body is one artifact, decided and
    stored by `_process_artifact`; any other status or a network error is
    `case_fetch_failed`, with one WARNING for the whole tick."""
    fetch_case = fetch_case or http_fetch_status
    template = entry.poll.case_url_template
    assert template is not None and entry.poll.cases_from_route is not None

    token: str | None = None
    if entry.poll.auth is not None:
        token = entry.poll.auth.token()
        if token is None:
            counters["no_credential"] = counters.get("no_credential", 0) + 1
            log.warning(
                "intake poll skipped entry=%s url=%s: no_credential", entry.name, template)
            return

    try:
        cases = await store.open_cases(
            entry.poll.cases_from_route, entry.kind,
            since=now - timedelta(seconds=entry.poll.case_window_s))
    except Exception as exc:  # noqa: BLE001 — a store failure is a WARNING, never fatal
        log.warning("intake case read failed entry=%s: %s", entry.name, exc)
        return

    forbidden = _CASE_FORBIDDEN.setdefault(entry.name, set())
    open_cases = [c for c in cases
                  if not _case_is_final(c.decisions) and c.case_id not in forbidden]
    open_cases.sort(key=lambda c: c.first_recorded_at)
    # Round-robin over the open set: a cap that always took the oldest would
    # starve every newer case while more than the cap stayed open.
    start = _CASE_CURSORS.get(entry.name, 0) % len(open_cases) if open_cases else 0
    rotated = open_cases[start:] + open_cases[:start]
    chosen = rotated[: entry.poll.max_cases_per_tick]
    _CASE_CURSORS[entry.name] = start + len(chosen)
    deferred = len(open_cases) - len(chosen)
    if deferred:
        counters["cases_deferred"] = counters.get("cases_deferred", 0) + deferred

    no_action = 0
    failures: list[str] = []
    newly_forbidden: list[str] = []
    if entry.interlock is not None:
        counters[NOT_YET_CHECKED_LAST_POLL] = 0
    for case in chosen:
        url = template.replace(CASE_ID_PLACEHOLDER, urllib.parse.quote(case.case_id, safe=""))
        try:
            status, payload = fetch_case(url, token)
        except Exception as exc:  # noqa: BLE001
            counters["case_fetch_failed"] = counters.get("case_fetch_failed", 0) + 1
            failures.append(str(exc))
            continue
        if status == 404:
            counters["case_no_action"] = counters.get("case_no_action", 0) + 1
            no_action += 1
            continue
        if status == 403:
            forbidden.add(case.case_id)
            newly_forbidden.append(case.case_id)
            counters["case_forbidden"] = counters.get("case_forbidden", 0) + 1
            continue
        if status != 200:
            counters["case_fetch_failed"] = counters.get("case_fetch_failed", 0) + 1
            failures.append(f"HTTP {status}")
            continue
        artifact = pointer.get(payload, entry.poll.items_pointer, default=None)
        if not isinstance(artifact, Mapping):
            counters["case_fetch_failed"] = counters.get("case_fetch_failed", 0) + 1
            failures.append(f"items_pointer {entry.poll.items_pointer!r} did not resolve to an object")
            continue
        await _process_artifact(
            entry, decl, validator, artifact, store=store, answered=answered,
            gate_for=gate_for, produce=produce, counters=counters, now=now,
            startup_versions=startup_versions, interlock_rules=interlock_rules)

    if newly_forbidden:
        log.warning(
            "intake case poll entry=%s: %d case(s) answered HTTP 403, final, not polled again: %s",
            entry.name, len(newly_forbidden), ", ".join(newly_forbidden))
    if failures:
        log.warning(
            "intake case poll entry=%s: %d of %d case fetches failed (first: %s)",
            entry.name, len(failures), len(chosen), failures[0])
    log.info(
        "intake case poll entry=%s open=%d fetched=%d no_action=%d failed=%d deferred=%d forbidden=%d",
        entry.name, len(open_cases), len(chosen), no_action, len(failures), deferred,
        len(forbidden))


def log_counters(name: str, counters: Mapping[str, int]) -> None:
    """One line per entry: polled, decided, admitted, refused by reason,
    provisional by reason, held_provisional, resolved_provisional,
    skipped_unchanged, deferred, authz_unavailable, delivery_failed —
    logged every 60s and at shutdown, the same convention
    `assembler.log_counters` uses. An entry with an `interlock` block also
    shows `not_yet_checked` (every time a release waited on a failed state
    read, since the start) and `not_yet_checked_last_poll` (how many waited
    in the newest poll that fetched anything; 0 when none did)."""
    log.info("intake entry=%s %s", name, json.dumps(dict(counters), sort_keys=True))


# --- process wiring -----------------------------------------------------
# Everything below is the real runner: urllib, a Kafka consumer/producer per
# entry, and asyncpg. None of it is exercised by the unit tests, which
# inject `fetch`/`store`/`gate_for`/`produce`/an `AnsweredMap` directly
# against `run_poll` and `decide_artifact` — the same split `assembler.py`
# and `main.py` use between their pure/injectable core and their runner.

CONFIG_PATH = os.getenv("OPENDDIL_EGRESS_INTAKE_CONFIG")
KINDS_DIR = Path(os.getenv(
    "OPENDDIL_EGRESS_KINDS_DIR", str(Path(__file__).parent / "kind-schemas")))
INTERLOCKS_DIR = os.getenv("OPENDDIL_EGRESS_INTERLOCKS_DIR")
BROKERS = os.getenv("OPENDDIL_EGRESS_BROKERS", "redpanda-hq:19092")
COUNTER_LOG_INTERVAL_S = 60.0

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s [intake] %(message)s",
    stream=sys.stdout,
)

_running = True


def _stop(signum, _frame):
    global _running
    log.info("signal %s — draining and stopping", signum)
    _running = False


def _decode(payload: bytes) -> dict:
    return json.loads(payload.decode("utf-8"))


def http_fetch(url: str, token: str | None = None, *, timeout: float = 10.0) -> Any:
    """GET `url` and parse the body as JSON, with an optional bearer token
    added as `Authorization: Bearer <token>`. Any non-2xx or network error
    raises — `run_poll` is the one place that turns that into one WARNING
    and nothing else; a poll failure is never fatal here."""
    req = urllib.request.Request(url, method="GET")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_fetch_status(url: str, token: str | None = None, *, timeout: float = 10.0) -> tuple[int, Any]:
    """GET `url` and return `(status, parsed JSON body)`. Unlike
    `http_fetch`, an HTTP error status is RETURNED (with a `None` body), not
    raised, so a caller can tell a 404 ("nothing yet") from an outage. A
    network error still raises."""
    req = urllib.request.Request(url, method="GET")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, None


def _make_produce(producer) -> Callable[[str, bytes, bytes], None]:
    def produce(topic: str, value: bytes, key: bytes) -> None:
        delivery.send_one(producer, topic, value, key)
    return produce


@dataclass(frozen=True)
class ExistingRecord:
    """The one existing `intake_records` row for a (kind, key), as `run_poll`
    needs it to decide whether to skip, re-decide (a held provisional
    refusal), or treat the artifact as a revision."""

    body_sha256: str
    decision: dict
    decided_at: datetime


@dataclass(frozen=True)
class CaseRow:
    """One delivered ledger row that opened a case, with the decisions of
    every `intake_records` row of the entry's kind that answers it.
    `decisions` is what `_case_is_final` reads."""

    case_id: str
    first_recorded_at: datetime
    decisions: tuple[dict, ...] = ()


class IntakeStore:
    """Postgres via asyncpg, a fresh connection per call — the same
    convention `pane_api.py` uses, for the same reason: this process is
    not on any hot read path where a held pool would matter, and a fresh
    connection means no connection-liveness bookkeeping to get wrong."""

    def __init__(self, dsn: str | None) -> None:
        self._dsn = dsn

    async def get_existing(self, kind: str, key: str) -> ExistingRecord | None:
        import asyncpg  # noqa: PLC0415
        conn = await asyncpg.connect(self._dsn)
        try:
            row = await conn.fetchrow(
                "SELECT body_sha256, decision, decided_at FROM intake_records"
                " WHERE kind = $1 AND key = $2",
                kind, key,
            )
        finally:
            await conn.close()
        if row is None:
            return None
        decision = row["decision"]
        if isinstance(decision, str):
            decision = json.loads(decision)
        return ExistingRecord(
            body_sha256=row["body_sha256"], decision=decision, decided_at=row["decided_at"])

    async def read_asset_state(self, asset_id: str, *, connect=None) -> AssetState | None:
        """The asset's stored state for the release interlock, read in one
        read-only repeatable-read transaction so the four reads agree with
        each other. None when `telemetry_latest_state` has no row for the
        asset. Only reads; every value is a bound parameter."""
        if connect is None:
            import asyncpg  # noqa: PLC0415
            connect = asyncpg.connect
        conn = await connect(self._dsn)
        try:
            async with conn.transaction(readonly=True, isolation="repeatable_read"):
                row = await conn.fetchrow(
                    "SELECT platform_variant, reporting_status, emitting, emitting_at,"
                    " launcher_raised, launcher_raised_at FROM telemetry_latest_state"
                    " WHERE asset_id = $1",
                    asset_id,
                )
                if row is None:
                    return None
                launches = await conn.fetchrow(
                    "SELECT count(*) AS n, max(updated_at) AS latest FROM effector_launch"
                    " WHERE launcher_asset_id = $1 AND terminal_state IS NULL",
                    asset_id,
                )
                munitions = await conn.fetchrow(
                    "SELECT count(*) AS n, max(updated_at) AS latest FROM munition_track"
                    " WHERE launcher_asset_id = $1 AND terminal_state IS NULL",
                    asset_id,
                )
                unresolved = await conn.fetchrow(
                    "SELECT count(*) AS n, max(updated_at) AS latest FROM effector_launch"
                    " WHERE launcher_asset_id = $1 AND terminal_state = 'unresolved'",
                    asset_id,
                )
        finally:
            await conn.close()
        return AssetState(
            platform_variant=row["platform_variant"],
            reporting_status=row["reporting_status"],
            emitting=row["emitting"], emitting_at=row["emitting_at"],
            launcher_raised=row["launcher_raised"],
            launcher_raised_at=row["launcher_raised_at"],
            launches_in_flight=launches["n"], launches_in_flight_at=launches["latest"],
            munitions_in_flight=munitions["n"], munitions_in_flight_at=munitions["latest"],
            launches_unresolved=unresolved["n"], launches_unresolved_at=unresolved["latest"],
        )

    async def open_cases(self, route: str, kind: str, *, since: datetime) -> list[CaseRow]:
        """Delivered ledger rows of `route` with a case id, first recorded at
        or after `since`, each with the stored decisions of `kind` intake
        rows that answer it. An intake row stores the ACTION's key as its
        key; the link to the case is `decision.answered_id`, the value the
        action's `answers.ref_pointer` read, so that is matched against the
        ledger row's case_id and event_id. Not episode_id: an episode id now
        spans occurrences, so matching it would attach an old case's
        decisions to a newer occurrence of the same fault."""
        import asyncpg  # noqa: PLC0415
        conn = await asyncpg.connect(self._dsn)
        try:
            rows = await conn.fetch(
                """
                SELECT d."case_id", d."first_recorded_at",
                       COALESCE(
                           (SELECT jsonb_agg(r."decision") FROM intake_records r
                            WHERE r."kind" = $2
                              AND r."decision"->>'answered_id' IN (d."case_id", d."event_id")),
                           '[]'::jsonb) AS decisions
                FROM "egress_delivered_events" d
                WHERE d."route" = $1 AND d."outcome" = 'delivered'
                  AND d."case_id" IS NOT NULL AND d."first_recorded_at" >= $3
                ORDER BY d."first_recorded_at" ASC
                """,
                route, kind, since,
            )
        finally:
            await conn.close()
        out = []
        for row in rows:
            decisions = row["decisions"]
            if isinstance(decisions, str):
                decisions = json.loads(decisions)
            out.append(CaseRow(
                case_id=row["case_id"], first_recorded_at=row["first_recorded_at"],
                decisions=tuple(decisions or ())))
        return out

    async def upsert(
        self, *, kind: str, key: str, originator_nation: str | None,
        releasable_to: list[str], owning_tier: str, body: Mapping[str, Any],
        body_sha256: str, decision: Mapping[str, Any], decided_at: datetime,
    ) -> None:
        import asyncpg  # noqa: PLC0415
        conn = await asyncpg.connect(self._dsn)
        try:
            await conn.execute(
                """
                INSERT INTO intake_records (
                    kind, key, originator_nation, releasable_to, owning_tier,
                    body, body_sha256, decision, decided_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                ON CONFLICT (kind, key) DO UPDATE SET
                    originator_nation = EXCLUDED.originator_nation,
                    releasable_to = EXCLUDED.releasable_to,
                    owning_tier = EXCLUDED.owning_tier,
                    body = EXCLUDED.body,
                    body_sha256 = EXCLUDED.body_sha256,
                    decision = EXCLUDED.decision,
                    decided_at = EXCLUDED.decided_at
                """,
                kind, key, originator_nation, releasable_to, owning_tier,
                json.dumps(body), body_sha256, json.dumps(decision), decided_at,
            )
        finally:
            await conn.close()


class _AnswersConsumer:
    """Assigns every partition of the answers topic from the earliest
    offset, with no committed group: ADR-0046 v2 §5-6 wants every entry to
    see the whole topic from its own start, independent of any other
    entry's consumption and of this process's own restarts. Modelled on
    `tests/hero_scenario_v3/_cm_helpers.py`'s `consume_topic_recent`, but
    long-lived — this one keeps tailing between polls instead of stopping
    once caught up."""

    def __init__(self, consumer, topic: str) -> None:
        from confluent_kafka import OFFSET_BEGINNING, TopicPartition  # noqa: PLC0415
        self._consumer = consumer
        self._topic = topic
        metadata = consumer.list_topics(topic=topic, timeout=10)
        partitions = sorted(metadata.topics[topic].partitions.keys())
        assignments = []
        self._highs: dict[int, int] = {}
        self._empty_at_start: set[int] = set()
        for p in partitions:
            low, high = consumer.get_watermark_offsets(
                TopicPartition(topic, p), timeout=10, cached=False)
            self._highs[p] = high
            if low >= high:
                self._empty_at_start.add(p)
            # The log start, not offset 0: after a reset trims a partition,
            # 0 is out of range, and with no `auto.offset.reset` the
            # consumer would jump to END and skip every answer that landed
            # above the trim.
            assignments.append(TopicPartition(topic, p, OFFSET_BEGINNING))
        consumer.assign(assignments)

    def drain(
        self, answered: AnsweredMap, decl: Declarations, id_pointer: str,
        decode: Callable[[bytes], Any],
    ) -> None:
        from confluent_kafka import TopicPartition  # noqa: PLC0415
        while True:
            msg = self._consumer.poll(0)
            if msg is None:
                break
            if msg.error():
                continue
            try:
                record = decode(msg.value())
            except Exception:  # noqa: BLE001 — an undecodable answer is skipped
                continue
            id_value = pointer.get(record, id_pointer, default=None)
            if isinstance(id_value, str) and id_value:
                answered.put(id_value, extract_label_at(record, decl.label))
        if not self._highs:
            answered.caught_up = True
            return
        # A partition empty at startup (recreated at 0, or trimmed to log
        # start == high watermark, as a scenario reset leaves it) has
        # nothing to catch up on, and its position stays invalid until a
        # message arrives -- so it counts as caught up. Without this, an
        # answer to a record the reset removed defers forever instead of
        # being refused `answered_record_unknown`.
        positions = self._consumer.position(
            [TopicPartition(self._topic, p) for p in self._highs])
        answered.caught_up = all(
            pos.partition in self._empty_at_start
            or pos.offset >= self._highs[pos.partition]
            for pos in positions)


def _registry_refresh_s() -> float:
    return float(os.getenv("OPENDDIL_REGISTRY_REFRESH_S", "15"))


_VERSION_KEYS = ("policy_version", "corpus_version", "registry_version")


def refresh_versions(
    entry_name: str, subject: str, held: Mapping[str, str] | None,
) -> Mapping[str, str] | None:
    """Ask the PDP again for the versions pre-PDP refusals cite.

    A changed answer is logged as REGISTRY_VERSIONS_CHANGED and returned. If
    the PDP is unreachable `held` comes back unchanged: the decisions that
    need the PDP already fail closed per call, so this does not exit."""
    try:
        answer = ask_topaz(subject)
    except AuthzUnavailable as exc:
        log.warning(
            "REGISTRY_VERSIONS refresh failed for entry=%s: %s; "
            "pre-PDP refusals keep citing %s",
            entry_name, exc, json.dumps(held, sort_keys=True))
        return held
    new = {k: answer[k] for k in _VERSION_KEYS}
    if dict(held or {}) != new:
        log.info("REGISTRY_VERSIONS_CHANGED entry=%s %s -> %s", entry_name,
                 json.dumps(held, sort_keys=True), json.dumps(new, sort_keys=True))
        return new
    return held


async def _run_entry_forever(
    entry: IntakeEntry, decl: Declarations, answers_decl: Declarations,
    validator: Callable[[Mapping[str, Any]], str | None], *,
    store: IntakeStore, answers_consumer: _AnswersConsumer, answered: AnsweredMap,
    startup_versions: Mapping[str, str] | None = None,
    interlock_rules: Mapping[str, Sequence[Rule]] | None = None,
) -> None:
    from confluent_kafka import Producer  # noqa: PLC0415
    producer = Producer({"bootstrap.servers": BROKERS})
    produce = _make_produce(producer)
    counters: dict[str, int] = {}
    last_counter_log = asyncio.get_event_loop().time()
    versions = startup_versions
    refresh_s = _registry_refresh_s()
    last_ask = asyncio.get_event_loop().time()
    try:
        while _running:
            if refresh_s > 0 and asyncio.get_event_loop().time() - last_ask >= refresh_s:
                versions = refresh_versions(entry.name, entry.source_destination, versions)
                last_ask = asyncio.get_event_loop().time()
            answers_consumer.drain(answered, answers_decl, entry.answers.id_pointer, _decode)
            await run_poll(
                entry, decl, validator,
                fetch=http_fetch, store=store, answered=answered,
                gate_for=lambda subject: EgressGate.for_destination(subject),
                produce=produce, counters=counters, now=datetime.now(timezone.utc),
                startup_versions=versions, interlock_rules=interlock_rules,
            )
            now_monotonic = asyncio.get_event_loop().time()
            if now_monotonic - last_counter_log >= COUNTER_LOG_INTERVAL_S:
                log_counters(entry.name, counters)
                last_counter_log = now_monotonic
            await asyncio.sleep(entry.poll.interval_s)
    finally:
        log_counters(entry.name, counters)
        producer.flush(10)


# Every column `IntakeStore.read_asset_state` names, by table: the ones it
# selects and the ones it filters on. Start-up refuses when one is missing, so
# a store behind on its migrations is found before the first release and not
# by it.
INTERLOCK_STATE_COLUMNS: dict[str, tuple[str, ...]] = {
    "telemetry_latest_state": (
        "asset_id", "platform_variant", "reporting_status", "emitting", "emitting_at",
        "launcher_raised", "launcher_raised_at"),
    "effector_launch": ("launcher_asset_id", "terminal_state", "updated_at"),
    "munition_track": ("launcher_asset_id", "terminal_state", "updated_at"),
}


async def require_interlock_columns(
    store_dsn: str | None,
    *,
    connect: Callable[[str | None], Awaitable[Any]] | None = None,
) -> None:
    """Refuse to start unless all three tables the interlock reads carry
    every column the read names."""
    await require_columns(store_dsn, INTERLOCK_STATE_COLUMNS, connect=connect)


def startup_interlock_rules(
    directory: str | None, entries: Sequence[IntakeEntry],
) -> dict[str, tuple[Rule, ...]] | None:
    """The rules for this process, or None when they cannot be loaded (already logged)."""
    try:
        rules = rules_from_env(directory)
    except RulesError as exc:
        log.error(
            "FATAL: interlock rules failed to load: %s; check the folder before the next "
            "start with: python interlock.py <folder>", exc)
        return None
    if directory:
        log.info(
            "interlock rules loaded: %d variant(s), %d rule(s)",
            len(rules), sum(len(v) for v in rules.values()))
    if not rules:
        for entry in entries:
            if entry.interlock is not None:
                log.warning(
                    "entry %r has an interlock block and no interlock rules are loaded: "
                    "every release on it is refused interlock_state_unknown", entry.name)
    return rules


async def _main_async() -> int:
    from confluent_kafka import Consumer  # noqa: PLC0415

    from kinds import (  # noqa: PLC0415
        load_declarations, load_kinds, open_objects_in_kind, outside_references_in_kind)

    if not CONFIG_PATH:
        log.error("FATAL: OPENDDIL_EGRESS_INTAKE_CONFIG is not set")
        return 2

    store_dsn = store_dsn_from_env()

    known = load_kinds(KINDS_DIR) if KINDS_DIR.is_dir() else {}
    declarations_map = load_declarations(KINDS_DIR) if KINDS_DIR.is_dir() else {}

    try:
        entries = load_intake_config(CONFIG_PATH, declarations_map)
    except Exception as exc:  # noqa: BLE001 — a bad config must not start the runner
        log.error("FATAL: intake config failed to load: %s", exc)
        return 2

    for entry in entries:
        if entry.kind not in known:
            log.error(
                "FATAL: entry %r: kind %r has no schema in %s", entry.name, entry.kind, KINDS_DIR)
            return 2
        if entry.answers.kind not in known:
            log.error(
                "FATAL: entry %r: answers.kind %r has no schema in %s",
                entry.name, entry.answers.kind, KINDS_DIR)
            return 2
        # A field the kind does not name is refused only where its schema
        # closes the object; the folder is supplied at deploy time, so the
        # start checks it. The kind an entry answers is another service's
        # record and is not checked here. A reference outside the file names
        # a schema the start does not hold, so it cannot be checked.
        outside = outside_references_in_kind(KINDS_DIR, entry.kind)
        if outside:
            log.error(
                "FATAL: entry %r: kind %r refers outside its file at %s; the start "
                "cannot check what it does not hold, so the referenced schema must "
                "be written into the file",
                entry.name, entry.kind, ", ".join(outside))
            return 2
        opened = open_objects_in_kind(KINDS_DIR, entry.kind)
        if opened:
            log.error(
                "FATAL: entry %r: kind %r leaves %d object(s) open to fields it does "
                "not name, at %s; each must set additionalProperties to false, or "
                "to true to say it is open on purpose",
                entry.name, entry.kind, len(opened), ", ".join(opened))
            return 2

    interlock_rules = startup_interlock_rules(INTERLOCKS_DIR, entries)
    if interlock_rules is None:
        return 2

    signal_module.signal(signal_module.SIGTERM, _stop)
    signal_module.signal(signal_module.SIGINT, _stop)

    # R6b: the answers topic and onward topic each entry names, and the
    # `intake_records` table every entry writes to, must exist before any
    # entry starts polling.
    if entries:
        from confluent_kafka.admin import AdminClient  # noqa: PLC0415
        admin = AdminClient({"bootstrap.servers": BROKERS})
        wanted_topics = sorted(
            {e.answers.topic for e in entries} | {e.onward_topic for e in entries})
        require_topics(admin, wanted_topics)
        with_interlock = any(e.interlock is not None for e in entries)
        await require_tables(
            store_dsn,
            ["intake_records"]
            + (["egress_delivered_events"]
               if any(e.poll.case_url_template for e in entries) else [])
            + (["telemetry_latest_state", "effector_launch", "munition_track"]
               if with_interlock else []))
        if with_interlock:
            await require_interlock_columns(store_dsn)

    # Registry versions, loaded unconditionally before any entry starts
    # polling — see gate.py's `load_registry_versions`. Probed against the
    # first entry's source destination, an existing `gate_for` call this
    # process already makes once per on_behalf_of check; retried with
    # backoff rather than failing on the first transient outage.
    startup_versions: dict[str, str] | None = None
    if entries:
        try:
            startup_versions = load_registry_versions(entries[0].source_destination)
        except AuthzUnavailable as exc:
            log.error("FATAL: registry versions unavailable: %s", exc)
            return 2

    store = IntakeStore(store_dsn)

    tasks = []
    for entry in entries:
        decl = declarations_map[entry.kind]
        answers_decl = declarations_map[entry.answers.kind]
        validator = known[entry.kind]
        consumer = Consumer({
            "bootstrap.servers": BROKERS,
            "group.id": f"egress-intake-{entry.name}-{secrets.token_hex(4)}",
            "enable.auto.commit": False,
        })
        answers_consumer = _AnswersConsumer(consumer, entry.answers.topic)
        answered = AnsweredMap()
        tasks.append(asyncio.create_task(_run_entry_forever(
            entry, decl, answers_decl, validator,
            store=store, answers_consumer=answers_consumer, answered=answered,
            startup_versions=startup_versions,
            interlock_rules=interlock_rules,
        )))

    if tasks:
        await asyncio.gather(*tasks)
    return 0


def main() -> int:
    return asyncio.run(_main_async())


if __name__ == "__main__":
    raise SystemExit(main())
