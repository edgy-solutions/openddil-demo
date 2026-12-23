"""Pure tests for the hero suite run record and the runner's wiring (made-up results)."""
import ast
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SUITE_DIR = Path(__file__).resolve().parent / "hero_scenario_v3"
sys.path.insert(0, str(SUITE_DIR))

import run_record as rr  # noqa: E402
import run_all  # noqa: E402

TOP_KEYS = {"schema", "suite", "started_at", "finished_at", "duration_s",
            "exit_code", "timeout_s", "gate", "counts", "tests", "versions"}
ENTRY_KEYS = {"name", "outcome", "duration_s", "skip_reason", "last_line"}
VERSION_KEYS = {"repo_commit", "repo_dirty", "compose_dir_is_repo_dir", "chart_version", "images"}
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


# a ------------------------------------------------------------------------
def test_build_record_four_results():
    tests = [
        rr.entry_for("test_01.py", "PASS", "PASS: ok", 1.23456),
        rr.entry_for("test_02.py", "SKIP", "SKIP: no Playwright binary", 0.5),
        rr.entry_for("test_03.py", "FAIL", "FAIL: bad", 2.0),
        rr.entry_for("test_04.py", "TIMEOUT", "exceeded 300s", 300.0),
    ]
    rec = rr.build_record(
        started_at=1_700_000_000, finished_at=1_700_000_010,
        gate={"outcome": "passed", "duration_s": 1.5}, tests=tests,
        timeout_s=300, exit_code=1, versions={})
    assert set(rec) == TOP_KEYS
    assert [t["outcome"] for t in rec["tests"]] == ["PASS", "SKIP", "FAIL", "TIMEOUT"]
    assert [t["duration_s"] for t in rec["tests"]] == [1.235, 0.5, 2.0, 300.0]
    assert [t["skip_reason"] for t in rec["tests"]] == [None, "no Playwright binary", None, None]
    for t in rec["tests"]:
        assert set(t) == ENTRY_KEYS
    assert rec["counts"] == {"PASS": 1, "SKIP": 1, "FAIL": 1, "TIMEOUT": 1, "NOT_RUN": 0}
    assert rec["exit_code"] == 1
    assert rec["timeout_s"] == 300
    assert rec["started_at"] == "2023-11-14T22:13:20Z"
    assert rec["finished_at"] == "2023-11-14T22:13:30Z"
    assert TIME_RE.match(rec["started_at"]) and TIME_RE.match(rec["finished_at"])
    assert rec["duration_s"] == 10.0
    assert rec["gate"] == {"outcome": "passed", "duration_s": 1.5}


def test_not_run_entry_has_no_duration():
    e = rr.entry_for("test_01.py", "NOT_RUN", "", None)
    assert e["duration_s"] is None and e["skip_reason"] is None


# b ------------------------------------------------------------------------
def test_skip_reason():
    assert rr.skip_reason("SKIP", "SKIP: no Playwright binary") == "no Playwright binary"
    assert rr.skip_reason("SKIP", "SKIP:") == ""
    assert rr.skip_reason("PASS", "PASS: fine") is None
    assert rr.skip_reason("FAIL", "FAIL: SKIP: x") is None
    assert rr.skip_reason("TIMEOUT", "exceeded 300s") is None


# c ------------------------------------------------------------------------
def test_unknown_outcome_raises():
    with pytest.raises(ValueError):
        rr.entry_for("test_01.py", "MAYBE", "", 1.0)


# d ------------------------------------------------------------------------
MARKER = "MARKER-STDOUT-TEXT"
SHA = "a" * 40


def fake_run(images_out='[]', git_code=0, status_out="", compose_code=0):
    def run(cmd, cwd):
        if cmd[:2] == ["git", "rev-parse"]:
            return git_code, SHA + "\n"
        if cmd[:2] == ["git", "status"]:
            return git_code, status_out
        return compose_code, images_out
    return run


def versions(run, env=None):
    return rr.collect_versions(repo_dir="r", compose_dir="c", env=env or {}, run=run)


def check_shape(v):
    assert set(v) == VERSION_KEYS
    for item in v.values():
        assert set(item) == {"value", "unknown_because"}
        assert MARKER not in str(item["unknown_because"])


