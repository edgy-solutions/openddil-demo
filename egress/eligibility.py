"""eligibility.py: which kinds may cross a one-way route (ADR-0061 Decision 5).

Stdlib only, like gate.py: raw schemas are read with `json`, not through
kinds.py's jsonschema path. The test itself is `check_kind` from
openddil_kinds (openddil-contracts, copied into the image at /proto).

A kind is eligible only when its schema is closed (`x-closure: enforce`),
declares `x-cross-domain: eligible`, and `check_kind` reports no load
refusal. The reasons returned name checks, never schema contents or values.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Mapping

from openddil_kinds import check_kind

SCHEMA_SUFFIX = ".schema.json"

REASON_UNDECLARED = "kind_undeclared"
REASON_NOT_ENFORCE = "not_enforce"
REASON_NOT_DECLARED_ELIGIBLE = "not_declared_eligible"


def kind_eligibility(schema: Mapping | None) -> tuple[bool, list[str]]:
    """(eligible, reasons). `None` is a kind with no schema: undeclared."""
    if schema is None:
        return False, [REASON_UNDECLARED]
    report = check_kind(schema)
    reasons = list(report["load_refusals"])
    if report["closure"] != "enforce":
        reasons.append(REASON_NOT_ENFORCE)
    if not report["eligible_declared"]:
        reasons.append(REASON_NOT_DECLARED_ELIGIBLE)
    return not reasons, reasons


def eligibility_for(schemas: Mapping[str, Mapping]) -> Callable[[str], bool]:
    """A per-decision callable. It reads `schemas` on every call, so a kind
    that loses eligibility after load is refused at the next decision."""

    def eligible(kind: str) -> bool:
        return kind_eligibility(schemas.get(kind))[0]

    return eligible


def load_raw_schemas(directory: str | Path) -> dict[str, Mapping]:
    """Every `<Kind>.schema.json` in `directory`, parsed with json only. A
    missing directory is no kinds."""
    directory = Path(directory)
    if not directory.is_dir():
        return {}
    return {
        path.name[: -len(SCHEMA_SUFFIX)]: json.loads(path.read_text())
        for path in sorted(directory.glob("*" + SCHEMA_SUFFIX))
    }
