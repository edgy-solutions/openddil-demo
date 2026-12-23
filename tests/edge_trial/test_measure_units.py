"""Unit tests for the yardstick meter. No broker, no Docker."""
import json
import pathlib

import pytest

from edge_trial import cgroup, fit, measure

HERE = pathlib.Path(__file__).parent
CG = HERE / "testdata" / "cgroup"
# The candidate file schema the writer must match, copied into the repo. The pins below change only
# when the copy is updated on purpose; an edit to the schema upstream does not break this suite.
SCHEMA_MD = HERE / "testdata" / "candidate-schema.md"
SCHEMA_SHA256 = "ce39298f07bd850de515b6213253931f9b39be2a6feb0c08b5014377d7f5087f"
SCHEMA_VERSION = "1"


# ---- fit ---------------------------------------------------------------------

def test_fit_exact_line():
    f = fit.linear_fit([0, 1, 2, 3], [1, 3, 5, 7])
    assert f["slope"] == pytest.approx(2.0)
    assert f["intercept"] == pytest.approx(1.0)
    assert f["r2"] == pytest.approx(1.0)


def test_fit_noisy_slope_within_tolerance():
    xs = list(range(0, 100, 5))
    noise = [0.3, -0.2, 0.1, -0.4, 0.25, -0.1, 0.0, 0.35, -0.3, 0.2] * 2
    ys = [3.0 * x + 10 + e for x, e in zip(xs, noise)]
    f = fit.linear_fit(xs, ys)
    assert f["slope"] == pytest.approx(3.0, abs=0.01)
    assert 0.99 < f["r2"] <= 1.0


def test_fit_poor_r2():
    f = fit.linear_fit([0, 1, 2, 3, 4], [5, 0, 9, 1, 6])
    assert f["r2"] < 0.9


def test_fit_errors():
    with pytest.raises(ValueError):
        fit.linear_fit([1], [2])
    with pytest.raises(ValueError):
        fit.linear_fit([4, 4, 4], [1, 2, 3])
    with pytest.raises(ValueError):
        fit.linear_fit([], [])


def test_window_median():
    s = [(t, 100.0 if t < 5 else 10.0 + t) for t in range(10)]
    assert fit.window_median(s, 3) == 18.0  # t = 7, 8, 9
    assert fit.median([3, 1, 2]) == 2
    assert fit.median([1, 2, 3, 4]) == 2.5
    with pytest.raises(ValueError):
        fit.window_median([], 3)


# ---- cgroup parsers on recorded files ----------------------------------------------

def test_cgroup_recorded_files():
    assert cgroup.parse_proc_cgroup((CG / "proc-cgroup.txt").read_text()).startswith("/system.slice/docker-")
    ms = cgroup.parse_memory_stat((CG / "memory.stat").read_text())
    assert ms["anon"] is not None and ms["file"] is not None
    assert ms["anon"] != ms["file"] or ms["anon"] == 0
    assert cgroup.parse_cpu_stat((CG / "cpu.stat").read_text()) > 0
    assert cgroup.parse_cpu_max((CG / "cpu.max").read_text()) == (400000, 100000)
    assert cgroup.parse_memory_max((CG / "memory.max").read_text()) == 8589934592
    assert cgroup.parse_int((CG / "memory.current").read_text()) > 0


def test_cgroup_text_parsers():
    assert cgroup.parse_memory_max("max\n") is None
    assert cgroup.parse_cpu_max("max 100000\n") == (None, 100000)
    assert cgroup.parse_memory_stat("anon 10\nfile 20\nkernel 5\n") == {"anon": 10, "file": 20, "all": {"anon": 10, "file": 20, "kernel": 5}}
    with pytest.raises(ValueError):
        cgroup.parse_proc_cgroup("12:memory:/x\n")


# ---- guards ------------------------------------------------------------------------

def test_disk_guard_both_sides_of_the_line():
    floor = 50e9
    step = 10e9  # needs 12e9 of room
    assert measure.disk_ok(floor + 1.2 * step, step)  # exactly on the line
    assert measure.disk_ok(floor + 1.2 * step + 1, step)
    assert not measure.disk_ok(floor + 1.2 * step - 1, step)
    assert measure.disk_ok(floor, 0)
    assert not measure.disk_ok(floor - 1, 0)


def test_check_disk_stops_before_writing():
    class U:
        free = 60e9
    with pytest.raises(measure.DiskStop) as e:
        measure.check_disk(10e9, usage=lambda p: U)
    assert "50 GB" in str(e.value)
    assert measure.check_disk(5e9, usage=lambda p: U) == 60e9


def test_hold_guard_with_injected_clock():
    now = [0.0]
    g = measure.HoldGuard(100, clock=lambda: now[0], sleeper=lambda s: now.__setitem__(0, now[0] + s))
    g.check()
    now[0] = 99.9
    assert not g.exceeded()
    g.check()
    now[0] = 100.0
    assert g.exceeded()
    with pytest.raises(measure.HoldExceeded):
        g.check()


def test_hold_guard_sleep_stops_a_long_wait():
    now = [0.0]
    g = measure.HoldGuard(10, clock=lambda: now[0], sleeper=lambda s: now.__setitem__(0, now[0] + s))
    with pytest.raises(measure.HoldExceeded):
        g.sleep(60)
    assert 10 <= now[0] <= 11


def test_plan_cpus_keeps_broker_and_harness_apart():
    p = measure.plan_cpus([0, 6, 7, 9, 11, 13, 30, 31], [0, 6, 7, 19, 20, 28, 30, 31])
    assert p["broker"] == [0, 6, 7, 30]
    assert p["harness"] == [9, 11, 13, 31]
    assert not p["shared"]
    assert measure.parse_cpulist("0,6-7") == [0, 6, 7]


