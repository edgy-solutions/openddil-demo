"""Scenario 9's producer: whole-asset snapshots of about 3.1 MB on one compacted topic, at acks=1.

It does not use the mix generator. Records are printable ASCII (the simulator's snapshots are JSON); the first
bytes carry the key index, the per-key sequence number and the send time, so latency and read-back can be checked.
"""
import multiprocessing as mp
import time

from .loadgen import hist_bucket, producer_conf
from .record import Filler

RECORD_BYTES = 3086218  # mean size of a whole-asset snapshot record, measured on a lab
KEYS = ("asset-0", "asset-1", "asset-2")
BASE_RATE = 0.094  # records/s in the lab
LARGE_TOPIC = "ys-large-records"
# Source: openddil-helm openddil-demo/templates/_helpers.tpl:2462 (asset-element-telemetry): 1 partition,
# replication 1, compacted, 16 MiB message ceiling.
LARGE_TOPIC_CONFIG = {
    "cleanup.policy": "compact",
    "min.cleanable.dirty.ratio": "0.1",
    "segment.ms": "60000",
    "retention.ms": "-1",
    "max.message.bytes": "16777216",
}
LARGE_TOPIC_SPEC = {"name": LARGE_TOPIC, "partitions": 1, "replication": 1, "config": LARGE_TOPIC_CONFIG}
# The simulator's publisher (publisher.py:190-201) is aiokafka with acks=1, no idempotence, and compression and
# linger left unset; message.max.bytes is librdkafka's name for its max_request_size of 16 MiB.
LARGE_PRODUCER_CONF = {
    "acks": "1",
    "enable.idempotence": False,
    "compression.type": "none",
    "linger.ms": 0,
    "message.max.bytes": 16777216,
}
# key index (2), sequence (12), send time ns (20), each zero padded, separated by "|"
HEADER_LEN = 2 + 1 + 12 + 1 + 20 + 1


def encode_header(key_idx, seq, send_ns):
    return f"{key_idx:02d}|{seq:012d}|{send_ns:020d}|".encode("ascii")


def decode_header(value):
    """(key index, sequence, send time ns) from the first bytes of a value."""
    head = bytes(value[:HEADER_LEN]).decode("ascii")
    k, s, t, _ = head.split("|")
    return int(k), int(s), int(t)


def make_value(filler, key_idx, seq, send_ns, size=RECORD_BYTES):
    return encode_header(key_idx, seq, send_ns) + filler.take(size - HEADER_LEN)


def record_key(n):
    """The nth record sent (from 0): its key index and its per-key sequence number. Keys are taken in turn."""
    return n % len(KEYS), n // len(KEYS)


def last_seq_sent(n_sent):
    """{key: last sequence number sent} after n_sent records."""
    out = {}
    for n in range(max(0, n_sent - len(KEYS)), n_sent):
        k, s = record_key(n)
        out[KEYS[k]] = s
    return out


def worker_main(cfg, mult, t0, stop, q):
    from confluent_kafka import Producer

    filler = Filler("text", RECORD_BYTES)
    st = {"hist": {}, "lat_max": 0.0, "errors": {}, "stalls": 0}
    stats = {"large": {"target_n": 0, "target_bytes": 0, "ok_n": 0, "ok_bytes": 0}}
    s = stats["large"]

    def on_delivery(err, msg):
        if err is not None:
            name = err.name()
            st["errors"][name] = st["errors"].get(name, 0) + 1
            return
        v = msg.value()
        lat_ms = (time.time_ns() - decode_header(v)[2]) / 1e6
        b = hist_bucket(lat_ms)
        st["hist"][b] = st["hist"].get(b, 0) + 1
        st["lat_max"] = max(st["lat_max"], lat_ms)
        s["ok_n"] += 1
        s["ok_bytes"] += len(v)

    p = Producer(producer_conf(cfg["bootstrap"], LARGE_PRODUCER_CONF))
    try:
        p.list_topics(timeout=10)
    except Exception:
        pass
    q.put({"ready": 0})
    while t0.value == 0.0 and not stop.is_set():
        time.sleep(0.05)
    while time.time() < t0.value and not stop.is_set():
        time.sleep(0.005)

    interval = cfg.get("interval_s", 2.0)
    sent = cfg.get("sent_start", 0)
    k, acc, last = 0, 0.0, time.time()
    last_cpu = 0.0

    def report(kk):
        nonlocal last_cpu
        cpu = time.process_time()
        rep = {"k": kk, "worker": 0, "t": time.time(), "mult": mult.value, "streams": {"large": dict(s)},
               "hist": dict(st["hist"]), "lat_max_ms": st["lat_max"], "errors": dict(st["errors"]),
               "stalls": st["stalls"], "queue_len": len(p), "cpu_s": cpu - last_cpu, "sent_total": sent}
        last_cpu = cpu
        for f in s:
            s[f] = 0
        st["hist"].clear()
        st["lat_max"] = 0.0
        st["errors"].clear()
        st["stalls"] = 0
        q.put(rep)

    while not stop.is_set():
        now = time.time()
        dt, last = now - last, now
        acc += BASE_RATE * mult.value * dt
        while acc >= 1.0:
            acc -= 1.0
            ki, seq = record_key(sent)
            val = make_value(filler, ki, seq, time.time_ns())
            while True:
                try:
                    p.produce(LARGE_TOPIC, value=val, key=KEYS[ki].encode(), on_delivery=on_delivery)
                    break
                except BufferError:
                    st["stalls"] += 1
                    p.poll(0.05)
            sent += 1
            s["target_n"] += 1
            s["target_bytes"] += RECORD_BYTES
        p.poll(0)
        while time.time() >= t0.value + (k + 1) * interval:
            report(k)
            k += 1
        time.sleep(0.002)
    p.flush(120)
    report("final")


def start_worker(cfg):
    """Spawn the one worker. Returns (processes, mult, t0, stop, queue), as loadgen.start_workers does."""
    ctx = mp.get_context("spawn")
    mult = ctx.Value("d", 1.0)
    t0 = ctx.Value("d", 0.0)
    stop = ctx.Event()
    q = ctx.Queue()
    pr = ctx.Process(target=worker_main, args=(cfg, mult, t0, stop, q), daemon=True)
    pr.start()
    return [pr], mult, t0, stop, q
