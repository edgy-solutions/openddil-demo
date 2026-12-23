"""Unit tests for the record and wording mends in the measurement harness. Plain dicts and fakes only."""
import pathlib
import types

import pytest

from edge_trial import measure
from test_measure_units import CAND, full_m
from test_count_units import FakeGen, StepCtx, fake_steps  # noqa: F401  (fixture)
from test_round2_units import TOP, pt


def _src(m, commit="c"):
    return measure.build_candidate(m, CAND, "full", "/r", "d", commit)["source"]


# ---- part 1: a run that ends on a guard ----------------------------------------------

def test_guard_stop_after_held_steps_sets_not_saturated_below():
    o = measure.saturation_outcome([pt(40, write=10), pt(60, write=15)], TOP, guard_stop=True)
    assert o["not_saturated_below_mb_s"] == 15 and o["action"] == "stop"
    assert o["saturated_at"] is None and o["generator_bound_mb_s"] is None
    assert o["ingest_max_mb_s"] == 15


def test_guard_stop_after_a_failed_first_try_stays_null():
    o = measure.saturation_outcome([pt(40, write=10), pt(60, write=1)], TOP, guard_stop=True)
    assert o["not_saturated_below_mb_s"] is None and o["action"] == "stop"
    assert o["saturated_at"] is None and o["generator_bound_mb_s"] is None and o["ingest_max_mb_s"] == 10
    assert o["first_try_failed_at"]["mult"] == 60


def test_guard_stop_with_no_points_stays_null():
    o = measure.saturation_outcome([], TOP, guard_stop=True)
    assert o["not_saturated_below_mb_s"] is None and o["action"] == "next"


def test_guard_stop_false_is_unchanged():
    o = measure.saturation_outcome([pt(40, write=10), pt(60, write=15)], TOP)
    assert o["not_saturated_below_mb_s"] is None and o["action"] == "next"


def test_guard_stop_leaves_a_real_stop_alone():
    o = measure.saturation_outcome([pt(40, write=10, busy=0.9)], TOP, guard_stop=True)
    assert o["generator_bound_mb_s"] == 10 and o["not_saturated_below_mb_s"] is None


def test_apply_outcome_passes_guard_stop_through():
    res = {}
    measure._apply_outcome(res, [pt(40, write=10)], TOP, guard_stop=True)
    assert res["not_saturated_below_mb_s"] == 10
    res = {}
    measure._apply_outcome(res, [pt(40, write=10)], TOP)
    assert res["not_saturated_below_mb_s"] is None


def _drive_s10(monkeypatch, exc):
    from edge_trial import mix
    monkeypatch.setattr(measure, "fill_state", lambda ctx, f: {"payload_bytes": 0})
    monkeypatch.setattr(mix, "load_scenario", lambda n: None)
    monkeypatch.setattr(mix, "totals", lambda s, m: {"total": {"bytes_s": 1.0}})

    def steps(ctx, mults, warm, hold_s, rate, make, points, peaks, after):
        points.extend([pt(40, write=10), pt(60, write=15)])
        raise exc

    monkeypatch.setattr(measure, "run_steps", steps)
    ctx = types.SimpleNamespace(prof={"sat_mults": [40, 60, 90], "sat_warm_s": 1, "sat_hold_s": 1}, cpus={"harness": [1, 2]})
    res = {}
    with pytest.raises(type(exc)):
        measure.s10_saturation(ctx, res)
    return res


@pytest.mark.parametrize("exc", [measure.DiskStop("disk"), measure.HoldExceeded("hold")])
def test_s10_guard_stop_records_not_saturated_below(monkeypatch, exc):
    assert _drive_s10(monkeypatch, exc)["not_saturated_below_mb_s"] == 15


def test_s10_other_exception_does_not_claim_it(monkeypatch):
    res = _drive_s10(monkeypatch, RuntimeError("boom"))
    assert res["not_saturated_below_mb_s"] is None and res["ingest_max_mb_s"] == 15


# ---- part 3: a fit check that did not pass --------------------------------------------

