"""Load and validate a soak params file (see params.schema.md). Stdlib only.

ParamError carries the name of the offending field; the scripts print it and
exit 2.
"""
from __future__ import annotations

import json
import re

MECHANISMS = ("link-route", "netem")
# measure -> "min" (value must be >= mark) or "max" (value must be <= mark)
MEASURES = {
    "delivery": "min",
    "relay_lag_s": "max",
    "relay_restarts": "max",
    "held_rows": "max",
    "broker_volume_share": "max",
    "sessions_surviving": "min",
    "label_with_key": "min",
    "label_without_key": "max",
}
NAME_RE = re.compile(r"[a-z]{1,24}")
TIER_ID = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"
TIER_ID_RE = re.compile(TIER_ID)
PROXY_RE = re.compile(r"uplink-" + TIER_ID)
PROFILE_FIELDS = ("mechanism", "loss_rate", "latency_ms", "jitter_ms", "bandwidth_kbps")


class ParamError(Exception):
    def __init__(self, field: str, msg: str):
        super().__init__(f"{field}: {msg}")
        self.field = field


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise ParamError("params", f"cannot read {path}: {exc}") from exc
    validate(data)
    return data


def validate(p: dict) -> None:
    if not isinstance(p, dict):
        raise ParamError("params", "must be a JSON object")
    name = p.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ParamError("name", "must match [a-z]{1,24}")
    for f in ("duration_s", "read_interval_s", "read_timeout_s", "broker_volume_size_bytes"):
        if not _num(p.get(f)) or p[f] <= 0:
            raise ParamError(f, "must be a number > 0")
    links = p.get("links")
    if not isinstance(links, list) or not links:
        raise ParamError("links", "must be a non-empty list")
    seen = set()
    for i, link in enumerate(links):
        w = f"links[{i}]"
        if not isinstance(link, dict):
            raise ParamError(w, "must be an object")
        proxy = link.get("proxy")
        if not isinstance(proxy, str) or not PROXY_RE.fullmatch(proxy):
            raise ParamError(f"{w}.proxy", "must be a chart proxy name, uplink-<tier id>")
        if proxy in seen:
            raise ParamError(f"{w}.proxy", f"{proxy} appears twice")
        seen.add(proxy)
        prof = link.get("profile")
        if not isinstance(prof, dict):
            raise ParamError(f"{w}.profile", "must be an object")
        mech = prof.get("mechanism")
        if isinstance(mech, str) and mech.startswith("toxiproxy-"):
            raise ParamError(f"{w}.profile.mechanism",
                             f"{mech} is refused: the soak goes through the gateway's link route, "
                             "and loss is not on the link route (a follow-up); use link-route")
        if mech not in MECHANISMS:
            raise ParamError(f"{w}.profile.mechanism", f"must be one of {', '.join(MECHANISMS)}")
        for f in ("latency_ms", "jitter_ms", "bandwidth_kbps"):
            if not _num(prof.get(f)) or prof[f] < 0:
                raise ParamError(f"{w}.profile.{f}", "must be a number >= 0")
        lr = prof.get("loss_rate")
        if not _num(lr) or not 0 <= lr <= 1:
            raise ParamError(f"{w}.profile.loss_rate", "must be a number in 0..1")
        if mech == "link-route":
            if lr != 0:
                raise ParamError(f"{w}.profile.loss_rate",
                                 "the link route has no loss setting; a follow-up")
            if not (prof["latency_ms"] > 0 or prof["bandwidth_kbps"] > 0):
                raise ParamError(f"{w}.profile",
                                 "link-route needs latency_ms > 0 or bandwidth_kbps > 0")
    ch = p.get("pep_children", [])
    if (not isinstance(ch, list)
            or not all(isinstance(c, str) and TIER_ID_RE.fullmatch(c) for c in ch)):
        raise ParamError("pep_children", "must be a list of tier ids")
    kinds = p.get("kinds")
    if (not isinstance(kinds, list) or not kinds
            or not all(isinstance(k, str) and k for k in kinds)):
        raise ParamError("kinds", "must be a non-empty list of strings")
    labels = p.get("labels")
    if not isinstance(labels, dict) or labels.get("keyFilter") is not True:
        raise ParamError("labels.keyFilter", "must be true: a soak runs with labels on")
    if not isinstance(labels.get("policySetIndex"), str) or not labels["policySetIndex"]:
        raise ParamError("labels.policySetIndex", "must be a non-empty file name")
    stops = p.get("stops")
    if not isinstance(stops, dict):
        raise ParamError("stops", "must be an object")
    if not _num(stops.get("broker_volume_share_max")) or not 0 < stops["broker_volume_share_max"] <= 1:
        raise ParamError("stops.broker_volume_share_max", "must be a number in (0, 1]")
    ids = stops.get("case_record_ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
        raise ParamError("stops.case_record_ids", "must be a list of strings")
    marks = p.get("pass_marks")
    if not isinstance(marks, dict):
        raise ParamError("pass_marks", "must be an object")
    for m, v in marks.items():
        if m not in MEASURES:
            raise ParamError(f"pass_marks.{m}", f"unknown measure; one of {', '.join(MEASURES)}")
        if v is not None and not _num(v):
            raise ParamError(f"pass_marks.{m}", "must be a number or null")
    if "baseline" not in p:
        raise ParamError("baseline", "must be present (an object, or null)")
    if p["baseline"] is not None and not isinstance(p["baseline"], dict):
        raise ParamError("baseline", "must be an object or null")
