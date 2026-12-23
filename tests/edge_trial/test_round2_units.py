"""Unit tests for scenarios 9 and 10 (saturation, large records). No broker, no Docker."""
import copy

import pytest

from edge_trial import large, loadgen, measure
from test_measure_units import CAND, full_m


def pt(mult=40, attempt=1, write=10.0, target=10.0, errors=None, stalls=0, p99=5.0, busy=0.1):
    return {"mult": mult, "attempt": attempt, "write_mb_s": write, "write_target_mb_s": target,
            "errors": errors or {}, "stalls": stalls, "p99_ms": p99, "gen_busy": busy}


# ---- step_held ----------------------------------------------------------------

def test_step_held_all_four_pass():
    assert measure.step_held(pt()) == (True, [])
    assert measure.step_held(pt(write=9.5, p99=1000.0))[0] is True  # both limits are inclusive


def test_step_held_write_below_95_percent():
    held, failed = measure.step_held(pt(write=9.4))
    assert not held and failed == ["write_below_95pct_of_target"]


def test_step_held_errors():
    assert measure.step_held(pt(errors={"_MSG_TIMED_OUT": 2})) == (False, ["errors"])


def test_step_held_stalls():
    assert measure.step_held(pt(stalls=1)) == (False, ["stalls"])


def test_step_held_p99():
    assert measure.step_held(pt(p99=1000.1)) == (False, ["p99_over_1000ms"])
    assert measure.step_held(pt(p99=None)) == (False, ["p99_over_1000ms"])


def test_step_held_lists_every_failure():
    held, failed = measure.step_held(pt(write=1.0, errors={"x": 1}, stalls=3, p99=2000))
    assert not held and len(failed) == 4


# ---- saturation_outcome ---------------------------------------------------------

TOP = 90


def test_outcome_saturated_after_failed_repeat():
    pts = [pt(40, write=10), pt(60, write=15), pt(90, write=15, target=22, p99=3000), pt(90, 2, write=14, target=22)]
    o = measure.saturation_outcome(pts, TOP)
    assert o["action"] == "stop"
    assert o["saturated_at"] == {"mult": 90, "achieved_mb_s": 14, "failed": ["write_below_95pct_of_target"]}
    assert o["ingest_max_mb_s"] == 15
    assert o["generator_bound_mb_s"] is None and o["not_saturated_below_mb_s"] is None


def test_outcome_failed_step_asks_for_a_repeat():
    o = measure.saturation_outcome([pt(40), pt(60, write=1)], TOP)
    assert o["action"] == "repeat" and o["saturated_at"] is None


def test_outcome_failed_step_whose_repeat_holds_continues():
    pts = [pt(40, write=10), pt(60, write=1, stalls=1), pt(60, 2, write=15, target=15), pt(90, write=22, target=22)]
    o = measure.saturation_outcome(pts[:3], TOP)
    assert o["action"] == "next" and o["saturated_at"] is None and o["ingest_max_mb_s"] == 15
    o = measure.saturation_outcome(pts, TOP)
    assert o["not_saturated_below_mb_s"] == 22 and o["action"] == "stop"


def test_outcome_generator_bound_is_not_the_brokers_limit():
    pts = [pt(40, write=10), pt(60, write=5, target=15, busy=0.85)]
    o = measure.saturation_outcome(pts, TOP)
    assert o["generator_bound_mb_s"] == 5 and o["saturated_at"] is None and o["action"] == "stop"
    assert o["ingest_max_mb_s"] == 10
    held_bound = measure.saturation_outcome([pt(40, write=10, busy=0.8)], TOP)
    assert held_bound["generator_bound_mb_s"] == 10 and held_bound["ingest_max_mb_s"] == 10


def test_outcome_not_saturated_below_the_top():
    o = measure.saturation_outcome([pt(40), pt(60, write=15, target=15), pt(90, write=22, target=22)], TOP)
    assert o["not_saturated_below_mb_s"] == 22 and o["saturated_at"] is None
    assert measure.saturation_outcome([pt(40), pt(60)], TOP)["not_saturated_below_mb_s"] is None


def test_outcome_ingest_max_is_the_last_held_step():
    pts = [pt(40, write=10), pt(60, write=14.5, target=15), pt(90, write=3, target=22), pt(90, 2, write=4, target=22)]
    assert measure.saturation_outcome(pts, TOP)["ingest_max_mb_s"] == 14.5


# ---- latency histogram over a window -----------------------------------------------

