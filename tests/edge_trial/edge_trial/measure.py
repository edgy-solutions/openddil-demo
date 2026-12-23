"""The broker yardstick's meter: one scenario (or one fill step) per invocation, merged into measure.json.

Design and use: see tests/edge_trial/README.md. Every Docker object this module touches is named
yardstick-*; it never prunes. Memory figures come from the broker's own accounting where the image has it,
and from the container's cgroup v2 files otherwise; both are kept in measure.json.
"""
import datetime
import json
import math
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

from . import cgroup, fit, load_json
from .loadgen import LATENCY_BUCKET_PCT, producer_settings

ROOT = pathlib.Path(__file__).resolve().parent.parent
BROKERS = ROOT / "brokers"
BOOTSTRAP = "127.0.0.1:39092"
METRICS_URL = "http://127.0.0.1:39644/public_metrics"
MB, GB, MIB = 1e6, 1e9, 1048576.0
DISK_FLOOR = 50e9
DISK_FACTOR = 1.2
DEFAULT_MAX_HOLD_S = 7000
EDGE_PARTITIONS, EDGE_CONNECTIONS = 120, 40  # yardstick/tiers.json, edge tier

SCHEMA_FIELDS = ("name", "version", "measured", "source", "storage_bytes_per_data_byte", "mem_baseline_mib",
                 "mem_per_partition_mib", "mem_per_connection_mib", "cpu_cores_per_mb_s", "restart_seconds_base",
                 "restart_seconds_per_gb", "drain_mb_s")
# The candidate schema's optional fields (testdata/candidate-schema.md), by name. measured_on is left out: it is not set for H1 runs.
DERIVED_OPTIONAL = ("cpu_cores_per_mb_s_write", "cpu_cores_per_mb_s_read", "restart_seconds_clean_base",
                    "restart_seconds_clean_per_gb", "storage_bytes_per_data_byte_text", "ingest_mb_s_max",
                    "restart_max_measured_gb")
OPTIONAL_FIELDS = DERIVED_OPTIONAL + ("reference", "provisional", "provenance", "mem_floor_mib_per_core", "broker_cores",
                                      "tiers")
BROKER_FIELDS = ("storage_bytes_per_data_byte", "mem_baseline_mib", "mem_per_partition_mib", "mem_per_connection_mib",
                 "cpu_cores_per_mb_s", "restart_seconds_base", "restart_seconds_per_gb", "drain_mb_s")

PROFILES = {
    "full": {"idle_s": 300, "idle_window_s": 180, "partitions": [0, 100, 400, 1200], "part_hold_s": 180,
             "connections": [0, 40, 150, 600], "conn_hold_s": 180, "storage_gb": [1, 5, 20],
             "cpu_mults": [1, 4, 16, 40], "cpu_hold_s": 600, "cpu_modes": ["combined", "write", "read"],
             "kill_marks_gb": [0, 10, 40, 80], "clean_mark_gb": 40, "drain_gb": 20,
             "fit_steady_s": 600, "fit_cut_s": 600, "fit_restore_s": 600, "fill_mult": 40.0,
             "sat_mults": [40, 60, 90, 135, 200, 300, 450, 675, 1000], "sat_warm_s": 30, "sat_hold_s": 300,
             "large_mults": [1, 4, 16, 24, 36, 54, 81, 122, 182, 273, 410, 615], "large_warm_s": 30,
             "large_hold_s": 300},
    "reduced": {"idle_s": 60, "idle_window_s": 30, "partitions": [0, 20, 60], "part_hold_s": 30,
                "connections": [0, 10, 30], "conn_hold_s": 30, "storage_gb": [0.2, 0.5, 1],
                "cpu_mults": [1, 4], "cpu_hold_s": 60, "cpu_modes": ["combined"],
                "kill_marks_gb": [0, 1], "clean_mark_gb": 1, "drain_gb": 1,
                "fit_steady_s": 100, "fit_cut_s": 100, "fit_restore_s": 100, "fill_mult": 40.0,
                "sat_mults": [4, 6], "sat_warm_s": 10, "sat_hold_s": 30,
                "large_mults": [1, 4], "large_warm_s": 10, "large_hold_s": 30},
}

# Scenarios 9 and 10: a step is held when all four conditions hold; the generator is the limit above this busy share.
HELD_FRACTION, HELD_P99_MS, GEN_BUSY_LIMIT = 0.95, 1000.0, 0.80
COMPACTION_EVERY_S, COMPACTION_MAX_S, COMPACTION_RATIO_STOP = 60, 900, 4.0

NATIVE_REASON = ("reference row, not a candidate: Apache's docs call apache/kafka-native experimental, intended for "
                 "local development and testing only and not recommended for production; it supports serial GC, not G1. "
                 "It shows how much of Kafka's edge cost is the JVM.")

KAFKA_NOTE = "Kafka with log.flush.interval.messages=1: each append is fsynced before the produce response."

CANDIDATES = {
    "redpanda": {"name": "Redpanda", "version": "26.1.7", "compose": "redpanda.yml", "reference": False,
                 "containers": {"broker": "yardstick-redpanda-broker"}, "start_order": ["broker"],
                 "data": ("broker", "/var/lib/redpanda/data"), "mem": "redpanda", "min_limit_mib": 4608, "min_limit_why": "--memory 4G plus 512 MiB",
                 "mem_floor_mib_per_core": 1024,  # 1 GiB per shard outside developer mode (ruled 21 December)
                 "note": "Redpanda with developer mode off, fsync on, --memory 4G (1 GiB per shard minimum), --overprovisioned, "
                         "write_caching_default false (write caching off). Start arguments in run.json."},
    "redpanda-edge": {"name": "Redpanda, edge-sized", "version": "26.1.7", "compose": "redpanda-edge.yml", "reference": False,
                      "containers": {"broker": "yardstick-redpanda-edge-broker"}, "start_order": ["broker"],
                      "data": ("broker", "/var/lib/redpanda/data"), "mem": "redpanda", "min_limit_mib": 1536, "min_limit_why": "--memory 1G plus 512 MiB",
                      "mem_floor_mib_per_core": 1024, "box": "1 core (cpus 1), 8 GiB cgroup limit, --memory 1G", "cpus_limit": 1,
                      "broker_cores": 1, "tiers": ["edge"],  # one core, and sized for the edge tier only
                      "note": "Redpanda as in the redpanda row (developer mode off, fsync on, write caching off) at the edge "
                              "size: --smp 1 --memory 1G, one CPU. Start arguments in run.json."},
    "kafka": {"name": "Apache Kafka (JVM, tuned small)", "version": "4.4.0", "compose": "kafka.yml", "reference": False,
              "containers": {"broker": "yardstick-kafka-broker"}, "start_order": ["broker"],
              "data": ("broker", "/var/lib/kafka/data"), "mem": "jcmd", "min_limit_mib": 1536, "min_limit_why": "-Xmx1g heap plus 512 MiB",
              "note": KAFKA_NOTE},
    "kafka-native": {"name": "Apache Kafka native image (reference)", "version": "4.4.0", "compose": "kafka-native.yml",
                     "reference": True, "containers": {"broker": "yardstick-kafka-native-broker"},
                     "start_order": ["broker"], "data": ("broker", "/var/lib/kafka/data"), "mem": "cgroup",
                     "note": KAFKA_NOTE},
    "nisshi": {"name": "Nisshi", "version": "0.9.0", "compose": "nisshi.yml", "reference": False,
               "containers": {"db": "yardstick-nisshi-pg", "broker": "yardstick-nisshi-broker"},
               "start_order": ["db", "broker"], "data": ("db", "/var/lib/postgresql/data"), "mem": "cgroup",
               "note": "Nisshi on Postgres 17 with fsync=on and synchronous_commit=on (Postgres defaults). "
                       "CreatePartitions (KIP-195) is not supported; this was accepted for measurement on 22 December. "
                       "Nothing in the OpenDDIL code adds partitions to an existing topic."},
}
REDPANDA_ROWS = ("redpanda", "redpanda-edge")
FILL_TOPICS = ("trial-a", "trial-b", "trial-c", "tactical-events", "link-heartbeat")
READ_TOPICS = ("trial-a", "trial-b", "trial-c")


class HoldExceeded(Exception):
    pass


class DiskStop(Exception):
    pass


# ---- guards (pure) -----------------------------------------------------------

def disk_ok(free_bytes, step_bytes, floor=DISK_FLOOR, factor=DISK_FACTOR):
    """True when free space less factor x the step's bytes stays at or above the floor."""
    return free_bytes - factor * step_bytes >= floor


def check_disk(step_bytes, usage=shutil.disk_usage, path="/var/lib/docker"):
    free = usage(path if os.path.exists(path) else "/").free
    if not disk_ok(free, step_bytes):
        raise DiskStop(f"disk guard: free {free / GB:.1f} GB less {DISK_FACTOR} x {step_bytes / GB:.2f} GB for this step "
                       f"would be under the {DISK_FLOOR / GB:.0f} GB floor; nothing written")
    return free


class HoldGuard:
    """Stops a scenario that has held the lock too long. The clock is injectable."""

    def __init__(self, max_s=DEFAULT_MAX_HOLD_S, clock=time.monotonic, sleeper=time.sleep):
        self.max_s, self.clock, self.sleeper = max_s, clock, sleeper
        self.t0 = clock()

    def elapsed(self):
        return self.clock() - self.t0

    def exceeded(self):
        return self.elapsed() >= self.max_s

    def check(self):
        if self.exceeded():
            raise HoldExceeded(f"hold guard: {self.elapsed():.0f} s reached the {self.max_s:.0f} s limit")

    def sleep(self, s, chunk=1.0):
        end = self.clock() + s
        while True:
            self.check()
            left = end - self.clock()
            if left <= 0:
                return
            self.sleeper(min(chunk, left))


# ---- small helpers -----------------------------------------------------------

def iso(t=None):
    d = datetime.datetime.fromtimestamp(t, datetime.timezone.utc) if t else datetime.datetime.now(datetime.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def sh(cmd, check=True, timeout=600, env=None, cwd=None):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:4])}... rc {r.returncode}: {(r.stderr or r.stdout).strip()[-400:]}")
    return r


def dk(*args, **kw):
    """docker, for yardstick- objects only. kill, start, stop, exec, rm and inspect must name one."""
    if args and args[0] in ("kill", "start", "stop", "exec", "rm", "inspect", "cp"):
        if not any(a.startswith("yardstick-") for a in args[1:]):
            raise RuntimeError(f"refusing docker {args[0]} on an object that is not yardstick-*")
    return sh(["docker", *args], **kw)


def parse_cpulist(s):
    out = []
    for part in s.replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-")
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def fmt_cpulist(cpus):
    return ",".join(str(c) for c in cpus)


def plan_cpus(affinity, docker_avail=None, n=4):
    """Broker cores (n, allowed by both this process and Docker) and harness cores (the rest, top n)."""
    aff = sorted(affinity)
    ok = [c for c in aff if docker_avail is None or c in docker_avail]
    broker = ok[:n] if len(ok) >= n else sorted(docker_avail or aff)[:n]
    rest = [c for c in aff if c not in broker]
    shared = len(rest) == 0
    harness = rest[-n:] if rest else aff
    return {"broker": broker, "harness": harness, "shared": shared or any(c in broker for c in harness)}


def docker_available_cpus():
    """Docker names the cores it can give when it refuses an impossible request."""
    r = sh(["docker", "run", "--rm", "--name", "yardstick-cpuprobe", "--cpuset-cpus", "8000", "--entrypoint", "true",
            "docker.redpanda.com/redpandadata/redpanda:v26.1.7"], check=False, timeout=60)
    m = re.search(r"available:\s*([0-9,\-]+)", r.stderr)
    return parse_cpulist(m.group(1)) if m else None


def host_info():
    mem = {}
    for line in pathlib.Path("/proc/meminfo").read_text().splitlines()[:3]:
        k, v = line.split(":")
        mem[k] = int(v.split()[0]) * 1024
    return {"nproc": os.cpu_count(), "affinity": sorted(os.sched_getaffinity(0)), "meminfo_bytes": mem,
            "platform": os.environ.get("EDGE_TRIAL_PLATFORM") or platform.platform()}