# ---- the writer --------------------------------------------------------------------

def full_m():
    """A complete set of raw results, as the scenarios leave them."""
    mib = measure.MIB
    return {
        "scenarios": {
            "1": {"baseline_bytes": 300 * mib, "mem_source": "x"},
            "2": {"fit": {"slope": 0.5 * mib, "intercept": 1, "r2": 0.99, "n": 4}, "mem_source": "x"},
            "3": {"fit": {"slope": 0.1 * mib, "intercept": 1, "r2": 0.95, "n": 4}},
            "5": {"modes": {"combined": {"fit": {"slope": 0.2, "intercept": 0, "r2": 0.99, "n": 4}},
                            "write": {"fit": {"slope": 0.15, "intercept": 0, "r2": 0.99, "n": 4}},
                            "read": {"fit": {"slope": 0.05, "intercept": 0, "r2": 0.99, "n": 4}}},
                  "ingest_max_mb_s": 12.5},
            "7": {"drain_mb_s": 90.0},
            "8": {"passed": True},
        },
        "fill": {
            "random": {"points": [{"payload_bytes": 1e9, "stored_bytes_net": 1.1e9},
                                  {"payload_bytes": 5e9, "stored_bytes_net": 5.5e9}],
                       "restarts": [{"kind": "kill", "gb_retained": 0.0, "seconds": 5.0},
                                    {"kind": "kill", "gb_retained": 10.0, "seconds": 15.0},
                                    {"kind": "clean", "gb_retained": 10.0, "seconds": 8.0},
                                    {"kind": "clean", "gb_retained": 20.0, "seconds": 11.0}]},
            "text": {"points": [{"payload_bytes": 1e9, "stored_bytes_net": 0.5e9},
                                {"payload_bytes": 5e9, "stored_bytes_net": 2.5e9}], "restarts": []},
        },
    }


CAND = {"name": "T", "version": "1", "reference": False}


def test_units_are_decimal():
    d = measure.derive(full_m(), CAND)
    assert d["storage_bytes_per_data_byte"] == pytest.approx(1.1)
    assert d["storage_bytes_per_data_byte_text"] == pytest.approx(0.5)
    assert d["mem_baseline_mib"] == pytest.approx(300.0)
    assert d["mem_per_partition_mib"] == pytest.approx(0.5)
    assert d["restart_seconds_base"] == pytest.approx(5.0)
    assert d["restart_seconds_per_gb"] == pytest.approx(1.0)  # seconds per 1e9 bytes
    assert d["restart_seconds_clean_per_gb"] == pytest.approx(0.3)
    assert d["drain_mb_s"] == 90.0


def schema_version(text):
    import re
    m = re.search(r"^Schema version: (\S+)\s*$", text, re.M)
    return m.group(1) if m else None


def test_schema_copy_matches_pins():
    import hashlib
    data = SCHEMA_MD.read_bytes()
    assert hashlib.sha256(data).hexdigest() == SCHEMA_SHA256
    assert schema_version(data.decode()) == SCHEMA_VERSION


def schema_fields():
    text = SCHEMA_MD.read_text()
    import re
    req, opt = [], []
    cur = req
    for line in text.splitlines():
        if line.startswith("## Optional"):
            cur = opt
        m = re.match(r"\| ([a-z_, ]+?) \|", line)
        if m and m.group(1) not in ("Field",):
            cur.extend(x.strip() for x in m.group(1).split(","))
    return req, opt


def test_writer_keys_match_schema():
    doc = measure.build_candidate(full_m(), CAND, "full", "/run", "2026-12-19", "abc1234")
    assert set(doc) <= set(measure.SCHEMA_FIELDS) | set(measure.OPTIONAL_FIELDS)
    assert set(measure.SCHEMA_FIELDS) <= set(doc)
    assert "measured_on" not in doc
    assert len(measure.SCHEMA_FIELDS) == 12 and len(measure.OPTIONAL_FIELDS) == 13
    req, opt = schema_fields()
    assert req and opt
    assert set(req) == set(measure.SCHEMA_FIELDS)
    assert set(opt) - {"measured_on"} == set(measure.OPTIONAL_FIELDS)
    json.dumps(doc)


# The schema's optional names, written out here as a second check beside the repo copy.
# Values are what full_m() gives.
SCHEMA_OPTIONAL = {
    "cpu_cores_per_mb_s_write": 0.15,
    "cpu_cores_per_mb_s_read": 0.05,
    "restart_seconds_clean_base": 5.0,
    "restart_seconds_clean_per_gb": 0.3,
    "storage_bytes_per_data_byte_text": 0.5,
    "ingest_mb_s_max": 12.5,
    "restart_max_measured_gb": 10.0,
}


def test_writer_writes_schema_optional_names():
    doc = measure.build_candidate(full_m(), CAND, "full", "/run", "2026-12-19", "abc1234")
    assert set(measure.DERIVED_OPTIONAL) == set(SCHEMA_OPTIONAL)
    assert set(measure.OPTIONAL_FIELDS) == set(SCHEMA_OPTIONAL) | {
        "reference", "provisional", "provenance", "mem_floor_mib_per_core", "broker_cores", "tiers"}
    for name, want in SCHEMA_OPTIONAL.items():
        assert name in doc, name
        assert doc[name] == pytest.approx(want), (name, doc[name])
    assert doc["reference"] is False
    assert doc["cpu_cores_per_mb_s"] is not None  # the single figure is still written