@pytest.mark.parametrize("res,want", [
    ({"passed": True}, "ok"),
    ({}, "ok"),
    ({"passed": False, "why": ["OOM kill"]}, "failed"),
    ({"passed": False, "why": ["OOM kill", "run failed"]}, "failed"),
    ({"passed": False, "why": ["run failed"]}, "not_run"),
    ({"passed": False, "why": ["produce errors"]}, "failed"),
])
def test_scenario_status(res, want):
    assert measure.scenario_status(res) == want


def test_status_rank_puts_the_new_statuses_above_ok():
    r = measure._STATUS_RANK
    assert r["ok"] < r["not_run"] < r["failed"] < r["partial"]


# ---- part 5: no per-GB figure from one clean restart ----------------------------------

def _restarts(*clean):
    rs = [{"kind": "kill", "gb_retained": 0.0, "seconds": 5.0}, {"kind": "kill", "gb_retained": 10.0, "seconds": 15.0}]
    return [*rs, *({"kind": "clean", "gb_retained": g, "seconds": s} for g, s in clean)]


def _m_with(*clean):
    m = full_m()
    m["fill"]["random"]["restarts"] = _restarts(*clean)
    return m


def test_one_clean_point_gives_no_per_gb_figure():
    d = measure.derive(_m_with((10.0, 8.0)), CAND)
    assert d["restart_seconds_clean_per_gb"] is None and d["restart_seconds_clean_base"] == 5.0
    assert ("Clean restart measured once: 8.0 s at 10.0 GB retained. One point gives no per-GB figure, so "
            "restart_seconds_clean_per_gb is null; the base is the empty-log kill restart.") in _src(_m_with((10.0, 8.0)))


def test_two_clean_points_give_a_slope():
    m = _m_with((10.0, 8.0), (20.0, 11.0))
    d = measure.derive(m, CAND)
    assert d["restart_seconds_clean_per_gb"] == pytest.approx(0.3)
    assert d["restart_seconds_clean_base"] == pytest.approx(5.0)
    assert "Clean restart fitted on 3 points." in _src(m)


def test_same_gb_twice_is_one_point():
    d = measure.derive(_m_with((10.0, 8.0), (10.0, 9.0)), CAND)
    assert d["restart_seconds_clean_per_gb"] is None


def test_no_clean_point_gives_neither_and_no_sentence():
    m = _m_with()
    d = measure.derive(m, CAND)
    assert d["restart_seconds_clean_per_gb"] is None and d["restart_seconds_clean_base"] is None
    assert "Clean restart" not in _src(m) and "Clean-restart" not in _src(m)


# ---- part 2: what ingest_mb_s_max is --------------------------------------------------

def _m10(**s10):
    m = full_m()
    m["scenarios"]["10"] = {"ingest_max_mb_s": 77.0, **s10}
    return m


def test_ingest_sentence_saturated():
    assert "ingest_mb_s_max is the last step held before the broker saturated (scenario 10)." in _src(
        _m10(saturated_at={"mult": 90}))


def test_ingest_sentence_guard_stop():
    src = _src(_m10(status="stopped", stopped_by="disk guard: low", generator_bound_mb_s=None))
    assert ("ingest_mb_s_max is the highest step run, not a ceiling: scenario 10 ended on a guard before the broker "
            "saturated (disk guard: low).") in src
    assert "highest step run" in _src(_m10(status="partial", stopped_by="hold"))


def test_ingest_sentence_generator_bound():
    src = _src(_m10(generator_bound_mb_s=61.25, status="stopped", stopped_by="x"))
    assert "ingest_mb_s_max is not the broker's ceiling: the load generator was the limit at 61.2 MB/s (scenario 10)." in src
    assert "highest step run" not in src


def test_ingest_sentence_top_step_held():
    assert ("ingest_mb_s_max is the top step of the ladder, held; the broker did not saturate (scenario 10)."
            in _src(_m10(not_saturated_below_mb_s=77.0)))


def test_ingest_sentence_none_otherwise():
    assert "(scenario 10)" not in _src(_m10())


def test_floor_sentence_only_without_scenario_10():
    assert "is a floor (scenario 5's top step held)" in _src(full_m())
    assert "is a floor" not in _src(_m10(saturated_at={"mult": 90}))


# ---- part 4: the fit check sentence ---------------------------------------------------

def _m8(**s8):
    m = full_m()
    m["scenarios"]["8"] = s8
    return m