def test_versions_all_known():
    out = json.dumps([
        {"ContainerName": "b", "Repository": "r2", "Tag": "1", "ID": "i2"},
        {"ContainerName": "a", "Repository": "r1", "Tag": "2"},
    ])
    v = versions(fake_run(images_out=out, status_out=" M x\n"),
                 {"HERO_CHART_VERSION": "1.2.3"})
    check_shape(v)
    assert v["repo_commit"] == {"value": SHA, "unknown_because": None}
    assert v["repo_dirty"] == {"value": True, "unknown_because": None}
    assert v["chart_version"] == {"value": "1.2.3", "unknown_because": None}
    assert v["images"]["unknown_because"] is None
    assert v["images"]["value"] == [
        {"container": "a", "repository": "r1", "tag": "2", "id": None},
        {"container": "b", "repository": "r2", "tag": "1", "id": "i2"},
    ]


def test_versions_clean_tree():
    assert versions(fake_run())["repo_dirty"] == {"value": False, "unknown_because": None}


def test_versions_git_missing():
    def run(cmd, cwd):
        if cmd[0] == "git":
            raise FileNotFoundError(MARKER)
        return 0, "[]"
    v = versions(run)
    check_shape(v)
    for k in ("repo_commit", "repo_dirty"):
        assert v[k]["value"] is None
        assert v[k]["unknown_because"] == "FileNotFoundError"


def test_versions_timeout_and_nonzero_exit():
    def run(cmd, cwd):
        if cmd[0] == "docker":
            raise subprocess.TimeoutExpired(cmd, 30)
        return 3, MARKER
    v = versions(run)
    check_shape(v)
    assert v["repo_commit"] == {"value": None, "unknown_because": "exit 3"}
    assert v["repo_dirty"] == {"value": None, "unknown_because": "exit 3"}
    assert v["images"] == {"value": None, "unknown_because": "TimeoutExpired"}
    v = versions(fake_run(compose_code=5, images_out=MARKER))
    assert v["images"] == {"value": None, "unknown_because": "exit 5"}


@pytest.mark.parametrize("env", [{}, {"HERO_CHART_VERSION": ""}])
def test_versions_chart_unset_or_empty(env):
    v = versions(fake_run(), env)
    check_shape(v)
    assert v["chart_version"] == {"value": None,
                                  "unknown_because": "HERO_CHART_VERSION not set"}


def test_versions_compose_forms():
    objs = [{"ContainerName": "b", "Repository": "x", "Tag": "t", "ID": "1"},
            {"ContainerName": "a", "Repository": "y", "Tag": "t", "ID": "2"}]
    lines = "\n".join(json.dumps(o) for o in objs) + "\n"
    v = versions(fake_run(images_out=lines))
    check_shape(v)
    assert [i["container"] for i in v["images"]["value"]] == ["a", "b"]
    v = versions(fake_run(images_out="[]"))
    check_shape(v)
    assert v["images"] == {"value": [], "unknown_because": None}
    for garbage in (MARKER, '{"a": 1}\n' + MARKER, "[1, 2]", '"text"', ""):
        v = versions(fake_run(images_out=garbage))
        check_shape(v)
        assert v["images"] == {"value": None, "unknown_because": "unrecognised output"}


# e ------------------------------------------------------------------------
RECORD = rr.build_record(started_at=1_700_000_000, finished_at=1_700_000_001,
                         gate={"outcome": "passed", "duration_s": 0.1},
                         tests=[], timeout_s=300, exit_code=0, versions={})


def test_write_record_roundtrip(tmp_path):
    p = rr.write_record(RECORD, tmp_path)
    assert json.loads(p.read_text()) == RECORD
    assert p.read_text().endswith("\n")
    assert list(tmp_path.iterdir()) == [p]
    assert p.name.startswith("hero-run-20231114T221320Z-")
    assert p.name.endswith(".json")


def test_write_record_has_an_ordinary_file_mode(tmp_path):
    plain = tmp_path / "plain"
    plain.write_text("x")
    p = rr.write_record(RECORD, tmp_path, name="x.json")
    assert stat.S_IMODE(p.stat().st_mode) == stat.S_IMODE(plain.stat().st_mode)