def test_schema_optional_names_null_when_not_measured():
    m = full_m()
    del m["scenarios"]["5"]
    m["fill"]["random"]["restarts"] = []
    m["fill"]["text"]["points"] = []
    doc = measure.build_candidate(m, CAND, "full", "/run", "2026-12-19", "abc1234")
    for name in SCHEMA_OPTIONAL:
        assert name in doc and doc[name] is None, (name, doc.get(name))


def test_measured_true_only_when_everything_holds():
    assert measure.build_candidate(full_m(), CAND, "full", "/r", "d", "c")["measured"] is True


@pytest.mark.parametrize("field", measure.BROKER_FIELDS)
def test_measured_false_when_a_broker_field_is_null(field):
    m = full_m()
    sc = m["scenarios"]
    if field == "mem_baseline_mib":
        del sc["1"]
    elif field == "mem_per_partition_mib":
        del sc["2"]
    elif field == "mem_per_connection_mib":
        del sc["3"]
    elif field == "cpu_cores_per_mb_s":
        del sc["5"]["modes"]["combined"]
    elif field == "drain_mb_s":
        del sc["7"]
    elif field == "storage_bytes_per_data_byte":
        del m["fill"]["random"]["points"][1]
    else:
        m["fill"]["random"]["restarts"] = [r for r in m["fill"]["random"]["restarts"] if r["gb_retained"] == 0.0]
    doc = measure.build_candidate(m, CAND, "full", "/r", "d", "c")
    assert doc[field] is None
    assert doc["measured"] is False


def test_measured_false_on_failed_fit_reference_or_reduced():
    m = full_m()
    m["scenarios"]["8"]["passed"] = False
    assert measure.build_candidate(m, CAND, "full", "/r", "d", "c")["measured"] is False
    del m["scenarios"]["8"]
    assert measure.build_candidate(m, CAND, "full", "/r", "d", "c")["measured"] is False
    ref = dict(CAND, reference=True)
    d = measure.build_candidate(full_m(), ref, "full", "/r", "d", "c")
    assert d["measured"] is False and d["reference"] is True
    assert "experimental" in d["source"] and "not recommended for production" in d["source"]
    assert measure.build_candidate(full_m(), CAND, "reduced", "/r", "d", "c")["measured"] is False


def test_reduced_source_starts_with_smoke_text():
    d = measure.build_candidate(full_m(), CAND, "reduced", "/r", "d", "c")
    assert d["source"].startswith("SMOKE RUN, reduced steps, not a measurement")
    assert not measure.build_candidate(full_m(), CAND, "full", "/r", "d", "c")["source"].startswith("SMOKE")


def test_source_names_folder_date_commit_profile_and_carry_over():
    s = measure.build_candidate(full_m(), CAND, "full", "/the/run", "2026-12-19", "abc1234")["source"]
    for want in ("/the/run", "2026-12-19", "abc1234", "full", "were measured once, on the H1 box, and are used unchanged for region and HQ"):
        assert want in s


def test_low_r2_adds_warning():
    m = full_m()
    m["scenarios"]["2"]["fit"]["r2"] = 0.5
    assert "WARNING" in measure.build_candidate(m, CAND, "full", "/r", "d", "c")["source"]


def test_empty_results_are_all_null():
    d = measure.build_candidate({}, CAND, "full", "/r", "d", "c")
    assert d["measured"] is False
    assert all(d[k] is None for k in measure.BROKER_FIELDS)


def test_fit_ram_uses_edge_tier():
    m = full_m()
    want = 300 + 0.5 * 120 + 0.1 * 40
    assert measure.fit_ram_mib(m) == pytest.approx(want)


def test_docker_wrapper_refuses_foreign_objects():
    with pytest.raises(RuntimeError):
        measure.dk("kill", "-s", "KILL", "some-other-container")


def test_docker_wrapper_allows_the_yardstick_prefix(monkeypatch):
    seen = []
    monkeypatch.setattr(measure, "sh", lambda cmd, **k: seen.append(cmd))
    measure.dk("kill", "-s", "KILL", "yardstick-redpanda-broker")
    assert seen == [["docker", "kill", "-s", "KILL", "yardstick-redpanda-broker"]]


def _guard_accepts(monkeypatch, name):
    """True when the docker wrapper's guard lets `name` through. The guard is the oracle, so these
    tests follow its prefix and never repeat it."""
    monkeypatch.setattr(measure, "sh", lambda cmd, **k: None)
    try:
        measure.dk("inspect", name)
    except RuntimeError:
        return False
    return True


def test_every_compose_name_passes_the_docker_guard(monkeypatch):
    import yaml
    files = sorted((HERE / "brokers").glob("*.yml"))
    assert files, "no compose files found"
    for f in files:
        compose = yaml.safe_load(f.read_text())
        assert _guard_accepts(monkeypatch, compose.get("name", "")), f"{f.name}: project name"
        for service, spec in compose["services"].items():
            # A service with no container_name would get a name Docker Compose makes up, which the
            # wrapper could then not stop or remove.
            assert "container_name" in spec, f"{f.name}: service {service} has no container_name"
            assert _guard_accepts(monkeypatch, spec["container_name"]), f"{f.name}: {service}"


def test_every_candidate_container_is_in_its_compose_file_and_passes_the_guard(monkeypatch):
    import yaml
    used = set()
    for row, cand in measure.CANDIDATES.items():
        used.add(cand["compose"])
        compose = yaml.safe_load((HERE / "brokers" / cand["compose"]).read_text())
        declared = {spec.get("container_name") for spec in compose["services"].values()}
        for role, name in cand["containers"].items():
            assert name in declared, f"{row}: {role} container {name} is not in {cand['compose']}"
            assert _guard_accepts(monkeypatch, name), f"{row}: {role}"
    assert used == {f.name for f in (HERE / "brokers").glob("*.yml")}, "a compose file no candidate uses"