def test_fit_sentence_not_run_only_when_complete():
    m = full_m()
    del m["scenarios"]["8"]
    assert "Fit check (scenario 8) has not run." in _src(m)
    m["scenarios"]["5"]["modes"].pop("read")
    assert "Fit check" not in _src(m)


def test_fit_sentence_passed_has_none():
    assert "Fit check" not in _src(_m8(passed=True))


def test_fit_sentence_oom_kill():
    s8 = dict(passed=False, why=["OOM kill"], mem_limit="900m", computed_ram_mib=812.34,
              oom_and_restarts={"db": "true 1", "broker": "true 0", "web": "false 0"})
    src = _src(_m8(**s8))
    assert ("Fit check (scenario 8) failed: the broker and db container was killed for memory at the 900m limit. "
            "The limit came from a computed need of 812.3 MiB.") in src
    src = _src(_m8(**{**s8, "run_error": "died", "computed_ram_mib": None, "oom_and_restarts": {}}))
    assert ("failed: the a container was killed for memory at the 900m limit, then the meter's own client crashed "
            "(died).") in src and "computed need" not in src


def test_fit_sentence_crash_without_kill():
    src = _src(_m8(passed=False, run_error="segv", why=["run failed"]))
    assert "Fit check (scenario 8) not run: the meter's own client crashed (segv), so there is no fit verdict." in src


def test_fit_sentence_other_failures():
    assert "Fit check (scenario 8) failed: produce errors, stall." in _src(_m8(passed=False, why=["produce errors", "stall"]))
    assert "Fit check (scenario 8) failed; no reason was stored." in _src(_m8(passed=False))


# ---- part 6 ----------------------------------------------------------------------------

def _rep(t, lat_max=None, hist=None):
    r = {"t": t, "hist": hist or {}, "errors": {}, "stalls": 0, "lat_max_ms": lat_max,
         "streams": {"A": {"ok_bytes": 1, "target_bytes": 1, "ok_n": 1, "target_n": 1}}}
    return measure.report_window(r)


def test_window_stats_latency_samples_and_max():
    ws = [_rep(10, 5.0, {3: 2, 4: 1}), _rep(12, 9.5, {3: 4}), _rep(99, 500.0, {3: 1})]
    w = measure.window_stats(ws, 8, 20, 1, 2.0)
    assert w["latency_samples"] == 7 and w["lat_max_ms"] == 9.5 and w["reports"] == 2
    w = measure.window_stats(ws, 50, 60, 1, 2.0)
    assert w["lat_max_ms"] is None and w["latency_samples"] == 0


def test_latency_bucket_width_comes_from_the_log_step():
    from edge_trial import loadgen
    assert loadgen.LATENCY_BUCKET_PCT == 2.0


def test_producer_settings_match_producer_conf_without_bootstrap():
    from edge_trial import loadgen
    s = loadgen.producer_settings({"acks": "1"})
    assert "bootstrap.servers" not in s and s["acks"] == "1" and s["queue.buffering.max.messages"] == 500000
    assert loadgen.producer_conf("b:1", {"acks": "1"}) == {"bootstrap.servers": "b:1", **s}
    assert loadgen.producer_settings() == loadgen.producer_settings(None)


def test_s10_stores_the_producer_settings(monkeypatch):
    assert _drive_s10(monkeypatch, measure.DiskStop("d"))["producer_config"]["acks"] == "all"


def test_cgroup_parses_throttle_lines_from_the_recorded_file():
    import pathlib
    from edge_trial import cgroup
    text = (pathlib.Path(__file__).parent / "testdata" / "cgroup" / "cpu.stat").read_text()
    assert cgroup.parse_cpu_throttle(text) == {"nr_periods": 1, "nr_throttled": 0, "throttled_usec": 0}
    assert cgroup.parse_cpu_stat(text) == 28324
    assert cgroup.parse_cpu_throttle("usage_usec 5\n") == {"nr_periods": None, "nr_throttled": None, "throttled_usec": None}


def test_cpu_sample_cores():
    ticks = [{"t": 100.0, "usage_usec": 0}, {"t": 110.04, "usage_usec": 5_000_000}, {"t": 120.0, "usage_usec": 20_000_000}]
    out = measure.cpu_sample_cores(ticks)
    assert [x[0] for x in out] == [10.0, 20.0] and len(out) == 2
    assert out[0][1] == pytest.approx(5.0 / 10.04) and out[1][1] == pytest.approx(15.0 / 9.96)
    assert measure.cpu_sample_cores(ticks[:1]) == [] and measure.cpu_sample_cores([]) == []


