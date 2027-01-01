#!/usr/bin/env python3
"""Print the chart's exerciseControl.sequences fragment for one soak.

  make_sequences.py params.json [--release R] [--pep-url URL]
                    [--pep-uplink uplink-<id>] [--pep-children id,id]
                    [--format yaml|json]

Two sequences, <name>on (one POST per link) and <name>off (one POST per link
with an empty toxics object). Every step goes to ONE gateway's link route:
POST <pep-url>/proxies/uplink is that gateway's own uplink (--pep-uplink) and
POST <pep-url>/proxies/<id> is the link uplink-<id> of a direct child tier
(--pep-children, or pep_children in the params file). The body is the complete
desired state, {"toxics": {latency_ms, jitter_ms, bandwidth_kb_s}}; 0 removes
a toxic. A step carries no header, token or credential: the control service
adds the session (demo fix/exercise-link-steps-via-pep). No loss setting
exists on the link route (a follow-up), so the soak runs with no loss.
No waits. Exit 0 ok, 2 a refusal naming the field, 3 netem (a node write, no
sequence). --toxiproxy-host and --port are refused.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import soak_params  # noqa: E402
import control  # noqa: E402  (the repo's own validator, not a copy)

NETEM_MSG = "netem is a node write, outside the chart; no sequence emitted"
# gateway/pep.py WAN_TOXIC_BOUNDS (inclusive); a test compares them with pep's own
BOUNDS = {"latency_ms": 60000, "jitter_ms": 60000, "bandwidth_kb_s": 1000000}
PEP_URL_RE = re.compile(r"http://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?")


def toxics_for(i: int, profile: dict) -> dict:
    """The complete desired state of one link, as the route's body wants it."""
    w = f"links[{i}].profile"
    for f in ("latency_ms", "jitter_ms"):
        v = profile[f]
        if v != int(v):
            raise soak_params.ParamError(f"{w}.{f}", "must be a whole number of milliseconds")
    kbps = profile["bandwidth_kbps"]
    t = {"latency_ms": int(profile["latency_ms"]), "jitter_ms": int(profile["jitter_ms"]),
         "bandwidth_kb_s": max(1, round(kbps / 8)) if kbps > 0 else 0}
    field = {"latency_ms": "latency_ms", "jitter_ms": "jitter_ms", "bandwidth_kb_s": "bandwidth_kbps"}
    for k, bound in BOUNDS.items():
        if not 0 <= t[k] <= bound:
            raise soak_params.ParamError(
                f"{w}.{field[k]}", f"{k} {t[k]} is outside the route's bound 0..{bound}")
    return t


def check_profile(i: int, profile: dict) -> None:
    w = f"links[{i}].profile"
    if profile["mechanism"] != "link-route":
        raise soak_params.ParamError(f"{w}.mechanism", "must be link-route")
    if profile["loss_rate"] != 0:
        raise soak_params.ParamError(
            f"{w}.loss_rate", "the link route has no loss setting; a follow-up")
    if not (profile["latency_ms"] > 0 or profile["bandwidth_kbps"] > 0):
        raise soak_params.ParamError(f"{w}", "link-route needs latency_ms > 0 or bandwidth_kbps > 0")


def check_pep_url(url: str) -> None:
    if "-toxiproxy" in url:
        raise soak_params.ParamError("--pep-url", "must not name toxiproxy: the soak goes through the gateway")
    if not PEP_URL_RE.fullmatch(url):
        raise soak_params.ParamError(
            "--pep-url", "must be plain http://host[:port], no path, query or '@'")