def test_the_guard_refuses_a_name_without_the_prefix(monkeypatch):
    assert not _guard_accepts(monkeypatch, "some-other-container")


# ---- durability settings ---------------------------------------------------------

BROKER_DIR = HERE / "brokers"


def _compose(name):
    import yaml
    return yaml.safe_load((BROKER_DIR / name).read_text())


def test_redpanda_compose_fsync_on():
    cmd = _compose("redpanda.yml")["services"]["broker"]["command"]
    assert "--unsafe-bypass-fsync=false" in cmd
    assert "--unsafe-bypass-fsync=true" not in cmd
    assert "--overprovisioned" in cmd


def test_redpanda_compose_developer_mode_off_and_memory():
    svc = _compose("redpanda.yml")["services"]["broker"]
    ep = svc["entrypoint"]
    assert ep[:2] == ["bash", "-c"] and ep[-1] == "rp"
    assert "rpk redpanda config set redpanda.developer_mode false" in ep[2] and "exec /entrypoint.sh" in ep[2]
    cmd = svc["command"]
    assert cmd[cmd.index("--memory") + 1] == "4G"
    assert "2G" not in cmd and "--smp" in cmd and "--reserve-memory" in cmd


def test_developer_mode_parse_three_cases():
    assert measure.parse_developer_mode("0\n", "") == "false (key absent)"
    assert measure.parse_developer_mode("1\n", "12:  developer_mode: false\n") == "false"
    assert measure.parse_developer_mode("1\n", "12:  developer_mode: true\n") == "true"


def test_redpanda_mode_fail_fast():
    ok = "/opt/redpanda/bin/redpanda redpanda --unsafe-bypass-fsync=false --smp 4"
    measure.check_redpanda_mode(ok, "false (key absent)")
    with pytest.raises(RuntimeError, match="unsafe-bypass-fsync=true"):
        measure.check_redpanda_mode(ok.replace("=false", "=true"), "false")
    with pytest.raises(RuntimeError, match="developer_mode true"):
        measure.check_redpanda_mode(ok, "true")


def test_cluster_properties_parse_and_record():
    import types
    vals = {"write_caching_default": '"false"', "topic_partitions_per_shard": "5000",
            "storage_min_free_bytes": "5368709120", "raft_replica_max_flush_delay_ms": "100",
            "raft_replica_max_pending_flush_bytes": "262144", "auto_create_topics_enabled": "false"}

    class C:
        def exec(self, role, script, timeout=300, check=True):
            if script.startswith("grep -c"):
                return types.SimpleNamespace(stdout="0\n", returncode=1)
            if script.startswith("grep -n"):
                return types.SimpleNamespace(stdout="", returncode=1)
            return types.SimpleNamespace(stdout=vals[script.split()[-1]] + "\n", returncode=0)

    info = measure.record_redpanda_mode(C(), "redpanda --unsafe-bypass-fsync=false")
    assert info["developer_mode"] == "false (key absent)"
    assert info["cluster"] == {k: v.strip('"') for k, v in vals.items()}
    assert info["cluster"]["storage_min_free_bytes"] == "5368709120"


@pytest.mark.parametrize("f", ["kafka.yml", "kafka-native.yml"])
def test_kafka_compose_flushes_every_message(f):
    assert _compose(f)["services"]["broker"]["environment"]["KAFKA_LOG_FLUSH_INTERVAL_MESSAGES"] == "1"


@pytest.mark.parametrize("cand,words", [("redpanda", ["fsync on", "write_caching_default false"]),
                                        ("kafka", ["log.flush.interval.messages=1"]),
                                        ("kafka-native", ["log.flush.interval.messages=1"]),
                                        ("nisshi", ["fsync=on", "synchronous_commit=on"])])
def test_candidate_note_names_durability(cand, words):
    for w in words:
        assert w in measure.CANDIDATES[cand]["note"]
    doc = measure.build_candidate({}, measure.CANDIDATES[cand], "reduced", "x", "2026-12-19", "abc")
    assert words[0] in doc["source"] and "SMOKE RUN" in doc["source"]


def test_no_power_cut_wording_for_sigkill():
    for fn in (measure.restart_once, measure.s6_restart):
        assert "process crash" in fn.__doc__ and "page cache survives" in fn.__doc__
    assert "power" not in pathlib.Path(measure.__file__).read_text().lower()


def test_running_line_parser_on_recorded_log():
    log = (HERE / "testdata" / "redpanda" / "container-log.txt").read_text()
    cmd = measure.parse_running_line(log)
    assert cmd.startswith("/opt/redpanda/bin/redpanda redpanda ")
    assert "--unsafe-bypass-fsync=false" in cmd
    assert measure.parse_running_line("nothing here\n") is None


def test_parse_config_value():
    assert measure.parse_config_value("false\n", "write_caching_default") == "false"
    assert measure.parse_config_value('"true"\n', "write_caching_default") == "true"
    assert measure.parse_config_value("KEY VALUE SOURCE\nwrite.caching false DEFAULT_CONFIG\n", "write.caching") == "false"