def _report(t, lats_ms, workers_ok=1000, errors=None, stalls=0):
    hist = {}
    for lat in lats_ms:
        b = loadgen.hist_bucket(lat)
        hist[b] = hist.get(b, 0) + 1
    r = {"t": t, "hist": hist, "errors": errors or {}, "stalls": stalls,
         "streams": {"A": {"ok_bytes": workers_ok, "target_bytes": workers_ok, "ok_n": len(lats_ms), "target_n": len(lats_ms)}}}
    return measure.report_window(r)


def test_window_percentiles_use_only_the_window():
    ws = [_report(5, [900.0] * 50)]  # warm-up, outside the window
    ws += [_report(10 + 2 * i, [1.0] * 99 + [50.0]) for i in range(5)]
    w = measure.window_stats(ws, 8, 20, 1, 2.0)
    assert w["reports"] == 5
    assert w["p50_ms"] == pytest.approx(1.0, rel=0.05)
    assert w["p99_ms"] == pytest.approx(1.0, rel=0.05)  # 99 of every 100 are 1 ms
    w2 = measure.window_stats(ws, 8, 20, 1, 2.0)
    assert w2["p99_ms"] < 10
    all_ = measure.window_stats(ws, 0, 20, 1, 2.0)
    assert all_["p99_ms"] > 100


def test_window_rates_errors_and_workers():
    ws = [_report(10 + 2 * i, [1.0] * 10, workers_ok=2000, errors={"e": 1}, stalls=1) for i in range(5)] * 2
    w = measure.window_stats(ws, 8, 20, 2, 2.0)  # two workers' reports: span is 5 reports x 2 s
    assert w["span_s"] == pytest.approx(10.0)
    assert w["ok_bytes_s"] == pytest.approx(2000 * 10 / 10.0)
    assert w["errors"] == {"e": 10} and w["stalls"] == 10
    assert measure.window_stats([], 0, 1, 1, 2.0)["p99_ms"] is None


# ---- generator busy -------------------------------------------------------------------

STAT = "1234 (python3 worker) S 1 1 1 0 -1 4194304 100 0 0 0 {u} {s} 0 0 20 0 1 0 100 1000 100 0 0 0"


def test_proc_cpu_seconds_with_spaces_in_the_name():
    assert measure.proc_cpu_seconds(STAT.format(u=300, s=100), 100) == pytest.approx(4.0)


def test_generator_busy_arithmetic():
    before = {1: measure.proc_cpu_seconds(STAT.format(u=1000, s=200), 100), 2: measure.proc_cpu_seconds(STAT.format(u=500, s=100), 100)}
    after = {1: measure.proc_cpu_seconds(STAT.format(u=1900, s=400), 100), 2: measure.proc_cpu_seconds(STAT.format(u=1400, s=200), 100)}
    # pid 1 used 11 s, pid 2 used 10 s, over 100 s on 4 cores
    assert measure.generator_busy(before, after, 100.0, 4) == pytest.approx(21.0 / 400.0)
    assert measure.generator_busy(before, {1: after[1]}, 100.0, 4) == pytest.approx(11.0 / 400.0)
    assert measure.generator_busy(before, after, 0, 4) is None


def test_read_proc_cpu_from_a_directory(tmp_path):
    (tmp_path / "77").mkdir()
    (tmp_path / "77" / "stat").write_text(STAT.format(u=250, s=50))
    assert measure.read_proc_cpu([77, 78], clk_tck=100, root=str(tmp_path)) == {77: pytest.approx(3.0)}


# ---- scenario 9 -----------------------------------------------------------------------

def test_large_multipliers_and_profiles():
    assert measure.PROFILES["full"]["large_mults"] == [1, 4, 16, 24, 36, 54, 81, 122, 182, 273, 410, 615]
    assert measure.PROFILES["full"]["sat_mults"] == [40, 60, 90, 135, 200, 300, 450, 675, 1000]
    f, r = measure.PROFILES["full"], measure.PROFILES["reduced"]
    assert (f["sat_warm_s"], f["sat_hold_s"], f["large_warm_s"], f["large_hold_s"]) == (30, 300, 30, 300)
    assert r["sat_mults"] == [4, 6] and (r["sat_warm_s"], r["sat_hold_s"]) == (10, 30)
    assert r["large_mults"] == [1, 4] and (r["large_warm_s"], r["large_hold_s"]) == (10, 30)
    steps = [16 * 1.5 ** i for i in range(1, 10)]
    assert [round(x) for x in steps] == [24, 36, 54, 81, 122, 182, 273, 410, 615]


