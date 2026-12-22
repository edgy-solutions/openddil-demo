"""The bridge reader: one consumer group held to a link rate. It forwards nothing."""
import threading
import time

from confluent_kafka import Consumer, KafkaException, TopicPartition


class TokenBucket:
    """Holds a byte stream to rate_bps bits a second. A debt is paid by sleeping."""

    def __init__(self, rate_bps, clock=time.monotonic, sleep=time.sleep):
        self.rate = rate_bps / 8.0 if rate_bps else None
        self.clock, self.sleep = clock, sleep
        self.tokens = self.rate or 0.0
        self.last = clock()

    def take(self, nbytes):
        if not self.rate:
            return 0.0
        now = self.clock()
        self.tokens = min(self.rate, self.tokens + (now - self.last) * self.rate)
        self.last = now
        self.tokens -= nbytes
        if self.tokens >= 0:
            return 0.0
        wait = -self.tokens / self.rate
        self.sleep(wait)
        return wait


class Bridge:
    def __init__(self, bootstrap, topics, rate_bps, group="edge-trial-bridge"):
        self.group = group
        self.topics = list(topics)
        self.bucket = TokenBucket(rate_bps)
        self.records = 0
        self.bytes = 0
        self.rate_bps = rate_bps
        self._paused = False
        self._applied_paused = False
        self._stop = threading.Event()
        self._assigned = []
        self._offsets = {}
        self._thread = None
        self.error = None
        self.c = Consumer({
            "bootstrap.servers": bootstrap, "group.id": group, "enable.auto.commit": False,
            "auto.offset.reset": "earliest", "fetch.wait.max.ms": 100,
        })

    def pause(self):
        self._paused = True

    def resume(self):
        self._paused = False

    @property
    def paused(self):
        return self._paused

    def _on_assign(self, c, parts):
        self._assigned = list(parts)
        self._applied_paused = False
        if self._paused:
            c.assign(parts)
            c.pause(parts)
            self._applied_paused = True

    def _on_revoke(self, c, parts):
        self._assigned = []

    def _apply_pause(self):
        want = self._paused
        if self._assigned and self._applied_paused != want:
            (self.c.pause if want else self.c.resume)(self._assigned)
            self._applied_paused = want

    def _commit(self):
        if not self._offsets:
            return
        offs = [TopicPartition(t, p, o + 1) for (t, p), o in self._offsets.items()]
        self._offsets = {}
        try:
            self.c.commit(offsets=offs, asynchronous=True)
        except KafkaException as e:
            self.error = str(e)

    def _run(self):
        self.c.subscribe(self.topics, on_assign=self._on_assign, on_revoke=self._on_revoke)
        last_commit = time.monotonic()
        while not self._stop.is_set():
            self._apply_pause()
            try:
                msgs = self.c.consume(num_messages=500, timeout=0.2)
            except KafkaException as e:
                self.error = str(e)
                time.sleep(0.5)
                continue
            nbytes = 0
            for m in msgs:
                if m.error():
                    self.error = str(m.error())
                    continue
                nbytes += len(m.value() or b"") + len(m.key() or b"")
                self._offsets[(m.topic(), m.partition())] = m.offset()
                self.records += 1
            self.bytes += nbytes
            if nbytes:
                self.bucket.take(nbytes)
            if time.monotonic() - last_commit >= 1.0:
                self._commit()
                last_commit = time.monotonic()
        self._commit()
        try:
            self.c.close()
        except Exception:
            pass

    def start(self):
        self._thread = threading.Thread(target=self._run, name="bridge", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(15)

    def snapshot(self):
        return {"records": self.records, "bytes": self.bytes, "paused": self._paused, "error": self.error}
