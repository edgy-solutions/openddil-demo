"""The generator: N worker processes, each with one Producer and its slice of the sources."""
import math
import multiprocessing as mp
import struct
import time

from .record import Filler, TYPE_NAMES, encode
from .schedule import build_streams

INTERVAL_S = 5.0
DEFAULT_PRODUCER_CONF = {
    "acks": "all",
    "linger.ms": 5,
    "enable.idempotence": True,
    "compression.type": "none",
}
_LOG_STEP = math.log(1.02)
LATENCY_BUCKET_PCT = round((math.exp(_LOG_STEP) - 1.0) * 100.0, 6)  # width of one histogram bucket, in percent
_SEND_NS = struct.Struct(">Q")


def hist_bucket(lat_ms):
    return int(math.log(max(lat_ms, 0.0) * 1000.0 + 1.0) / _LOG_STEP)


def hist_upper_ms(bucket):
    return (math.exp((bucket + 1) * _LOG_STEP) - 1.0) / 1000.0


def hist_percentile(hist, q):
    total = sum(hist.values())
    if not total:
        return None
    need = q * total
    run = 0
    for b in sorted(hist):
        run += hist[b]
        if run >= need:
            return hist_upper_ms(b)
    return hist_upper_ms(max(hist))


def producer_settings(overrides=None):
    """The producer's settings as producer_conf builds them, without the bootstrap address."""
    conf = {**DEFAULT_PRODUCER_CONF, **(overrides or {})}
    conf.setdefault("queue.buffering.max.messages", 500000)
    return conf


def producer_conf(bootstrap, overrides=None):
    return {"bootstrap.servers": bootstrap, **producer_settings(overrides)}


def worker_main(cfg, mult, t0, stop, q):
    """One worker process. mult and t0 are shared doubles; t0 is set by the parent once every worker is ready."""
    from confluent_kafka import Producer

    w, n = cfg["worker"], cfg["workers"]
    streams = build_streams(cfg["scenario"], cfg["mode"], cfg["mapping"], w, n)
    filler = Filler(cfg["filler"], max(s.size for s in streams))
    stats = {s.label: {"target_n": 0, "target_bytes": 0, "ok_n": 0, "ok_bytes": 0} for s in streams}
    st = {"hist": {}, "lat_max": 0.0, "errors": {}, "stalls": 0}

    def on_delivery(err, msg):
        if err is not None:
            name = err.name()
            st["errors"][name] = st["errors"].get(name, 0) + 1
            return
        v = msg.value()
        lat_ms = (time.time_ns() - _SEND_NS.unpack_from(v, 16)[0]) / 1e6
        b = hist_bucket(lat_ms)
        st["hist"][b] = st["hist"].get(b, 0) + 1
        if lat_ms > st["lat_max"]:
            st["lat_max"] = lat_ms
        s = stats[TYPE_NAMES[v[3]]]
        s["ok_n"] += 1
        s["ok_bytes"] += len(v)

    p = Producer(producer_conf(cfg["bootstrap"], cfg.get("producer_conf")))
    try:
        p.list_topics(timeout=10)  # fetch metadata before the clock starts
    except Exception:
        pass
    q.put({"ready": w})
    while t0.value == 0.0 and not stop.is_set():
        time.sleep(0.05)
    while time.time() < t0.value and not stop.is_set():
        time.sleep(0.005)

    interval = cfg.get("interval_s", INTERVAL_S)
    k = 0
    last = time.time()
    last_cpu = 0.0

    def report(kk):
        nonlocal last_cpu
        cpu = time.process_time()
        rep = {"k": kk, "worker": w, "t": time.time(), "mult": mult.value,
               "streams": {a: dict(b) for a, b in stats.items()},
               "hist": dict(st["hist"]), "lat_max_ms": st["lat_max"], "errors": dict(st["errors"]),
               "stalls": st["stalls"], "queue_len": len(p), "cpu_s": cpu - last_cpu}
        last_cpu = cpu
        for b in stats.values():
            for f in b:
                b[f] = 0
        st["hist"].clear()
        st["lat_max"] = 0.0
        st["errors"].clear()
        st["stalls"] = 0
        q.put(rep)

    while not stop.is_set():
        now = time.time()
        dt, last = now - last, now
        m = mult.value
        for s in streams:
            for idx, seq in s.due(dt, m):
                val = encode(s.label, idx, seq, time.time_ns(), s.size, filler)
                while True:
                    try:
                        p.produce(s.topic, value=val, key=s.key(idx), on_delivery=on_delivery)
                        break
                    except BufferError:
                        st["stalls"] += 1
                        p.poll(0.05)
                stats[s.label]["target_n"] += 1
                stats[s.label]["target_bytes"] += s.size
        p.poll(0)
        while time.time() >= t0.value + (k + 1) * interval:
            report(k)
            k += 1
        time.sleep(0.002)
    p.flush(60)
    report("final")


def start_workers(cfg, workers):
    """Spawn the workers. Returns (processes, mult, t0, stop, queue)."""
    ctx = mp.get_context("spawn")
    mult = ctx.Value("d", 1.0)
    t0 = ctx.Value("d", 0.0)
    stop = ctx.Event()
    q = ctx.Queue()
    procs = []
    for w in range(workers):
        c = {**cfg, "worker": w, "workers": workers}
        pr = ctx.Process(target=worker_main, args=(c, mult, t0, stop, q), daemon=True)
        pr.start()
        procs.append(pr)
    return procs, mult, t0, stop, q
