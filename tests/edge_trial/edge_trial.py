#!/usr/bin/env python3
"""Edge trial harness, draft. See README.md.

  edge_trial.py run --bootstrap H:P --scenario medium --mode refined --mapping as-built --phases smoke --workers 1
  edge_trial.py mix --scenario medium
  edge_trial.py measure --candidate redpanda --scenario 1 --profile reduced --out DIR
"""
import argparse
import json
import sys


def _cpu_modes(text):
    modes = [x.strip() for x in text.split(",")]
    bad = [x for x in modes if x not in ("combined", "write", "read")]
    if not text.strip() or bad:
        raise argparse.ArgumentTypeError(
            f"expected a comma-separated list drawn from combined,write,read; got {text!r}")
    return modes


def main(argv=None):
    ap = argparse.ArgumentParser(prog="edge_trial.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--bootstrap", required=True, metavar="H:P")
    r.add_argument("--scenario", default="medium")
    r.add_argument("--mode", choices=["raw", "refined"], required=True)
    r.add_argument("--mapping", choices=["as-built", "planning-arithmetic"], default="as-built")
    r.add_argument("--phases", choices=["smoke", "trial"], default="smoke")
    r.add_argument("--workers", type=int, default=1)
    r.add_argument("--retention", choices=["today", "proposed"], default="today")
    r.add_argument("--disk-bytes", type=int, default=None)
    r.add_argument("--container", default=None, help="container for docker stats (CPUPerc, MemUsage only)")
    r.add_argument("--out", default=None)
    r.add_argument("--reuse", action="store_true")
    r.add_argument("--keep", action="store_true")
    r.add_argument("--filler", choices=["random", "text"], default="random")
    r.add_argument("--producer-conf", action="append", metavar="K=V", help="override a producer setting")
    r.add_argument("--link-mbit", type=float, default=10.0, help="bridge link rate; 0 is unlimited")
    t = r.add_argument_group("trial phases")
    t.add_argument("--m", type=float, default=40.0, help="fill and disk-full multiplier M")
    t.add_argument("--warm-s", type=int, default=600)
    t.add_argument("--steady-s", type=int, default=900)
    t.add_argument("--cut-s", type=int, default=3600)
    t.add_argument("--cut-mult", type=float, default=1.0)
    t.add_argument("--fill-bytes", type=int, default=None)
    t.add_argument("--fill-max-s", type=int, default=None)
    t.add_argument("--restore-limit-s", type=int, default=14400)
    t.add_argument("--diskfull-limit-s", type=int, default=86400)
    me = sub.add_parser("measure", help="one yardstick scenario (or one fill step) against one candidate")
    me.add_argument("--candidate", choices=["redpanda", "redpanda-edge", "kafka", "kafka-native", "nisshi"], required=True)
    me.add_argument("--scenario", type=int, choices=range(1, 11), metavar="N")
    me.add_argument("--fill-step", type=float, metavar="GB", help="scenarios 4 and 6: the retained payload mark, GB")
    me.add_argument("--filler", choices=["random", "text"], default="random", help="scenario 4 filler")
    me.add_argument("--profile", choices=["full", "reduced"], default="full")
    me.add_argument("--out", required=True)
    me.add_argument("--cpu-modes", type=_cpu_modes, default=None, metavar="LIST",
                    help="scenario 5 only; runs only these modes (comma-separated from combined,write,read); "
                         "default is every mode in the profile")
    me.add_argument("--max-hold-s", type=float, default=7000)
    me.add_argument("--write", action="store_true", help="assemble candidates/<name>.json from measure.json")
    me.add_argument("--provisional", metavar="PROVENANCE", default=None,
                    help="with --write: mark the candidate provisional; the text says which run, suite and harness commits")
    me.add_argument("--cleanup", action="store_true", help="docker compose down -v for this candidate's project")
    m = sub.add_parser("mix")
    m.add_argument("--scenario", default="medium")
    a = ap.parse_args(argv)

    from edge_trial import mix  # the package next to this file

    if a.cmd == "measure":
        from edge_trial import measure
        return measure.main(a)

    if a.cmd == "mix":
        print(mix.table(mix.load_scenario(a.scenario)))
        return 0
    if a.retention == "proposed" and not a.disk_bytes:
        ap.error("--retention proposed needs --disk-bytes")
    from edge_trial import run as runner

    sc = mix.load_scenario(a.scenario)
    print(mix.table(sc), flush=True)
    summary = runner.run(a)
    for p in summary["phases"]:
        print(json.dumps({k: p[k] for k in ("name", "duration_s", "multiplier", "produce_errors", "latency_ms",
                                            "peak_bridge_lag", "generator_bound")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
