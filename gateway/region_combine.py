"""Combine one viewer's region rollup rows into one entry per region.

Pure: no I/O, no logging, no import of the gateway. Each function takes the
rows as the shape reader returns them (a count may be a digit string, a JSON
column may be a JSON string) and returns (regions, left_out). A row that
cannot be read whole is left out whole, and left_out holds one short shape
word for it ("asset_count:not-a-count"), never a value taken from the row.

Unknown is never written as a number. A count that is absent or null leaves
its row out (the store's count columns are NOT NULL, so this is a refusal of
a row the store should not hold). A row left out is counted on its region's
entry as `rows_left_out`, when its region id could be read; a region whose
rows were all left out still has an entry, with null where its data would be.
A wear component whose asset counts add up to 0 has a null mean.

Three smaller unknowns are shown the same way, as null and never as a value:
a region's `observed_at` is null when any row read for it had no time (the
oldest time is then not known); a factor's `severity_breakdown` is null when
a row counted assets for that factor and gave no breakdown (the names would
not add up to the count); a wear component with no unit has a null unit.
For the unit, absent, null and empty are one thing: the rows' writer leaves
an empty text out of the stored JSON, so the store cannot hold an empty unit
apart from none. A wear row whose weighted sum is not a finite number is
left out.

The class key of a row (`label_key`) is read only to decide `merged_lossy`
and is never part of the output.
"""
from __future__ import annotations

import json
import math

FLEET_COUNTS = ("nominal", "degraded", "critical", "non_operational",
                "destroyed", "deactivated", "removed", "asset_count")


class _Bad(Exception):
    """A row cannot be read whole. The message is the shape word."""


def _count(value, word: str) -> int:
    if isinstance(value, bool):
        raise _Bad(word)
    if isinstance(value, int):
        if value < 0:
            raise _Bad(word)
        return value
    if (isinstance(value, str) and value.isascii() and value.isdigit()):
        return int(value)
    raise _Bad(word)


def _text(value, word: str) -> str:
    if not isinstance(value, str) or not value:
        raise _Bad(word)
    return value


def _region_id(row) -> str:
    if not isinstance(row, dict):
        raise _Bad("row:not-an-object")
    rid = row.get("region_id")
    if rid is None:
        raise _Bad("region_id:missing")
    if not isinstance(rid, str) or not rid:
        raise _Bad("region_id:not-text")
    return rid


def _common(row) -> tuple[str | None, bool]:
    """(observed_at, has_key) of a row whose region id was read, or _Bad."""
    observed = row.get("observed_at")
    if observed is not None and not isinstance(observed, str):
        raise _Bad("observed_at:not-text")
    key = row.get("label_key")
    if key is not None and not isinstance(key, str):
        raise _Bad("label_key:not-text")
    return observed, key is not None


def _json_list(value, name: str) -> list:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise _Bad(f"{name}:not-a-list") from None
    if not isinstance(value, list):
        raise _Bad(f"{name}:not-a-list")
    return value


def _pick(obj: dict, *names):
    for n in names:
        if n in obj:
            return obj[n]
    return None


def _oldest(a: str | None, b: str) -> str:
    return b if a is None else min(a, b)


def _run(rows, read_row, new_entry, add_row, finish):
    """Shared loop: read each row whole or leave it out, then add it to its
    region's entry. `read_row(row)` returns the parsed parts; `add_row` is
    only called once the row was read whole. A row left out counts on its
    region's entry when its region id could be read, so a region never drops
    out of the answer because its rows could not be read. `finish` is given
    an entry with `rows` 0 for such a region."""
    acc: dict[str, dict] = {}
    left_out: list[str] = []
    for row in rows:
        try:
            rid = _region_id(row)
        except _Bad as exc:
            left_out.append(str(exc))
            continue
        e = acc.get(rid)
        if e is None:
            e = acc[rid] = new_entry()
            e.update(rows=0, keyless=0, left_out=0, observed_at=None,
                     observed_unknown=False)
        try:
            observed, keyed = _common(row)
            parts = read_row(row)
        except _Bad as exc:
            left_out.append(str(exc))
            e["left_out"] += 1
            continue
        e["rows"] += 1
        e["keyless"] += 0 if keyed else 1
        if observed is None:
            e["observed_unknown"] = True
        else:
            e["observed_at"] = _oldest(e["observed_at"], observed)
        add_row(e, parts)
    return [finish(rid, acc[rid]) for rid in sorted(acc)], left_out


def _marks(e) -> dict:
    """The fields every entry ends with, whatever the table. `observed_at`
    is the oldest time of the rows read, and null when one of them had no
    time: the oldest is then not known, and a time taken from the others
    could be newer than the row that had none."""
    observed = None if e["observed_unknown"] else e["observed_at"]
    return {"observed_at": observed, "merged_lossy": _lossy(e),
            "partial_count": e["rows"], "rows_left_out": e["left_out"]}


def combine_fleet(rows) -> tuple[list[dict], list[str]]:
    def read_row(row):
        out = {}
        for c in FLEET_COUNTS:
            v = row.get(c)
            if v is None:
                raise _Bad(f"{c}:missing")
            out[c] = _count(v, f"{c}:not-a-count")
        return out

    def add_row(e, parts):
        for c in FLEET_COUNTS:
            e[c] += parts[c]

    def finish(rid, e):
        entry = {"region_id": rid}
        for c in FLEET_COUNTS:
            entry[c] = e[c] if e["rows"] else None
        entry.update(_marks(e))
        return entry

    return _run(rows, read_row, lambda: dict.fromkeys(FLEET_COUNTS, 0),
                add_row, finish)