def test_throttle_delta():
    a = {"cg": {"b": {"nr_periods": 10, "nr_throttled": 1, "throttled_usec": 100},
                "d": {"nr_periods": None, "nr_throttled": None, "throttled_usec": None}}}
    b = {"cg": {"b": {"nr_periods": 30, "nr_throttled": 4, "throttled_usec": 900},
                "d": {"nr_periods": 5, "nr_throttled": 0, "throttled_usec": 0}}}
    assert measure.throttle_delta(a, b) == {"b": {"nr_periods": 20, "nr_throttled": 3, "throttled_usec": 800},
                                            "d": {"nr_periods": None, "nr_throttled": None, "throttled_usec": None}}


def test_hold_keeps_the_cpu_ticks(monkeypatch):
    clock = {"t": 0.0}
    snaps = iter([{"t": t, "cg": {"b": {"usage_usec": 10 * t}, "d": {"usage_usec": t}}} for t in (0.0, 5.0, 10.0)])
    monkeypatch.setattr(measure, "snapshot", lambda ctx: next(snaps))
    monkeypatch.setattr(measure, "mem_value", lambda s: (1.0, "x"))
    monkeypatch.setattr(measure.time, "time", lambda: clock["t"])
    ctx = types.SimpleNamespace(guard=types.SimpleNamespace(
        check=lambda: None, sleep=lambda s: clock.__setitem__("t", clock["t"] + s)))
    keep = []
    samples, last = measure.hold(ctx, 10.0, every=5.0, keep=keep)
    assert keep == [{"t": 0.0, "usage_usec": 0}, {"t": 5.0, "usage_usec": 55.0}, {"t": 10.0, "usage_usec": 110.0}]
    assert len(samples) == 3 and last["t"] == 10.0


def test_run_steps_points_carry_the_new_fields(fake_steps):
    gen = FakeGen(1000 * 1000 / 60)
    points = []
    measure.run_steps(StepCtx, [1], 0, 60, lambda m: 1000.0, lambda m: gen, points, [])
    p = points[0]
    assert (p["reports"], p["latency_samples"], p["lat_max_ms"]) == (1, 10, 3.0)
    assert p["latency_bucket_pct"] == 2.0 and p["cpu_samples"] == [] and p["cpu_throttle"] == {}
    assert p["cpu_source"] == "cgroup v2 cpu.stat usage_usec, summed over the candidate's containers"


def test_commit_sentence_with_and_without_stored_commits():
    old = _src(full_m())
    assert "row written at harness commit c (this record was made before each scenario stored" in old
    assert "HEADER.txt has them); profile" in old
    assert "harness commit c; profile" in _src({})
    m = full_m()
    m["scenarios"]["1"] = {"harness_commit": "aaa"}
    m["scenarios"]["10"] = {"harness_commit": "bbb"}
    m["scenarios"]["2"] = {"harness_commit": "aaa"}
    m["scenario_runs"] = {"4@5/random": {"harness_commit": "bbb"}}
    src = _src(m, "ccc")
    assert "harness commits by scenario: aaa (1, 2), bbb (10, 4@5/random); row written at ccc; profile" in src
    assert "harness commit ccc" not in src


def test_harness_commit_falls_back_to_unknown(monkeypatch):
    monkeypatch.setattr(measure, "sh", lambda *a, **k: types.SimpleNamespace(stdout="\n"))
    assert measure.harness_commit() == "unknown"
    monkeypatch.setattr(measure, "sh", lambda *a, **k: types.SimpleNamespace(stdout="abc1234\n"))
    assert measure.harness_commit() == "abc1234"


# ---- part A: main drives a fit check through scenario_status --------------------------

def _run_main_s8(monkeypatch, tmp_path, fn):
    class Ctx:
        def __init__(self, a, cand, prof, guard, cpus):
            self.m, self.out, self.settings = {}, pathlib.Path(a.out), {}

        def running(self):
            return False

    monkeypatch.setitem(measure.SCENARIOS, 8, fn)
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
    a = types.SimpleNamespace(candidate="redpanda", scenario=8, out=str(tmp_path), cleanup=False, write=False,
                              profile="reduced", fill_step=None, filler="random", max_hold_s=10, cpu_modes=None)
    return measure.main(a), saved["scenarios"]["8"]


