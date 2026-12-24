"""Unit tests: the per-variant interlock rule loader and its startup wiring (ADR-0052).

`tmp_path` only. No container, no port, no network, no database. One test
starts a second interpreter to ask what the module read from the environment.
"""
from __future__ import annotations

import inspect
import logging
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import interlock  # noqa: E402
import intake  # noqa: E402
from interlock import (  # noqa: E402
    AssetState, Rule, RulesError, load_rules, rules_from_env,
)
from test_intake_interlock import make_entry  # noqa: E402

NOW = datetime(2026, 12, 24, 4, 0, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 12, 24, 3, 0, 0, tzinfo=timezone.utc)
MARK = "MARKER_9731"

CHART = """\
rules:
- refuse_while:
  - emitting
  - round_unresolved
  task_ref: task-x
- refuse_while:
  - round_in_flight
  task_ref: task-y
variant: variant-a
"""

CHART_RULES = (Rule("task-x", ("emitting", "round_unresolved")),
               Rule("task-y", ("round_in_flight",)))


def write(folder: Path, name: str, text: str | bytes) -> Path:
    path = folder / name
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def one_rule(rule: str, variant: str = "variant-a") -> str:
    return f"variant: {variant}\nrules:\n{rule}"


GOOD_RULE = "- task_ref: t\n  refuse_while: [emitting]\n"


def test_env_unset_or_empty_gives_empty():
    assert rules_from_env(None) == {}
    assert rules_from_env("") == {}


def test_env_folder_loads(tmp_path):
    write(tmp_path, "variant-a.yaml", CHART)
    assert rules_from_env(str(tmp_path)) == {"variant-a": CHART_RULES}


def test_chart_shaped_file(tmp_path):
    write(tmp_path, "variant-a.yaml", CHART)
    assert load_rules(tmp_path) == {"variant-a": CHART_RULES}


def test_two_files_sorted_empty_rules_and_empty_folder(tmp_path):
    assert load_rules(tmp_path) == {}
    write(tmp_path, "variant-b.yaml", "rules: []\nvariant: variant-b\n")
    write(tmp_path, "variant-a.yaml", CHART)
    got = load_rules(tmp_path)
    assert list(got) == ["variant-a", "variant-b"]
    assert got["variant-b"] == ()
    assert isinstance(got["variant-a"], tuple)


def test_same_task_ref_twice_is_allowed(tmp_path):
    write(tmp_path, "variant-a.yaml", one_rule(GOOD_RULE + GOOD_RULE))
    assert len(load_rules(tmp_path)["variant-a"]) == 2


def test_configmap_layout_through_links(tmp_path):
    data = tmp_path / "..data"
    data.mkdir()
    (tmp_path / "..2026_01_01_00_00_00.1").mkdir()
    write(data, "variant-a.yaml", CHART)
    write(data, "variant-b.yaml", "rules: []\nvariant: variant-b\n")
    try:
        for n in ("variant-a.yaml", "variant-b.yaml"):
            os.symlink(os.path.join("..data", n), tmp_path / n)
    except OSError:
        pytest.skip("symbolic links are not available")
    got = load_rules(tmp_path)
    assert got == {"variant-a": CHART_RULES, "variant-b": ()}


def test_dot_file_is_ignored(tmp_path):
    write(tmp_path, ".hidden.yaml", "{{ garbage")
    write(tmp_path, "variant-a.yaml", CHART)
    assert list(load_rules(tmp_path)) == ["variant-a"]


def _folder_missing(tmp_path):
    return str(tmp_path / "nope")


def _folder_is_file(tmp_path):
    return str(write(tmp_path, "afile", "x"))


def _file(name, text):
    def make(tmp_path):
        write(tmp_path, name, text)
        return str(tmp_path)
    return make


def _subfolder(tmp_path):
    (tmp_path / "sub.yaml").mkdir()
    return str(tmp_path)


def _rule(body, variant="variant-a"):
    return _file(f"{variant}.yaml", one_rule(body, variant))


def _doc(text):
    return _file("variant-a.yaml", text)


NOT_RULE = "not a rule file (expected <variant>.yaml)"
V = "variant-a.yaml: "
R = V + "rule 0: "
STATE_LIST = "emitting, launcher_raised, round_in_flight, round_unresolved"

