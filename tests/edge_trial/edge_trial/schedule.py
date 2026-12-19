"""Time-based scheduling: one fractional accumulator per stream, sources round-robin."""
from .record import key


def worker_slice(count, worker, workers):
    """The source indices a worker owns: index modulo the worker count."""
    return [i for i in range(count) if i % workers == worker]


class Stream:
    """One (type, mode): the sources a worker owns, one accumulator, dense sequence numbers."""

    def __init__(self, label, sources, rate_per_source, size, topic, scalable=True):
        self.label = label
        self.sources = list(sources)
        self.rate_per_source = rate_per_source
        self.size = size
        self.topic = topic
        self.scalable = scalable
        self.acc = 0.0
        self.pos = 0
        self.seq = {s: 0 for s in self.sources}

    def due(self, dt, mult):
        """Records due after dt seconds: [(source index, sequence)]."""
        if not self.sources:
            return []
        m = mult if self.scalable else 1.0
        self.acc += dt * self.rate_per_source * len(self.sources) * m
        n = int(self.acc)
        if n <= 0:
            return []
        self.acc -= n
        out = []
        srcs = self.sources
        for _ in range(n):
            s = srcs[self.pos]
            self.pos = (self.pos + 1) % len(srcs)
            out.append((s, self.seq[s]))
            self.seq[s] += 1
        return out

    def key(self, index):
        return key(self.label, index)


def build_streams(scenario, mode, mapping, worker, workers):
    """Streams for one worker. D and the heartbeat are not scaled by the multiplier.

    The heartbeat is one source (index 0), so only worker 0 writes it."""
    topics = mapping["topics"]
    streams = []
    for t in ("A", "B", "C"):
        spec = scenario["types"][t]
        streams.append(Stream(t, worker_slice(spec["sources"], worker, workers),
                              spec[mode]["rec_per_s"], spec[mode]["bytes"], topics[t][mode]))
    al = scenario["alarms"]
    streams.append(Stream("D", worker_slice(al["sources"], worker, workers),
                          al["background_per_source_per_hour"] / 3600.0, al["bytes"], topics["D"][mode],
                          scalable=False))
    hb = scenario["heartbeat"]
    streams.append(Stream("H", [0] if worker == 0 else [], hb["rec_per_s"], hb["bytes"], topics["H"][mode],
                          scalable=False))
    return streams