@pytest.mark.parametrize("upd,status,rc", [
    (dict(passed=False, why=["OOM kill"]), "failed", 5),
    (dict(passed=False, why=["OOM kill", "run failed"]), "failed", 5),
    (dict(passed=False, why=["run failed"]), "not_run", 6),
    (dict(passed=True), "ok", 0),
])
def test_main_stores_the_fit_check_status_and_returns_its_code(monkeypatch, tmp_path, upd, status, rc):
    got_rc, rec = _run_main_s8(monkeypatch, tmp_path, lambda ctx, res: res.update(**upd))
    assert rec["status"] == status
    assert got_rc == rc


def test_main_a_disk_stop_before_a_verdict_is_stopped_with_no_passed_key(monkeypatch, tmp_path):
    def fn(ctx, res):
        raise measure.DiskStop("disk")

    got_rc, rec = _run_main_s8(monkeypatch, tmp_path, fn)
    assert rec["status"] == "stopped" and "passed" not in rec
    assert got_rc == 4


# ---- part B: a fit check with no verdict, and a child's error cut to one line ---------

def _s8_src(s8):
    m = full_m()
    m["scenarios"]["8"] = s8
    return _src(m)


def test_fit_no_verdict_stopped():
    s = _s8_src({"status": "stopped", "stopped_by": "disk guard /x/y", "error": "Boom: /a/b"})
    assert "Fit check (scenario 8) gave no verdict: it ended before one was reached (status stopped)." in s
    assert "/x/y" not in s and "/a/b" not in s


def test_fit_no_verdict_no_status():
    s = _s8_src({"why": ["x"]})
    assert "Fit check (scenario 8) gave no verdict: it ended before one was reached (status not stored)." in s


def test_fit_failed_without_a_reason():
    assert "Fit check (scenario 8) failed; no reason was stored." in _s8_src({"passed": False})
    assert "Fit check (scenario 8) failed; no reason was stored." in _s8_src({"passed": False, "why": []})


def test_fit_error_text_is_its_first_line_only():
    err = "Traceback (most recent call last):\n  File \"/some/path/file.py\", line 3\nValueError: x"
    s = _s8_src({"passed": False, "why": ["run failed"], "run_error": err})
    assert "/some/path" not in s and "Traceback (most recent call last):" in s
    s = _s8_src({"passed": False, "why": ["OOM kill"], "run_error": err, "oom_and_restarts": {"broker": "true"}})
    assert "/some/path" not in s and "then the meter's own client crashed (Traceback (most recent call last):)." in s


def test_fit_long_error_is_cut():
    s = _s8_src({"passed": False, "why": ["run failed"], "run_error": "e" * 300})
    assert "e" * 120 + "..." in s and "e" * 121 not in s


def test_fit_one_line_errors_keep_their_sentences():
    s = _s8_src({"passed": False, "why": ["run failed"], "run_error": "KafkaError: gone"})
    assert "Fit check (scenario 8) not run: the meter's own client crashed (KafkaError: gone), so there is no fit verdict." in s
    s = _s8_src({"passed": False, "why": ["OOM kill"], "run_error": "KafkaError: gone", "mem_limit": "1g",
                 "oom_and_restarts": {"broker": "true x1"}, "computed_ram_mib": 512.0})
    assert ("Fit check (scenario 8) failed: the broker container was killed for memory at the 1g limit, then the "
            "meter's own client crashed (KafkaError: gone). The limit came from a computed need of 512.0 MiB.") in s


def test_first_line_helper():
    assert measure._first_line("a\nb") == "a"
    assert measure._first_line("  a  \nb") == "a"
    assert measure._first_line("") == "no message" and measure._first_line(None) == "no message"
    assert measure._first_line("x" * 130, 10) == "x" * 10 + "..."
    assert measure._first_line("x" * 10, 10) == "x" * 10


# ---- part C: restart fits ------------------------------------------------------------

