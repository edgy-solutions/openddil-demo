"""The sampler: watermarks, group lag and an optional docker stats line, every 5 s. Kafka protocol only."""
import json
import subprocess
import threading
import time

from confluent_kafka import Consumer, ConsumerGroupTopicPartitions, TopicPartition
from confluent_kafka.admin import AdminClient


def docker_stats(container):
    """CPUPerc and MemUsage only; no other field is kept."""
    try:
        r = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{json .}}", container],
                           capture_output=True, text=True, timeout=20)
        d = json.loads(r.stdout.strip().splitlines()[0])
        return {"cpu_perc": d.get("CPUPerc"), "mem_usage": d.get("MemUsage")}
    except Exception as e:
        return {"error": type(e).__name__}


class Sampler:
    def __init__(self, bootstrap, topics, groups, container=None, interval_s=5.0):
        self.topics = list(topics)
        self.groups = list(groups)
        self.container = container
        self.interval = interval_s
        self.admin = AdminClient({"bootstrap.servers": bootstrap})
        self.consumer = Consumer({"bootstrap.servers": bootstrap, "group.id": "edge-trial-sampler",
                                  "enable.auto.commit": False})
        self._lock = threading.Lock()
        self._latest = {}
        self._stop = threading.Event()
        self._thread = None

    def sample(self):
        snap = {"t": time.time(), "watermarks": {}, "groups": {}}
        md = self.admin.list_topics(timeout=10)
        for t in self.topics:
            tm = md.topics.get(t)
            if tm is None or tm.error is not None:
                snap["watermarks"][t] = None
                continue
            marks = []
            for p in sorted(tm.partitions):
                lo, hi = self.consumer.get_watermark_offsets(TopicPartition(t, p), timeout=5, cached=False)
                marks.append([lo, hi])
            snap["watermarks"][t] = marks
        for g in self.groups:
            snap["groups"][g] = self._group(g, snap["watermarks"])
        if self.container:
            snap["docker"] = docker_stats(self.container)
        return snap

    def _group(self, g, marks):
        try:
            fut = self.admin.list_consumer_group_offsets([ConsumerGroupTopicPartitions(g)])[g]
            res = fut.result(timeout=10)
        except Exception as e:
            return {"error": type(e).__name__}
        committed = {}
        for tp in res.topic_partitions:
            if tp.offset >= 0:
                committed[(tp.topic, tp.partition)] = tp.offset
        out, total = {}, 0
        for t, m in marks.items():
            if not m:
                continue
            lags, offs = [], []
            for p, (lo, hi) in enumerate(m):
                c = committed.get((t, p))
                lag = hi - (c if c is not None else lo)
                lags.append(max(lag, 0))
                offs.append(c)
            out[t] = {"committed": offs, "lag": sum(lags)}
            total += sum(lags)
        return {"topics": out, "lag": total}

    def _run(self):
        nxt = time.monotonic()
        while not self._stop.is_set():
            try:
                s = self.sample()
            except Exception as e:
                s = {"t": time.time(), "error": f"{type(e).__name__}: {e}"}
            with self._lock:
                self._latest = s
            nxt += self.interval
            self._stop.wait(max(0.0, nxt - time.monotonic()))

    def start(self):
        self._thread = threading.Thread(target=self._run, name="sampler", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(30)
        try:
            self.consumer.close()
        except Exception:
            pass

    def latest(self):
        with self._lock:
            return dict(self._latest)
