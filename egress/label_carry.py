"""label_carry.py -- the label columns of an intake row, from the record's provenance.label.

A port of the projector's `label_from` (src/handlers/base.py), kept here so the egress image does
not import the projector. The two must agree: the store's trigger checks `label` against
`label_key` on every write, and this is what it checks.

  no `label` member, not a dict, or no non-empty `key`
        -> (None, None): both columns NULL, so the trigger keys from the nation columns.
  key `refused:<reason>`
        -> that key with no body; a reason that is not [a-z0-9_]+ becomes
           `refused:reason_malformed`. Any body beside it is dropped.
  otherwise decode `body` (base64, then UTF-8, then JSON, which must be an object)
        -> (key, the object), or on any failure (key, {"undecodable": <step>}) with step one of
           base64, utf8, json, not_object. The trigger refuses that, so it is counted, not lost.

Nothing here logs; a label key or body is never written to a log.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from typing import Any, Mapping

_REASON = re.compile(r"[a-z0-9_]+")
_REFUSED = "refused:"


def label_columns(record: Mapping[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """(label_key, label) for the row; (None, None) when the record carries no usable label."""
    prov = record.get("provenance") if isinstance(record, Mapping) else None
    label = prov.get("label") if isinstance(prov, Mapping) else None
    if not isinstance(label, Mapping):
        return None, None
    key = label.get("key")
    if not isinstance(key, str) or not key:
        return None, None
    if key.startswith(_REFUSED):
        reason = key[len(_REFUSED):]
        if _REASON.fullmatch(reason):
            return key, None
        return _REFUSED + "reason_malformed", None
    return key, _decode_body(label.get("body"))


def _decode_body(body: Any) -> dict[str, Any]:
    try:
        raw = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError, TypeError):
        return {"undecodable": "base64"}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"undecodable": "utf8"}
    try:
        value = json.loads(text)
    except ValueError:
        return {"undecodable": "json"}
    if not isinstance(value, dict):
        return {"undecodable": "not_object"}
    return value