def test_record_header_round_trip():
    filler = large.Filler("text", large.RECORD_BYTES)
    v = large.make_value(filler, 2, 123456, 1_700_000_000_123_456_789)
    assert len(v) == large.RECORD_BYTES == 3086218
    assert large.decode_header(v) == (2, 123456, 1_700_000_000_123_456_789)
    assert all(32 <= b < 127 for b in v[:5000])
    assert len(large.encode_header(0, 0, 0)) == large.HEADER_LEN


def test_keys_are_taken_in_turn():
    assert large.KEYS == ("asset-0", "asset-1", "asset-2")
    assert [large.record_key(n) for n in range(7)] == [(0, 0), (1, 0), (2, 0), (0, 1), (1, 1), (2, 1), (0, 2)]
    assert large.last_seq_sent(7) == {"asset-0": 2, "asset-1": 1, "asset-2": 1}
    assert large.last_seq_sent(2) == {"asset-0": 0, "asset-1": 0}


def test_topic_and_producer_config_constants():
    assert large.LARGE_TOPIC == "ys-large-records"
    assert large.LARGE_TOPIC_CONFIG == {"cleanup.policy": "compact", "min.cleanable.dirty.ratio": "0.1",
                                        "segment.ms": "60000", "retention.ms": "-1", "max.message.bytes": "16777216"}
    assert (large.LARGE_TOPIC_SPEC["partitions"], large.LARGE_TOPIC_SPEC["replication"]) == (1, 1)
    assert large.LARGE_PRODUCER_CONF == {"acks": "1", "enable.idempotence": False, "compression.type": "none",
                                         "linger.ms": 0, "message.max.bytes": 16777216}
    assert large.BASE_RATE == 0.094
    assert loadgen.producer_conf("h:1", large.LARGE_PRODUCER_CONF)["acks"] == "1"


def test_latest_per_key_ok():
    sent = {"asset-0": 5, "asset-1": 4, "asset-2": 4}
    reads = [("asset-0", 3), ("asset-1", 1), ("asset-0", 5), ("asset-2", 4), ("asset-1", 4)]
    assert measure.latest_per_key_ok(reads, sent) is True
    assert measure.latest_per_key_ok(reads[:-1], sent) is False  # asset-1 ends at seq 1
    assert measure.latest_per_key_ok(reads + [("asset-0", 2)], sent) is False  # an older value read last
    assert measure.latest_per_key_ok([], sent) is False
    assert measure.latest_per_key_ok(reads, {}) is False


def test_compaction_watch_stops_early_and_at_the_cap():
    unit = 3 * large.RECORD_BYTES
    clock = {"t": 0.0}
    sizes = iter([20 * unit, 9 * unit, 3.5 * unit])
    r = measure.compaction_watch(lambda: next(sizes), lambda s: clock.__setitem__("t", clock["t"] + s), lambda: clock["t"])
    assert r["reached"] and r["seconds_to_ratio"] == 120.0 and r["last_ratio"] == pytest.approx(3.5)
    assert [x["t_s"] for x in r["series"]] == [0.0, 60.0, 120.0]
    clock["t"] = 0.0
    r = measure.compaction_watch(lambda: 10 * unit, lambda s: clock.__setitem__("t", clock["t"] + s), lambda: clock["t"])
    assert not r["reached"] and r["seconds_to_ratio"] is None and r["series"][-1]["t_s"] == 900.0
    assert len(r["series"]) == 16


# ---- candidate derivation --------------------------------------------------------------

def test_candidate_ingest_from_scenario_10_when_present():
    m = full_m()
    m["scenarios"]["10"] = {"ingest_max_mb_s": 77.0}
    assert measure.derive(m, CAND)["ingest_mb_s_max"] == 77.0
    src = measure.build_candidate(m, CAND, "full", "/r", "d", "c")["source"]
    assert "is a floor" not in src


def test_candidate_ingest_from_scenario_5_with_floor_note():
    m = full_m()
    assert measure.derive(m, CAND)["ingest_mb_s_max"] == 12.5
    src = measure.build_candidate(m, CAND, "full", "/r", "d", "c")["source"]
    assert "ingest_mb_s_max is a floor (scenario 5's top step held)" in src