REFUSALS = [
    ("folder missing", _folder_missing, "interlock rules folder is not a directory", False),
    ("folder is a file", _folder_is_file, "interlock rules folder is not a directory", False),
    ("notes.txt", _file("notes.txt", "x"), f"notes.txt: {NOT_RULE}", False),
    ("subfolder", _subfolder, f"sub.yaml: {NOT_RULE}", False),
    ("stem with space", _file("bad name.yaml", "x"), f"bad name.yaml: {NOT_RULE}", False),
    ("not utf-8", _doc(b"\xff\xfe"), V + "is not UTF-8", False),
    ("invalid yaml", _doc("rules: [\n"), V + "is not valid YAML", False),
    ("repeated top key", _doc("variant: variant-a\nvariant: variant-a\nrules: []\n"),
     V + "a key repeats in a mapping", True),
    ("repeated rule key",
     _rule("- task_ref: t\n  task_ref: u\n  refuse_while: [emitting]\n"),
     V + "a key repeats in a mapping", True),
    ("merge key",
     _doc("variant: variant-a\nrules: []\nx: &a {k: 1}\ny:\n  <<: *a\n"),
     V + "merge keys are not allowed", False),
    ("list document", _doc("- a\n"), V + "the document is a list, not a mapping", False),
    ("string document", _doc("hello\n"), V + "the document is a str, not a mapping", True),
    ("empty file", _doc(""), V + "the document is a NoneType, not a mapping", False),
    ("variant missing", _doc("rules: []\n"), V + "'variant' is missing", False),
    ("rules missing", _doc("variant: variant-a\n"), V + "'rules' is missing", False),
    ("extra top key", _doc(f"variant: variant-a\nrules: []\n{MARK}: {MARK}\n"),
     V + "1 unexpected top-level key(s)", True),
    ("variant int", _doc("variant: 5\nrules: []\n"),
     V + "'variant' is a int, not a string", False),
    ("variant mismatch", _doc(f"variant: {MARK}\nrules: []\n"),
     V + "'variant' does not match the file name", True),
    ("rules mapping", _doc("variant: variant-a\nrules: {}\n"),
     V + "'rules' is a dict, not a list", False),
    ("rule string", _rule(f"- {MARK}\n"), R + "is a str, not a mapping", True),
    ("task_ref missing", _rule("- refuse_while: [emitting]\n"), R + "'task_ref' is missing", False),
    ("refuse_while missing", _rule("- task_ref: t\n"), R + "'refuse_while' is missing", False),
    ("extra rule key",
     _rule(f"- task_ref: t\n  refuse_while: [emitting]\n  {MARK}: {MARK}\n"),
     R + "1 unexpected key(s)", True),
    ("task_ref empty", _rule("- task_ref: ''\n  refuse_while: [emitting]\n"),
     R + "'task_ref' is not a non-empty string", False),
    ("task_ref int", _rule("- task_ref: 3\n  refuse_while: [emitting]\n"),
     R + "'task_ref' is not a non-empty string", False),
    ("refuse_while string", _rule(f"- task_ref: t\n  refuse_while: {MARK}\n"),
     R + "'refuse_while' is not a non-empty list", True),
    ("refuse_while empty", _rule("- task_ref: t\n  refuse_while: []\n"),
     R + "'refuse_while' is not a non-empty list", False),
    ("unknown state", _rule(f"- task_ref: t\n  refuse_while: [emitting, {MARK}]\n"),
     R + f"refuse_while[1] is not one of {STATE_LIST}", True),
    ("non-string state", _rule("- task_ref: t\n  refuse_while: [4]\n"),
     R + f"refuse_while[0] is not one of {STATE_LIST}", False),
    ("repeated state", _rule("- task_ref: t\n  refuse_while: [emitting, emitting]\n"),
     R + "refuse_while[1] repeats an earlier entry", False),
]


@pytest.mark.parametrize("make,message,plantable",
                         [r[1:] for r in REFUSALS], ids=[r[0] for r in REFUSALS])
def test_refusals(tmp_path, make, message, plantable):
    folder = make(tmp_path)
    with pytest.raises(RulesError) as info:
        load_rules(folder)
    assert str(info.value) == message
    assert MARK not in str(info.value)


def test_planted_marker_in_every_string_slot(tmp_path):
    cases = [
        ("variant-a.yaml", f"variant: {MARK}\nrules: []\n"),
        ("variant-a.yaml", one_rule(f"- task_ref: {MARK}\n  refuse_while: [{MARK}]\n")),
        ("variant-a.yaml", one_rule(f"- task_ref: t\n  refuse_while: [emitting]\n  {MARK}: 1\n")),
        ("variant-a.yaml", one_rule(f"- task_ref: t\n  refuse_while: [emitting]\n  k: {MARK}\n")),
        ("variant-a.yaml", f"variant: variant-a\nrules: []\n{MARK}: 1\n"),
        ("variant-a.yaml", f"variant: variant-a\nrules: []\nk: {MARK}\n"),
        ("variant-a.yaml", f"{MARK}: 1\n{MARK}: 2\n"),
        ("variant-a.yaml", f"[{MARK}\n"),
    ]
    for name, text in cases:
        folder = tmp_path / str(abs(hash(text)))
        folder.mkdir()
        write(folder, name, text)
        with pytest.raises(RulesError) as info:
            load_rules(folder)
        assert MARK not in str(info.value)


