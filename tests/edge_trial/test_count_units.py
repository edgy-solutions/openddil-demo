"""Unit tests for the broker write count. No broker, no Docker."""
import pathlib
import types

import pytest

from edge_trial import measure
from test_measure_units import CAND, full_m

MB = measure.MB


# ---- pure parts -------------------------------------------------------------------

def test_count_tolerance():
    assert measure.count_tolerance(600, 2) == 0.03
    assert measure.count_tolerance(30, 2) == pytest.approx(4 / 30)
    assert round(measure.count_tolerance(30, 2) * 100, 1) == 13.3


def test_count_check_cases():
    cc = measure.count_check
    assert cc("x", 100.0, 100.0, 0.03)["ok"] is True
    assert cc("x", 98.0, 100.0, 0.03)["ok"] is True
    r = cc("x", 95.0, 100.0, 0.03)
    assert r["ok"] is False and r["diff_pct"] == pytest.approx(5.0) and r["tolerance_pct"] == pytest.approx(3.0)
    z = cc("x", 0, 0, 0.03)
    assert z["ok"] is True and z["diff_pct"] == 0
    b = cc("x", 5, 0, 0.03)
    assert b["ok"] is False and b["diff_pct"] is None
    with pytest.raises(measure.CountMismatch) as e:
        measure.confirm("step", 5 * MB, 10 * MB, 0.03)
    assert e.value.check["ok"] is False and "step" in str(e.value) and "5.000 MB" in str(e.value)


def test_broker_written_two_topics_missing_partition():
    before = {"t": 1, "parts": {("a", 0): 10, ("a", 1): 5, ("b", 0): 0}}
    after = {"t": 2, "parts": {("a", 0): 20, ("a", 1): 5, ("a", 2): 4, ("b", 0): 3}}  # a-2 is missing from before
    sizes = {"a": {"mean_value_bytes": 100.0, "sampled": 5}, "b": {"mean_value_bytes": 1000.0, "sampled": 3}}
    r = measure.broker_written(before, after, sizes)
    assert r["records"] == 10 + 0 + 4 + 3
    assert r["per_topic"]["a"] == {"records": 14, "bytes": 1400.0}
    assert r["per_topic"]["b"] == {"records": 3, "bytes": 3000.0}
    assert r["bytes"] == 4400.0


# ---- run_steps and write_payload with fakes -----------------------------------------

class FakeGen:
    interval = 2.0
    topics = ("t1",)
    errors, stalls = {}, 0

    def __init__(self, rate_bytes_s, total=0):
        self.rate = rate_bytes_s
        self._total = total
        self.procs = [1]
        self.stopped = False

    def pids(self):
        return [1]

    def window(self, a, b):
        return {"ok_bytes_s": self.rate, "target_bytes_s": self.rate, "ok_n_s": self.rate / 100, "target_n_s": self.rate / 100,
                "p50_ms": 1.0, "p99_ms": 2.0, "errors": {}, "stalls": 0,
                "reports": 1, "latency_samples": 10, "lat_max_ms": 3.0}

    def stop(self):
        self.stopped = True

    def total(self):
        return self._total


class StepCtx:
    cpus = {"harness": [1, 2]}

    class guard:
        @staticmethod
        def check():
            pass

        @staticmethod
        def sleep(s):
            pass


@pytest.fixture
def fake_steps(monkeypatch):
    clock = {"n": 0}
    state = {"records": 1000}

    def end_offsets(topics, timeout_s=30):
        clock["n"] += 1
        # the second call of a step is 60 s after the first; records grow by state["records"] in between
        return {"t": 100.0 + 60.0 * ((clock["n"] - 1) % 2), "took_s": 0.0,
                "parts": {("t1", 0): 0 if clock["n"] % 2 else state["records"]}}

    monkeypatch.setattr(measure, "end_offsets", end_offsets)
    monkeypatch.setattr(measure, "value_sizes", lambda b, a, **k: {"t1": {"mean_value_bytes": 1000.0, "sampled": 10}})
    monkeypatch.setattr(measure, "snapshot_cpu", lambda ctx: {"t": 0.0})
    monkeypatch.setattr(measure, "hold", lambda ctx, s, every=10.0, keep=None: ([(0, 3.5e8)], {"t": 60.0}))
    monkeypatch.setattr(measure, "read_proc_cpu", lambda pids: {})
    monkeypatch.setattr(measure, "window_mem", lambda ctx, samples, w: 3.5e8)
    monkeypatch.setattr(measure, "mem_value", lambda last: (3.5e8, "src"))
    monkeypatch.setattr(measure, "check_disk", lambda n: None)
    monkeypatch.setattr(measure, "cpu_cores", lambda a, b: 1.0)
    monkeypatch.setattr(measure, "generator_busy", lambda *a: 0.1)
    ticks = iter(range(1000, 100000, 60))
    monkeypatch.setattr(measure.time, "time", lambda: next(ticks) * 1.0)
    return state


def test_run_steps_matching_step_records_count_check(fake_steps):
    # broker: 1000 records x 1000 B in 60 s = 16667 B/s
    gen = FakeGen(1000 * 1000 / 60)
    points = []
    measure.run_steps(StepCtx, [1], 0, 60, lambda m: 1000.0, lambda m: gen, points, [])
    assert points[0]["count_check"]["ok"] is True
    assert points[0]["count_check"]["broker"] == pytest.approx(1000 * 1000 / 60)


