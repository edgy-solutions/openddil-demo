#!/usr/bin/env python3
"""Helpers for run.sh. Stdlib only.

  envelope <case_dir>            print the harness input line for a case
  normalise <case_dir> [--bless] read the harness output line on stdin, mask
                                 the nondeterministic fields, print key-sorted JSON
"""
import json, os, re, sys

UUID4 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
# RFC 3339 date-time, as now() and ts_format emit it.
RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")

UUID_TOKEN = "<UUID_V4>"
TIME_TOKEN = "<RFC3339_NOW>"


def envelope(case):
    doc = json.load(open(os.path.join(case, "input.json")))
    mp = os.path.join(case, "meta.json")
    meta = json.load(open(mp)) if os.path.exists(mp) else {}
    print(json.dumps({"doc": doc, "meta": meta}))


def get_parent(obj, path):
    parts = path.split(".")
    for p in parts[:-1]:
        if not isinstance(obj, dict) or p not in obj:
            return None, None
        obj = obj[p]
    return (obj, parts[-1]) if isinstance(obj, dict) and parts[-1] in obj else (None, None)


def mask(out, path, rx, token, what):
    parent, key = get_parent(out, path)
    if parent is None:
        return None
    v = parent[key]
    if not (isinstance(v, str) and rx.match(v)):
        return "%s at %s is not a %s: %r" % (path, path, what, v)
    parent[key] = token
    return None


def normalise(case):
    raw = sys.stdin.read().strip()
    out = json.loads(raw)
    problems = []
    # ONLY the fields fed by uuid_v4() and now() are masked. Each is first
    # checked for the right shape, so a mapping that starts emitting garbage
    # there fails instead of being hidden behind a token.
    # An absent field is not masked and not an error: the golden then pins
    # its absence (the failing-mapping cases).
    #  - doc.event_id            <- uuid_v4()
    #  - doc.provenance.ingest_time <- now(), always
    doc = out.get("doc")
    if isinstance(doc, dict):
        for path, rx, tok, what in (
            ("event_id", UUID4, UUID_TOKEN, "UUID v4"),
            ("provenance.ingest_time", RFC3339, TIME_TOKEN, "RFC 3339 time"),
        ):
            p = mask(doc, path, rx, tok, what)
            if p:
                problems.append(p)
        # Fields that are now() only on some inputs (sim-time input, below
        # 1e9 seconds, is replaced by now()). The case lists them in
        # `mask-now`, one dotted path per line, relative to doc. Listing is
        # per case so that a real timestamp passed through from an epoch
        # input stays UNMASKED and pinned.
        mn = os.path.join(case, "mask-now")
        if os.path.exists(mn):
            for line in open(mn).read().split():
                p = mask(doc, line, RFC3339, TIME_TOKEN, "RFC 3339 time")
                if p:
                    problems.append(p)
                elif get_parent(doc, line)[0] is None:
                    problems.append("mask-now path %s not in output" % line)
    if problems:
        for p in problems:
            print("MASKFAIL " + p, file=sys.stderr)
        sys.exit(3)
    print(json.dumps(out, sort_keys=True, indent=2))


if __name__ == "__main__":
    cmd, case = sys.argv[1], sys.argv[2]
    {"envelope": envelope, "normalise": normalise}[cmd](case)