def _restart_m(kills, cleans):
    m = full_m()
    rs = [{"kind": "kill", "gb_retained": g, "seconds": s} for g, s in kills]
    rs += [{"kind": "clean", "gb_retained": g, "seconds": s} for g, s in cleans]
    m["fill"]["random"]["restarts"] = rs
    return m


def test_restart_fits_none_without_restarts():
    m = full_m()
    m["fill"]["random"]["restarts"] = []
    assert measure.restart_fits(m) == {"restart kill": None, "restart clean": None}


def test_restart_fits_match_derive_for_the_existing_record():
    f = measure.restart_fits(full_m())
    d = measure.derive(full_m(), CAND)
    assert f["restart kill"]["slope"] == d["restart_seconds_per_gb"]
    assert f["restart clean"]["slope"] == d["restart_seconds_clean_per_gb"]
    assert f["restart clean"]["label"] == "restart clean"


def test_clean_restart_with_a_falling_time_is_not_written():
    m = _restart_m([(0.0, 5.0), (10.0, 15.0)], [(10.0, 4.0), (20.0, 3.0)])
    d = measure.derive(m, CAND)
    assert d["restart_seconds_clean_per_gb"] is None and d["restart_seconds_clean_base"] == 5.0
    s = _src(m)
    assert ("Clean restart fitted on 3 points gave a per-GB figure below zero (-0.100 s per GB), which a restart "
            "cannot have; restart_seconds_clean_per_gb is null and the base is the empty-log kill restart.") in s
    assert "Clean restart fitted on 3 points." not in s


def test_clean_restart_with_a_rising_time_keeps_its_number():
    d = measure.derive(full_m(), CAND)
    assert d["restart_seconds_clean_per_gb"] is not None and d["restart_seconds_clean_per_gb"] > 0
    s = _src(full_m())
    assert "Clean restart fitted on 3 points." in s and "below zero" not in s


def test_a_scattered_clean_restart_fit_is_kept_and_named():
    m = _restart_m([(0.0, 5.0), (10.0, 15.0)], [(5.0, 20.0), (10.0, 6.0), (15.0, 30.0), (20.0, 12.0), (25.0, 40.0)])
    fit = measure.restart_fits(m)["restart clean"]
    assert fit["r2"] < 0.9 and fit["slope"] > 0
    assert measure.derive(m, CAND)["restart_seconds_clean_per_gb"] == fit["slope"]
    assert "restart clean (R2 " in _src(m)


def test_a_scattered_kill_restart_fit_is_named():
    m = _restart_m([(0.0, 5.0), (5.0, 30.0), (10.0, 6.0), (15.0, 35.0), (20.0, 9.0)], [])
    s = _src(m)
    assert "WARNING: fit with R2 below 0.9: restart kill (R2 " in s


def test_all_fits_lists_only_the_restart_fits_that_exist():
    m = full_m()
    m["fill"]["random"]["restarts"] = []
    assert "restart kill" not in measure.all_fits(m) and "restart clean" not in measure.all_fits(m)
    assert {"restart kill", "restart clean"} <= set(measure.all_fits(full_m()))


def test_a_falling_kill_fit_warns_and_the_fields_stay_numbers():
    m = _restart_m([(0.0, 15.0), (10.0, 5.0)], [])
    d = measure.derive(m, CAND)
    assert d["restart_seconds_per_gb"] == pytest.approx(-1.0) and d["restart_seconds_base"] == pytest.approx(15.0)
    assert "WARNING: the kill-restart fit's per-GB figure is below zero (-1.000 s per GB)." in _src(m)
    assert "kill-restart fit's per-GB" not in _src(full_m())


# ---- part D: a guard stop while a failed first try waits for its repeat ---------------

def test_outcome_without_a_guard_stop_has_no_first_try_failed_at():
    o = measure.saturation_outcome([pt(40, write=10), pt(60, write=1)], TOP)
    assert o["first_try_failed_at"] is None and o["action"] == "repeat"


def test_guard_stop_after_a_failed_first_try_records_it():
    o = measure.saturation_outcome([pt(40, write=10), pt(60, write=1)], TOP, guard_stop=True)
    assert o["first_try_failed_at"] == {"mult": 60, "achieved_mb_s": 1, "failed": ["write_below_95pct_of_target"]}
    assert o["action"] == "stop" and o["not_saturated_below_mb_s"] is None
    assert o["ingest_max_mb_s"] == 10 and o["saturated_at"] is None and o["generator_bound_mb_s"] is None


