"""manifest.py -- the one-way hand-off's manifest: body builder, shape check,
label conversion and the far-side checker `verify`. Pure: no I/O.

A manifest lists the records handed off in one batch (spec piece 3). It is
built here, decided by an `EgressGate` and produced by handoff.py, and
checked by a far side (or the second-lab stand-in) with `verify`.

Label shape. Every label this module touches is in the gate's shape,
`{originator_nation, releasable_to}`, taken through the gate's own cleaning
(`gate._clean_nation`, `gate._clean_nations`). A record's label comes from
`gate.extract_label_at`; the heartbeat's label is the route's `declared_label`
(an lk1 body) converted by `label_from_declared`. `releasable_to` is sorted,
so one label has one spelling.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

from canonical import sha256_hex
from gate import _clean_nation, _clean_nations

ZERO_SHA = "0" * 64
MANIFEST_VERSION = "1"


def label_from_declared(declared: Mapping[str, Any]) -> dict[str, Any]:
    """The gate-shaped label of an lk1 `declared_label` body: originator =
    `dims.nation.author`, releasable_to = `dims.nation.release` (None, which
    lk1 spells "not declared", gives `[]`)."""
    nation = ((declared or {}).get("dims") or {}).get("nation") or {}
    return {
        "originator_nation": _clean_nation(nation.get("author")),
        "releasable_to": sorted(_clean_nations(nation.get("release"))),
    }


def build_body(
    *, route: str, destination: str, seq: int, prev_sha256: str, emitted_at: str,
    rows: Sequence[Mapping[str, Any]], label: Mapping[str, Any], heartbeat: bool,
) -> dict[str, Any]:
    """The manifest body. `rows` are `egress_oneway_records` rows (seq, key,
    kind, kind_version, label_key, sha256); entries are ordered by `seq`. A
    row's `kind_version` is the kind schema's digest, listed as
    `kind_sha256`."""
    entries = [
        {
            "seq": r["seq"], "kind": r["kind"], "kind_sha256": r["kind_version"],
            "key": r["key"], "label_key": r["label_key"], "sha256": r["sha256"],
        }
        for r in sorted(rows, key=lambda r: r["seq"])
    ]
    body: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "key": f"{route}:{seq}",
        "route": route,
        "destination": destination,
        "seq": seq,
        "prev_sha256": prev_sha256,
        "emitted_at": emitted_at,
        "heartbeat": bool(heartbeat),
        "count": len(entries),
        "entries": entries,
        "label": {
            "originator_nation": label.get("originator_nation"),
            "releasable_to": list(label.get("releasable_to") or []),
        },
    }
    if entries:
        body["first_seq"] = entries[0]["seq"]
        body["last_seq"] = entries[-1]["seq"]
    return body


def check_shape(body: Mapping[str, Any]) -> str | None:
    """What the schema leaves to code: `count` matches `entries`, `heartbeat`
    is true exactly when there are none, and `first_seq` / `last_seq` are
    present exactly when there are entries and equal their first and last
    `seq`. None when the body is consistent, else the first problem."""
    entries = body.get("entries")
    if not isinstance(entries, list):
        return "entries is not a list"
    count = len(entries)
    if body.get("count") != count:
        return "count does not match entries"
    if bool(body.get("heartbeat")) != (count == 0):
        return "heartbeat must be true exactly when there are no entries"
    if count == 0:
        if "first_seq" in body or "last_seq" in body:
            return "first_seq and last_seq must be absent when count is 0"
        return None
    if "first_seq" not in body or "last_seq" not in body:
        return "first_seq and last_seq must be present when count is above 0"
    if body["first_seq"] != entries[0].get("seq") or body["last_seq"] != entries[-1].get("seq"):
        return "first_seq and last_seq do not match the entries"
    return None


# --- the far-side checker -------------------------------------------------------

@dataclass(frozen=True)
class Finding:
    """One thing `verify` found wrong. `kind` is one of manifest_missing,
    record_missing, record_unlisted, record_sha_mismatch (or
    manifest_unreadable for bytes that are not a manifest)."""

    kind: str
    detail: str


def _text(value: bytes | str | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


def verify(
    manifests: Iterable[bytes],
    records: Iterable[tuple[bytes | str | None, bytes]],
    label_key_of: Callable[[Mapping[str, Any]], str | None] | None = None,
) -> list[Finding]:
    """Check what a far side received. `manifests` are the manifest value
    bytes as received; `records` are `(key, value)` pairs in arrival order.

    Reports
      - manifest_missing: a `seq` gap, or a `prev_sha256` that is not the
        SHA-256 of the previous manifest's received bytes (one finding per
        break; a gap is reported once, not again as a chain break);
      - record_missing: a listed record never received;
      - record_sha_mismatch: a listed record received, but no received value
        for its key has the listed SHA-256 (hashed over the canonical form,
        never the wire bytes);
      - record_unlisted: a received record no manifest lists, once a LATER
        received record of the same label group is listed (a later manifest
        closed past it). `label_key_of(decoded_record)` names a record's
        label group; without it all records are one group. A record after
        the last listed one is a batch still open, and is not reported.
        Not reported at all while a manifest is missing, because the
        missing one may be the one that lists it.
    A manifest or record received twice is accepted once.
    """
    findings: list[Finding] = []

    by_seq: dict[int, tuple[bytes, Mapping[str, Any]]] = {}
    for raw in manifests:
        try:
            body = json.loads(raw.decode("utf-8"))
            seq = body["seq"]
            if not isinstance(body, dict) or isinstance(seq, bool) or not isinstance(seq, int):
                raise ValueError("not a manifest")
        except Exception:  # noqa: BLE001 -- anything unreadable is reported, not raised
            findings.append(Finding("manifest_unreadable", "a received manifest is not readable JSON"))
            continue
        by_seq.setdefault(seq, (raw, body))

    prev_seq, prev_digest = 0, ZERO_SHA
    for seq in sorted(by_seq):
        raw, body = by_seq[seq]
        if seq != prev_seq + 1:
            findings.append(Finding(
                "manifest_missing", f"gap: manifest seq {prev_seq + 1} to {seq - 1} not received"))
        elif body.get("prev_sha256") != prev_digest:
            findings.append(Finding(
                "manifest_missing",
                f"prev_sha256 of manifest seq {seq} does not match manifest seq {prev_seq}"))
        prev_seq, prev_digest = seq, hashlib.sha256(raw).hexdigest()

    received: list[tuple[str, str, Mapping[str, Any] | None]] = []
    seen_pairs: set[tuple[str, str]] = set()
    shas_by_key: dict[str, set[str]] = {}
    for key, value in records:
        k = _text(key)
        try:
            decoded = json.loads(value.decode("utf-8"))
            sha = sha256_hex(decoded)
        except Exception:  # noqa: BLE001 -- an unreadable record cannot match any listing
            decoded, sha = None, hashlib.sha256(value).hexdigest()
        shas_by_key.setdefault(k, set()).add(sha)
        if (k, sha) not in seen_pairs:
            seen_pairs.add((k, sha))
            received.append((k, sha, decoded if isinstance(decoded, Mapping) else None))

    listed: set[tuple[str, str]] = set()
    for seq in sorted(by_seq):
        for entry in by_seq[seq][1].get("entries") or ():
            pair = (entry.get("key"), entry.get("sha256"))
            if pair in listed:
                continue
            listed.add(pair)
            have = shas_by_key.get(pair[0])
            if have is None:
                findings.append(Finding(
                    "record_missing", f"record key={pair[0]} seq={entry.get('seq')} listed but not received"))
            elif pair[1] not in have:
                findings.append(Finding(
                    "record_sha_mismatch", f"record key={pair[0]} seq={entry.get('seq')} does not match its listed sha256"))

    def group(decoded: Mapping[str, Any] | None) -> str | None:
        if label_key_of is None or decoded is None:
            return None
        return label_key_of(decoded)

    # With a manifest missing, a record no received manifest lists may be
    # listed by the missing one; say so once (above) rather than twice.
    if any(f.kind == "manifest_missing" for f in findings):
        return findings
    last_listed: dict[str | None, int] = {}
    for index, (k, sha, decoded) in enumerate(received):
        if (k, sha) in listed:
            last_listed[group(decoded)] = index
    for index, (k, sha, decoded) in enumerate(received):
        if (k, sha) not in listed and index < last_listed.get(group(decoded), -1):
            findings.append(Finding(
                "record_unlisted", f"record key={k} received but listed by no manifest"))
    return findings