def test_all_or_nothing_then_fixed(tmp_path):
    write(tmp_path, "variant-a.yaml", CHART)
    bad = write(tmp_path, "variant-b.yaml", "variant: variant-b\n")
    with pytest.raises(RulesError):
        load_rules(tmp_path)
    write(tmp_path, "variant-b.yaml", "variant: variant-b\nrules: []\n")
    assert bad.exists()
    assert list(load_rules(tmp_path)) == ["variant-a", "variant-b"]


def test_loaded_rules_drive_the_check(tmp_path):
    write(tmp_path, "variant-a.yaml",
          "rules:\n- refuse_while:\n  - emitting\n  task_ref: task-x\nvariant: variant-a\n")
    rules = load_rules(tmp_path)
    st = AssetState(
        platform_variant="variant-a", reporting_status="reporting",
        emitting=True, emitting_at=T1, launcher_raised=False, launcher_raised_at=T1,
        launches_in_flight=0, launches_in_flight_at=None,
        munitions_in_flight=0, munitions_in_flight_at=None,
        launches_unresolved=0, launches_unresolved_at=None)
    result = interlock.check(rules, st, "asset-1", ["task-x"], now=NOW)
    assert result.reason == interlock.REASON_INTERLOCK_CONFLICT


def _records(caplog, level):
    return [r for r in caplog.records
            if r.name == "egress.intake" and r.levelno == level]


def test_startup_unset_directory(caplog):
    caplog.set_level(logging.DEBUG, logger="egress.intake")
    assert intake.startup_interlock_rules(None, [make_entry(interlock=None)]) == {}
    assert intake.startup_interlock_rules("", []) == {}
    assert not _records(caplog, logging.INFO)
    assert not _records(caplog, logging.WARNING)


def test_startup_unset_directory_with_interlock_entry_warns(caplog):
    caplog.set_level(logging.DEBUG, logger="egress.intake")
    assert intake.startup_interlock_rules(None, [make_entry()]) == {}
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "'releases'" in warnings[0].getMessage()
    assert not _records(caplog, logging.INFO)


def test_startup_good_folder(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="egress.intake")
    write(tmp_path, "variant-a.yaml", CHART)
    got = intake.startup_interlock_rules(str(tmp_path), [make_entry()])
    assert got == {"variant-a": CHART_RULES}
    infos = _records(caplog, logging.INFO)
    assert [r.getMessage() for r in infos] == ["interlock rules loaded: 1 variant(s), 2 rule(s)"]
    assert not _records(caplog, logging.WARNING)


def test_startup_bad_folder(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="egress.intake")
    write(tmp_path, "variant-a.yaml", "variant: variant-a\n")
    assert intake.startup_interlock_rules(str(tmp_path), [make_entry()]) is None
    errors = _records(caplog, logging.ERROR)
    assert len(errors) == 1
    assert errors[0].getMessage().startswith("FATAL: interlock rules failed to load: ")


def test_main_wiring_shape():
    src = inspect.getsource(intake._main_async)
    assert "startup_interlock_rules(INTERLOCKS_DIR, entries)" in src
    assert "interlock_rules=interlock_rules" in src
    assert "interlock_rules={}" not in src
    # A load failure ends the start with exit 2; it never runs with no rules.
    assert re.search(r"if interlock_rules is None:\s+return 2\n", src)


def test_the_folder_comes_from_its_own_environment_variable(tmp_path):
    """The module reads the folder's path at import, so a fresh interpreter
    is asked what it read."""
    code = "import intake; print(repr(intake.INTERLOCKS_DIR))"
    here = str(Path(intake.__file__).parent)
    base = {k: v for k, v in os.environ.items() if k != "OPENDDIL_EGRESS_INTERLOCKS_DIR"}
    unset = subprocess.run(
        [sys.executable, "-B", "-c", code], cwd=here, env=base,
        capture_output=True, text=True, timeout=60)
    assert unset.returncode == 0, unset.stderr[-300:]
    assert unset.stdout.strip() == "None"
    given = subprocess.run(
        [sys.executable, "-B", "-c", code], cwd=here,
        env={**base, "OPENDDIL_EGRESS_INTERLOCKS_DIR": str(tmp_path)},
        capture_output=True, text=True, timeout=60)
    assert given.returncode == 0, given.stderr[-300:]
    assert given.stdout.strip() == repr(str(tmp_path))