def test_guard_stop_after_a_held_step_has_no_first_try_failed_at():
    o = measure.saturation_outcome([pt(40, write=10), pt(60, write=15)], TOP, guard_stop=True)
    assert o["first_try_failed_at"] is None


def test_apply_outcome_copies_first_try_failed_at():
    res = {}
    measure._apply_outcome(res, [pt(40, write=10), pt(60, write=1)], TOP, guard_stop=True)
    assert res["first_try_failed_at"]["mult"] == 60
    res = {}
    measure._apply_outcome(res, [pt(40, write=10)], TOP, guard_stop=True)
    assert res["first_try_failed_at"] is None


def _drive_s10_failed_first_try(monkeypatch, exc):
    from edge_trial import mix
    monkeypatch.setattr(measure, "fill_state", lambda ctx, f: {"payload_bytes": 0})
    monkeypatch.setattr(mix, "load_scenario", lambda n: None)
    monkeypatch.setattr(mix, "totals", lambda s, m: {"total": {"bytes_s": 1.0}})

    def steps(ctx, mults, warm, hold_s, rate, make, points, peaks, after):
        points.extend([pt(40, write=10), pt(60, write=1)])
        raise exc

    monkeypatch.setattr(measure, "run_steps", steps)
    ctx = types.SimpleNamespace(prof={"sat_mults": [40, 60, 90], "sat_warm_s": 1, "sat_hold_s": 1}, cpus={"harness": [1, 2]})
    res = {}
    with pytest.raises(type(exc)):
        measure.s10_saturation(ctx, res)
    return res


@pytest.mark.parametrize("exc", [measure.DiskStop("disk"), measure.HoldExceeded("hold")])
def test_s10_guard_stop_after_a_failed_first_try_records_it(monkeypatch, exc):
    res = _drive_s10_failed_first_try(monkeypatch, exc)
    assert res["first_try_failed_at"] == {"mult": 60, "achieved_mb_s": 1, "failed": ["write_below_95pct_of_target"]}
    assert res["not_saturated_below_mb_s"] is None and res["saturated_at"] is None


def test_s10_other_exception_does_not_claim_a_failed_first_try(monkeypatch):
    res = _drive_s10_failed_first_try(monkeypatch, RuntimeError("boom"))
    assert res["first_try_failed_at"] is None


def test_s9_guard_stop_after_a_failed_first_try_records_it(monkeypatch):
    ctx = types.SimpleNamespace(prof={"large_mults": [1, 4, 16], "large_warm_s": 1, "large_hold_s": 1}, cpus={"harness": [1]},
                                m={}, fresh=lambda: None)
    monkeypatch.setattr(measure, "make_topics", lambda *a, **k: None)

    def steps(ctx, mults, warm, hold_s, rate, make, points, peaks, after):
        points.extend([pt(1, write=10), pt(4, write=1)])
        raise measure.DiskStop("disk")

    monkeypatch.setattr(measure, "run_steps", steps)
    res = {}
    with pytest.raises(measure.DiskStop):
        measure.s9_large_records(ctx, res)
    assert res["first_try_failed_at"]["mult"] == 4 and res["not_saturated_below_mb_s"] is None


def test_run_steps_guard_after_a_failed_first_try(fake_steps):
    calls = {"n": 0}

    class G:
        @staticmethod
        def check():
            calls["n"] += 1
            if calls["n"] == 2:
                raise measure.DiskStop("disk")

        @staticmethod
        def sleep(s):
            pass

    ctx = types.SimpleNamespace(cpus={"harness": [1, 2]}, guard=G)
    class Short(FakeGen):  # the broker count matches, but the target was twice what got through: the step fails
        def window(self, a, b):
            w = super().window(a, b)
            w["target_bytes_s"] *= 2
            return w

    gen = Short(1000 * 1000 / 60)
    points = []
    with pytest.raises(measure.DiskStop):
        measure.run_steps(ctx, [1, 2], 0, 60, lambda m: 1000.0, lambda m: gen, points, [])
    assert len(points) == 1 and points[0]["attempt"] == 1 and points[0]["held"] is False
    o = measure.saturation_outcome(points, 2, guard_stop=True)
    assert o["first_try_failed_at"]["mult"] == 1 and o["action"] == "stop"


