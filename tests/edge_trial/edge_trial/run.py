"""A run: topics, workers, bridge, sampler, phases, and the three output files."""
import datetime
import json
import pathlib
import queue
import sys
import time

import confluent_kafka
from confluent_kafka.admin import AdminClient, NewTopic

from . import load_json, shares
from .bridge import Bridge
from .loadgen import INTERVAL_S, hist_percentile, start_workers
from .mix import load_scenario, totals
from .sampler import Sampler

LABELS = ("A", "B", "C", "D", "H")
BRIDGE_GROUP = "edge-trial-bridge"


def iso(t=None):
    d = datetime.datetime.fromtimestamp(t, datetime.timezone.utc) if t else datetime.datetime.now(datetime.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# ---- phase lists -----------------------------------------------------------

def smoke_phases(a=None):
    return [{"name": "smoke", "mult": 0.1, "bridge": True, "max_s": 30}]


def trial_phases(a):
    """warm, fill, steady, cut, restore, diskfull, as in the design. Written, not run tonight.

    Raw mode does not fit an H1 disk, so it goes straight to diskfull."""
    mode_tot = totals(load_scenario(a.scenario), a.mode)["total"]
    m = a.m
    fill_bytes = a.fill_bytes or mode_tot["week_bytes"]
    fill_max = a.fill_max_s or int(fill_bytes / (mode_tot["bytes_s"] * m) * 1.25)
    diskfull = {"name": "diskfull", "mult": m, "bridge": False, "max_s": a.diskfull_limit_s, "until": "refusal_or_trim"}
    if a.mode == "raw":
        return [diskfull]
    return [
        {"name": "warm", "mult": 1.0, "bridge": True, "max_s": a.warm_s},
        {"name": "fill", "mult": m, "bridge": True, "max_s": fill_max, "until": "fill_bytes", "fill_bytes": fill_bytes},
        {"name": "steady", "mult": 1.0, "bridge": True, "max_s": a.steady_s},
        {"name": "cut", "mult": a.cut_mult, "bridge": False, "max_s": a.cut_s},
        {"name": "restore", "mult": 1.0, "bridge": True, "max_s": a.restore_limit_s, "until": "caught_up"},
        diskfull,
    ]


PHASE_LISTS = {"smoke": smoke_phases, "trial": trial_phases}


# ---- topics ----------------------------------------------------------------

def used_topics(mapping, mode):
    seen = []
    for lab in LABELS:
        t = mapping["topics"][lab][mode]
        if t not in seen:
            seen.append(t)
    return seen


def create_topics(admin, defs, cfgs, reuse):
    """Create every topic; never rely on auto-create. Returns the names this run created."""
    md = admin.list_topics(timeout=15)
    to_create = []
    for name, d in defs.items():
        have = md.topics.get(name)
        if have is not None and have.error is None:
            if reuse and len(have.partitions) == d["partitions"]:
                continue
            why = "partition count differs" if reuse else "it exists (use --reuse to accept)"
            raise SystemExit(f"topic {name} stops the run: {why}")
        to_create.append(NewTopic(name, d["partitions"], 1, config=cfgs[name]))
    for name, f in admin.create_topics(to_create, operation_timeout=30).items():
        f.result(timeout=60)
    created = [t.topic for t in to_create]
    deadline = time.time() + 30
    while time.time() < deadline:
        md = admin.list_topics(timeout=10)
        if all(n in md.topics and md.topics[n].error is None and len(md.topics[n].partitions) == defs[n]["partitions"]
               for n in created):
            break
        time.sleep(0.5)
    return created


# ---- merging ----------------------------------------------------------------

class PhaseAcc:
    def __init__(self, ph):
        self.ph = ph
        self.start = time.time()
        self.end = None
        self.stopped = None  # when the workers stopped, for the last phase only
        self.lines = 0
        self.streams = {}
        self.hist = {}
        self.lat_max = 0.0
        self.errors = {}
        self.stalls = 0
        self.peak_lag = 0
        self.adv = []
        self.bound_run = 0
        self.bound = False
        self.ended_by = None
        self.ok_bytes = 0

    def add(self, line, counts_time=True):
        if counts_time:
            self.lines += 1
        for lab, s in line["streams"].items():
            a = self.streams.setdefault(lab, {"target_n": 0, "ok_n": 0, "target_bytes": 0, "ok_bytes": 0})
            for f in a:
                a[f] += s[f]
            self.ok_bytes += s["ok_bytes"]
        for b, n in line["_hist"].items():
            self.hist[b] = self.hist.get(b, 0) + n
        self.lat_max = max(self.lat_max, line["latency_ms"]["max"] or 0.0)
        for e, n in line["errors"].items():
            self.errors[e] = self.errors.get(e, 0) + n
        self.stalls += line["stalls"]
        lag = (line.get("bridge") or {}).get("lag")
        if lag is not None:
            self.peak_lag = max(self.peak_lag, lag)

    def summary(self):
        # Rates divide by wall time. The last phase runs until the workers stop,
        # so its final (drain) line's counts are covered by its duration.
        stop = self.stopped or self.end
        dur = max((stop - self.start) if stop else self.lines * INTERVAL_S, 1e-9)
        streams = {}
        for lab, s in self.streams.items():
            ratio = s["ok_n"] / s["target_n"] if s["target_n"] else None
            streams[lab] = {"target_rps": round(s["target_n"] / dur, 3), "achieved_rps": round(s["ok_n"] / dur, 3),
                            "target_n": s["target_n"], "achieved_n": s["ok_n"], "ratio": ratio,
                            "target_bytes": s["target_bytes"], "achieved_bytes": s["ok_bytes"]}
        return {
            "name": self.ph["name"], "start": iso(self.start), "end": iso(self.end) if self.end else None,
            "duration_s": round(dur, 3), "multiplier": self.ph["mult"], "bridge": self.ph["bridge"],
            "ended_by": self.ended_by, "streams": streams,
            "latency_ms": {"p50": hist_percentile(self.hist, 0.50), "p99": hist_percentile(self.hist, 0.99),
                           "max": self.lat_max if self.hist else None},
            "errors": self.errors, "produce_errors": sum(self.errors.values()), "stalls": self.stalls,
            "peak_bridge_lag": self.peak_lag, "generator_bound": self.bound,
            "low_watermark_advances": self.adv,
        }


def merge(reps, k, interval):
    streams, hist, errors = {}, {}, {}
    lat_max, stalls, qlen, cpus = 0.0, 0, 0, []
    for r in reps:
        for lab, s in r["streams"].items():
            a = streams.setdefault(lab, {"target_n": 0, "ok_n": 0, "target_bytes": 0, "ok_bytes": 0})
            for f in a:
                a[f] += s[f]
        for b, n in r["hist"].items():
            hist[b] = hist.get(b, 0) + n
        for e, n in r["errors"].items():
            errors[e] = errors.get(e, 0) + n
        lat_max = max(lat_max, r["lat_max_ms"])
        stalls += r["stalls"]
        qlen += r["queue_len"]
        cpus.append(r["cpu_s"] / interval)
    return {
        "k": k, "streams": streams, "_hist": hist, "errors": errors, "stalls": stalls, "queue_len": qlen,
        "latency_ms": {"p50": hist_percentile(hist, 0.5), "p99": hist_percentile(hist, 0.99),
                       "max": lat_max if hist else None},
        "gen_cpu_per_worker": [round(c, 3) for c in cpus],
        "gen_cpu_mean": round(sum(cpus) / len(cpus), 3) if cpus else None,
    }


# ---- the run ------------------------------------------------------------------

def run(a):
    scenario = load_scenario(a.scenario)
    mapping = load_json("mappings", a.mapping)
    topics_doc = load_json("topics", "edge-topics")
    mode = a.mode
    phases = PHASE_LISTS[a.phases](a)
    names = used_topics(mapping, mode)
    defs = {n: topics_doc["topics"][n] for n in names}
    cfgs, plan = shares.configs(defs, a.retention, a.disk_bytes)
    out = pathlib.Path(a.out or pathlib.Path("edge-trial-runs") / datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    out.mkdir(parents=True, exist_ok=True)
    producer_overrides = dict(kv.split("=", 1) for kv in (a.producer_conf or []))
    link_bps = a.link_mbit * 1e6 if a.link_mbit else None

    runjson = {
        "scenario": scenario, "mapping": mapping, "mode": mode, "phases_name": a.phases, "phases": phases,
        "retention_profile": a.retention, "disk_bytes": a.disk_bytes, "retention_plan": plan,
        "topics": {n: {"partitions": defs[n]["partitions"], "config": cfgs[n]} for n in names},
        "settings": {"workers": a.workers, "filler": a.filler, "producer_conf": producer_overrides,
                     "link_mbit": a.link_mbit, "bridge_group": BRIDGE_GROUP, "interval_s": INTERVAL_S,
                     "reuse": a.reuse, "keep": a.keep, "container": a.container},
        "bootstrap": a.bootstrap,
        "confluent_kafka_version": confluent_kafka.version()[0],
        "librdkafka_version": confluent_kafka.libversion()[0],
        "started": iso(), "phase_times": [],
    }

    def save_run():
        (out / "run.json").write_text(json.dumps(runjson, indent=2, default=str) + "\n")

    save_run()
    admin = AdminClient({"bootstrap.servers": a.bootstrap})
    created = create_topics(admin, defs, cfgs, a.reuse)
    bridge = Bridge(a.bootstrap, names, link_bps, BRIDGE_GROUP)
    sampler = Sampler(a.bootstrap, names, [BRIDGE_GROUP], a.container, INTERVAL_S)
    cfg = {"bootstrap": a.bootstrap, "scenario": scenario, "mapping": mapping, "mode": mode,
           "filler": a.filler, "producer_conf": producer_overrides, "interval_s": INTERVAL_S}
    procs = []
    accs = []
    try:
        procs, mult, t0, stop, q = start_workers(cfg, a.workers)
        ready = 0
        deadline = time.time() + 90
        while ready < a.workers:
            if time.time() > deadline or not all(p.is_alive() for p in procs):
                raise SystemExit("a worker did not become ready")
            try:
                r = q.get(timeout=0.5)
            except queue.Empty:
                continue
            ready += 1 if "ready" in r else 0
        sampler.start()
        bridge.start()
        start = time.time() + 1.0
        t0.value = start
        metrics = open(out / "metrics.jsonl", "w", buffering=1)
        pending = {}

        def collect(k, deadline):
            got = pending.setdefault(k, {})
            while len(got) < a.workers and time.time() < deadline:
                try:
                    r = q.get(timeout=0.2)
                except queue.Empty:
                    continue
                if "ready" not in r:
                    pending.setdefault(r["k"], {})[r["worker"]] = r
            return list(pending.pop(k).values())

        def enter(i, at=None):
            ph = phases[i]
            acc = PhaseAcc(ph)
            if at is not None:
                acc.start = at  # the first phase starts when the workers do (t0), not before
            accs.append(acc)
            mult.value = ph["mult"]
            (bridge.resume if ph["bridge"] else bridge.pause)()
            runjson["phase_times"].append({"name": ph["name"], "start": iso(acc.start)})
            save_run()
            return acc

        def write_line(acc, line, reps, snap, final=False):
            br = (snap.get("groups") or {}).get(BRIDGE_GROUP) or {}
            line.update({"t": iso(), "phase": acc.ph["name"], "mult": acc.ph["mult"], "final": final,
                         "bridge": {**bridge.snapshot(), "lag": br.get("lag")},
                         "watermarks": snap.get("watermarks"), "groups": snap.get("groups"),
                         "docker": snap.get("docker"), "sampler_error": snap.get("error"),
                         "missing_workers": a.workers - len(reps)})
            out_line = {k: v for k, v in line.items() if k != "_hist"}
            metrics.write(json.dumps(out_line) + "\n")

        i, k = 0, 0
        acc = enter(0, at=start)
        prev_low = {}
        last_snap_t = None
        while True:
            tick_end = start + (k + 1) * INTERVAL_S
            time.sleep(max(0.0, tick_end + 0.5 - time.time()))
            reps = collect(k, tick_end + 4.0)
            line = merge(reps, k, INTERVAL_S)
            snap = sampler.latest()
            write_line(acc, line, reps, snap)
            acc.add(line)
            # low watermarks that advanced: the order topics lose data
            if snap.get("t") != last_snap_t and snap.get("watermarks"):
                last_snap_t = snap["t"]
                for t, marks in snap["watermarks"].items():
                    if not marks:
                        continue
                    low = sum(m[0] for m in marks)
                    if t in prev_low and low > prev_low[t] and all(x["topic"] != t for x in acc.adv):
                        acc.adv.append({"topic": t, "at": iso(), "low_sum": low, "was": prev_low[t]})
                    prev_low[t] = low
            # generator bound: below 95% of target and workers at >= 90% of a core, for 30 s
            tn = sum(s["target_n"] for s in line["streams"].values())
            on = sum(s["ok_n"] for s in line["streams"].values())
            slow = tn > 0 and on < 0.95 * tn and (line["gen_cpu_mean"] or 0) >= 0.9
            acc.bound_run = acc.bound_run + 1 if slow else 0
            if acc.bound_run * INTERVAL_S >= 30:
                acc.bound = True
            # end of phase
            ph = acc.ph
            ended = None
            if acc.lines * INTERVAL_S >= ph["max_s"]:
                ended = "limit"
            until = ph.get("until")
            if until == "fill_bytes" and acc.ok_bytes >= ph["fill_bytes"]:
                ended = "fill_bytes"
            elif until == "caught_up" and acc.lines >= 2 and (line["bridge"]["lag"] is not None) \
                    and line["bridge"]["lag"] <= max(tn / INTERVAL_S, 1):
                ended = "caught_up"
            elif until == "refusal_or_trim" and (acc.errors or acc.adv):
                ended = "refusal_or_trim"
            if ended:
                acc.ended_by = ended
                acc.end = time.time()
                runjson["phase_times"][-1]["end"] = iso(acc.end)
                i += 1
                if i >= len(phases):
                    break
                acc = enter(i)
            k += 1

        stop.set()
        accs[-1].stopped = time.time()
        fin = collect("final", time.time() + 120)
        if fin:
            line = merge(fin, "final", INTERVAL_S)
            write_line(accs[-1], line, fin, sampler.latest(), final=True)
            accs[-1].add(line, counts_time=False)
        metrics.close()
        summary = {"phases": [x.summary() for x in accs],
                   "produce_errors": sum(sum(x.errors.values()) for x in accs)}
        (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        runjson["ended"] = iso()
        save_run()
        return summary
    finally:
        try:
            stop.set()
        except Exception:
            pass
        for p in procs:
            p.join(30)
            if p.is_alive():
                p.terminate()
        bridge.stop()
        sampler.stop()
        try:
            for f in admin.delete_consumer_groups([BRIDGE_GROUP]).values():
                f.result(timeout=15)
        except Exception:
            pass
        if created and not a.keep:
            try:
                for f in admin.delete_topics(created, operation_timeout=30).values():
                    f.result(timeout=60)
            except Exception as e:
                print(f"topic delete failed: {e}", file=sys.stderr)
        runjson.setdefault("ended", iso())
        runjson["topics_created"] = created
        runjson["topics_deleted"] = bool(created) and not a.keep
        save_run()
