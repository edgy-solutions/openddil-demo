#!/usr/bin/env python3
"""Read-only soak checker.

  soak_check.py params.json --sources sources.json --out DIR

Writes DIR/prediction.md first, then one read round every read_interval_s
until duration_s (each read is an HTTP GET; one JSON line per read in
DIR/reads.jsonl), then DIR/summary.md. Changes nothing: GET only.
Exit 0 all pass, 1 a fail, 2 bad input, 4 a stop (DIR/stop.md names the read).
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import soak_params  # noqa: E402

SOURCE_KEYS = ("delivery_sent", "delivery_projected", "relay_lag_s", "relay_restarts",
               "held_rows", "broker_volume_used_bytes", "sessions_surviving",
               "label_with_key", "label_without_key", "case_states")
# the measure rows of the summary -> the source keys each needs
NEEDS = {
    "delivery": ("delivery_sent", "delivery_projected"),
    "relay_lag_s": ("relay_lag_s",),
    "relay_restarts": ("relay_restarts",),
    "held_rows": ("held_rows",),
    "broker_volume_share": ("broker_volume_used_bytes",),
    "sessions_surviving": ("sessions_surviving",),
    "label_with_key": ("label_with_key",),
    "label_without_key": ("label_without_key",),
}
_PROM_LINE = re.compile(r'^([A-Za-z_:][A-Za-z0-9_:]*)(\{(.*)\})?\s+([-+0-9.eE]+|NaN|[-+]Inf)\s*(\d+)?$')
_LABEL = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)="((?:[^"\\]|\\.)*)"')


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# --- baseline comparison -----------------------------------------------------

def _flatten(p: dict) -> dict:
    flat: dict = {}
    for k, v in p.items():
        if k in ("name", "baseline"):
            continue
        if k == "links" and isinstance(v, list):
            for link in v:
                if isinstance(link, dict) and "proxy" in link:
                    for pk, pv in (link.get("profile") or {}).items():
                        flat[f"links.{link['proxy']}.{pk}"] = pv
                else:
                    flat.setdefault("links", []).append(link)
        elif isinstance(v, dict):
            for sk, sv in v.items():
                flat[f"{k}.{sk}"] = sv
        else:
            flat[k] = v
    return flat


NO_LOSS_LINE = ("This soak runs with no loss: it does not compare on loss with the "
                "last packet-loss soak.")


def compare_baseline(params: dict) -> list[str]:
    cur = _flatten(params)
    base = params.get("baseline")
    if base is None:
        return [f"- {k}: NO-BASELINE (params {json.dumps(v)})" for k, v in sorted(cur.items())]
    b = _flatten(base)
    out = []
    for k in sorted(set(cur) | set(b)):
        if k in cur and k in b and cur[k] == b[k]:
            out.append(f"- {k}: SAME ({json.dumps(cur[k])})")
        else:
            out.append(f"- {k}: DIFFERENT params={json.dumps(cur.get(k, '<absent>'))} "
                       f"baseline={json.dumps(b.get(k, '<absent>'))}")
    return out


def write_prediction(params: dict, out: Path, sources: dict) -> None:
    lines = [f"# Prediction: soak {params['name']}", "",
             f"Written {now_utc()} before the first read.", "",
             NO_LOSS_LINE, "",
             f"- duration_s: {params['duration_s']}, read_interval_s: {params['read_interval_s']}, "
             f"read_timeout_s: {params['read_timeout_s']}",
             f"- kinds: {', '.join(params['kinds'])}",
             f"- labels: keyFilter on, policy set index {params['labels']['policySetIndex']}",
             "", "## Links", ""]
    for link in params["links"]:
        p = link["profile"]
        lines.append(f"- {link['proxy']}: {p['mechanism']}, "
                     f"latency {p['latency_ms']} ms, jitter {p['jitter_ms']} ms, "
                     f"bandwidth {p['bandwidth_kbps']} kbps; "
                     "loss: none (no loss setting on the link route; a follow-up)")
    lines += ["", "## Pass marks", ""]
    for m in soak_params.MEASURES:
        mark = params["pass_marks"].get(m)
        lines.append(f"- {m}: {'report only' if mark is None else soak_params.MEASURES[m] + ' ' + str(mark)}"
                     + ("" if _has_source(m, sources) else " (NO-SOURCE)"))
    st = params["stops"]
    lines += ["", "## Stops", "",
              f"- broker volume share above {st['broker_volume_share_max']} "
              f"(of {params['broker_volume_size_bytes']} bytes)",
              f"- a changed state on any of: {', '.join(st['case_record_ids']) or '(none listed)'}",
              "", "## Baseline comparison", ""] + compare_baseline(params)
    (out / "prediction.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --- sources and parsing -----------------------------------------------------

def load_sources(path: str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise soak_params.ParamError("--sources", f"cannot read {path}: {exc}") from exc
    m = data.get("measures") if isinstance(data, dict) else None
    if not isinstance(m, dict):
        raise soak_params.ParamError("--sources", "must be an object with a 'measures' object")
    for k, v in m.items():
        if k not in SOURCE_KEYS:
            raise soak_params.ParamError(f"--sources.{k}", f"unknown measure; one of {', '.join(SOURCE_KEYS)}")
        if v is None:
            continue
        if (not isinstance(v, dict) or not isinstance(v.get("url"), str)
                or not v["url"].startswith(("http://", "https://"))
                or not isinstance(v.get("parse"), dict)
                or v["parse"].get("type") not in ("prom", "json")):
            raise soak_params.ParamError(f"--sources.{k}", "needs url (http) and parse {type: prom|json, ...}")
    return {k: m.get(k) for k in SOURCE_KEYS}


def _has_source(measure: str, sources: dict) -> bool:
    return all(sources.get(k) for k in NEEDS[measure])


def parse_prom(text: str, rule: dict):
    want = rule.get("labels") or {}
    by = rule.get("by")
    total, groups, found = 0.0, {}, False
    for line in text.splitlines():
        m = _PROM_LINE.match(line.strip())
        if not m or m.group(1) != rule["metric"]:
            continue
        labels = dict(_LABEL.findall(m.group(3) or ""))
        if any(labels.get(k) != v for k, v in want.items()):
            continue
        try:
            val = float(m.group(4))
        except ValueError:
            continue
        found = True
        if by:
            groups[labels.get(by, "")] = groups.get(labels.get(by, ""), 0.0) + val
        else:
            total += val
    if not found:
        raise ValueError(f"metric {rule['metric']} not in the response")
    return groups if by else total


def parse_json(text: str, rule: dict):
    v = json.loads(text)
    for part in rule["path"].split(".") if rule.get("path") else []:
        v = v[int(part)] if isinstance(v, list) else v[part]
    return v


def fetch(url: str, timeout: float) -> str:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - a GET, by design
        return r.read().decode("utf-8", "replace")


def read_one(src: dict, timeout: float) -> tuple:
    """(value, error) for one source. A timeout is its own error string."""
    try:
        text = fetch(src["url"], timeout)
        rule = src["parse"]
        return (parse_prom(text, rule) if rule["type"] == "prom" else parse_json(text, rule)), None
    except (socket.timeout, TimeoutError):
        return None, "timeout"
    except urllib.error.URLError as exc:
        return None, "timeout" if isinstance(exc.reason, (socket.timeout, TimeoutError)) else f"error: {exc.reason}"
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        return None, f"error: {type(exc).__name__}: {exc}"


# --- evaluation --------------------------------------------------------------

def _scalars(v) -> list:
    if isinstance(v, dict):
        return [x for x in (_scalars(i) for i in v.values()) for x in x]
    return [float(v)] if isinstance(v, (int, float)) and not isinstance(v, bool) else []


def derive(last: dict, params: dict) -> dict:
    """measure -> value (number, dict, or None when not yet readable)."""
    vals = {}
    for m in NEEDS:
        if m == "delivery":
            s, p = last.get("delivery_sent"), last.get("delivery_projected")
            if s is None or p is None:
                vals[m] = None
            elif isinstance(s, dict) and isinstance(p, dict):
                vals[m] = {k: (p.get(k, 0.0) / s[k] if s[k] else None) for k in s}
                vals[m] = {k: v for k, v in vals[m].items() if v is not None} or None
            elif isinstance(s, (int, float)) and isinstance(p, (int, float)):
                vals[m] = p / s if s else None
            else:
                vals[m] = None
        elif m == "broker_volume_share":
            u = last.get("broker_volume_used_bytes")
            vals[m] = None if not isinstance(u, (int, float)) else u / params["broker_volume_size_bytes"]
        else:
            vals[m] = last.get(m)
    return vals


def verdict(measure: str, value, mark, has_source: bool) -> str:
    if not has_source:
        return "NO-SOURCE"
    if mark is None:
        return "REPORT ONLY"
    nums = _scalars(value)
    if not nums:
        return "FAIL"
    ok = all(n >= mark if soak_params.MEASURES[measure] == "min" else n <= mark for n in nums)
    return "PASS" if ok else "FAIL"


def run(params: dict, sources: dict, out: Path, sleep=time.sleep, clock=time.monotonic) -> int:
    out.mkdir(parents=True, exist_ok=True)
    write_prediction(params, out, sources)
    reads = (out / "reads.jsonl").open("a", encoding="utf-8")
    interval, duration = float(params["read_interval_s"]), float(params["duration_s"])
    timeout = float(params["read_timeout_s"])
    watch = set(params["stops"]["case_record_ids"])
    first_state: dict = {}
    last: dict = {}
    t0, n, stop = clock(), 0, None
    while stop is None:
        n += 1
        for key in SOURCE_KEYS:
            src = sources.get(key)
            rec = {"t": now_utc(), "round": n, "source": key}
            if not src:
                rec.update(status="NO-SOURCE", value=None)
            else:
                val, err = read_one(src, timeout)
                rec.update(url=src["url"], value=val)
                if err:
                    rec["error"] = err
                else:
                    last[key] = val
                    if key == "case_states" and isinstance(val, dict):
                        for cid in watch & set(val):
                            if cid not in first_state:
                                first_state[cid] = val[cid]
                            elif val[cid] != first_state[cid]:
                                stop = stop or (rec["t"], n, f"case record {cid} changed state: "
                                                f"{first_state[cid]!r} -> {val[cid]!r}")
            reads.write(json.dumps(rec) + "\n")
            reads.flush()
        share = derive(last, params)["broker_volume_share"]
        if stop is None and share is not None and share > params["stops"]["broker_volume_share_max"]:
            stop = (now_utc(), n, f"broker volume share {share:.4f} above "
                    f"{params['stops']['broker_volume_share_max']}")
        nxt = n * interval
        if stop is not None or nxt > duration:
            break
        sleep(max(0.0, t0 + nxt - clock()))
    reads.close()
    if stop:
        (out / "stop.md").write_text(
            f"# Stop\n\nRead round {stop[1]} at {stop[0]}: {stop[2]}.\n"
            "The checker changed nothing; see reads.jsonl for the round.\n", encoding="utf-8")
    code = summarise(params, sources, last, out, stop)
    return 4 if stop else code


def summarise(params: dict, sources: dict, last: dict, out: Path, stop) -> int:
    vals = derive(last, params)
    lines = [f"# Summary: soak {params['name']}", "", NO_LOSS_LINE, "",
             f"Stopped early: {stop[2]}" if stop else "Ran to duration_s.", "",
             "| measure | last value | pass mark | result |", "|---|---|---|---|"]
    failed = False
    for m in NEEDS:
        has = _has_source(m, sources)
        mark = params["pass_marks"].get(m)
        v = verdict(m, vals[m], mark, has)
        failed |= v == "FAIL"
        lines.append(f"| {m} | {json.dumps(vals[m]) if has else 'NO-SOURCE'} | "
                     f"{'none' if mark is None else mark} | {v} |")
    if params["stops"]["case_record_ids"] and not sources.get("case_states"):
        lines += ["", "case_states: NO-SOURCE; the case record ids in stops were not watched."]
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 1 if failed else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("params")
    ap.add_argument("--sources", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    try:
        params = soak_params.load(args.params)
        sources = load_sources(args.sources)
    except soak_params.ParamError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    return run(params, sources, Path(args.out))


if __name__ == "__main__":
    sys.exit(main())