GUARD_S10 = {"status": "stopped", "stopped_by": "disk guard", "ingest_max_mb_s": 10, "generator_bound_mb_s": None}


def test_ingest_sentence_names_a_failed_first_try():
    s = measure._ingest_sentence({**GUARD_S10, "first_try_failed_at": {"mult": 60, "achieved_mb_s": 1.26, "failed": []}})
    assert s.endswith(" The step at x60 had failed once (1.3 MB/s) and its repeat had not run when the guard stopped the "
                      "run, so that step is neither held nor a saturation point.")


def test_ingest_sentence_unchanged_without_the_key():
    assert "failed once" not in measure._ingest_sentence(GUARD_S10)
    assert "failed once" not in measure._ingest_sentence({**GUARD_S10, "first_try_failed_at": None})


# ---- part E: the carried-over sentence ----------------------------------------------

def test_carried_over_sentence_says_what_follows_when_a_sentence_follows():
    s = _src(full_m())  # scenario 5 floor sentence follows
    assert ("CPU and ingest_mb_s_max were measured once, on the H1 box, and are used unchanged for region and HQ; "
            "what ingest_mb_s_max stands for is said next.") in s
    m = full_m()
    m["scenarios"]["10"] = {"saturated_at": {"mult": 90}, "ingest_max_mb_s": 12.5}
    assert "what ingest_mb_s_max stands for is said next." in _src(m)
    assert "carried over" not in s


def test_carried_over_sentence_ends_plainly_when_nothing_follows():
    m = full_m()
    m["scenarios"]["5"].pop("ingest_max_mb_s")
    m["scenarios"]["10"] = {"ingest_max_mb_s": None}
    s = _src(m)
    assert "are used unchanged for region and HQ." in s and "said next" not in s


def test_a_clean_restart_fit_that_errors_says_so(monkeypatch):
    m = _restart_m([(0.0, 5.0), (10.0, 15.0)], [(10.0, 4.0), (20.0, 6.0)])
    real = measure.fit_point

    def fake(*a, **k):
        label = k.get("label", a[-1] if a else None)
        if label == "restart clean":
            return {"error": "no line through these points", "label": label}
        return real(*a, **k)

    monkeypatch.setattr(measure, "fit_point", fake)
    d = measure.derive(m, CAND)
    assert d["restart_seconds_clean_per_gb"] is None and d["restart_seconds_clean_base"] == 5.0
    s = _src(m)
    assert ("Clean restart measured at 2 sizes, but the fit gave no line (no line through these points); "
            "restart_seconds_clean_per_gb is null and the base is the empty-log kill restart.") in s
    assert "Clean restart measured once" not in s and "One point gives no per-GB figure" not in s


def test_one_clean_point_still_says_measured_once():
    # passes before and after the change
    m = _restart_m([(0.0, 5.0), (10.0, 15.0)], [(10.0, 4.0)])
    s = _src(m)
    assert "Clean restart measured once: 4.0 s at 10.0 GB retained. One point gives no per-GB figure" in s
    assert "fit gave no line" not in s


def test_first_line_trims_absolute_paths():
    r = measure._first_line("FileNotFoundError: [Errno 2] No such file or directory: '/opt/app/work/run/measure.json'")
    assert "/opt/app" not in r and "work/run" not in r and "'.../measure.json'" in r
    assert measure._first_line("~/a/b") == ".../b"
    assert measure._first_line("/tmp/x/y.json") == ".../y.json"
    assert measure._first_line("/tmp/x/") == ".../"
    two = measure._first_line("copy /srv/a/one.txt to /srv/b/c/two.txt")
    assert two == "copy .../one.txt to .../two.txt"
    assert measure._first_line("/tmp") == "/tmp"


def test_first_line_leaves_rates_fractions_and_urls_alone():
    # passes before and after the change
    t = "held 3.5 MB/s at 2/3 of the ladder, see http://localhost:9092/a/b and ./rel/x"
    assert measure._first_line(t) == t


def test_fit_error_path_does_not_reach_the_row():
    s = _s8_src({"passed": False, "why": ["run failed"], "run_error": "OSError: cannot open /srv/data/runs/r1/out.json"})
    assert "/srv/data" not in s and ".../out.json" in s