class FakeCtx:
    cname = "redpanda"

    def __init__(self, cluster, topics):
        self.cluster, self.topics, self.calls, self.m = cluster, topics, [], {}

    def exec(self, role, script, timeout=300, check=True):
        import types
        self.calls.append(script)
        if script == "rpk cluster config get write_caching_default":
            return types.SimpleNamespace(stdout=self.cluster + "\n", returncode=0)
        if script.startswith("rpk cluster config set write_caching_default false"):
            self.cluster = "false"
            return types.SimpleNamespace(stdout="", returncode=0)
        name = script.split()[-1]
        return types.SimpleNamespace(stdout=f"KEY VALUE SOURCE\nwrite.caching {self.topics[name]} DEFAULT_CONFIG\n", returncode=0)


def test_write_caching_false_is_left_alone():
    c = FakeCtx("false", {})
    info = measure.ensure_write_caching_off(c)
    assert info == {"write_caching_default": "false", "set_by_harness": False}
    assert not any("config set" in x for x in c.calls)


def test_write_caching_true_leads_to_set_call():
    c = FakeCtx("true", {})
    info = measure.ensure_write_caching_off(c)
    assert info["set_by_harness"] is True and info["write_caching_default"] == "true"
    assert info["write_caching_default_after"] == "false"
    assert any("config set write_caching_default false" in x for x in c.calls)


def test_topic_with_write_caching_on_fails():
    assert measure.check_topics_write_caching(FakeCtx("false", {"a": "false"}), ["a"]) == {"a": "false"}
    with pytest.raises(RuntimeError, match="write.caching is on"):
        measure.check_topics_write_caching(FakeCtx("false", {"a": "false", "b": "true"}), ["a", "b"])


class _FlushCtx:
    def compose(self, *args):
        doc = {"services": {"broker": {"environment": {"KAFKA_LOG_FLUSH_INTERVAL_MESSAGES": "1"}}}}
        return type("R", (), {"stdout": json.dumps(doc)})()


class _FakeAdmin:
    def __init__(self, entries=None, error=None):
        self.entries, self.error, self.asked = entries, error, []

    def describe_configs(self, resources, request_timeout):
        import weakref
        self.asked += resources
        admin = weakref.ref(self)  # like librdkafka: a future does not keep its client alive

        class Fut:
            def result(self, timeout):
                a = admin()
                if a is None:
                    raise RuntimeError("_DESTROY: the client was dropped before the result")
                if a.error:
                    raise a.error
                return a.entries
        return {r: Fut() for r in resources}


def test_kafka_flush_setting_reads_the_broker_over_the_client_listener(monkeypatch):
    from confluent_kafka.admin import ConfigResource
    entry = type("E", (), {"value": "1"})()
    asked = []

    def make():  # a fresh client each call, held only by the caller, as make_admin's is
        a = _FakeAdmin(entries={"log.flush.interval.messages": entry})
        a.asked = asked
        return a
    monkeypatch.setattr(measure, "make_admin", make)
    out = measure.kafka_flush_setting(_FlushCtx())
    assert out == {"log_flush_interval_messages_env": "1", "log_flush_interval_messages": "1"}
    assert [(r.restype, r.name) for r in asked] == [(ConfigResource.Type.BROKER, "1")]


def test_kafka_flush_setting_falls_back_to_the_environment(monkeypatch):
    monkeypatch.setattr(measure, "make_admin", lambda: _FakeAdmin(error=RuntimeError("no broker")))
    out = measure.kafka_flush_setting(_FlushCtx())
    assert out["log_flush_interval_messages_env"] == "1"
    assert out["log_flush_interval_messages"] is None
    assert "RuntimeError: no broker" in out["note"]


# ---- scenario 5 in parts (--cpu-modes) ---------------------------------------------