# ---- the broker under test ---------------------------------------------------

class Ctx:
    def __init__(self, a, cand, prof, guard, cpus):
        self.a, self.cand, self.prof, self.guard, self.cpus = a, cand, prof, guard, cpus
        self.out = pathlib.Path(a.out)
        self.cname = a.candidate
        self.mem_limit = None
        self.m = {}
        self.settings = None

    def compose(self, *args, mem_limit=None, timeout=900):
        env = dict(os.environ, BROKER_CPUSET=fmt_cpulist(self.cpus["broker"]))
        env["MEM_LIMIT"] = mem_limit or self.mem_limit or "8g"
        return sh(["docker", "compose", "-f", str(BROKERS / self.cand["compose"]), *args], env=env, timeout=timeout)

    def running(self):
        for name in self.cand["containers"].values():
            r = dk("inspect", "-f", "{{.State.Running}}", name, check=False)
            if r.returncode != 0 or r.stdout.strip() != "true":
                return False
        return True

    def up(self, mem_limit=None):
        self.compose("up", "-d", "--wait", mem_limit=mem_limit)
        self.record_images()
        self.record_settings()

    def down(self):
        self.compose("down", "-v", "--remove-orphans")

    def fresh(self, mem_limit=None):
        self.down()
        self.up(mem_limit)

    def record_images(self):
        imgs = self.m.setdefault("images", {})
        for name in self.cand["containers"].values():
            ref = dk("inspect", "-f", "{{.Config.Image}}", name).stdout.strip()
            r = sh(["docker", "image", "inspect", "-f", "{{.Id}} {{json .RepoDigests}}", ref], check=False)
            imgs[ref] = r.stdout.strip()

    def record_settings(self):
        """What each broker really runs with, kept in ctx.settings and written to run.json by main."""
        bs = {}
        cfg = json.loads(self.compose("config", "--format", "json").stdout)
        bs["compose"] = {svc: {"command": d.get("command"), "environment": d.get("environment")}
                         for svc, d in cfg.get("services", {}).items()}
        if self.cname in REDPANDA_ROWS:
            log = dk("logs", self.cand["containers"]["broker"]).stdout
            bs["running_line"] = parse_running_line(log)
            bs.update(record_redpanda_mode(self, bs["running_line"]))
            bs.update(ensure_write_caching_off(self))
        elif self.cname in ("kafka", "kafka-native"):
            bs.update(kafka_flush_setting(self))
        elif self.cname == "nisshi":
            bs["postgres"] = {k: self.exec("db", f"psql -U postgres -Atc 'SHOW {k}'").stdout.strip()
                              for k in ("fsync", "synchronous_commit")}
        self.settings = bs

    def exec(self, role, script, timeout=300, check=True):
        return dk("exec", self.cand["containers"][role], "sh", "-c", script, timeout=timeout, check=check)


def kafka_flush_setting(ctx):
    """Effective log.flush.interval.messages from the running broker, read with DescribeConfigs over the client listener.

    Not with kafka-configs.sh inside the container: the broker advertises the host address, so a tool inside the
    container that bootstraps on localhost is sent to an address it cannot reach and retries until it times out.
    """
    from confluent_kafka.admin import ConfigResource
    env = ((json.loads(ctx.compose("config", "--format", "json").stdout).get("services", {}).get("broker") or {})
           .get("environment") or {})
    out = {"log_flush_interval_messages_env": env.get("KAFKA_LOG_FLUSH_INTERVAL_MESSAGES")}
    res = ConfigResource(ConfigResource.Type.BROKER, "1")
    try:
        admin = make_admin()  # held until the result is in: a client that is dropped fails its futures with _DESTROY
        entries = admin.describe_configs([res], request_timeout=30)[res].result(timeout=60)
        entry = entries.get("log.flush.interval.messages")
        out["log_flush_interval_messages"] = entry.value if entry is not None else None
    except Exception as e:
        out["log_flush_interval_messages"] = None
        out["note"] = f"DescribeConfigs failed ({type(e).__name__}: {e}); only the environment value is recorded."
    return out


def broker_mem(ctx):
    """(bytes or None, source). The broker's own figure; None means fall back to the cgroup."""
    kind = ctx.cand["mem"]
    try:
        if kind == "redpanda":
            text = urllib.request.urlopen(METRICS_URL, timeout=5).read().decode()
            tot, hit = 0.0, False
            for line in text.splitlines():
                if line.startswith("redpanda_memory_allocated_memory"):
                    tot += float(line.rsplit(" ", 1)[1])
                    hit = True
            return (tot, "redpanda_memory_allocated_memory") if hit else (None, "metric not found")
        if kind == "jcmd":
            script = ('command -v jcmd >/dev/null || { echo NOJCMD; exit 0; }; P=$(jcmd | awk "NR==1{print \\$1}"); '
                      'jcmd $P GC.run >/dev/null; jcmd $P GC.heap_info')
            out = ctx.exec("broker", script, timeout=60).stdout
            if "NOJCMD" in out:
                return None, "not available: jcmd is not in the image"
            m = re.search(r"used\s+(\d+)([KMG])", out)
            if not m:
                return None, "not available: heap_info not parsed"
            return float(m.group(1)) * {"K": 1024, "M": MIB, "G": MIB * 1024}[m.group(2)], "jcmd GC.heap_info used"
    except Exception as e:
        return None, f"error {type(e).__name__}"
    return None, "cgroup only"


def snapshot(ctx):
    cg = {role: cgroup.read(name) for role, name in ctx.cand["containers"].items()}
    bb, src = broker_mem(ctx)
    return {"t": time.time(), "cg": cg, "broker_bytes": bb, "broker_src": src}


def mem_value(snap):
    """The figure the slopes use: the broker's own, else the sum of the containers' anonymous memory."""
    if snap["broker_bytes"] is not None:
        return snap["broker_bytes"], snap["broker_src"]
    return float(sum(c["anon"] for c in snap["cg"].values())), "cgroup anon" + (
        " (sum of containers)" if len(snap["cg"]) > 1 else "")


def hold(ctx, seconds, tick=None, every=5.0, keep=None):
    """Wait, sampling memory every few seconds. Returns [(t, mem_bytes)] and the last snapshot.

    keep, when given, is a list that gets {"t", "usage_usec"} (CPU summed over the containers) at each tick.
    """
    samples, last = [], None
    end = time.time() + seconds
    while True:
        ctx.guard.check()
        last = snapshot(ctx)
        samples.append((last["t"], mem_value(last)[0]))
        if keep is not None:
            keep.append({"t": last["t"], "usage_usec": sum(c["usage_usec"] for c in last["cg"].values())})
        if tick:
            tick()
        left = end - time.time()
        if left <= 0:
            return samples, last
        ctx.guard.sleep(min(every, left))


def cpu_sample_cores(ticks):
    """[[seconds since the first tick, cores used since the tick before]] for each tick after the first."""
    out = []
    for a, b in zip(ticks, ticks[1:]):
        dt = b["t"] - a["t"]
        cores = (b["usage_usec"] - a["usage_usec"]) / 1e6 / dt if dt > 0 else None
        out.append([round(b["t"] - ticks[0]["t"], 1), cores])
    return out


def throttle_delta(a_snap, b_snap):
    """{role: {nr_periods, nr_throttled, throttled_usec}} change between two snapshots; None where a reading is None."""
    out = {}
    for role, b in b_snap.get("cg", {}).items():
        a = a_snap.get("cg", {}).get(role, {})
        out[role] = {k: (b[k] - a[k] if a.get(k) is not None and b.get(k) is not None else None)
                     for k in ("nr_periods", "nr_throttled", "throttled_usec")}
    return out


CPU_SOURCE = "cgroup v2 cpu.stat usage_usec, summed over the candidate's containers"


def window_mem(ctx, samples, window_s):
    return fit.window_median(samples, window_s)


def stored_bytes(ctx):
    role, path = ctx.cand["data"]
    out = ctx.exec(role, f"du -sb {path}").stdout.split()
    total = int(out[0])
    parts = {"data_dir": total}
    if ctx.cname == "nisshi":
        db = ctx.exec("db", "psql -U postgres -Atc 'select pg_database_size(current_database())'").stdout.strip()
        wal = ctx.exec("db", f"du -sb {path}/pg_wal").stdout.split()[0]
        parts.update(pg_database_size=int(db), wal=int(wal))
        total = int(db) + int(wal)
    return total, parts


# ---- Kafka clients ----------------------------------------------------------

def make_admin():
    from confluent_kafka.admin import AdminClient
    return AdminClient({"bootstrap.servers": BOOTSTRAP})


# A write step's own count is checked against what the broker stored. The generator's report intervals do not line
# up with the offset snapshots, so a window can be off by up to one interval at each end.
COUNT_TOLERANCE = 0.03


class CountMismatch(Exception):
    """A write step whose generator count and broker count differ by more than the tolerance; .check is the dict."""

    def __init__(self, check):
        self.check = check
        sfx = " MB/s" if check["unit"].endswith("/s") else " MB"
        d = check["diff_pct"]
        diff = "no broker bytes" if d is None else f"{d:.1f} %"
        super().__init__(f"{check['label']}: generator {check['generator'] / MB:.3f}{sfx} against broker "
                         f"{check['broker'] / MB:.3f}{sfx}, difference {diff}, tolerance {check['tolerance_pct']:.1f} %")


def mapping_topics(mapping, mode="refined"):
    """The topics a mapping writes in the given mode, sorted and distinct."""
    return tuple(sorted({t[mode] for t in mapping["topics"].values()}))


# Errors a broker gives while a partition's leader is not yet known, as just after a topic is created or a
# broker starts. end_offsets waits these out; every other error still raises.
LEADER_PENDING = ("NOT_LEADER_FOR_PARTITION", "LEADER_NOT_AVAILABLE", "UNKNOWN_TOPIC_OR_PART")


def leader_pending(err):
    """True when a KafkaError, or a KafkaException carrying one, says only that a leader is not yet known."""
    if isinstance(err, Exception) and err.args:
        err = err.args[0]
    name = getattr(err, "name", None)
    return callable(name) and name() in LEADER_PENDING


def end_offsets(topics, timeout_s=30, retry_every_s=1.0):
    """High watermark of every partition of the named topics, read from the broker.

    A partition whose leader is not yet known is asked again until timeout_s has passed. Any other failure raises.
    """
    from confluent_kafka import Consumer, KafkaException, TopicPartition
    t0 = time.time()
    deadline = t0 + timeout_s
    c = Consumer({"bootstrap.servers": BOOTSTRAP, "group.id": "ys-count", "enable.auto.commit": False})
    try:
        while True:
            try:
                md = c.list_topics(timeout=timeout_s)
                parts = {}
                for t in topics:
                    tm = md.topics.get(t)
                    if tm is not None and tm.error is not None and leader_pending(tm.error):
                        raise KafkaException(tm.error)
                    if tm is None or tm.error is not None or not tm.partitions:
                        raise RuntimeError(f"no metadata for topic {t}: {tm.error if tm is not None else 'unknown topic'}")
                    for p in tm.partitions:
                        _, hi = c.get_watermark_offsets(TopicPartition(t, p), timeout=timeout_s, cached=False)
                        parts[(t, p)] = hi
                break
            except KafkaException as e:
                if not leader_pending(e) or time.time() + retry_every_s > deadline:
                    raise
                time.sleep(retry_every_s)
    finally:
        c.close()
    now = time.time()
    return {"t": now, "took_s": now - t0, "parts": parts}