def test_run_steps_one_over_w_mismatch_raises_and_keeps_point(fake_steps):
    gen = FakeGen(1000 * 1000 / 60 / 3)  # a third of the broker's rate
    points = []
    with pytest.raises(measure.CountMismatch):
        measure.run_steps(StepCtx, [1], 0, 60, lambda m: 1000.0, lambda m: gen, points, [])
    assert len(points) == 1 and points[0]["count_check"]["ok"] is False and gen.stopped


def _fill_setup(monkeypatch, gen_total, broker_bytes):
    gen = FakeGen(0, total=gen_total)
    monkeypatch.setattr(measure, "Gen", lambda *a, **k: gen)
    monkeypatch.setattr(measure, "check_disk", lambda n: None)
    monkeypatch.setattr(measure, "load_json", lambda *a: {"topics": {"A": {"refined": "t1"}}})
    calls = []

    def eo(topics, timeout_s=30):
        calls.append(1)
        return {"t": 1.0, "took_s": 0, "parts": {("t1", 0): 0 if len(calls) == 1 else int(broker_bytes / 1000)}}

    monkeypatch.setattr(measure, "end_offsets", eo)
    monkeypatch.setattr(measure, "value_sizes", lambda b, a, **k: {"t1": {"mean_value_bytes": 1000.0, "sampled": 5}})
    monkeypatch.setattr(measure.time, "sleep", lambda s: None)
    return gen


def test_write_payload_records_count_check(monkeypatch):
    _fill_setup(monkeypatch, 5_000_000, 5_000_000)
    st = {"payload_bytes": 0, "writes": []}
    measure.write_payload(StepCtx, st, 1000, "random", 1)
    assert st["writes"][0]["count_check"]["ok"] is True and st["payload_bytes"] == 5_000_000


def test_write_payload_mismatch_raises(monkeypatch):
    _fill_setup(monkeypatch, 5_000_000, 9_000_000)
    st = {"payload_bytes": 0, "writes": []}
    with pytest.raises(measure.CountMismatch):
        measure.write_payload(StepCtx, st, 1000, "random", 1)
    assert st["writes"][0]["count_check"]["ok"] is False


def test_write_payload_keeps_the_original_exception(monkeypatch):
    _fill_setup(monkeypatch, 5_000_000, 9_000_000)

    class Boom(Exception):
        pass

    class G:
        @staticmethod
        def check():
            raise Boom()

    ctx = types.SimpleNamespace(guard=G)
    with pytest.raises(Boom):
        measure.write_payload(ctx, {"payload_bytes": 0, "writes": []}, 10**12, "random", 1)


# ---- the scenario runner ------------------------------------------------------------

def test_runner_turns_a_count_mismatch_into_error_rc2(monkeypatch, tmp_path):
    check = measure.count_check("step", 1.0, 3.0, 0.03)

    def boom(ctx, res):
        raise measure.CountMismatch(check)

    class Ctx:
        def __init__(self, a, cand, prof, guard, cpus):
            self.m, self.out, self.settings = {}, pathlib.Path(a.out), {}

        def running(self):
            return False

    monkeypatch.setitem(measure.SCENARIOS, 99, boom)
    monkeypatch.setattr(measure, "Ctx", Ctx)
    monkeypatch.setattr(measure, "sh", lambda *a, **k: types.SimpleNamespace(returncode=1, stdout=""))
    monkeypatch.setattr(measure, "profile_for", lambda c, p: {})
    monkeypatch.setattr(measure, "plan_cpus", lambda *a: {"broker": [0], "harness": [1], "shared": False})
    monkeypatch.setattr(measure, "docker_available_cpus", lambda: [0, 1])
    monkeypatch.setattr(measure.os, "sched_setaffinity", lambda *a: None)
    monkeypatch.setattr(measure, "host_info", lambda: {})
    monkeypatch.setattr(measure, "load_m", lambda out: {})
    saved = {}
    monkeypatch.setattr(measure, "save_m", lambda out, m: saved.update(m))
    a = types.SimpleNamespace(candidate="redpanda", scenario=99, out=str(tmp_path), cleanup=False, write=False,
                              profile="reduced", fill_step=None, filler="random", max_hold_s=10, cpu_modes=None)
    assert measure.main(a) == 2
    r = saved["scenarios"]["99"]
    assert r["status"] == "error" and "CountMismatch" in r["error"] and "step" in r["error"]


# ---- candidate row ------------------------------------------------------------------

def _with_points(*checks):
    m = full_m()
    m["scenarios"]["10"] = {"points": [{"mult": 1, **({"count_check": c} if c else {})} for c in checks]}
    return m


def test_build_candidate_confirmed_line():
    ok = measure.count_check("x", 1.0, 1.0, 0.03)
    src = measure.build_candidate(_with_points(ok, ok), CAND, "full", "/r", "d", "c")["source"]
    assert "were confirmed against the broker's end offsets" in src and "carry no broker count" not in src


def test_build_candidate_unconfirmed_line():
    ok = measure.count_check("x", 1.0, 1.0, 0.03)
    src = measure.build_candidate(_with_points(ok, None), CAND, "full", "/r", "d", "c")["source"]
    assert "Some write steps carry no broker count" in src and "were confirmed" not in src


def test_nisshi_note_records_createpartitions():
    assert "CreatePartitions" in measure.CANDIDATES["nisshi"]["note"]