def _measure_args(*extra):
    import importlib.util
    spec = importlib.util.spec_from_file_location("edge_trial_cli", pathlib.Path(__file__).parent / "edge_trial.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cap = {}
    mod.measure = None
    import edge_trial.measure as mm
    orig = mm.main
    mm.main = lambda a: cap.setdefault("a", a) and 0
    try:
        mod.main(["measure", "--candidate", "redpanda", "--scenario", "5", "--out", "/x", *extra])
    finally:
        mm.main = orig
    return cap["a"]


def test_cpu_modes_cli_accepts_lists():
    assert _measure_args("--cpu-modes", "combined,write").cpu_modes == ["combined", "write"]
    assert _measure_args("--cpu-modes", "read").cpu_modes == ["read"]
    assert _measure_args().cpu_modes is None


@pytest.mark.parametrize("bad", ["fast", "", "write,fast"])
def test_cpu_modes_cli_rejects(bad):
    with pytest.raises(SystemExit) as e:
        _measure_args("--cpu-modes", bad)
    assert e.value.code == 2


def test_filter_cpu_modes_keeps_profile_order():
    prof = ["combined", "write", "read"]
    assert measure.filter_cpu_modes(prof, ["read", "combined"]) == ["combined", "read"]
    assert measure.filter_cpu_modes(prof, None) == prof
    assert measure.filter_cpu_modes(["combined"], ["read"]) == []


def _s5(modes, status="ok", ingest=None, t0="t0", t1="t1", **kw):
    return {"started": t0, "ended": t1, "wall_s": 10, "status": status, "ingest_max_mb_s": ingest,
            "modes": {m: {"points": [{"mult": 1, "tag": tag}]} for m, tag in modes.items()}, **kw}


def test_merge_s5_two_parts_make_all_modes():
    a = _s5({"combined": "a", "write": "a"}, ingest=5.0, t0="a0", t1="a1")
    b = _s5({"read": "b"}, ingest=None, t0="b0", t1="b1")
    r = measure.merge_s5(a, b, ["read"])
    assert set(r["modes"]) == {"combined", "write", "read"}
    assert r["status"] == "ok" and r["ingest_max_mb_s"] == 5.0
    assert (r["started"], r["ended"]) == ("a0", "b1")
    assert len(r["parts"]) == 2 and r["parts"][1]["cpu_modes"] == ["read"]


def test_merge_s5_rerun_replaces_points_and_max_ingest():
    a = _s5({"combined": "old", "write": "keep"}, ingest=5.0)
    b = _s5({"combined": "new"}, ingest=7.0)
    r = measure.merge_s5(a, b, ["combined"])
    assert r["modes"]["combined"]["points"][0]["tag"] == "new"
    assert r["modes"]["write"]["points"][0]["tag"] == "keep"
    assert r["ingest_max_mb_s"] == 7.0


def test_merge_s5_status_is_worst_of():
    a = _s5({"combined": "a"}, status="partial", stopped_by="hold")
    b = _s5({"read": "b"}, status="ok")
    r = measure.merge_s5(a, b, ["read"])
    assert r["status"] == "partial" and r["stopped_by"] == "hold"
    c = _s5({"write": "c"}, status="error", error="E: x")
    r = measure.merge_s5(r, c, ["write"])
    assert r["status"] == "error" and len(r["parts"]) == 3 and r["parts"][0]["stopped_by"] == "hold"
    d = measure.merge_s5(r, _s5({"write": "d"}), ["write"])
    assert d["status"] == "error"  # an earlier failed part is not forgotten


def test_merge_s5_without_cpu_modes_replaces():
    a = _s5({"combined": "a", "write": "a"})
    b = _s5({"combined": "b"})
    assert measure.merge_s5(a, b, None) is b


def test_build_candidate_missing_cpu_mode_is_incomplete():
    m = full_m()
    sc5 = m["scenarios"]["5"]
    assert set(sc5["modes"]) >= {"combined"}
    sc5["modes"].pop("read", None)
    doc = measure.build_candidate(m, CAND, "full", "/run", "2026-12-19", "abc1234")
    assert doc["measured"] is False


def test_build_candidate_records_a_crashed_fit_check_as_not_run():
    m = full_m()
    m["scenarios"]["8"] = {"passed": False, "run_error": "runner died with signal 11 (SIGSEGV)", "why": ["run failed"]}
    src = measure.build_candidate(m, CAND, "full", "/run", "2026-12-19", "abc1234")["source"]
    assert "Fit check (scenario 8) not run: the meter's own client crashed (runner died with signal 11 (SIGSEGV))" in src
    assert "did not pass or has not run" not in src


def test_build_candidate_keeps_the_fit_line_without_a_crash():
    m = full_m()
    m["scenarios"]["8"] = {"passed": False, "why": ["OOM kill"]}
    src = measure.build_candidate(m, CAND, "full", "/run", "2026-12-19", "abc1234")["source"]
    assert "not run: the meter's own client crashed" not in src


def test_build_candidate_records_the_candidates_minimum_memory():
    cand = dict(CAND, min_limit_mib=1536, min_limit_why="-Xmx1g heap plus 512 MiB")
    src = measure.build_candidate(full_m(), cand, "full", "/run", "2026-12-19", "abc1234")["source"]
    assert "This candidate's minimum memory is 1536 MiB (-Xmx1g heap plus 512 MiB)" in src
    assert "minimum memory" not in measure.build_candidate(full_m(), CAND, "full", "/r", "d", "c")["source"]


def test_every_minimum_says_why():
    for key, cand in measure.CANDIDATES.items():
        if cand.get("min_limit_mib"):
            assert cand.get("min_limit_why"), key


# ---- fill state across a fresh volume ----------------------------------------------

class FillCtx:
    def __init__(self, m=None, running=True):
        self.m = m if m is not None else {}
        self._running = running
        self.fresh_calls = 0

    def running(self):
        return self._running

    def fresh(self):
        self.fresh_calls += 1


@pytest.fixture
def fake_fill(monkeypatch):
    monkeypatch.setattr(measure, "load_json", lambda *a: {"topics": {n: {"partitions": 1, "config": {}}
                                                                      for n in measure.FILL_TOPICS}})
    monkeypatch.setattr(measure, "make_topics", lambda *a, **k: None)
    monkeypatch.setattr(measure, "stored_bytes", lambda ctx: (7, 1))


def test_fill_state_keeps_other_fillers_points(fake_fill):
    ctx = FillCtx()
    r = measure.fill_state(ctx, "random")
    r["points"].append({"payload_bytes": 1e9, "stored_bytes_net": 1.1e9})
    assert measure.fill_state(ctx, "random") is r  # live: continued
    t = measure.fill_state(ctx, "text")
    assert ctx.fresh_calls == 2 and t["points"] == []
    assert ctx.m["fill"]["random"]["points"] and ctx.m["fill"]["random"]["closed"] is True
    assert "closed_at" in ctx.m["fill"]["random"] and not t.get("closed")
    measure.fill_state(ctx, "random")  # and the reverse: text keeps its record, closed
    assert ctx.m["fill"]["text"]["closed"] is True


def test_fill_state_resume_closed_starts_over(fake_fill):
    ctx = FillCtx()
    r = measure.fill_state(ctx, "random")
    r["points"].append({"payload_bytes": 1e9, "stored_bytes_net": 1.1e9})
    r["payload_bytes"] = 5
    measure.fill_state(ctx, "text")
    again = measure.fill_state(ctx, "random")
    assert again["payload_bytes"] == 0 and again["points"] == [] and not again.get("closed")
    hist = ctx.m["fill_history"]
    assert len(hist) == 1 and hist[0]["points"] and hist[0]["closed"] and hist[0]["payload_bytes"] == 5
    assert measure.fill_state(ctx, "text", init=False) is None  # closed is not live


def test_fill_state_wiped_volume_closes_and_restarts(fake_fill):
    ctx = FillCtx()
    r = measure.fill_state(ctx, "random")
    r["points"].append({"x": 1})
    ctx.m["fill_volume_wiped"] = True
    n = measure.fill_state(ctx, "random")
    assert n is not r and "fill_volume_wiped" not in ctx.m
    assert ctx.m["fill_history"][0]["points"] == [{"x": 1}]


def test_derive_reads_closed_and_live_fill():
    m = full_m()
    m["fill"]["random"]["closed"] = True
    m["fill"]["random"]["closed_at"] = "t"
    d = measure.derive(m, CAND)
    assert d["storage_bytes_per_data_byte"] == pytest.approx(1.1)
    assert d["storage_bytes_per_data_byte_text"] == pytest.approx(0.5)


def test_s6_does_not_run_on_a_closed_random_state(fake_fill):
    ctx = FillCtx()
    ctx.a = type("A", (), {"fill_step": 40.0})()
    r = measure.fill_state(ctx, "random")
    r["payload_bytes"] = 40 * measure.GB
    measure.fill_state(ctx, "text")  # closes random
    with pytest.raises(RuntimeError, match="run scenario 4"):
        measure.s6_restart(ctx, {})


@pytest.mark.parametrize("row", ["redpanda", "redpanda-edge"])
def test_redpanda_min_limit_covers_its_memory_flag(row):
    # Scenario 8 starts the broker under max(min_limit_mib, the computed RAM). Seastar needs the whole
    # --memory free at start, so a min_limit_mib below --memory plus headroom makes the broker exit.
    import yaml
    compose = yaml.safe_load((HERE / "brokers" / measure.CANDIDATES[row]["compose"]).read_text())
    cmd = [str(a) for a in compose["services"]["broker"]["command"]]
    mem = cmd[cmd.index("--memory") + 1]
    assert mem[-1] in "GM"
    mib = int(mem[:-1]) * (1024 if mem[-1] == "G" else 1)
    assert measure.CANDIDATES[row]["min_limit_mib"] >= mib + 512


def test_kafka_min_limit_covers_its_heap():
    # Kafka runs with a fixed heap, as Redpanda runs with a fixed --memory: scenario 8 must not start it
    # under a limit smaller than the heap it was told to use.
    env = _compose("kafka.yml")["services"]["broker"]["environment"]
    xmx = [o for o in env["KAFKA_HEAP_OPTS"].split() if o.startswith("-Xmx")][0][4:]
    assert xmx[-1] in "gm"
    mib = int(xmx[:-1]) * (1024 if xmx[-1] == "g" else 1)
    assert measure.CANDIDATES["kafka"]["min_limit_mib"] >= mib + 512


def test_redpanda_edge_is_the_redpanda_row_at_edge_size():
    full, edge = _compose("redpanda.yml")["services"]["broker"], _compose("redpanda-edge.yml")["services"]["broker"]
    def arg(cmd, flag):
        return str(cmd[cmd.index(flag) + 1])
    assert (arg(edge["command"], "--smp"), arg(edge["command"], "--memory"), str(edge["cpus"])) == ("1", "1G", "1")
    for k in ("image", "entrypoint", "ulimits", "ports", "healthcheck", "cpuset", "mem_limit"):
        assert edge[k] == full[k], k
    strip = {"--smp", "--memory"}
    rest = lambda c: [str(a) for i, a in enumerate(c) if a not in strip and (i == 0 or c[i - 1] not in strip)]
    assert rest(edge["command"]) == rest(full["command"])
    assert "redpanda-edge" in measure.REDPANDA_ROWS


def test_provisional_and_floor_written():
    doc = measure.build_candidate(full_m(), CAND, "full", "/run", "2026-12-21", "abc1234")
    assert doc["provisional"] is False and "provenance" not in doc
    rp = measure.CANDIDATES["redpanda"]
    doc = measure.build_candidate(full_m(), rp, "full", "/run", "2026-12-21", "abc1234",
                                  provenance="run /run; suite e873499, not reviewed; harness 7ee778b and ef07d35")
    assert doc["provisional"] is True and doc["provenance"].startswith("run /run")
    assert doc["mem_floor_mib_per_core"] == 1024
    assert set(doc) <= set(measure.SCHEMA_FIELDS) | set(measure.OPTIONAL_FIELDS)
    for row in ("kafka", "kafka-native", "nisshi"):
        assert "mem_floor_mib_per_core" not in measure.CANDIDATES[row]
    edge = measure.build_candidate(full_m(), measure.CANDIDATES["redpanda-edge"], "full", "/run", "2026-12-21", "abc1234")
    assert "box 1 core" in edge["source"] and edge["mem_floor_mib_per_core"] == 1024


def test_edge_sized_row_writes_broker_cores_and_tiers():
    cand = measure.CANDIDATES["redpanda-edge"]
    doc = measure.build_candidate(full_m(), cand, "full", "/run", "2026-12-22", "abc1234")
    assert doc["broker_cores"] == 1 and doc["tiers"] == ["edge"]
    assert set(doc) <= set(measure.SCHEMA_FIELDS) | set(measure.OPTIONAL_FIELDS)
    other = measure.build_candidate(full_m(), CAND, "full", "/run", "2026-12-22", "abc1234")
    assert "broker_cores" not in other and "tiers" not in other


# ---- end offsets wait out a partition with no leader yet -----------------------------------------------
class _FakeConsumer:
    """Stands in for confluent_kafka.Consumer: one topic, one partition; the first `fail` watermark reads raise."""

    def __init__(self, err_code, fail):
        from confluent_kafka import KafkaError
        self.err, self.fail, self.calls = KafkaError(err_code), fail, 0

    def list_topics(self, timeout):
        from types import SimpleNamespace as NS
        return NS(topics={"t": NS(error=None, partitions={0: None})})

    def get_watermark_offsets(self, tp, timeout, cached):
        from confluent_kafka import KafkaException
        self.calls += 1
        if self.calls <= self.fail:
            raise KafkaException(self.err)
        return 0, 42

    def close(self):
        pass


def _patch_consumer(monkeypatch, fake):
    import confluent_kafka
    monkeypatch.setattr(confluent_kafka, "Consumer", lambda conf: fake)


def test_end_offsets_waits_for_a_leader(monkeypatch):
    from confluent_kafka import KafkaError
    fake = _FakeConsumer(KafkaError.NOT_LEADER_FOR_PARTITION, fail=2)
    _patch_consumer(monkeypatch, fake)
    got = measure.end_offsets(["t"], timeout_s=5, retry_every_s=0.01)
    assert got["parts"] == {("t", 0): 42} and fake.calls == 3


def test_end_offsets_raises_any_other_error(monkeypatch):
    import pytest
    from confluent_kafka import KafkaError, KafkaException
    fake = _FakeConsumer(KafkaError.TOPIC_AUTHORIZATION_FAILED, fail=1)
    _patch_consumer(monkeypatch, fake)
    with pytest.raises(KafkaException):
        measure.end_offsets(["t"], timeout_s=5, retry_every_s=0.01)
    assert fake.calls == 1


def test_end_offsets_gives_up_at_the_deadline(monkeypatch):
    import pytest
    from confluent_kafka import KafkaError, KafkaException
    fake = _FakeConsumer(KafkaError.LEADER_NOT_AVAILABLE, fail=10**6)
    _patch_consumer(monkeypatch, fake)
    with pytest.raises(KafkaException):
        measure.end_offsets(["t"], timeout_s=0.2, retry_every_s=0.05)
    assert 1 < fake.calls < 10


# Scenario 8 runs the load in a spawned child, so a client-library crash ends that run and not the meter.
def _returns(x):
    return {"twice": x * 2}


def _raises(x):
    raise RuntimeError(f"no broker for {x}")


def _segfaults(x):
    import os
    import signal
    os.kill(os.getpid(), signal.SIGSEGV)


def _leaves_a_worker_then_segfaults(path):
    import os
    import signal
    import subprocess
    worker = subprocess.Popen(["sleep", "60"])
    pathlib.Path(path).write_text(str(worker.pid))
    os.kill(os.getpid(), signal.SIGSEGV)


def test_run_isolated_returns_the_result():
    assert measure.run_isolated(_returns, 21) == ({"twice": 42}, None)


def test_run_isolated_reports_an_exception():
    assert measure.run_isolated(_raises, "s8") == (None, "RuntimeError: no broker for s8")


def _reads_the_probe(_):
    return getattr(measure, "_isolated_probe", None)


def test_run_isolated_starts_a_fresh_interpreter():
    # Not a fork: nothing the parent set up (a Kafka client's threads included) is copied into the child.
    measure._isolated_probe = "set in the parent"
    try:
        assert measure.run_isolated(_reads_the_probe, None) == (None, None)
    finally:
        del measure._isolated_probe


def _fitcheck_child_view(arg):
    # What _fitcheck_run sees in the child, up to the point where it would start the load.
    from edge_trial import run
    ns, phases = arg
    measure._install_fitcheck_phases(phases)
    return ns.container, ns.phases, run.PHASE_LISTS[ns.phases](ns)


def test_fitcheck_args_and_phases_reach_the_spawned_child():
    # The child gets its arguments by pickling, and imports the runner afresh: a phase list set in
    # the parent is not there, so it travels with the arguments.
    ns = measure._fitcheck_namespace("broker-x", "/nonexistent/fitcheck")
    phases = [{"name": "steady", "mult": 1.0, "bridge": True, "max_s": 5}]
    assert measure.run_isolated(_fitcheck_child_view, (ns, phases)) == (
        ("broker-x", "fitcheck", phases), None)


def test_run_isolated_survives_a_segfault(capfd):
    summary, err = measure.run_isolated(_segfaults, None)
    assert summary is None
    assert err == "runner died with signal 11 (SIGSEGV)"
    assert "_segfaults" in capfd.readouterr().err  # the child's stack, for the step's log


def test_run_isolated_kills_what_the_child_left_running(tmp_path):
    import os
    import time
    pid_file = tmp_path / "worker.pid"
    _, err = measure.run_isolated(_leaves_a_worker_then_segfaults, str(pid_file))
    assert err.startswith("runner died with signal 11")
    pid = int(pid_file.read_text())
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the child's worker outlived it")


def test_host_info_platform_from_environment(monkeypatch):
    import platform
    monkeypatch.setenv("EDGE_TRIAL_PLATFORM", "container, not a VM")
    assert measure.host_info()["platform"] == "container, not a VM"
    monkeypatch.delenv("EDGE_TRIAL_PLATFORM")
    assert measure.host_info()["platform"] == platform.platform()


def test_compose_files_require_broker_cpuset():
    files = sorted((HERE / "brokers").glob("*.yml"))
    assert len(files) == 5
    for f in files:
        text = f.read_text()
        assert "${BROKER_CPUSET:?" in text, f.name
        assert "BROKER_CPUSET:-" not in text, f.name