def value_sizes(before, after, max_records=200, max_bytes=32 * 1024 * 1024, timeout_s=60):
    """Mean stored value length per topic, read from the last records each grown partition gained.

    Returns {topic: {"mean_value_bytes", "sampled"}}. A topic that grew but yields no record raises.
    """
    from confluent_kafka import Consumer, TopicPartition
    grown = {}
    for (t, p), hi in after["parts"].items():
        lo = before["parts"].get((t, p), 0)
        if hi > lo:
            grown.setdefault(t, []).append((p, lo, hi))
    out = {}
    c = Consumer({"bootstrap.servers": BOOTSTRAP, "group.id": "ys-count", "enable.auto.commit": False})
    try:
        for t, ps in grown.items():
            k = max(1, max_records // len(ps))
            start = {p: max(lo, hi - k) for p, lo, hi in ps}
            last = {p: hi - 1 for p, lo, hi in ps}
            c.assign([TopicPartition(t, p, start[p]) for p in start])
            n = size = 0
            end = time.time() + timeout_s
            open_parts = set(start)
            while open_parts and n < max_records and size < max_bytes and time.time() < end:
                msg = c.poll(1.0)
                if msg is None or msg.error():
                    continue
                p = msg.partition()
                if p not in open_parts or msg.offset() > last[p]:
                    continue
                v = msg.value()
                if v is not None:
                    n += 1
                    size += len(v)
                if msg.offset() >= last[p]:
                    open_parts.discard(p)
            if n == 0:
                raise RuntimeError(f"topic {t} grew but no record could be read back from it")
            out[t] = {"mean_value_bytes": size / n, "sampled": n}
            c.unassign()
    finally:
        c.close()
    return out


def broker_written(before, after, sizes):
    """Records and bytes the broker stored between two end_offsets snapshots, at the mean value size per topic."""
    per = {}
    for (t, p), hi in after["parts"].items():
        e = per.setdefault(t, {"records": 0, "bytes": 0.0})
        e["records"] += max(0, hi - before["parts"].get((t, p), 0))
    for t, e in per.items():
        if e["records"]:
            e["bytes"] = e["records"] * sizes[t]["mean_value_bytes"]
    return {"records": sum(e["records"] for e in per.values()), "bytes": sum(e["bytes"] for e in per.values()),
            "per_topic": per}


def count_tolerance(window_s, interval_s):
    """Share a windowed rate may differ: two report intervals over the window, never under COUNT_TOLERANCE."""
    return max(COUNT_TOLERANCE, 2 * interval_s / window_s)


def count_check(label, gen_value, broker_value, tolerance, gen_records=None, broker_records=None, unit="bytes"):
    """The two counts side by side. Raises nothing; confirm raises."""
    if broker_value == 0:
        diff, ok = (0.0, True) if gen_value == 0 else (None, False)
    else:
        diff = abs(gen_value - broker_value) / broker_value
        ok = diff <= tolerance
    return {"label": label, "unit": unit, "generator": gen_value, "broker": broker_value,
            "diff_pct": None if diff is None else diff * 100, "tolerance_pct": tolerance * 100,
            "generator_records": gen_records, "broker_records": broker_records, "ok": ok}


def confirm(label, gen_value, broker_value, tolerance, **kw):
    """count_check, then CountMismatch when the counts differ by more than the tolerance."""
    c = count_check(label, gen_value, broker_value, tolerance, **kw)
    if not c["ok"]:
        raise CountMismatch(c)
    return c


def rate_check(label, gen_rate, gen_n_rate, before, after, sizes, window_s, interval_s):
    """count_check of a generator's byte rate against the broker's over the offset snapshots' own times."""
    bw = broker_written(before, after, sizes)
    dt = after["t"] - before["t"]
    return count_check(label, gen_rate, bw["bytes"] / dt, count_tolerance(window_s, interval_s),
                       gen_records=gen_n_rate, broker_records=bw["records"] / dt, unit="bytes/s")


def total_check(label, gen, before, topics, clean):
    """After gen.stop(): the generator's whole-life total against the broker's. When another exception is already
    on its way (clean is False) a count that cannot be taken gives None, so that exception reaches the caller."""
    try:
        after = end_offsets(topics)
        bw = broker_written(before, after, value_sizes(before, after))
        return count_check(label, gen.total(), bw["bytes"], COUNT_TOLERANCE, broker_records=bw["records"])
    except Exception:
        if clean:
            raise
        return None


def parse_running_line(log):
    """The command line rpk prints after 'Running:' in the container log (same line if text follows)."""
    lines = log.splitlines()
    for i, ln in enumerate(lines):
        if "Running:" in ln:
            tail = ln.split("Running:", 1)[1].strip()
            if tail:
                return tail
            for nxt in lines[i + 1:]:
                if nxt.strip():
                    return nxt.strip()
    return None


def parse_config_value(text, key):
    """Value of `key` in the KEY VALUE SOURCE table rpk prints, or a bare value when the text is one word."""
    words = text.split()
    if len(words) == 1:
        return words[0].strip('"')
    for ln in text.splitlines():
        parts = ln.split()
        if len(parts) >= 2 and parts[0] == key:
            return parts[1].strip('"')
    return None


REDPANDA_CLUSTER_KEYS = ("write_caching_default", "topic_partitions_per_shard", "storage_min_free_bytes",
                         "raft_replica_max_flush_delay_ms", "raft_replica_max_pending_flush_bytes",
                         "auto_create_topics_enabled")


def parse_developer_mode(count_out, lines_out):
    """'false (key absent)' when grep -c reads 0, else the value on the developer_mode line ('true' or 'false')."""
    if count_out.strip().splitlines()[:1] in (["0"], []):
        return "false (key absent)"
    for ln in lines_out.splitlines():
        if "developer_mode" in ln:
            val = ln.split("developer_mode", 1)[1].lstrip(" :").strip().strip("\"'").lower()
            if val in ("true", "false"):
                return val
    raise RuntimeError(f"cannot read developer_mode from: {lines_out.strip()[:200]}")


def check_redpanda_mode(running_line, developer_mode):
    """Fail the invocation when the broker runs without fsync or in developer mode; nothing is measured then."""
    if running_line and "--unsafe-bypass-fsync=true" in running_line:
        raise RuntimeError("redpanda runs with --unsafe-bypass-fsync=true; fsync must be on, not measuring")
    if developer_mode == "true":
        raise RuntimeError("redpanda runs with developer_mode true; it must be off, not measuring")


def record_redpanda_mode(ctx, running_line):
    """Redpanda only: developer mode as the broker really has it, and the cluster properties that depend on it."""
    path = "/etc/redpanda/redpanda.yaml"
    cnt = ctx.exec("broker", f"grep -c developer_mode {path}", check=False)
    lines = ctx.exec("broker", f"grep -n developer_mode {path}", check=False)
    mode = parse_developer_mode(cnt.stdout, lines.stdout)
    check_redpanda_mode(running_line, mode)
    cluster = {k: parse_config_value(ctx.exec("broker", f"rpk cluster config get {k}").stdout, k)
               for k in REDPANDA_CLUSTER_KEYS}
    return {"developer_mode": mode, "cluster": cluster}


def ensure_write_caching_off(ctx):
    """Redpanda only: with write caching on, acks=all can return before fsync. Read, set if needed, record."""
    r = ctx.exec("broker", "rpk cluster config get write_caching_default")
    val = parse_config_value(r.stdout, "write_caching_default")
    info = {"write_caching_default": val, "set_by_harness": False}
    if val != "false":
        ctx.exec("broker", "rpk cluster config set write_caching_default false")
        info["set_by_harness"] = True
        info["write_caching_default_after"] = parse_config_value(
            ctx.exec("broker", "rpk cluster config get write_caching_default").stdout, "write_caching_default")
    return info


def check_topics_write_caching(ctx, names):
    """Redpanda only: fail if any named topic has write.caching on. Returns {topic: value}."""
    if ctx.cname not in REDPANDA_ROWS:
        return {}
    seen = {}
    for n in names:
        r = ctx.exec("broker", f"rpk topic describe -c {n}")
        seen[n] = parse_config_value(r.stdout, "write.caching")
    bad = {n: v for n, v in seen.items() if v not in ("false", None)}
    ctx.m.setdefault("topic_write_caching", {}).update(seen)
    if bad:
        raise RuntimeError(f"write.caching is on for {bad}; durability is not the same as the other brokers")
    return seen


def make_topics(ctx, topics):
    create_topics(topics)
    check_topics_write_caching(ctx, [t[0] for t in topics])


def create_topics(topics):
    """topics: [(name, partitions, config)]. Waits for them to be visible."""
    from confluent_kafka.admin import NewTopic
    admin = make_admin()
    futs = admin.create_topics([NewTopic(n, p, 1, config=c) for n, p, c in topics], operation_timeout=60)
    for f in futs.values():
        f.result(timeout=180)
    want = {n: p for n, p, _ in topics}
    end = time.time() + 60
    while time.time() < end:
        md = admin.list_topics(timeout=15)
        if all(n in md.topics and len(md.topics[n].partitions) == p for n, p in want.items()):
            return
        time.sleep(0.5)
    raise RuntimeError("topics not visible after 60 s")


def probe_ack(timeout_s=900, interval=0.1, clock=time.monotonic, t0=None):
    """Seconds from t0 to the first produce acknowledged with acks=all, trying every 100 ms."""
    from confluent_kafka import Producer
    t0 = clock() if t0 is None else t0
    while clock() - t0 < timeout_s:
        t_try = clock()
        res = []
        p = Producer({"bootstrap.servers": BOOTSTRAP, "acks": "all", "message.timeout.ms": 1000,
                      "socket.connection.setup.timeout.ms": 1000, "reconnect.backoff.ms": 50,
                      "reconnect.backoff.max.ms": 100})  # a bad setting raises here, on purpose
        try:
            p.produce("ys-probe", value=b"p", on_delivery=lambda e, m: res.append(e))
            p.flush(1.0)
        except Exception:
            res = []
        if res and res[0] is None:
            return clock() - t0
        time.sleep(max(0.0, interval - (clock() - t_try)))
    raise RuntimeError("no acknowledged produce within the timeout")


class Gen:
    """The existing load generator (loadgen.start_workers) with its reports collected on a thread."""

    def __init__(self, ctx, mult, filler="random", interval_s=2.0, workers=None):
        from .mix import load_scenario
        self.interval = interval_s
        self.topics = mapping_topics(load_json("mappings", "measure"))
        if workers is None:
            workers = 1 if mult <= 4 else 2 if mult <= 16 else 3
        cfg = {"bootstrap": BOOTSTRAP, "scenario": load_scenario("medium"), "mapping": load_json("mappings", "measure"),
               "mode": "refined", "filler": filler, "producer_conf": {}, "interval_s": interval_s}
        self.procs, self.mult, self.t0, self.stopev, self.q = self._spawn(cfg, workers)
        self.mult.value = mult
        self.workers = len(self.procs)
        workers = self.workers
        self.reports = []  # (t, ok_bytes, target_bytes)
        self.windows = []  # one dict per worker report, for window_stats
        self.sent_total = 0
        self.errors = {}
        self.stalls = 0
        self.ok_bytes = 0
        self._lock = threading.Lock()
        self._done = False
        ready, end = 0, time.time() + 90
        import queue
        while ready < workers:
            if time.time() > end or not all(p.is_alive() for p in self.procs):
                self.kill()
                raise RuntimeError("a generator worker did not become ready")
            try:
                r = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            ready += 1 if "ready" in r else 0
        self.t0.value = time.time() + 1.0
        self._th = threading.Thread(target=self._collect, daemon=True)
        self._th.start()

    def _spawn(self, cfg, workers):
        from .loadgen import start_workers
        return start_workers(cfg, workers)

    def _collect(self):
        import queue
        while True:
            try:
                r = self.q.get(timeout=0.3)
            except queue.Empty:
                if self._done:
                    return
                continue
            if "ready" in r:
                continue
            ok = sum(s["ok_bytes"] for s in r["streams"].values())
            tg = sum(s["target_bytes"] for s in r["streams"].values())
            with self._lock:
                self.reports.append((r["t"], ok, tg))
                self.windows.append(report_window(r))
                self.sent_total = max(self.sent_total, r.get("sent_total", 0))
                self.ok_bytes += ok
                self.stalls += r["stalls"]
                for e, n in r["errors"].items():
                    self.errors[e] = self.errors.get(e, 0) + n

    def total(self):
        with self._lock:
            return self.ok_bytes

    def rate(self, t_from, t_to):
        """(ok bytes/s, target bytes/s) over the reports that end inside (t_from, t_to]."""
        with self._lock:
            rs = [(ok, tg) for t, ok, tg in self.reports if t_from < t <= t_to]
        if not rs:
            return 0.0, 0.0
        # Every worker sends one report per interval, so the window spans len(rs) / workers intervals.
        span = len(rs) / self.workers * self.interval
        return sum(o for o, _ in rs) / span, sum(t for _, t in rs) / span

    def window(self, t_from, t_to):
        """window_stats over the reports that end inside (t_from, t_to]."""
        with self._lock:
            ws = list(self.windows)
        return window_stats(ws, t_from, t_to, self.workers, self.interval)

    def pids(self):
        return [p.pid for p in self.procs]

    def stop(self):
        self.stopev.set()
        for p in self.procs:
            p.join(90)
            if p.is_alive():
                p.terminate()
        time.sleep(0.5)
        self._done = True
        self._th.join(30)

    def kill(self):
        self.stopev.set()
        for p in self.procs:
            p.terminate()


class LargeGen(Gen):
    """Scenario 9's producer (large.worker_main), one worker, collected the way Gen collects its reports."""

    def __init__(self, ctx, mult, sent_start=0, interval_s=2.0):
        from .large import LARGE_TOPIC
        self._sent_start = sent_start
        super().__init__(ctx, mult, "text", interval_s=interval_s, workers=1)
        self.topics = (LARGE_TOPIC,)

    def _spawn(self, cfg, workers):
        from .large import start_worker
        return start_worker({"bootstrap": BOOTSTRAP, "interval_s": cfg["interval_s"], "sent_start": self._sent_start})


# ---- scenarios 9 and 10: pure decisions and measures ---------------------------

def _count(x):
    return sum(x.values()) if isinstance(x, dict) else int(x or 0)


def step_held(point):
    """(held, failed conditions). Held needs all four: write at least 95% of target, no errors, no stalls, p99 at most 1 s."""
    failed = []
    tg = point.get("write_target_mb_s") or 0
    if not tg or (point.get("write_mb_s") or 0) < HELD_FRACTION * tg:
        failed.append("write_below_95pct_of_target")
    if _count(point.get("errors")):
        failed.append("errors")
    if _count(point.get("stalls")):
        failed.append("stalls")
    p99 = point.get("p99_ms")
    if p99 is None or p99 > HELD_P99_MS:
        failed.append("p99_over_1000ms")
    return not failed, failed


def saturation_outcome(points, top_mult=None, guard_stop=False):
    """The run's result from its points (each with mult, attempt 1 or 2, and the step_held fields plus gen_busy).

    action says what the driver does next: "next" (go on), "repeat" (the last step failed once), "stop".
    A generator-bound step (gen_busy at or over 0.80) ends the run and is never the broker's limit.
    guard_stop says the disk or hold guard ended the run: when the walk ended without a stop and the last point held,
    that point's rate is recorded as not_saturated_below_mb_s, so the record differs from a run that never ran.
    """
    out = {"ingest_max_mb_s": None, "saturated_at": None, "generator_bound_mb_s": None,
           "not_saturated_below_mb_s": None, "action": "next", "first_try_failed_at": None}
    for pt in points:
        held, failed = step_held(pt)
        if held:
            out["ingest_max_mb_s"] = pt["write_mb_s"]
        if (pt.get("gen_busy") or 0.0) >= GEN_BUSY_LIMIT:
            out["generator_bound_mb_s"] = pt["write_mb_s"]
            out["action"] = "stop"
            return out
        if held:
            out["action"] = "next"
            if top_mult is not None and pt["mult"] == top_mult:
                out["not_saturated_below_mb_s"] = pt["write_mb_s"]
                out["action"] = "stop"
                return out
        elif pt.get("attempt", 1) < 2:
            out["action"] = "repeat"
        else:
            out["saturated_at"] = {"mult": pt["mult"], "achieved_mb_s": pt["write_mb_s"], "failed": failed}
            out["action"] = "stop"
            return out
    if guard_stop and points and step_held(points[-1])[0]:
        out["not_saturated_below_mb_s"] = points[-1]["write_mb_s"]
        out["action"] = "stop"
    elif guard_stop and out["action"] == "repeat":
        # the last point failed on attempt 1 and its repeat never ran: say so, claim nothing else
        last = points[-1]
        out["first_try_failed_at"] = {"mult": last["mult"], "achieved_mb_s": last["write_mb_s"],
                                      "failed": step_held(last)[1]}
        out["action"] = "stop"
    return out


def report_window(r):
    """One worker report reduced to what window_stats sums."""
    ss = r["streams"].values()
    return {"t": r["t"], "hist": r["hist"], "errors": r["errors"], "stalls": r["stalls"],
            "ok_bytes": sum(x["ok_bytes"] for x in ss), "target_bytes": sum(x["target_bytes"] for x in ss),
            "ok_n": sum(x["ok_n"] for x in ss), "target_n": sum(x["target_n"] for x in ss),
            "lat_max_ms": r.get("lat_max_ms")}


def window_stats(ws, t_from, t_to, workers, interval):
    """Rates, latency percentiles, errors and stalls over the reports ending in (t_from, t_to]."""
    from .loadgen import hist_percentile
    rs = [w for w in ws if t_from < w["t"] <= t_to]
    hist, errors = {}, {}
    for w in rs:
        for b, n in w["hist"].items():
            hist[b] = hist.get(b, 0) + n
        for e, n in w["errors"].items():
            errors[e] = errors.get(e, 0) + n
    maxes = [w["lat_max_ms"] for w in rs if w.get("lat_max_ms") is not None]
    span = (len(rs) / workers) * interval if rs else 0.0
    per = (lambda k: sum(w[k] for w in rs) / span) if span else (lambda k: 0.0)
    return {"reports": len(rs), "span_s": span, "ok_bytes_s": per("ok_bytes"), "target_bytes_s": per("target_bytes"),
            "ok_n_s": per("ok_n"), "target_n_s": per("target_n"), "p50_ms": hist_percentile(hist, 0.5),
            "p99_ms": hist_percentile(hist, 0.99), "errors": errors, "stalls": sum(w["stalls"] for w in rs),
            "latency_samples": sum(hist.values()), "lat_max_ms": max(maxes) if maxes else None}


def proc_cpu_seconds(stat_text, clk_tck):
    """utime + stime of one process, in seconds, from the text of /proc/<pid>/stat (the name may hold spaces)."""
    f = stat_text.rsplit(")", 1)[1].split()
    return (int(f[11]) + int(f[12])) / clk_tck


def read_proc_cpu(pids, clk_tck=None, root="/proc"):
    clk_tck = clk_tck or os.sysconf("SC_CLK_TCK")
    out = {}
    for pid in pids:
        try:
            out[pid] = proc_cpu_seconds(pathlib.Path(root, str(pid), "stat").read_text(), clk_tck)
        except (OSError, IndexError, ValueError):
            pass
    return out


def generator_busy(before, after, hold_s, cores):
    """CPU seconds the generator processes used over the hold, over hold_s x cores."""
    used = sum(after[p] - before[p] for p in after if p in before)
    return used / (hold_s * cores) if hold_s > 0 and cores else None


def latest_per_key_ok(reads, last_sent):
    """True when, for every key sent, the last value read for it carries the last sequence number sent."""
    last = {}
    for k, seq in reads:
        last[k] = seq
    return bool(last_sent) and all(last.get(k) == seq for k, seq in last_sent.items())


def compaction_watch(size_fn, sleep, clock=time.monotonic, every=COMPACTION_EVERY_S, max_s=COMPACTION_MAX_S,
                     stop_ratio=COMPACTION_RATIO_STOP, unit=None):
    """Sample the data size every `every` s for up to max_s; stop early when size / unit is at or under stop_ratio."""
    from .large import KEYS, RECORD_BYTES
    unit = unit or len(KEYS) * RECORD_BYTES
    t0, series = clock(), []
    while True:
        t = clock() - t0
        size = size_fn()
        series.append({"t_s": round(t, 1), "data_bytes": size, "ratio": size / unit})
        if size / unit <= stop_ratio:
            return {"series": series, "last_ratio": series[-1]["ratio"], "seconds_to_ratio": round(t, 1),
                    "stop_ratio": stop_ratio, "reached": True}
        if t + every > max_s:
            return {"series": series, "last_ratio": series[-1]["ratio"], "seconds_to_ratio": None,
                    "stop_ratio": stop_ratio, "reached": False}
        sleep(every)


def read_back(topic, last_sent, timeout_s=600):
    """Read the topic from the beginning to its high watermark with 16 MiB fetches."""
    from confluent_kafka import Consumer, KafkaError, TopicPartition, OFFSET_BEGINNING
    from .large import KEYS, decode_header
    c = Consumer({"bootstrap.servers": BOOTSTRAP, "group.id": f"ys-readback-{int(time.time())}",
                  "enable.auto.commit": False, "fetch.max.bytes": 16777216, "max.partition.fetch.bytes": 16777216,
                  "enable.partition.eof": True})
    errors, reads, n = {}, [], 0
    t0 = time.time()
    try:
        tp = TopicPartition(topic, 0, OFFSET_BEGINNING)
        lo, hi = c.get_watermark_offsets(tp, timeout=15, cached=False)
        c.assign([tp])
        done = hi <= lo
        while not done and time.time() - t0 < timeout_s:
            for m in c.consume(10, 1.0):
                if m.error() is not None:
                    if m.error().code() == KafkaError._PARTITION_EOF:
                        done = True
                    else:
                        nm = m.error().name()
                        errors[nm] = errors.get(nm, 0) + 1
                    continue
                n += 1
                ki, seq, _ = decode_header(m.value())
                reads.append((KEYS[ki], seq))
                if m.offset() >= hi - 1:
                    done = True
    except Exception as e:
        errors[type(e).__name__] = errors.get(type(e).__name__, 0) + 1
    finally:
        try:
            c.close()
        except Exception:
            pass
    return {"records_read": n, "seconds": round(time.time() - t0, 2), "latest_per_key_ok": latest_per_key_ok(reads, last_sent),
            "last_sent": last_sent, "errors": errors, "fetch_max_bytes": 16777216, "max_partition_fetch_bytes": 16777216}


def _apply_outcome(res, points, top_mult, guard_stop=False):
    o = saturation_outcome(points, top_mult, guard_stop)
    for k in ("ingest_max_mb_s", "saturated_at", "generator_bound_mb_s", "not_saturated_below_mb_s",
              "first_try_failed_at"):
        res[k] = o[k]
    return o


def run_steps(ctx, mults, warm_s, hold_s, rate_bytes_s, make_gen, points, mem_peaks, after_gen=None):
    """Rise through mults; repeat a failed step once; stop at saturation or a generator-bound step.

    points is filled in place, so a hold or disk stop keeps what was measured. make_gen(mult) returns a started
    generator; after_gen(gen) runs once the generator has stopped.
    """
    cores = len(ctx.cpus["harness"])
    for mult in mults:
        attempt = 1
        while True:
            ctx.guard.check()
            check_disk(rate_bytes_s(mult) * hold_s)
            gen = make_gen(mult)
            try:
                ctx.guard.sleep(warm_s)
                a0, p0, t_a = snapshot_cpu(ctx), read_proc_cpu(gen.pids()), time.time()
                o0 = end_offsets(gen.topics)
                ticks = []
                samples, a1 = hold(ctx, hold_s, every=10.0, keep=ticks)
                p1, t_b = read_proc_cpu(gen.pids()), time.time()
                o1 = end_offsets(gen.topics)
                w = gen.window(t_a, t_b)
            finally:
                gen.stop()
                if after_gen:
                    after_gen(gen)
            sizes = value_sizes(o0, o1)  # outside the timed window
            mems = [v for _, v in samples]
            mem_peaks.append(max(mems))
            pt = {"mult": mult, "attempt": attempt, "window_s": t_b - t_a, "write_mb_s": w["ok_bytes_s"] / MB,
                  "write_target_mb_s": w["target_bytes_s"] / MB, "records_s": w["ok_n_s"], "target_records_s": w["target_n_s"],
                  "p50_ms": w["p50_ms"], "p99_ms": w["p99_ms"], "errors": w["errors"], "stalls": w["stalls"],
                  "broker_cores": cpu_cores(a0, a1), "mem_mib_median": _mib(window_mem(ctx, samples, hold_s)),
                  "mem_mib_peak": _mib(max(mems)), "mem_source": mem_value(a1)[1],
                  "gen_busy": generator_busy(p0, p1, t_b - t_a, cores), "gen_workers": len(gen.procs),
                  "reports": w["reports"], "latency_samples": w["latency_samples"], "lat_max_ms": w["lat_max_ms"],
                  "latency_bucket_pct": LATENCY_BUCKET_PCT, "cpu_source": CPU_SOURCE,
                  "cpu_samples": cpu_sample_cores(ticks), "cpu_throttle": throttle_delta(a0, a1)}
            pt["held"], pt["failed"] = step_held(pt)
            pt["count_check"] = rate_check(f"write step x{mult} attempt {attempt}", w["ok_bytes_s"], w["ok_n_s"],
                                           o0, o1, sizes, t_b - t_a, gen.interval)
            points.append(pt)
            if not pt["count_check"]["ok"]:
                raise CountMismatch(pt["count_check"])  # the point stays in points
            o = saturation_outcome(points, mults[-1])
            if o["action"] == "repeat":
                attempt = 2
                continue
            break
        if o["action"] == "stop":
            return o
    return saturation_outcome(points, mults[-1])


class Reader(threading.Thread):
    """One consumer on a thread. rate_bps holds it to a link rate; until_end stops it at the end offsets it saw at start."""

    def __init__(self, topics, group, earliest, rate_bps=None, until_end=False):
        super().__init__(daemon=True)
        from confluent_kafka import Consumer
        from .bridge import TokenBucket
        self.c = Consumer({"bootstrap.servers": BOOTSTRAP, "group.id": group, "enable.auto.commit": False,
                           "auto.offset.reset": "earliest" if earliest else "latest",
                           "fetch.max.bytes": 52428800, "max.partition.fetch.bytes": 8388608})
        self.topics, self.bucket = list(topics), TokenBucket(rate_bps) if rate_bps else None
        self.until_end = until_end
        self.bytes = 0
        self.msgs = 0
        self.target = None
        self.error = None
        self.stop_ev = threading.Event()
        self.t_first = None
        self.t_last = None
        if until_end:
            from confluent_kafka import TopicPartition
            n = 0
            md = self.c.list_topics(timeout=15)
            for t in self.topics:
                for p in md.topics[t].partitions:
                    lo, hi = self.c.get_watermark_offsets(TopicPartition(t, p), timeout=10, cached=False)
                    n += hi - lo
            self.target = n

    def run(self):
        try:
            self.c.subscribe(self.topics)
            while not self.stop_ev.is_set():
                msgs = self.c.consume(500, 0.5)
                nb = 0
                for m in msgs:
                    if m.error() is None:
                        nb += len(m.value())
                        self.msgs += 1
                if nb:
                    now = time.time()
                    self.t_first = self.t_first or now
                    self.t_last = now
                    self.bytes += nb
                    if self.bucket:
                        self.bucket.take(nb)
                if self.target is not None and self.msgs >= self.target:
                    break
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
        finally:
            try:
                self.c.close()
            except Exception:
                pass

    def stop(self):
        self.stop_ev.set()
        self.join(30)


# ---- measure.json -----------------------------------------------------------

def load_m(out):
    p = pathlib.Path(out) / "measure.json"
    return json.loads(p.read_text()) if p.exists() else {}


def save_m(out, m):
    p = pathlib.Path(out) / "measure.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(m, indent=2, default=str) + "\n")
    os.replace(tmp, p)


def fit_point(xs, ys, label):
    try:
        f = fit.linear_fit(xs, ys)
    except ValueError as e:
        return {"error": str(e), "label": label}
    f["label"] = label
    f["flag_r2_below_0.9"] = f["r2"] < 0.9
    return f


# ---- fill state (shared by scenarios 4, 5, 6, 7) -------------------------------

def fill_state(ctx, filler, init=True):
    """The live fill state of one filler, starting it on a fresh volume when it is not live.

    A fresh volume wipes the data, so another filler's running state cannot be continued. Its recorded points,
    restarts and writes stay in m["fill"][name], marked closed. Resuming a closed filler starts it over (the old
    record moves to m["fill_history"]). Each filler's block must therefore be run contiguously to be fitted.
    """
    st = ctx.m.setdefault("fill", {})
    cur = st.get(filler)
    if cur and not cur.get("closed") and ctx.running() and not ctx.m.get("fill_volume_wiped"):
        return cur
    if not init:
        return None
    now = iso()
    for d in st.values():  # the volume is about to go: close every state that was still running
        if not d.get("closed"):
            d.update(closed=True, closed_at=now)
    if cur:
        ctx.m.setdefault("fill_history", []).append(st.pop(filler))
    ctx.m.pop("fill_volume_wiped", None)
    ctx.fresh()
    topics = load_json("topics", "edge-topics")["topics"]
    make_topics(ctx, [(n, topics[n]["partitions"], topics[n]["config"]) for n in FILL_TOPICS] + [("ys-probe", 1, {})])
    base, parts = stored_bytes(ctx)
    st[filler] = {"payload_bytes": 0, "baseline_stored_bytes": base, "baseline_parts": parts,
                  "points": [], "restarts": [], "writes": [], "filler": filler}
    return st[filler]


def write_payload(ctx, st, add_bytes, filler, mult):
    """Write add_bytes more of the medium mix at the multiplier; stop clean on the hold or disk guards."""
    check_disk(add_bytes)
    topics = mapping_topics(load_json("mappings", "measure"))
    before = end_offsets(topics)
    gen = Gen(ctx, mult, filler, interval_s=2.0)
    t_start = time.time()
    last_disk = time.time()
    clean = False
    try:
        while gen.total() < add_bytes:
            ctx.guard.check()
            if time.time() - last_disk > 10:
                last_disk = time.time()
                check_disk(0)
            time.sleep(0.5)
        clean = True
    finally:
        gen.stop()
        st["payload_bytes"] += gen.total()
        rec = {"added_bytes": gen.total(), "mult": mult, "seconds": round(time.time() - t_start, 1),
               "errors": gen.errors, "stalls": gen.stalls}
        st["writes"].append(rec)
        cc = total_check(f"fill write x{mult}", gen, before, topics, clean)
        if cc:
            rec["count_check"] = cc
    if not cc["ok"]:  # reached only when the loop ended normally, so no other exception is replaced
        raise CountMismatch(cc)
    return gen


# ---- scenarios -----------------------------------------------------------------

def s1_idle(ctx, res):
    p = ctx.prof
    ctx.fresh()
    samples, last = hold(ctx, p["idle_s"])
    base = window_mem(ctx, samples, p["idle_window_s"])
    res.update(baseline_bytes=base, mem_source=mem_value(last)[1], window_s=p["idle_window_s"], hold_s=p["idle_s"],
               last_snapshot=last)


def is_partition_limit(e):
    """True when a topic create was refused by the broker's partition admission
    (Redpanda: INVALID_PARTITIONS, "Can not increase partition count due to memory limit")."""
    t = str(e)
    return "INVALID_PARTITIONS" in t and "limit" in t


def s2_partitions(ctx, res):
    p = ctx.prof
    ctx.fresh()
    from confluent_kafka import Producer
    pts, have, k = [], 0, 0
    res["points"] = pts
    for n in p["partitions"]:
        ctx.guard.check()
        refused = None
        while have < n:
            take = min(400, n - have)
            try:
                make_topics(ctx, [(f"ys-p-{k}", take, {})])
            except Exception as e:
                if not is_partition_limit(e):
                    raise
                refused = str(e)
                break
            pr = Producer({"bootstrap.servers": BOOTSTRAP, "acks": "all"})
            for i in range(take):
                pr.produce(f"ys-p-{k}", value=b"x", partition=i)
            pr.flush(60)
            have += take
            k += 1
        if refused is not None:
            # The broker's own partition admission refused this step: a limit of the broker at its size.
            res["partition_limit"] = {"held": have, "refused_at": n, "error": refused}
            break
        samples, last = hold(ctx, p["part_hold_s"])
        v = window_mem(ctx, samples, max(10, p["part_hold_s"] // 2))
        pts.append({"partitions": n, "mem_bytes": v, "mem_source": mem_value(last)[1],
                    "cgroup_anon": sum(c["anon"] for c in last["cg"].values())})
    res["fit"] = fit_point([q["partitions"] for q in pts], [q["mem_bytes"] for q in pts], "mem vs partitions, bytes")


def s3_connections(ctx, res):
    from confluent_kafka import Consumer, Producer
    p = ctx.prof
    ctx.fresh()
    make_topics(ctx, [("ys-conn", 1, {})])
    clients, consumers, pts = [], [], []
    res["points"] = pts

    def tick():
        for c in consumers:
            c.poll(0)

    try:
        for n in p["connections"]:
            ctx.guard.check()
            while len(clients) < n:
                i = len(clients)
                if i % 2 == 0:
                    c = Consumer({"bootstrap.servers": BOOTSTRAP, "group.id": f"ys-g-{i}", "auto.offset.reset": "latest"})
                    c.subscribe(["ys-conn"])
                    consumers.append(c)
                    clients.append(c)
                else:
                    pr = Producer({"bootstrap.servers": BOOTSTRAP})
                    pr.list_topics(timeout=15)
                    clients.append(pr)
            end = time.time() + 30
            while time.time() < end and consumers and not all(c.assignment() for c in consumers):
                tick()
                time.sleep(0.2)
            samples, last = hold(ctx, p["conn_hold_s"], tick=tick)
            v = window_mem(ctx, samples, max(10, p["conn_hold_s"] // 2))
            pts.append({"clients": n, "consumers_with_assignment": sum(1 for c in consumers if c.assignment()),
                        "mem_bytes": v, "mem_source": mem_value(last)[1]})
    finally:
        for c in consumers:
            try:
                c.close()
            except Exception:
                pass
    res["fit"] = fit_point([q["clients"] for q in pts], [q["mem_bytes"] for q in pts], "mem vs clients, bytes")


def s4_storage(ctx, res):
    a = ctx.a
    filler = a.filler
    st = fill_state(ctx, filler)
    target = a.fill_step * GB
    add = target - st["payload_bytes"]
    if add > 0:
        write_payload(ctx, st, add, filler, ctx.prof["fill_mult"])
    ctx.guard.sleep(15)  # let the segments settle before du
    stored, parts = stored_bytes(ctx)
    pt = {"fill_step_gb": a.fill_step, "payload_bytes": st["payload_bytes"], "stored_bytes_net": stored - st["baseline_stored_bytes"],
          "stored_parts": parts, "filler": filler}
    st["points"].append(pt)
    res.update(point=pt)


def restart_once(ctx, kind):
    """kind 'kill' sends SIGKILL. SIGKILL is a process crash; the page cache survives it. This measures restart time only."""
    names = ctx.cand["containers"]
    order = ctx.cand["start_order"]
    if kind == "kill":
        for role in reversed(order):
            dk("kill", "-s", "KILL", names[role])
        stop_s = None
    else:
        t = time.monotonic()
        for role in reversed(order):
            dk("stop", "-t", "120", names[role], timeout=180)
        stop_s = time.monotonic() - t
    t0 = time.monotonic()
    for role in order:
        dk("start", names[role])
        if role != order[-1]:  # the store first: wait until it accepts connections
            end = time.time() + 120
            while time.time() < end and ctx.exec(role, "pg_isready -U postgres", timeout=20, check=False).returncode != 0:
                time.sleep(0.2)
    secs = probe_ack(t0=t0)
    return {"kind": kind, "seconds": secs, "stop_seconds": stop_s}


def s6_restart(ctx, res):
    """Restart time after SIGKILL. SIGKILL is a process crash; the page cache survives it. This measures restart time only."""
    a = ctx.a
    st = fill_state(ctx, "random")
    target = a.fill_step * GB
    if st["payload_bytes"] < 0.98 * target:
        raise RuntimeError(f"fill is at {st['payload_bytes'] / GB:.2f} GB, not at {a.fill_step} GB; run scenario 4 to this step first")
    r = restart_once(ctx, "kill")
    r.update(gb_target=a.fill_step, gb_retained=st["payload_bytes"] / GB)
    st["restarts"].append(r)
    res["restarts"] = [r]
    if ctx.prof["clean_mark_gb"] == a.fill_step and not ctx.cand["reference"]:
        c = restart_once(ctx, "clean")
        c.update(gb_target=a.fill_step, gb_retained=st["payload_bytes"] / GB)
        st["restarts"].append(c)
        res["restarts"].append(c)


def cpu_cores(a_snaps, b_snaps):
    dt = b_snaps["t"] - a_snaps["t"]
    used = sum(b_snaps["cg"][r]["usage_usec"] - a_snaps["cg"][r]["usage_usec"] for r in b_snaps["cg"])
    return used / 1e6 / dt


def scenario_status(res):
    """"ok" unless the scenario's own verdict is a fail: "not_run" when only the meter's client crashed, else "failed"."""
    if res.get("passed") is not False:
        return "ok"
    return "not_run" if res.get("why") == ["run failed"] else "failed"


def filter_cpu_modes(profile_modes, wanted):
    """The profile's modes, in the profile's order, limited to those wanted (None keeps all)."""
    return [m for m in profile_modes if wanted is None or m in wanted]


_STATUS_RANK = {"ok": 0, "not_run": 1, "failed": 2, "partial": 3, "stopped": 4, "error": 5}


def merge_s5(old, new, modes):
    """Fold one --cpu-modes run of scenario 5 into the earlier result. Without modes, the new run replaces."""
    if not modes:
        return new
    old = old or {}

    def part(r, ms):
        d = {"cpu_modes": ms, **{k: r.get(k) for k in ("started", "ended", "wall_s", "status")}}
        d.update({k: r[k] for k in ("stopped_by", "error") if k in r})
        return d

    parts = list(old.get("parts") or ([part(old, old.get("cpu_modes") or list(old.get("modes", {})))] if old else []))
    parts.append(part(new, list(modes)))
    merged = {**old, **new}
    merged["modes"] = {**old.get("modes", {}), **new.get("modes", {})}
    ings = [x for x in (old.get("ingest_max_mb_s"), new.get("ingest_max_mb_s")) if x is not None]
    merged["ingest_max_mb_s"] = max(ings) if ings else None
    worst = max((p_["status"] for p_ in parts), key=lambda s_: _STATUS_RANK.get(s_, 3))
    merged["status"] = worst
    merged["parts"] = parts
    merged["started"] = parts[0]["started"]
    merged["ended"] = parts[-1]["ended"]
    for k in ("stopped_by", "error"):
        merged.pop(k, None)
        for p_ in parts:
            if k in p_:
                merged[k] = p_[k]
    return merged


def s5_cpu(ctx, res):
    from .mix import load_scenario, totals
    p = ctx.prof
    st = fill_state(ctx, "random")
    mix_bps = totals(load_scenario("medium"), "refined")["total"]["bytes_s"]
    modes = {}
    res["modes"] = modes
    for mode in filter_cpu_modes(p["cpu_modes"], getattr(ctx.a, "cpu_modes", None)):
        pts = modes.setdefault(mode, {"points": []})["points"]
        for mult in p["cpu_mults"]:
            ctx.guard.check()
            rate = mix_bps * mult
            if mode != "read":
                check_disk(rate * p["cpu_hold_s"])
            gen = Gen(ctx, mult, "random", interval_s=2.0) if mode != "read" else None
            rd = None
            if mode == "combined":
                rd = Reader(READ_TOPICS, f"ys-tail-{mode}-{mult}-{int(time.time())}", earliest=False)
            elif mode == "read":
                rd = Reader(READ_TOPICS, f"ys-read-{mult}-{int(time.time())}", earliest=True, rate_bps=rate * 8)
            if rd:
                rd.start()
            try:
                warm = min(30, p["cpu_hold_s"] / 4)
                ctx.guard.sleep(warm)
                a0, rb0 = snapshot_cpu(ctx), (rd.bytes if rd else 0)
                o0 = end_offsets(gen.topics) if gen else None
                ctx.guard.sleep(p["cpu_hold_s"] - warm)
                a1, rb1 = snapshot_cpu(ctx), (rd.bytes if rd else 0)
                o1 = end_offsets(gen.topics) if gen else None
                dt = a1["t"] - a0["t"]
                w_ok, w_tg = gen.rate(a0["t"], a1["t"]) if gen else (0.0, 0.0)
                r_mb = (rb1 - rb0) / dt / MB
                cores = cpu_cores(a0, a1)
                pt = {"mult": mult, "cores": cores, "write_mb_s": w_ok / MB, "write_target_mb_s": w_tg / MB,
                      "read_mb_s": r_mb, "moved_mb_s": w_ok / MB + r_mb, "window_s": dt,
                      "errors": gen.errors if gen else {}, "stalls": gen.stalls if gen else 0}
                if gen:
                    pt["count_check"] = rate_check(f"write {mode} x{mult}", w_ok, None, o0, o1,
                                                   value_sizes(o0, o1), dt, gen.interval)
                pts.append(pt)
                if gen and not pt["count_check"]["ok"]:
                    raise CountMismatch(pt["count_check"])
            finally:
                if gen:
                    gen.stop()
                    st["payload_bytes"] += gen.total()
                if rd:
                    rd.stop()
    for mode, key in (("combined", "moved_mb_s"), ("write", "write_mb_s"), ("read", "read_mb_s")):
        if mode in modes and len(modes[mode]["points"]) >= 2:
            pts = modes[mode]["points"]
            modes[mode]["fit"] = fit_point([q[key] for q in pts], [q["cores"] for q in pts], f"cores vs {key}")
    held = [q["write_mb_s"] for mode in ("combined", "write") if mode in modes for q in modes[mode]["points"]
            if q["write_target_mb_s"] and q["write_mb_s"] >= 0.95 * q["write_target_mb_s"] and not q["errors"]]
    res["ingest_max_mb_s"] = max(held) if held else None


def s10_saturation(ctx, res):
    """Maximum intake: scenario 5's mix, write only, raised until the broker saturates."""
    from .mix import load_scenario, totals
    p = ctx.prof
    st = fill_state(ctx, "random")
    mix_bps = totals(load_scenario("medium"), "refined")["total"]["bytes_s"]
    workers = len(ctx.cpus["harness"])
    points, peaks = [], []
    res.update(points=points, mults=p["sat_mults"], warm_s=p["sat_warm_s"], hold_s=p["sat_hold_s"],
               gen_workers=workers, harness_cores=workers, producer_config=producer_settings(None))

    def after(gen):
        st["payload_bytes"] += gen.total()

    try:
        run_steps(ctx, p["sat_mults"], p["sat_warm_s"], p["sat_hold_s"], lambda m: mix_bps * m,
                  lambda m: Gen(ctx, m, "random", interval_s=2.0, workers=workers), points, peaks, after)
    except (DiskStop, HoldExceeded):
        _apply_outcome(res, points, p["sat_mults"][-1], guard_stop=True)
        raise
    except BaseException:
        _apply_outcome(res, points, p["sat_mults"][-1], guard_stop=False)
        raise
    else:
        _apply_outcome(res, points, p["sat_mults"][-1])


def s9_large_records(ctx, res):
    """Whole-asset snapshots of about 3.1 MB on one compacted topic, at acks=1, then compaction and read-back."""
    from .large import (BASE_RATE, KEYS, LARGE_PRODUCER_CONF, LARGE_TOPIC, LARGE_TOPIC_CONFIG, LARGE_TOPIC_SPEC,
                        RECORD_BYTES, last_seq_sent)
    p = ctx.prof
    ctx.fresh()
    ctx.m["fill_volume_wiped"] = True  # the volume is new; a fill state from before no longer matches it
    make_topics(ctx, [(LARGE_TOPIC, 1, LARGE_TOPIC_CONFIG)])
    points, peaks = [], []
    sent = {"n": 0}
    res.update(points=points, mults=p["large_mults"], warm_s=p["large_warm_s"], hold_s=p["large_hold_s"],
               topic_config=LARGE_TOPIC_SPEC, producer_config=LARGE_PRODUCER_CONF, record_bytes=RECORD_BYTES,
               keys=list(KEYS), base_rate_records_s=BASE_RATE, compaction=None, read_back=None,
               mem_peak_over_baseline_mib=None)

    def make(mult):
        return LargeGen(ctx, mult, sent_start=sent["n"], interval_s=2.0)

    def after(gen):
        sent["n"] = max(sent["n"], gen.sent_total)

    try:
        run_steps(ctx, p["large_mults"], p["large_warm_s"], p["large_hold_s"],
                  lambda m: BASE_RATE * m * RECORD_BYTES, make, points, peaks, after)
    except (DiskStop, HoldExceeded):
        _apply_outcome(res, points, p["large_mults"][-1], guard_stop=True)
        raise
    except BaseException:
        _apply_outcome(res, points, p["large_mults"][-1], guard_stop=False)
        raise
    else:
        _apply_outcome(res, points, p["large_mults"][-1])
    res["records_sent"] = sent["n"]

    def size():
        peaks.append(mem_value(snapshot(ctx))[0])
        return stored_bytes(ctx)[0]

    res["compaction"] = compaction_watch(size, ctx.guard.sleep)
    res["compaction"]["baseline_note"] = "data size is the whole data directory, as scenario 4 sizes it"
    res["read_back"] = read_back(LARGE_TOPIC, last_seq_sent(sent["n"]))
    base = ctx.m.get("scenarios", {}).get("1", {}).get("baseline_bytes")
    if peaks:
        res["mem_peak_mib"] = _mib(max(peaks))
        res["mem_peak_over_baseline_mib"] = _mib(max(peaks) - base) if base is not None else None


def snapshot_cpu(ctx):
    return {"t": time.time(), "cg": {r: cgroup.read(n) for r, n in ctx.cand["containers"].items()}}


def raw_disk_rate(ctx):
    """One sequential read of a large segment file inside the data container, in MB/s (best effort)."""
    role, path = ctx.cand["data"]
    try:
        f = ctx.exec(role, f"find {path} -type f -size +20M | head -1").stdout.strip()
        if not f:
            return None
        t = time.monotonic()
        ctx.exec(role, f"dd if={f} of=/dev/null bs=1M count=256 iflag=direct 2>/dev/null || dd if={f} of=/dev/null bs=1M count=256 2>/dev/null")
        return 256 * 1048576 / (time.monotonic() - t) / MB
    except Exception:
        return None


def s7_drain(ctx, res):
    st = fill_state(ctx, "random")
    target = ctx.prof["drain_gb"] * GB
    if st["payload_bytes"] < target:
        write_payload(ctx, st, target - st["payload_bytes"], "random", ctx.prof["fill_mult"])
    res["backlog_bytes"] = st["payload_bytes"]
    res["container_mem_limit_bytes"] = cgroup.read(ctx.cand["containers"][ctx.cand["data"][0]])["memory_max"]
    res["raw_disk_mb_s"] = raw_disk_rate(ctx)
    out = {}
    for label, with_writes in (("alone", False), ("with_writes", True)):
        topics = mapping_topics(load_json("mappings", "measure"))
        before = end_offsets(topics) if with_writes else None
        gen = Gen(ctx, 1.0, "random", interval_s=2.0) if with_writes else None
        cc, clean = None, False
        rd = Reader(READ_TOPICS + ("tactical-events", "link-heartbeat"), f"ys-drain-{label}-{int(time.time())}",
                    earliest=True, until_end=True)
        t0 = time.time()
        rd.start()
        try:
            while rd.is_alive():
                ctx.guard.check()
                time.sleep(1)
            clean = True
        finally:
            rd.stop()
            if gen:
                gen.stop()
                st["payload_bytes"] += gen.total()
                cc = total_check("drain with writes", gen, before, topics, clean)
        dur = (rd.t_last or time.time()) - t0
        out[label] = {"bytes": rd.bytes, "seconds": dur, "mb_s": rd.bytes / dur / MB if dur > 0 else None,
                      "error": rd.error, "reader_note": "one python consumer; may be client-bound"}
        if cc:
            out[label]["count_check"] = cc
    res.update(out)
    res["drain_mb_s"] = out["with_writes"]["mb_s"]
    if not out["with_writes"]["count_check"]["ok"]:
        raise CountMismatch(out["with_writes"]["count_check"])


def fit_ram_mib(m):
    """The RAM the calculator gives the edge tier from the fitted values (yardstick.py ram(), edge partitions and connections)."""
    p = derive(m, {"reference": False})
    if None in (p["mem_baseline_mib"], p["mem_per_partition_mib"], p["mem_per_connection_mib"]):
        return None
    return p["mem_baseline_mib"] + p["mem_per_partition_mib"] * EDGE_PARTITIONS + p["mem_per_connection_mib"] * EDGE_CONNECTIONS


def _isolated_child(fn, arg, writer):
    import faulthandler
    os.setsid()
    faulthandler.enable(file=sys.stderr, all_threads=True)  # a crash leaves its Python stacks in the step's log
    try:
        out = ("ok", fn(arg))
    except BaseException as e:
        out = ("error", f"{type(e).__name__}: {e}")
    writer.send(out)


def run_isolated(fn, arg):
    """Run fn(arg) in a spawned child that leads its own process group.

    Returns (result, error). A broker killed under load can take the Kafka client library down with
    a segfault; in a child that ends one run, not the measuring process, and the caller can still
    read the broker's OOM state. The child's group, its load workers included, is killed afterwards.

    The child is spawned, not forked: the Kafka client library is not fork-safe, and the meter has
    just used an admin client (the flush-setting read in fresh()) whose threads may still be closing.
    A forked child starts from a copy of that state. fn and arg go to the child by pickling: fn must
    be importable by name, and arg built from picklable types. The child imports every module
    afresh, so state the parent set on a module is not there; pass it in arg.
    """
    import multiprocessing as mp
    import signal
    ctx = mp.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_isolated_child, args=(fn, arg, writer))
    proc.start()
    writer.close()
    try:
        kind, value = reader.recv()
    except EOFError:
        kind, value = None, None
    proc.join()
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    if kind == "ok":
        return value, None
    if kind == "error":
        return None, value
    code = proc.exitcode
    if code is not None and code < 0:
        return None, f"runner died with signal {-code} ({signal.Signals(-code).name})"
    return None, f"runner exited with code {code} and no result"


def _fitcheck_namespace(container, out):
    """The load runner's arguments for the fit check, as a Namespace so they pickle to the child."""
    import argparse
    return argparse.Namespace(bootstrap=BOOTSTRAP, scenario="medium", mode="refined", mapping="as-built",
                              phases="fitcheck", workers=2, retention="today", disk_bytes=None, container=container,
                              out=out, reuse=False, keep=False, filler="random", producer_conf=None, link_mbit=10.0)


def _install_fitcheck_phases(phases):
    from . import run as runner
    runner.PHASE_LISTS["fitcheck"] = lambda a: phases


def _fitcheck_run(arg):
    """In the spawned child: install the fit check's phase list (a fresh interpreter has only the
    built-in ones), then run the load."""
    from . import run as runner
    ns, phases = arg
    _install_fitcheck_phases(phases)
    return runner.run(ns)


def s8_fitcheck(ctx, res):
    p = ctx.prof
    mib = fit_ram_mib(ctx.m)
    if mib is None:
        raise RuntimeError("scenario 8 needs scenarios 1, 2 and 3 first (memory baseline, per partition, per connection)")
    limit = f"{max(64, ctx.cand.get('min_limit_mib', 0), math.ceil(mib))}m"  # Seastar needs --memory free at start
    ctx.m["fill_volume_wiped"] = True  # keep the fill results for the writer; the volume is gone
    ctx.fresh(mem_limit=limit)
    ctx.mem_limit = limit
    phases = [{"name": "steady", "mult": 1.0, "bridge": True, "max_s": p["fit_steady_s"]},
              {"name": "cut", "mult": 1.0, "bridge": False, "max_s": p["fit_cut_s"]},
              {"name": "restore", "mult": 1.0, "bridge": True, "max_s": p["fit_restore_s"], "until": "caught_up"}]
    ns = _fitcheck_namespace(ctx.cand["containers"]["broker"], str(ctx.out / "fitcheck"))
    res.update(mem_limit=limit, computed_ram_mib=mib)
    summary, err = run_isolated(_fitcheck_run, (ns, phases))
    if err:
        res["run_error"] = err
    inspect = {}
    for role, name in ctx.cand["containers"].items():
        r = dk("inspect", "-f", "{{.State.OOMKilled}} {{.RestartCount}}", name, check=False)
        inspect[role] = r.stdout.strip()
    oom = any(v.split()[0] == "true" for v in inspect.values() if v)
    errors = summary["produce_errors"] if summary else None
    stalls = sum(ph["stalls"] for ph in summary["phases"]) if summary else None
    res.update(oom_and_restarts=inspect, produce_errors=errors, stalls=stalls,
               passed=bool(summary) and not oom and errors == 0 and stalls == 0)
    if not res["passed"]:
        res["why"] = [w for w, bad in (("OOM kill", oom), ("produce errors", bool(errors)), ("stall", bool(stalls)),
                                       ("run failed", summary is None)) if bad]


SCENARIOS = {1: s1_idle, 2: s2_partitions, 3: s3_connections, 4: s4_storage, 5: s5_cpu, 6: s6_restart,
             7: s7_drain, 8: s8_fitcheck, 9: s9_large_records, 10: s10_saturation}


# ---- the writer -----------------------------------------------------------------

def _mib(x):
    return None if x is None else x / MIB


def _slope(fitd):
    return fitd["slope"] if fitd and "slope" in fitd else None


def restart_fits(m):
    """The kill-restart fit and the clean-restart fit (fit_point results), each None with too few distinct sizes."""
    rs = m.get("fill", {}).get("random", {}).get("restarts", [])
    kills = [(r["gb_retained"], r["seconds"]) for r in rs if r["kind"] == "kill"]
    out = {"restart kill": None, "restart clean": None}
    if len({g for g, _ in kills}) >= 2:
        out["restart kill"] = fit_point([g for g, _ in kills], [s for _, s in kills], "restart kill")
    empty = [s for g, s in kills if g < 0.01]
    above = [r for r in rs if r["kind"] == "clean" and r["gb_retained"] > 0.01]
    if above and empty and len({c["gb_retained"] for c in above}) >= 2:
        out["restart clean"] = fit_point([0.0] + [c["gb_retained"] for c in above],
                                         [empty[0]] + [c["seconds"] for c in above], "restart clean")
    return out


def derive(m, cand):
    """Broker parameters from the raw results in measure.json. A field not measured is None."""
    sc = m.get("scenarios", {})
    fill = m.get("fill", {})
    out = dict.fromkeys(BROKER_FIELDS + DERIVED_OPTIONAL)
    out["mem_baseline_mib"] = _mib(sc.get("1", {}).get("baseline_bytes"))
    out["mem_per_partition_mib"] = _mib(_slope(sc.get("2", {}).get("fit")))
    out["mem_per_connection_mib"] = _mib(_slope(sc.get("3", {}).get("fit")))
    for filler, key in (("random", "storage_bytes_per_data_byte"), ("text", "storage_bytes_per_data_byte_text")):
        pts = fill.get(filler, {}).get("points", [])
        if len({q["payload_bytes"] for q in pts}) >= 2:
            f = fit_point([q["payload_bytes"] for q in pts], [q["stored_bytes_net"] for q in pts], key)
            out[key] = _slope(f)
    modes = sc.get("5", {}).get("modes", {})
    out["cpu_cores_per_mb_s"] = _slope(modes.get("combined", {}).get("fit"))
    out["cpu_cores_per_mb_s_write"] = _slope(modes.get("write", {}).get("fit"))
    out["cpu_cores_per_mb_s_read"] = _slope(modes.get("read", {}).get("fit"))
    out["ingest_mb_s_max"] = (sc["10"] if "10" in sc else sc.get("5", {})).get("ingest_max_mb_s")
    rs = fill.get("random", {}).get("restarts", [])
    kills = [(r["gb_retained"], r["seconds"]) for r in rs if r["kind"] == "kill"]
    fits = restart_fits(m)
    f = fits["restart kill"]
    if f is not None:
        out["restart_seconds_base"], out["restart_seconds_per_gb"] = f.get("intercept"), f.get("slope")
        out["restart_max_measured_gb"] = max(g for g, _ in kills)  # the kill restart's largest point, GB of 1e9
    cleans = [r for r in rs if r["kind"] == "clean"]
    empty = [s for g, s in kills if g < 0.01]
    above = [c for c in cleans if c["gb_retained"] > 0.01]
    if above and empty:
        if len({c["gb_retained"] for c in above}) >= 2:
            f = fits["restart clean"]
            if "error" in f or f["slope"] < 0:
                # a restart cannot get faster with more data: write no slope, keep the empty-log restart as the base
                out["restart_seconds_clean_base"] = empty[0]
            else:
                out["restart_seconds_clean_base"], out["restart_seconds_clean_per_gb"] = f.get("intercept"), f.get("slope")
        else:
            # one clean point gives no slope; the empty-log restart is the same either way, so it is the base
            out["restart_seconds_clean_base"] = empty[0]
    out["drain_mb_s"] = sc.get("7", {}).get("drain_mb_s")
    return out


def all_fits(m):
    sc = m.get("scenarios", {})
    fits = {"mem vs partitions": sc.get("2", {}).get("fit"), "mem vs clients": sc.get("3", {}).get("fit")}
    for mode, d in sc.get("5", {}).get("modes", {}).items():
        fits[f"cpu {mode}"] = d.get("fit")
    fits.update({k: v for k, v in restart_fits(m).items() if v is not None})
    return fits


def write_items(m):
    """Every write point and write record in the measurement: s5 combined and write, s9, s10, fill writes, s7."""
    sc = m.get("scenarios", {})
    items = []
    for mode in ("combined", "write"):
        items += sc.get("5", {}).get("modes", {}).get(mode, {}).get("points", [])
    for k in ("9", "10"):
        items += sc.get(k, {}).get("points", [])
    for st in list(m.get("fill", {}).values()) + list(m.get("fill_history", [])):
        items += st.get("writes", [])
    if sc.get("7", {}).get("with_writes"):
        items.append(sc["7"]["with_writes"])
    return items


def _commit_text(m, commit):
    """The source line's commit words: the one commit, or the commit each stored scenario ran at."""
    runs = {**m.get("scenarios", {}), **m.get("scenario_runs", {})}
    by = {}
    for k, v in runs.items():
        if isinstance(v, dict) and v.get("harness_commit"):
            by.setdefault(v["harness_commit"], []).append(str(k))
    if not by:
        if runs:
            return (f"row written at harness commit {commit} (this record was made before each scenario stored the "
                    "commit it ran at; the run folder's HEADER.txt has them)")
        return f"harness commit {commit}"
    parts = ", ".join(f"{c} ({', '.join(sorted(ks))})" for c, ks in by.items())
    return f"harness commits by scenario: {parts}; row written at {commit}"


def _ingest_sentence(s10):
    """What ingest_mb_s_max is, read from the stored scenario 10 record (also one written before the guard fix)."""
    if s10.get("saturated_at"):
        return "ingest_mb_s_max is the last step held before the broker saturated (scenario 10)."
    if s10.get("status") in ("stopped", "partial") and s10.get("stopped_by") and s10.get("generator_bound_mb_s") is None:
        t = ("ingest_mb_s_max is the highest step run, not a ceiling: scenario 10 ended on a guard before the "
             f"broker saturated ({s10['stopped_by']}).")
        ft = s10.get("first_try_failed_at")
        if ft:
            t += (f" The step at x{ft['mult']} had failed once ({ft['achieved_mb_s']:.1f} MB/s) and its repeat had not run "
                  "when the guard stopped the run, so that step is neither held nor a saturation point.")
        return t
    if s10.get("generator_bound_mb_s") is not None:
        return ("ingest_mb_s_max is not the broker's ceiling: the load generator was the limit at "
                f"{s10['generator_bound_mb_s']:.1f} MB/s (scenario 10).")
    if s10.get("not_saturated_below_mb_s") is not None:
        return "ingest_mb_s_max is the top step of the ladder, held; the broker did not saturate (scenario 10)."
    return None


_ABS_PATH = re.compile(r"(?<![\w/.])(?:/|~/)[^\s'\"/:,;()\[\]]+/[^\s'\"/:,;()\[\]]*(?:/[^\s'\"/:,;()\[\]]*)*")


def _first_line(text, limit=120):
    """The first line of str(text), stripped, with every absolute path of two or more parts (starting / or ~/)
    cut to ".../" plus its last part so no folder names reach a row, then cut to limit characters (then "...");
    "no message" when empty."""
    if text is None:
        return "no message"
    lines = str(text).strip().splitlines()
    line = lines[0].strip() if lines else ""
    if not line:
        return "no message"
    line = _ABS_PATH.sub(lambda mt: ".../" + mt.group(0).rsplit("/", 1)[1], line)
    return line[:limit] + "..." if len(line) > limit else line


def _fit_sentence(m, p, complete):
    s8 = m.get("scenarios", {}).get("8")
    if not s8:
        return "Fit check (scenario 8) has not run." if complete else None
    if s8.get("passed") is True:
        return None
    if "passed" not in s8:
        return ("Fit check (scenario 8) gave no verdict: it ended before one was reached "
                f"(status {s8.get('status') or 'not stored'}).")
    why = s8.get("why") or []
    err = _first_line(s8.get("run_error")) if s8.get("run_error") else None
    if "OOM kill" in why:
        oom = s8.get("oom_and_restarts") or {}
        roles = sorted(r for r, v in oom.items() if str(v).startswith("true")) if isinstance(oom, dict) else []
        t = (f"Fit check (scenario 8) failed: the {' and '.join(roles) or 'a'} container was killed for memory at the "
             f"{s8.get('mem_limit')} limit")
        if err:
            t += f", then the meter's own client crashed ({err})"
        t += "."
        if s8.get("computed_ram_mib") is not None:
            t += f" The limit came from a computed need of {s8['computed_ram_mib']:.1f} MiB."
        return t
    if err:
        return f"Fit check (scenario 8) not run: the meter's own client crashed ({err}), so there is no fit verdict."
    return (f"Fit check (scenario 8) failed: {', '.join(why)}." if why
            else "Fit check (scenario 8) failed; no reason was stored.")


def build_candidate(m, cand, profile, run_folder, date, commit, provenance=None):
    p = derive(m, cand)
    reference = bool(cand["reference"])
    fit_passed = bool(m.get("scenarios", {}).get("8", {}).get("passed"))
    complete = all(p[k] is not None for k in BROKER_FIELDS)
    have = m.get("scenarios", {}).get("5", {}).get("modes", {})
    complete = complete and all(have.get(x, {}).get("fit") for x in PROFILES[profile]["cpu_modes"])
    measured = complete and fit_passed and not reference and profile == "full"
    src = []
    if profile == "reduced":
        src.append("SMOKE RUN, reduced steps, not a measurement.")
    src.append(f"Run folder {run_folder}; {date}; {_commit_text(m, commit)}; profile {profile}; "
               f"box {cand.get('box', '4 cores, 8 GiB')}, load generator on separate cores.")
    if cand.get("note"):
        src.append(cand["note"])
    if reference:
        src.append(NATIVE_REASON)
    fit_line = _fit_sentence(m, p, complete)
    if fit_line:
        src.append(fit_line)
    if cand.get("min_limit_mib"):
        src.append(f"This candidate's minimum memory is {cand['min_limit_mib']} MiB ({cand['min_limit_why']}); "
                   "the fit check starts the broker no lower than that.")
    low = [f"{k} (R2 {v['r2']:.2f})" for k, v in all_fits(m).items() if v and "r2" in v and v["r2"] < 0.9]
    if low:
        src.append("WARNING: fit with R2 below 0.9: " + "; ".join(low) + ".")
    ing = None
    if "10" in m.get("scenarios", {}):
        ing = _ingest_sentence(m["scenarios"]["10"])
    elif p["ingest_mb_s_max"] is not None:
        ing = "ingest_mb_s_max is a floor (scenario 5's top step held)."
    kfit = restart_fits(m)["restart kill"]
    if kfit is not None and "slope" in kfit and kfit["slope"] < 0:
        src.append(f"WARNING: the kill-restart fit's per-GB figure is below zero ({kfit['slope']:.3f} s per GB).")
    src.append("CPU and ingest_mb_s_max were measured once, on the H1 box, and are used unchanged for region and HQ"
               + ("; what ingest_mb_s_max stands for is said next." if ing else "."))
    if ing:
        src.append(ing)
    lim = m.get("scenarios", {}).get("2", {}).get("partition_limit")
    if lim:
        src.append(f"Scenario 2: the broker held {lim['held']} partitions and refused the step to {lim['refused_at']} "
                   f"(its partition admission limit); the partition fit uses the steps it held.")
    items = write_items(m)
    if items:
        if all(q.get("count_check", {}).get("ok") is True for q in items):
            src.append("Every write step's bytes were confirmed against the broker's end offsets (within 3 %, or two "
                       "generator report intervals for short windows).")
        else:
            src.append("Some write steps carry no broker count; they were measured before the count was added.")
    mems = {v.get("mem_source") for k, v in m.get("scenarios", {}).items() if k in ("1", "2", "3") and v.get("mem_source")}
    if mems:
        src.append("Memory figure: " + "; ".join(sorted(mems)) + ".")
    clean = [r for r in m.get("fill", {}).get("random", {}).get("restarts", [])
             if r["kind"] == "clean" and r["gb_retained"] > 0.01]
    cfit = restart_fits(m)["restart clean"]
    if p["restart_seconds_clean_per_gb"] is not None:
        src.append(f"Clean restart fitted on {len(clean) + 1} points.")
    elif cfit is not None and "slope" in cfit and cfit["slope"] < 0:
        src.append(f"Clean restart fitted on {len(clean) + 1} points gave a per-GB figure below zero "
                   f"({cfit['slope']:.3f} s per GB), which a restart cannot have; restart_seconds_clean_per_gb is null "
                   "and the base is the empty-log kill restart.")
    elif cfit is not None and "error" in cfit:
        n = len({r["gb_retained"] for r in clean})
        src.append(f"Clean restart measured at {n} sizes, but the fit gave no line ({_first_line(cfit['error'])}); "
                   "restart_seconds_clean_per_gb is null and the base is the empty-log kill restart.")
    elif p["restart_seconds_clean_base"] is not None and clean:
        c = clean[-1]
        src.append(f"Clean restart measured once: {c['seconds']:.1f} s at {c['gb_retained']:.1f} GB retained. One point "
                   "gives no per-GB figure, so restart_seconds_clean_per_gb is null; the base is the empty-log kill restart.")
    doc = {"name": cand["name"], "version": cand["version"], "measured": measured, "source": " ".join(src)}
    for k in BROKER_FIELDS:
        doc[k] = p[k]
    for k in DERIVED_OPTIONAL:
        doc[k] = p[k]
    doc["reference"] = reference
    # A provisional result says where it comes from; the calculator prints that line after each table.
    doc["provisional"] = bool(provenance)
    if provenance:
        doc["provenance"] = provenance
    if cand.get("mem_floor_mib_per_core"):
        doc["mem_floor_mib_per_core"] = cand["mem_floor_mib_per_core"]
    if cand.get("broker_cores"):
        doc["broker_cores"] = cand["broker_cores"]
    if cand.get("tiers"):
        doc["tiers"] = list(cand["tiers"])
    return doc


def harness_commit():
    r = sh(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"], check=False)
    return r.stdout.strip() or "unknown"


def write_candidate(ctx):
    m = load_m(ctx.out)
    date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    commit = harness_commit()
    doc = build_candidate(m, ctx.cand, ctx.a.profile, str(ctx.out), date, commit, ctx.a.provisional)
    d = ctx.out / "candidates"
    d.mkdir(exist_ok=True)
    f = d / f"{ctx.cname}.json"
    f.write_text(json.dumps(doc, indent=2) + "\n")
    (ctx.out / "images.json").write_text(json.dumps(m.get("images", {}), indent=2) + "\n")
    print(f"wrote {f}")
    return 0


# ---- entry ------------------------------------------------------------------------

def profile_for(cand, pname):
    p = dict(PROFILES[pname])
    if cand["reference"] and pname == "full":
        p["kill_marks_gb"], p["clean_mark_gb"] = [0, 10], None
    return p


def main(a):
    cand = CANDIDATES[a.candidate]
    n = a.scenario
    if not (a.cleanup or a.write):
        if n is None:
            print("measure needs --scenario, --write or --cleanup", file=sys.stderr)
            return 2
        if n in (4, 6) and a.fill_step is None:
            print("scenarios 4 and 6 need --fill-step GB", file=sys.stderr)
            return 2
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    aff = os.sched_getaffinity(0)
    name = cand["containers"]["broker"]
    insp = sh(["docker", "inspect", "-f", "{{.HostConfig.CpusetCpus}}", name], check=False)
    if insp.returncode == 0 and insp.stdout.strip():
        have = parse_cpulist(insp.stdout.strip())
        rest = [c for c in sorted(aff) if c not in have]
        cpus = {"broker": have, "harness": rest[-4:] if rest else sorted(aff), "shared": not rest}
    else:
        cpus = plan_cpus(aff, docker_available_cpus())
    os.sched_setaffinity(0, cpus["harness"])
    ctx = Ctx(a, cand, profile_for(cand, a.profile), HoldGuard(a.max_hold_s), cpus)
    ctx.m = load_m(out)
    if a.cleanup:
        ctx.down()
        print(f"{cand['compose']}: down -v done")
        return 0
    if a.write:
        return write_candidate(ctx)
    runj = out / "run.json"
    run = json.loads(runj.read_text()) if runj.exists() else {}
    run.update(candidate=a.candidate, profile=a.profile, harness_cpus=cpus["harness"], broker_cpus=cpus["broker"],
               cpus_shared=cpus["shared"], taskset_equivalent=f"taskset -c {fmt_cpulist(cpus['harness'])}",
               host=host_info(), max_hold_s=a.max_hold_s, mem_limit_default="8g", cpus_limit=cand.get("cpus_limit", 4))
    run.setdefault("invocations", []).append({"scenario": n, "fill_step": a.fill_step, "filler": a.filler, "started": iso()})
    runj.write_text(json.dumps(run, indent=2, default=str) + "\n")
    res = {"started": iso(), "profile": a.profile, "harness_commit": harness_commit()}
    t0 = time.time()
    inv = run["invocations"][-1]
    if ctx.running():
        try:
            ctx.record_settings()
        except Exception as e:
            print(f"recording broker settings failed: {e}", file=sys.stderr)
    rc = 0
    try:
        SCENARIOS[n](ctx, res)
        res["status"] = scenario_status(res)
        rc = {"ok": 0, "failed": 5, "not_run": 6}[res["status"]]
    except HoldExceeded as e:
        res.update(status="partial", stopped_by=str(e))
        print(str(e), file=sys.stderr)
        rc = 3
    except DiskStop as e:
        res.update(status="stopped", stopped_by=str(e))
        print(str(e), file=sys.stderr)
        rc = 4
    except Exception as e:
        res.update(status="error", error=f"{type(e).__name__}: {e}")
        print(res["error"], file=sys.stderr)
        rc = 2
    res.update(ended=iso(), wall_s=round(time.time() - t0, 1))
    inv["broker_settings"] = ctx.settings
    runj.write_text(json.dumps(run, indent=2, default=str) + "\n")
    m = ctx.m
    if n in (4, 6):
        key = f"{n}@{a.fill_step}" + (f"/{a.filler}" if n == 4 else "")
        m.setdefault("scenario_runs", {})[key] = res
    elif n == 5 and getattr(a, "cpu_modes", None):
        sc = m.setdefault("scenarios", {})
        sc["5"] = merge_s5(sc.get("5"), res, a.cpu_modes)
    else:
        m.setdefault("scenarios", {})[str(n)] = res
    save_m(out, m)
    print(f"scenario {n}: {res['status']} in {res['wall_s']} s")
    return rc