def route_path(i: int, proxy: str, pep_uplink: str | None, children: tuple) -> str:
    if pep_uplink and proxy == pep_uplink:
        return "/proxies/uplink"
    if proxy.startswith("uplink-") and proxy[len("uplink-"):] in children:
        return "/proxies/" + proxy[len("uplink-"):]
    raise soak_params.ParamError(
        f"links[{i}].proxy",
        f"{proxy} is not reachable from the gateway at --pep-url: it is neither the "
        "gateway's own uplink (--pep-uplink) nor uplink-<id> of a direct child (--pep-children)")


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
                    "--pep-url", f"url {s['url']!r} must not carry credentials ('@')")
            if "-toxiproxy" in s["url"]:
                raise soak_params.ParamError(
                    "--pep-url", f"url {s['url']!r} must not name toxiproxy")


def build(params: dict, pep_url: str, pep_uplink: str | None = None,
          children: tuple | list | None = None) -> dict:
    pep_url = pep_url.rstrip("/")
    check_pep_url(pep_url)
    if children is None:
        children = params.get("pep_children", [])
    children = tuple(children)
    on, off = [], []
    for i, link in enumerate(params["links"]):
        prof = link["profile"]
        if prof["mechanism"] == "netem":
            raise NetemError()
        check_profile(i, prof)
        url = pep_url + route_path(i, link["proxy"], pep_uplink, children)
        on.append({"method": "POST", "url": url, "body": {"toxics": toxics_for(i, prof)},
                   "name": f"degrade {link['proxy']}"})
        off.append({"method": "POST", "url": url, "body": {"toxics": {}},
                    "name": f"restore {link['proxy']}"})
    n = params["name"]
    seqs = {
        f"{n}on": {"label": f"Soak {n}: degrade the links", "steps": on},
        f"{n}off": {"label": f"Soak {n}: restore the links", "steps": off},
    }
    check_sequences(seqs)
    run_control_loader(seqs, pep_url)
    return seqs


def run_control_loader(seqs: dict, pep_url: str) -> None:
    """The service's own loader is the last word where it can be. A control.py
    from demo fix/exercise-link-steps-via-pep or later has LinkControl and
    refuses a link step without it, so it is given one for pep_url. A master
    control.py predates that and takes a link step as any http step; it is run
    as it is. Nothing else here differs: the steps are the same."""
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "sequences.json"
        f.write_text(json.dumps(seqs), encoding="utf-8")
        try:
            if hasattr(control, "LinkControl"):
                control.load_sequences(f, control.LinkControl(pep_url=pep_url, subject="soak-check"))
            else:
                control.load_sequences(f)
        except control.AdapterConfigError as exc:
            raise soak_params.ParamError("sequences", str(exc)) from exc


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
    ap.add_argument("--release", default="release", help="helm release name (default: release)")
    ap.add_argument("--pep-url", default=None,
                    help="the chosen gateway, plain http://host[:port] (default http://<release>-pep:8080)")
    ap.add_argument("--pep-uplink", default=None,
                    help="uplink-<id>: the chosen gateway's own uplink, sent to /proxies/uplink")
    ap.add_argument("--pep-children", default=None,
                    help="comma-separated direct child tier ids (default: pep_children of the params file)")
    ap.add_argument("--format", choices=("yaml", "json"), default="yaml")
    ap.add_argument("--toxiproxy-host", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--port", default=None, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    for opt, val in (("--toxiproxy-host", args.toxiproxy_host), ("--port", args.port)):
        if val is not None:
            print(f"refused: {opt}: the soak goes through the gateway's link route; "
                  "use --pep-url", file=sys.stderr)
            return 2
    pep_url = args.pep_url or f"http://{args.release}-pep:8080"
    try:
        params = soak_params.load(args.params)
        if args.pep_uplink is not None and not soak_params.PROXY_RE.fullmatch(args.pep_uplink):
            raise soak_params.ParamError("--pep-uplink", "must be uplink-<tier id>")
        children = None
        if args.pep_children is not None:
            children = [c.strip() for c in args.pep_children.split(",") if c.strip()]
            for c in children:
                if not soak_params.TIER_ID_RE.fullmatch(c):
                    raise soak_params.ParamError("--pep-children", f"{c!r} is not a tier id")
        seqs = build(params, pep_url, args.pep_uplink, children)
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