def _lossy(e) -> bool:
    """More than one row was combined and at least one had no class key. A
    keyless row is not known to be disjoint from the others, so a sum over
    them may count an asset twice. This holds for fleet counts as for factor
    counts and wear means."""
    return e["rows"] > 1 and e["keyless"] > 0


def combine_top_factors(rows) -> tuple[list[dict], list[str]]:
    def read_row(row):
        out = []
        for f in _json_list(row.get("factors"), "factors"):
            if not isinstance(f, dict):
                raise _Bad("factors[]:not-an-object")
            fid = _pick(f, "factor_id", "factorId")
            fid = _text(fid, "factors[]:factor_id:missing")
            count = _count(f.get("count"), "factors[]:count:not-a-count")
            sev = _pick(f, "severity_breakdown", "severityBreakdown")
            if sev is None:
                # No breakdown for a count above 0: the names are not known.
                # With a count of 0 there is nothing to break down.
                out.append((fid, count, None if count else {}))
                continue
            if not isinstance(sev, dict):
                raise _Bad("factors[]:severity_breakdown:not-an-object")
            sev_ok = {}
            for name, n in sev.items():
                if not isinstance(name, str):
                    raise _Bad("factors[]:severity_breakdown:name-not-text")
                sev_ok[name] = _count(
                    n, "factors[]:severity_breakdown:not-a-count")
            out.append((fid, count, sev_ok))
        return out

    def add_row(e, parts):
        for fid, count, sev in parts:
            f = e["factors"].setdefault(
                fid, {"count": 0, "sev": {}, "sev_unknown": False})
            f["count"] += count
            if sev is None:
                f["sev_unknown"] = True
                continue
            for name, n in sev.items():
                f["sev"][name] = f["sev"].get(name, 0) + n

    def finish(rid, e):
        ranked = sorted(e["factors"].items(), key=lambda kv: (-kv[1]["count"], kv[0]))
        factors = [{"factor_id": fid, "count": f["count"],
                    "severity_breakdown": (
                        None if f["sev_unknown"]
                        else {k: f["sev"][k] for k in sorted(f["sev"])})}
                   for fid, f in ranked]
        return {"region_id": rid, "factors": factors if e["rows"] else None,
                **_marks(e)}

    return _run(rows, read_row, lambda: {"factors": {}}, add_row, finish)


def _finite(value, word: str) -> float:
    if isinstance(value, bool):
        raise _Bad(word)
    if isinstance(value, (int, float)):
        try:
            f = float(value)
        except OverflowError:
            raise _Bad(word) from None
    elif isinstance(value, str):
        try:
            f = float(value)
        except ValueError:
            raise _Bad(word) from None
    else:
        raise _Bad(word)
    if not math.isfinite(f):
        raise _Bad(word)
    return f


def combine_wear_trends(rows) -> tuple[list[dict], list[str]]:
    def read_row(row):
        out = []
        for c in _json_list(row.get("components"), "components"):
            if not isinstance(c, dict):
                raise _Bad("components[]:not-an-object")
            cid = _text(_pick(c, "component_id", "componentId"),
                        "components[]:component_id:missing")
            # No unit given: absent, null and empty are one thing here (see
            # the module's note) and are shown as null.
            unit = c.get("unit")
            if unit is not None and not isinstance(unit, str):
                raise _Bad("components[]:unit:not-text")
            if unit == "":
                unit = None
            mean = _finite(_pick(c, "mean_rul_remaining", "meanRulRemaining"),
                           "components[]:mean_rul_remaining:not-a-finite-number")
            n = _count(_pick(c, "asset_count", "assetCount"),
                       "components[]:asset_count:not-a-count")
            try:
                weighted = mean * n
            except OverflowError:
                weighted = math.inf
            if not math.isfinite(weighted):
                raise _Bad("components[]:weighted-sum:not-a-finite-number")
            out.append((cid, unit, weighted, n))
        return out

    def add_row(e, parts):
        for cid, unit, weighted, n in parts:
            c = e["components"].setdefault((cid, unit), [0.0, 0])
            c[0] += weighted
            c[1] += n

    def mean_of(total, n):
        # No asset behind the component: its mean is not known, and null
        # says so where 0.0 would read as "no life left". The same when the
        # rows' sums together are past what a number can hold.
        if not n:
            return None
        try:
            m = total / n
        except OverflowError:
            return None
        return m if math.isfinite(m) else None

    def finish(rid, e):
        comps = []
        # By component id, then the null unit, then units by code point.
        order = sorted(e["components"],
                       key=lambda k: (k[0], k[1] is not None, k[1] or ""))
        for (cid, unit) in order:
            total, n = e["components"][(cid, unit)]
            comps.append({"component_id": cid, "unit": unit,
                          "mean_rul_remaining": mean_of(total, n),
                          "asset_count": n})
        return {"region_id": rid, "components": comps if e["rows"] else None,
                **_marks(e)}

    return _run(rows, read_row, lambda: {"components": {}}, add_row, finish)
