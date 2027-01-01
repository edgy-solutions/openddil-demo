#!/usr/bin/env python3
"""Print the chart's exerciseControl.sequences fragment for one soak.

  make_sequences.py params.json [--toxiproxy-host H] [--port N] [--release R]
                                [--format yaml|json]

Two sequences, <name>on (one POST per link per toxic) and <name>off (one
DELETE per toxic). No waits: toxics persist until removed. Exit 0 ok, 2 a
refusal naming the field, 3 netem (a node write, no sequence).
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import soak_params  # noqa: E402
import control  # noqa: E402  (the repo's own validator, not a copy)

NETEM_MSG = "netem is a node write, outside the chart; no sequence emitted"
STREAM = "upstream"  # the produce direction: bridge -> parent broker


def toxics_for(profile: dict) -> list[dict]:
    """The toxics one link needs: {name, type, stream, toxicity, attributes}."""
    mech = profile["mechanism"]
    out: list[dict] = []
    if mech == "toxiproxy-timeout":
        out.append({"name": "soak-timeout", "type": "timeout", "stream": STREAM,
                    "toxicity": float(profile["loss_rate"]), "attributes": {"timeout": 0}})
    elif mech == "toxiproxy-reset-peer":
        out.append({"name": "soak-reset-peer", "type": "reset_peer", "stream": STREAM,
                    "toxicity": float(profile["loss_rate"]), "attributes": {"timeout": 0}})
    elif mech == "toxiproxy-slicer":
        out.append({"name": "soak-slicer", "type": "slicer", "stream": STREAM,
                    "toxicity": 1.0,
                    "attributes": {"average_size": 64, "size_variation": 32, "delay": 1000}})
    if profile["latency_ms"] > 0 or mech == "toxiproxy-latency-only":
        out.append({"name": "soak-latency", "type": "latency", "stream": STREAM,
                    "toxicity": 1.0,
                    "attributes": {"latency": int(profile["latency_ms"]),
                                   "jitter": int(profile["jitter_ms"])}})
    if profile["bandwidth_kbps"] > 0:
        # toxiproxy's rate is KB/s; the params are kilobits/s
        out.append({"name": "soak-bandwidth", "type": "bandwidth", "stream": STREAM,
                    "toxicity": 1.0,
                    "attributes": {"rate": max(1, round(profile["bandwidth_kbps"] / 8))}})
    return out


def check_profile(i: int, profile: dict) -> None:
    w = f"links[{i}].profile"
    mech = profile["mechanism"]
    if mech not in ("toxiproxy-timeout", "toxiproxy-reset-peer") and profile["loss_rate"] != 0:
        raise soak_params.ParamError(
            f"{w}.loss_rate", f"only timeout and reset-peer use it; must be 0 for {mech}")
    if mech == "toxiproxy-latency-only" and profile["latency_ms"] <= 0:
        raise soak_params.ParamError(f"{w}.latency_ms", "must be > 0 for toxiproxy-latency-only")


def check_sequences(seqs: dict) -> None:
    """The control service's own rules, ahead of load_sequences, with the field named."""
    for name, seq in seqs.items():
        if not control.SEQUENCE_NAME_RE.fullmatch(name):
            raise soak_params.ParamError("name", f"sequence name {name!r} must match [a-z]{{1,32}}")
        if name in control.ALLOWED_OPS or name == "reset":
            raise soak_params.ParamError("name", f"sequence name {name!r} collides with a built-in op")
        if len(seq["steps"]) > control.SEQUENCE_MAX_STEPS:
            raise soak_params.ParamError(
                "links", f"sequence {name!r} would have {len(seq['steps'])} steps; "
                f"at most {control.SEQUENCE_MAX_STEPS}")
        for s in seq["steps"]:
            if "@" in s["url"]:
                raise soak_params.ParamError(
                    "--toxiproxy-host", f"url {s['url']!r} must not carry credentials ('@')")


def build(params: dict, host: str, port: int) -> dict:
    base = f"http://{host}:{port}"
    on, off = [], []
    for i, link in enumerate(params["links"]):
        prof = link["profile"]
        if prof["mechanism"] == "netem":
            raise NetemError()
        check_profile(i, prof)
        for t in toxics_for(prof):
            on.append({"method": "POST", "url": f"{base}/proxies/{link['proxy']}/toxics",
                       "body": t, "name": f"add {t['name']} on {link['proxy']}"})
            off.append({"method": "DELETE",
                        "url": f"{base}/proxies/{link['proxy']}/toxics/{t['name']}",
                        "body": {}, "name": f"remove {t['name']} from {link['proxy']}"})
    n = params["name"]
    seqs = {
        f"{n}on": {"label": f"Soak {n}: degrade the links", "steps": on},
        f"{n}off": {"label": f"Soak {n}: restore the links", "steps": off},
    }
    check_sequences(seqs)
    with tempfile.TemporaryDirectory() as d:  # the service's own loader is the last word
        f = Path(d) / "sequences.json"
        f.write_text(json.dumps(seqs), encoding="utf-8")
        try:
            control.load_sequences(f)
        except control.AdapterConfigError as exc:
            raise soak_params.ParamError("sequences", str(exc)) from exc
    return seqs


class NetemError(Exception):
    pass


def render_yaml(seqs: dict) -> str:
    """JSON scalars are YAML, so each step is one flow mapping line."""
    lines = ["exerciseControl:", "  sequences:"]
    for name, seq in seqs.items():
        lines += [f"    {name}:", f"      label: {json.dumps(seq['label'])}", "      steps:"]
        lines += [f"        - {json.dumps(s)}" for s in seq["steps"]]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("params")
    ap.add_argument("--toxiproxy-host", default=None,
                    help="default <release>-toxiproxy")
    ap.add_argument("--release", default="release", help="helm release name (default: release)")
    ap.add_argument("--port", type=int, default=8475)
    ap.add_argument("--format", choices=("yaml", "json"), default="yaml")
    args = ap.parse_args(argv)
    host = args.toxiproxy_host or f"{args.release}-toxiproxy"
    try:
        params = soak_params.load(args.params)
        seqs = build(params, host, args.port)
    except NetemError:
        print(NETEM_MSG, file=sys.stderr)
        return 3
    except soak_params.ParamError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(json.dumps(seqs, indent=2) + "\n" if args.format == "json" else render_yaml(seqs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