def test_write_record_creates_folder(tmp_path):
    d = tmp_path / "a" / "b"
    p = rr.write_record(RECORD, d, name="x.json")
    assert p == d / "x.json" and json.loads(p.read_text()) == RECORD


def test_write_record_on_a_file_raises(tmp_path):
    f = tmp_path / "afile"
    f.write_text("x")
    with pytest.raises(OSError):
        rr.write_record(RECORD, f)
    assert [p.name for p in tmp_path.iterdir()] == ["afile"]
    assert f.read_text() == "x"


def test_write_record_cleans_temp_on_failure(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError("no")
    monkeypatch.setattr(rr.os, "replace", boom)
    with pytest.raises(OSError):
        rr.write_record(RECORD, tmp_path)
    assert list(tmp_path.iterdir()) == []


# f ------------------------------------------------------------------------
NAMES = ["test_01_a.py", "test_02_b.py", "test_03_c.py"]


@pytest.fixture
def wired(monkeypatch, tmp_path):
    state = {"gate": True, "results": {}}
    monkeypatch.setattr(run_all, "wait_for_pipeline_ready", lambda: state["gate"])
    monkeypatch.setattr(run_all, "discover", lambda: list(NAMES))

    def fake_one(script, *a, **k):
        v, line = state["results"].get(script, ("PASS", "PASS: ok"))
        return script, v, line
    monkeypatch.setattr(run_all, "run_one", fake_one)

    def fake_versions_run(cmd, cwd):
        raise FileNotFoundError("none")
    monkeypatch.setattr(rr, "run", fake_versions_run)
    monkeypatch.setenv("HERO_RUN_RECORD_DIR", str(tmp_path))
    return state


def records(tmp_path):
    files = sorted(tmp_path.glob("hero-run-*.json"))
    return [json.loads(f.read_text()) for f in files], files


def test_main_all_pass(wired, tmp_path, capsys):
    assert run_all.main() == 0
    recs, files = records(tmp_path)
    assert len(recs) == 1 and len(list(tmp_path.iterdir())) == 1
    rec = recs[0]
    assert rec["exit_code"] == 0 and rec["gate"]["outcome"] == "passed"
    assert [t["name"] for t in rec["tests"]] == NAMES
    for t in rec["tests"]:
        assert isinstance(t["duration_s"], float) and t["duration_s"] >= 0
    assert rec["counts"]["PASS"] == 3
    assert rec["versions"]["repo_commit"]["value"] is None
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert last == f"Run record: {files[0]}"


def test_main_fail_and_skip(wired, tmp_path):
    wired["results"]["test_02_b.py"] = ("FAIL", "FAIL: broke")
    wired["results"]["test_03_c.py"] = ("SKIP", "SKIP: no GPU")
    assert run_all.main() == 1
    rec = records(tmp_path)[0][0]
    assert rec["exit_code"] == 1
    by = {t["name"]: t for t in rec["tests"]}
    assert by["test_02_b.py"]["outcome"] == "FAIL"
    assert by["test_03_c.py"]["skip_reason"] == "no GPU"


def test_main_timeout(wired, tmp_path):
    # a TIMEOUT alone fails the run: exit 1, recorded as its own outcome
    wired["results"]["test_02_b.py"] = ("TIMEOUT", "exceeded 300s")
    assert run_all.main() == 1
    rec = records(tmp_path)[0][0]
    assert rec["exit_code"] == 1
    by = {t["name"]: t for t in rec["tests"]}
    assert by["test_02_b.py"]["outcome"] == "TIMEOUT"
    assert by["test_02_b.py"]["skip_reason"] is None
    assert rec["counts"] == {"PASS": 2, "SKIP": 0, "FAIL": 0, "TIMEOUT": 1, "NOT_RUN": 0}


def test_main_gate_failure(wired, tmp_path):
    wired["gate"] = False
    assert run_all.main() == 2
    rec = records(tmp_path)[0][0]
    assert rec["exit_code"] == 2
    assert rec["gate"]["outcome"] == "failed"
    assert [t["outcome"] for t in rec["tests"]] == ["NOT_RUN"] * 3
    assert [t["duration_s"] for t in rec["tests"]] == [None] * 3
    assert rec["counts"]["NOT_RUN"] == 3


@pytest.mark.parametrize("gate,code", [(True, 0), (False, 2)])
def test_main_write_failure_keeps_exit_code(wired, tmp_path, monkeypatch, capsys, gate, code):
    wired["gate"] = gate
    f = tmp_path / "afile"
    f.write_text("x")
    monkeypatch.setenv("HERO_RUN_RECORD_DIR", str(f))
    assert run_all.main() == code
    cap = capsys.readouterr()
    assert "RUN RECORD NOT WRITTEN" in cap.err
    assert "Run record:" not in cap.out


@pytest.mark.parametrize("gate,code", [(True, 0), (False, 2)])
def test_main_record_fault_keeps_exit_code_and_is_seen(wired, monkeypatch, capsys, tmp_path, gate, code):
    wired["gate"] = gate

    def boom(**k):
        raise RuntimeError("a fault in the record code")
    monkeypatch.setattr(rr, "build_record", boom)
    assert run_all.main() == code
    cap = capsys.readouterr()
    assert "RUN RECORD NOT WRITTEN: RuntimeError" in cap.err
    assert "Traceback" in cap.err
    assert "Run record:" not in cap.out
    assert records(tmp_path)[0] == []


def test_main_times_the_gate_and_each_test(wired, monkeypatch, tmp_path):
    """A made-up clock that only the gate and the tests move: the record
    holds exactly what each took, and when the run started."""
    now = [100.0]
    took = {"test_01_a.py": 1.25, "test_02_b.py": 0.5, "test_03_c.py": 3.0}

    def gate():
        now[0] += 2.5
        return True

    def one(script, *a, **k):
        now[0] += took[script]
        return script, "PASS", "PASS: ok"
    monkeypatch.setattr(run_all, "wait_for_pipeline_ready", gate)
    monkeypatch.setattr(run_all, "run_one", one)
    monkeypatch.setattr(run_all, "time", SimpleNamespace(
        time=lambda: 1700000000.0, monotonic=lambda: now[0]))
    assert run_all.main() == 0
    rec = records(tmp_path)[0][0]
    assert rec["gate"] == {"outcome": "passed", "duration_s": 2.5}
    assert [(t["name"], t["duration_s"]) for t in rec["tests"]] == list(took.items())
    assert rec["started_at"] == "2023-11-14T22:13:20Z"


def test_versions_say_whether_compose_runs_in_this_checkout(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    same = rr.collect_versions(repo_dir=tmp_path, compose_dir=tmp_path / "." , env={}, run=fake_run())
    diff = rr.collect_versions(repo_dir=tmp_path, compose_dir=other, env={}, run=fake_run())
    assert same["compose_dir_is_repo_dir"] == {"value": True, "unknown_because": None}
    assert diff["compose_dir_is_repo_dir"] == {"value": False, "unknown_because": None}


# g ------------------------------------------------------------------------
def test_run_record_imports_no_suite_modules():
    tree = ast.parse((SUITE_DIR / "run_record.py").read_text())
    names = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            names |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            names.add((n.module or "").split(".")[0])
    assert names
    assert not names & {"_helpers", "run_all"}


# h ------------------------------------------------------------------------
def _pid_gone(pid):
    """True when the process no longer exists, or is only a zombie or dead."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return True  # reaped between the two checks
    except (OSError, IndexError):
        return False
    return state in ("Z", "X", "x")


# Long enough for a loaded machine to start the script and its child before
# the kill. The kill is SIGKILL to the whole group, so once run_one returns
# nothing can still write the pid file: waiting for it afterwards would not
# help, and a script killed before it wrote the pid is a too-short window.
REAL_TIMEOUT_S = 3


def _hang_script(tmp_path, print_first):
    """Write a script that hangs, with one child that sleeps; return the pid file."""
    pid_file = tmp_path / "child.pid"
    lines = ["import subprocess, sys, time"]
    if print_first:
        lines.append("print('started', flush=True)")
    lines += [
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],",
        "                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)",
        # written whole or not at all, so a kill mid-write leaves no empty file
        f"open({str(pid_file) + '.part'!r}, 'w').write(str(child.pid))",
        f"import os; os.replace({str(pid_file) + '.part'!r}, {str(pid_file)!r})",
        "time.sleep(60)",
    ]
    (tmp_path / "hang_test.py").write_text("\n".join(lines) + "\n")
    return pid_file


def _kill_left_over(pid_file, pid):
    if pid is None and pid_file.exists():
        pid = int(pid_file.read_text() or 0) or None
    if pid:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass


def _run_real_timeout(tmp_path, monkeypatch, print_first):
    """Run the real run_one on a script that hangs, with one child that sleeps."""
    pid_file = _hang_script(tmp_path, print_first)
    monkeypatch.setattr(run_all, "HERE", tmp_path)
    pid = None
    try:
        t0 = time.monotonic()
        result = run_all.run_one("hang_test.py", timeout_s=REAL_TIMEOUT_S)
        elapsed = time.monotonic() - t0
        assert pid_file.exists(), (
            f"the script was killed before it started its child: the machine "
            f"took over {REAL_TIMEOUT_S}s to start it")
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 5
        while not _pid_gone(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert _pid_gone(pid), f"child {pid} survived the timeout kill"
        assert elapsed < 20
        return result
    finally:
        _kill_left_over(pid_file, pid)


@pytest.mark.skipif(os.name == "nt", reason="process groups differ on Windows")
def test_run_one_real_timeout_kills_children_and_keeps_last_line(tmp_path, monkeypatch):
    script, verdict, msg = _run_real_timeout(tmp_path, monkeypatch, print_first=True)
    assert script == "hang_test.py"
    assert verdict == "TIMEOUT"
    assert f"exceeded {REAL_TIMEOUT_S}s and was killed with its children" in msg
    assert "last output: started" in msg


@pytest.mark.skipif(os.name == "nt", reason="process groups differ on Windows")
def test_run_one_real_timeout_with_no_output(tmp_path, monkeypatch):
    _, verdict, msg = _run_real_timeout(tmp_path, monkeypatch, print_first=False)
    assert verdict == "TIMEOUT"
    assert f"exceeded {REAL_TIMEOUT_S}s and was killed with its children" in msg
    assert msg.endswith("no output at all")


@pytest.mark.skipif(os.name == "nt", reason="process groups differ on Windows")
def test_main_writes_timeout_for_a_real_timed_out_scenario(tmp_path, monkeypatch):
    # The real run_one's timeout branch, through main and the written record.
    # run_one's default timeout is bound when the module loads, so main's call
    # is wrapped to pass the short one; everything else is main's own path.
    scripts = tmp_path / "scripts"
    out = tmp_path / "out"
    scripts.mkdir()
    out.mkdir()
    pid_file = _hang_script(scripts, print_first=True)
    monkeypatch.setattr(run_all, "HERE", scripts)
    monkeypatch.setattr(run_all, "wait_for_pipeline_ready", lambda: True)
    monkeypatch.setattr(run_all, "discover", lambda: ["hang_test.py"])
    real_one = run_all.run_one
    monkeypatch.setattr(run_all, "run_one",
                        lambda script: real_one(script, timeout_s=REAL_TIMEOUT_S))

    def fake_versions_run(cmd, cwd):
        raise FileNotFoundError("none")
    monkeypatch.setattr(rr, "run", fake_versions_run)
    monkeypatch.setenv("HERO_RUN_RECORD_DIR", str(out))
    try:
        assert run_all.main() == 1
    finally:
        _kill_left_over(pid_file, None)
    recs, _ = records(out)
    assert len(recs) == 1
    rec = recs[0]
    assert rec["exit_code"] == 1
    assert rec["counts"] == {"PASS": 0, "SKIP": 0, "FAIL": 0, "TIMEOUT": 1, "NOT_RUN": 0}
    (entry,) = rec["tests"]
    assert entry["name"] == "hang_test.py"
    assert entry["outcome"] == "TIMEOUT"
    assert entry["skip_reason"] is None
    assert f"exceeded {REAL_TIMEOUT_S}s and was killed with its children" in entry["last_line"]
    assert "last output: started" in entry["last_line"]
    assert entry["duration_s"] >= REAL_TIMEOUT_S - 0.5