def test_scenario_9_adds_no_candidate_field():
    base = measure.build_candidate(full_m(), CAND, "full", "/r", "d", "c")
    m = copy.deepcopy(full_m())
    m["scenarios"]["9"] = {"points": [], "ingest_max_mb_s": 3.0, "compaction": {}, "read_back": {}}
    doc = measure.build_candidate(m, CAND, "full", "/r", "d", "c")
    assert doc == base
    assert set(doc) <= set(measure.SCHEMA_FIELDS) | set(measure.OPTIONAL_FIELDS)
    assert len(measure.SCHEMA_FIELDS) == 12 and len(measure.OPTIONAL_FIELDS) == 13


def test_scenarios_registered():
    assert measure.SCENARIOS[9] is measure.s9_large_records and measure.SCENARIOS[10] is measure.s10_saturation


# ---- Gen.rate across workers ----------------------------------------------------

def bare_gen(workers, reports, interval=2.0):
    import threading
    g = measure.Gen.__new__(measure.Gen)
    g._lock, g.workers, g.interval, g.reports = threading.Lock(), workers, interval, reports
    return g


def test_gen_rate_is_the_total_across_workers():
    # Three workers each send 2 MB per 2 s interval over 10 s: 5 reports each, 15 in all.
    reps = [(float(t), 2e6, 2e6) for t in range(2, 12, 2) for _ in range(3)]
    ok, tg = bare_gen(3, reps).rate(0, 10)
    assert ok == pytest.approx(3e6) and tg == pytest.approx(3e6)  # 3 x 1 MB/s, not 1 MB/s
    assert bare_gen(1, reps[::3]).rate(0, 10)[0] == pytest.approx(1e6)
    assert bare_gen(2, []).rate(0, 10) == (0.0, 0.0)


# ---- scenario 2: the broker's partition admission limit ----------------------

class PartCtx:
    def __init__(self):
        self.prof = {"partitions": [0, 100, 400, 1200], "part_hold_s": 20}
        self.guard = type("G", (), {"check": lambda self: None})()
        self.created = []

    def fresh(self):
        pass


REFUSAL = ('KafkaError{code=INVALID_PARTITIONS,val=37,str="Can not increase partition count '
           'due to memory limit"}')


@pytest.fixture
def fake_s2(monkeypatch):
    import confluent_kafka

    class P:
        def __init__(self, conf):
            pass

        def produce(self, *a, **k):
            pass

        def flush(self, t):
            return 0

    monkeypatch.setattr(confluent_kafka, "Producer", P)
    monkeypatch.setattr(measure, "hold", lambda ctx, s: ([], {"cg": {"b": {"anon": 1}}}))
    monkeypatch.setattr(measure, "window_mem", lambda ctx, samples, w: 3.5e8)
    monkeypatch.setattr(measure, "mem_value", lambda last: (3.5e8, "redpanda_memory_allocated_memory"))


def test_s2_records_the_partition_limit_and_fits_what_held(fake_s2, monkeypatch):
    ctx = PartCtx()

    def make(ctx_, topics):
        total = sum(t[1] for t in ctx.created) + sum(t[1] for t in topics)
        if total > 800:
            raise RuntimeError(f"create ys-p-x failed: {REFUSAL}")
        ctx.created.extend(topics)
    monkeypatch.setattr(measure, "make_topics", make)
    res = {}
    measure.s2_partitions(ctx, res)
    assert [q["partitions"] for q in res["points"]] == [0, 100, 400]
    lim = res["partition_limit"]
    assert lim["held"] == 800 and lim["refused_at"] == 1200 and "memory limit" in lim["error"]
    assert res["fit"] is not None


def test_s2_other_create_errors_still_raise(fake_s2, monkeypatch):
    def make(ctx_, topics):
        raise RuntimeError("create failed: TOPIC_ALREADY_EXISTS")
    monkeypatch.setattr(measure, "make_topics", make)
    ctx = PartCtx()
    ctx.prof["partitions"] = [100]
    with pytest.raises(RuntimeError, match="TOPIC_ALREADY_EXISTS"):
        measure.s2_partitions(ctx, {})


def test_source_names_the_partition_limit():
    m = full_m()
    m["scenarios"]["2"]["partition_limit"] = {"held": 400, "refused_at": 1200, "error": REFUSAL}
    doc = measure.build_candidate(m, CAND, "full", "/r", "d", "c")
    assert "held 400 partitions and refused the step to 1200" in doc["source"]
    assert "partition admission" not in measure.build_candidate(full_m(), CAND, "full", "/r", "d", "c")["source"]
