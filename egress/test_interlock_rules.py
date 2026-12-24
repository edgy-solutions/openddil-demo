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


def test_two_files_sorted_and_empty_rules(tmp_path):
    write(tmp_path, "variant-b.yaml", "rules: []\nvariant: variant-b\n")
    write(tmp_path, "variant-a.yaml", CHART)
    got = load_rules(tmp_path)
    assert list(got) == ["variant-a", "variant-b"]
    assert got["variant-b"] == ()
    assert isinstance(got["variant-a"], tuple)


def _folder_with_nothing(tmp_path):
    return tmp_path


def _folder_with_only_a_hidden_file(tmp_path):
    write(tmp_path, ".hidden-note", MARK)
    return tmp_path


def _folder_with_only_the_dot_entries_of_an_empty_mount(tmp_path):
    # What a mounted config map with no keys looks like: a dated folder and a
    # link to it, both with dotted names, and nothing else.
    (tmp_path / "..2026_01_01_00_00_00.1").mkdir()
    (tmp_path / "..data").symlink_to("..2026_01_01_00_00_00.1")
    return tmp_path


NO_RULE_FILE = [_folder_with_nothing, _folder_with_only_a_hidden_file,
                _folder_with_only_the_dot_entries_of_an_empty_mount]


@pytest.mark.parametrize("make", NO_RULE_FILE, ids=lambda f: f.__name__.lstrip("_"))
def test_a_folder_that_holds_no_rule_file_is_refused(tmp_path, make):
    # A folder was named, so rules were meant to be in it. One that holds none
    # is a mount that failed or a wrong path, not a choice to run with no rules.
    folder = make(tmp_path)
    with pytest.raises(RulesError) as caught:
        load_rules(folder)
    assert str(caught.value) == (
        f"interlock rules folder {folder} holds no rule file (expected <variant>.yaml)")
    assert MARK not in str(caught.value)


def test_a_file_of_empty_rules_is_a_rule_file(tmp_path):
    # The choice to run a variant with no rules is written down: a file that
    # says `rules: []`. That is not the empty folder.
    write(tmp_path, "variant-b.yaml", "rules: []\nvariant: variant-b\n")
    assert load_rules(tmp_path) == {"variant-b": ()}


def _state(**over):
    base = dict(
        platform_variant="variant-a", reporting_status="reporting",
        emitting=False, emitting_at=T1, launcher_raised=False, launcher_raised_at=T1,
        launches_in_flight=0, launches_in_flight_at=None,
        munitions_in_flight=0, munitions_in_flight_at=None,
        launches_unresolved=0, launches_unresolved_at=None)
    base.update(over)
    return AssetState(**base)


def test_same_task_ref_twice_on_one_variant_is_refused(tmp_path):
    # A class written twice is most likely a mistake: it is refused, never
    # joined. The message gives both positions and not the class's name.
    write(tmp_path, "variant-a.yaml", one_rule(
        f"- task_ref: {MARK}\n  refuse_while: [launcher_raised]\n"
        "- task_ref: u\n  refuse_while: [round_in_flight]\n"
        f"- task_ref: {MARK}\n  refuse_while: [emitting]\n"))
    with pytest.raises(RulesError) as info:
        load_rules(tmp_path)
    assert str(info.value) == "variant-a.yaml: rule 2: 'task_ref' repeats rule 0's"
    assert MARK not in str(info.value)


def test_same_task_ref_with_the_same_states_twice_is_refused_too(tmp_path):
    write(tmp_path, "variant-a.yaml", one_rule(
        "- task_ref: t\n  refuse_while: [emitting]\n"
        "- task_ref: t\n  refuse_while: [emitting]\n"))
    with pytest.raises(RulesError) as info:
        load_rules(tmp_path)
    assert str(info.value) == "variant-a.yaml: rule 1: 'task_ref' repeats rule 0's"


def test_a_third_copy_is_named_against_the_first(tmp_path):
    write(tmp_path, "variant-a.yaml", one_rule(
        "- task_ref: s\n  refuse_while: [emitting]\n"
        "- task_ref: t\n  refuse_while: [emitting]\n"
        "- task_ref: u\n  refuse_while: [emitting]\n"
        "- task_ref: t\n  refuse_while: [launcher_raised]\n"))
    with pytest.raises(RulesError) as info:
        load_rules(tmp_path)
    assert str(info.value) == "variant-a.yaml: rule 3: 'task_ref' repeats rule 1's"


def test_same_task_ref_on_two_variants_loads(tmp_path):
    write(tmp_path, "variant-a.yaml", one_rule("- task_ref: t\n  refuse_while: [emitting]\n"))
    write(tmp_path, "variant-b.yaml", one_rule(
        "- task_ref: t\n  refuse_while: [launcher_raised]\n", "variant-b"))
    assert load_rules(tmp_path) == {
        "variant-a": (Rule("t", ("emitting",)),),
        "variant-b": (Rule("t", ("launcher_raised",)),)}


def test_the_check_still_reads_every_rule_it_is_handed_for_a_class():
    # The loader no longer hands the check two rules for one class. A mapping
    # built another way still can, and the check must not take only the first.
    rules = {"variant-a": (
        Rule("t", ("launcher_raised",)),
        Rule("u", ("round_in_flight",)),
        Rule("t", ("emitting",)))}
    quiet = interlock.check(rules, _state(), "asset-1", ["t"], now=NOW)
    assert quiet.reason is None
    assert [c["state"] for c in quiet.record["checked_states"]] == ["emitting", "launcher_raised"]
    first = interlock.check(rules, _state(launcher_raised=True), "asset-1", ["t"], now=NOW)
    assert first.reason == interlock.REASON_INTERLOCK_CONFLICT
    assert "launcher_raised=true" in first.detail and "emitting=true" not in first.detail
    last = interlock.check(rules, _state(emitting=True), "asset-1", ["t"], now=NOW)
    assert last.reason == interlock.REASON_INTERLOCK_CONFLICT
    assert "emitting=true" in last.detail


def test_task_refs_that_differ_only_in_case_or_spaces_are_two_classes(tmp_path):
    # The loader compares the text as written, the way the check matches it.
    write(tmp_path, "variant-a.yaml", one_rule(
        "- task_ref: t\n  refuse_while: [emitting]\n"
        "- task_ref: T\n  refuse_while: [emitting]\n"
        "- task_ref: 't '\n  refuse_while: [emitting]\n"))
    assert [r.task_ref for r in load_rules(tmp_path)["variant-a"]] == ["t", "T", "t "]


@pytest.mark.parametrize("asked", ["T", "t ", " t", "t\t"])
def test_the_check_matches_a_task_class_as_written(tmp_path, asked):
    # The check compares the text as written too. A class that differs from
    # the rule's only in case or in spaces is another class, with no rule.
    write(tmp_path, "variant-a.yaml", one_rule("- task_ref: t\n  refuse_while: [emitting]\n"))
    rules = load_rules(tmp_path)
    same = interlock.check(rules, _state(emitting=True), "asset-1", ["t"], now=NOW)
    assert same.reason == interlock.REASON_INTERLOCK_CONFLICT
    other = interlock.check(rules, _state(emitting=True), "asset-1", [asked], now=NOW)
    assert other.reason == interlock.REASON_INTERLOCK_NO_RULE


def test_a_repeat_in_one_file_loads_nothing_from_the_others(tmp_path):
    write(tmp_path, "variant-a.yaml", CHART)
    write(tmp_path, "variant-b.yaml", one_rule(
        "- task_ref: t\n  refuse_while: [emitting]\n"
        "- task_ref: t\n  refuse_while: [round_unresolved]\n", "variant-b"))
    with pytest.raises(RulesError) as info:
        load_rules(tmp_path)
    assert str(info.value) == "variant-b.yaml: rule 1: 'task_ref' repeats rule 0's"
    assert intake.startup_interlock_rules(str(tmp_path), [make_entry()]) is None


QUOTED = """\
variant: "007"
rules:
- task_ref: "123"
  refuse_while: [emitting]
- task_ref: "yes"
  refuse_while: ["round_in_flight"]
- task_ref: '007'
  refuse_while: [launcher_raised]
- task_ref: "null"
  refuse_while: [emitting]
"""


def test_quoted_scalars_read_as_text(tmp_path):
    write(tmp_path, "007.yaml", QUOTED)
    rules = load_rules(tmp_path)
    assert rules == {"007": (
        Rule("123", ("emitting",)), Rule("yes", ("round_in_flight",)),
        Rule("007", ("launcher_raised",)), Rule("null", ("emitting",)))}
    assert all(type(r.task_ref) is str for r in rules["007"])
    assert all(type(k) is str for k in rules)
    # A release that declares the text "123" meets the rule written as "123".
    state = _state(platform_variant="007", emitting=True)
    assert interlock.check(rules, state, "asset-1", ["123"], now=NOW).reason == (
        interlock.REASON_INTERLOCK_CONFLICT)


@pytest.mark.parametrize("line,message", [
    ("variant: 007\nrules: []\n", "007.yaml: 'variant' is a int, not a string"),
    ("variant: \"007\"\nrules:\n- task_ref: 123\n  refuse_while: [emitting]\n",
     "007.yaml: rule 0: 'task_ref' is not a non-empty string"),
    ("variant: \"007\"\nrules:\n- task_ref: yes\n  refuse_while: [emitting]\n",
     "007.yaml: rule 0: 'task_ref' is not a non-empty string"),
    ("variant: \"007\"\nrules:\n- task_ref: 007\n  refuse_while: [emitting]\n",
     "007.yaml: rule 0: 'task_ref' is not a non-empty string"),
    ("variant: \"007\"\nrules:\n- task_ref: null\n  refuse_while: [emitting]\n",
     "007.yaml: rule 0: 'task_ref' is not a non-empty string"),
    ("variant: \"007\"\nrules:\n- task_ref: t\n  refuse_while: [yes]\n",
     "007.yaml: rule 0: refuse_while[0] is not one of "
     "emitting, launcher_raised, round_in_flight, round_unresolved"),
])
def test_the_same_scalars_unquoted_are_refused_not_read_as_text(tmp_path, line, message):
    write(tmp_path, "007.yaml", line)
    with pytest.raises(RulesError) as info:
        load_rules(tmp_path)
    assert str(info.value) == message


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
    ("task_ref spaces only", _rule("- task_ref: '   '\n  refuse_while: [emitting]\n"),
     R + "'task_ref' is whitespace only", False),
    ("task_ref tab and newline only", _rule('- task_ref: "\\t \\n"\n  refuse_while: [emitting]\n'),
     R + "'task_ref' is whitespace only", False),
    ("task_ref spaces only, second rule",
     _rule("- task_ref: t\n  refuse_while: [emitting]\n- task_ref: ' '\n  refuse_while: [emitting]\n"),
     R.replace("rule 0", "rule 1") + "'task_ref' is whitespace only", False),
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
    ("repeated task_ref",
     _rule(f"- task_ref: {MARK}\n  refuse_while: [emitting]\n"
           f"- task_ref: {MARK}\n  refuse_while: [launcher_raised]\n"),
     V + "rule 1: 'task_ref' repeats rule 0's", True),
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
    assert errors[0].getMessage() == (
        "FATAL: interlock rules failed to load: variant-a.yaml: 'rules' is missing; "
        "check the folder before the next start with: python interlock.py <folder>")


def _unreadable(path: Path) -> None:
    path.chmod(0)
    try:
        path.read_bytes()
    except PermissionError:
        return
    pytest.skip("this user reads a file with no permission bits")


def test_unreadable_file_is_refused_by_name_and_nothing_loads(tmp_path):
    write(tmp_path, "variant-a.yaml", CHART)
    locked = write(tmp_path, "variant-b.yaml", f"variant: variant-b\nrules: []\n# {MARK}\n")
    _unreadable(locked)
    try:
        with pytest.raises(RulesError) as info:
            load_rules(tmp_path)
    finally:
        locked.chmod(0o600)
    assert str(info.value) == "variant-b.yaml: cannot be read (PermissionError)"
    assert MARK not in str(info.value)


def test_link_to_nothing_is_refused_by_name(tmp_path):
    write(tmp_path, "variant-a.yaml", CHART)
    try:
        os.symlink(tmp_path / f"{MARK}-gone", tmp_path / "variant-b.yaml")
    except OSError:
        pytest.skip("symbolic links are not available")
    with pytest.raises(RulesError) as info:
        load_rules(tmp_path)
    assert str(info.value) == "variant-b.yaml: cannot be read (FileNotFoundError)"


def test_startup_unreadable_file_stops_the_start(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="egress.intake")
    write(tmp_path, "variant-a.yaml", CHART)
    locked = write(tmp_path, "variant-b.yaml", f"variant: variant-b\nrules: []\n# {MARK}\n")
    _unreadable(locked)
    try:
        got = intake.startup_interlock_rules(str(tmp_path), [make_entry()])
    finally:
        locked.chmod(0o600)
    # None is what the runner turns into exit 2 (see the wiring test below).
    assert got is None
    assert [r.getMessage() for r in _records(caplog, logging.ERROR)] == [
        "FATAL: interlock rules failed to load: "
        "variant-b.yaml: cannot be read (PermissionError); "
        "check the folder before the next start with: python interlock.py <folder>"]
    assert MARK not in caplog.text
    assert not _records(caplog, logging.INFO)


@pytest.mark.parametrize("make", NO_RULE_FILE, ids=lambda f: f.__name__.lstrip("_"))
def test_startup_refuses_a_folder_that_holds_no_rule_file(tmp_path, caplog, make):
    # A folder that is set but holds no rule file is a load failure: the start
    # does not go on with no rules.
    caplog.set_level(logging.DEBUG, logger="egress.intake")
    folder = make(tmp_path)
    got = intake.startup_interlock_rules(str(folder), [make_entry(), make_entry(interlock=None)])
    assert got is None
    assert [r.getMessage() for r in _records(caplog, logging.ERROR)] == [
        f"FATAL: interlock rules failed to load: interlock rules folder {folder} holds no "
        "rule file (expected <variant>.yaml); check the folder before the next start "
        "with: python interlock.py <folder>"]
    assert MARK not in caplog.text
    assert not _records(caplog, logging.INFO)
    assert not _records(caplog, logging.WARNING)


def test_startup_with_a_file_of_empty_rules_loads(tmp_path, caplog):
    # A variant written down with no rules is not a load failure: the start
    # goes on. Rules are loaded, so the no-rules warning is not given.
    caplog.set_level(logging.DEBUG, logger="egress.intake")
    write(tmp_path, "variant-b.yaml", "rules: []\nvariant: variant-b\n")
    got = intake.startup_interlock_rules(str(tmp_path), [make_entry(), make_entry(interlock=None)])
    assert got == {"variant-b": ()}
    assert [r.getMessage() for r in _records(caplog, logging.INFO)] == [
        "interlock rules loaded: 1 variant(s), 0 rule(s)"]
    assert not _records(caplog, logging.ERROR)
    assert not _records(caplog, logging.WARNING)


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



# ---------------------------------------------------------------------------
# The folder check an operator runs before a start.

def _check(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", str(Path(__file__).parent / "interlock.py"), *argv],
        capture_output=True, text=True, timeout=60, env={"PATH": os.environ.get("PATH", "")})


def test_the_check_command_passes_a_folder_the_start_would_load(tmp_path):
    write(tmp_path, "variant-a.yaml", CHART)
    write(tmp_path, "variant-b.yaml", one_rule(
        "- task_ref: task-x\n  refuse_while: [emitting]\n"
        "- task_ref: task-z\n  refuse_while: [launcher_raised]\n", "variant-b"))
    write(tmp_path, "variant-c.yaml", "variant: variant-c\nrules: []\n")
    write(tmp_path, ".notes", "skipped")
    before = sorted((p.name, p.read_bytes()) for p in tmp_path.iterdir())
    done = _check(str(tmp_path))
    assert (done.returncode, done.stdout, done.stderr) == (
        0, "interlock rules ok: 3 variant(s), 4 rule(s)\n", "")
    assert sorted((p.name, p.read_bytes()) for p in tmp_path.iterdir()) == before


@pytest.mark.parametrize("name", ["notes.txt", "variant-a.yaml.bak", "variant-a.yaml~", "README"])
def test_the_check_command_names_a_stray_visible_file(tmp_path, name):
    write(tmp_path, "variant-a.yaml", CHART)
    write(tmp_path, name, MARK)
    done = _check(str(tmp_path))
    assert (done.returncode, done.stdout, done.stderr) == (
        1, f"interlock rules refused: {name}: not a rule file (expected <variant>.yaml)\n", "")
    # The start stops on the same folder, with the same words.
    with pytest.raises(RulesError) as info:
        load_rules(tmp_path)
    assert str(info.value) in done.stdout



class _ReachedTheBroker(Exception):
    pass


def _run_the_start(tmp_path, monkeypatch, rules_folder: Path) -> int:
    """The intake's start, from its entry point, with one entry and the given
    rules folder. It returns the start's exit code, or -1 once the start has
    passed every check and makes its first broker call, which a stand-in
    stops. No container and no port."""
    import asyncio  # noqa: PLC0415
    import json  # noqa: PLC0415

    kinds = tmp_path / "kinds"
    kinds.mkdir()
    (kinds / "WorkRelease.schema.json").write_bytes(
        (Path(intake.__file__).parent / "testdata" / "WorkRelease.schema.json").read_bytes())
    (kinds / "EventR.schema.json").write_text(json.dumps({
        "type": "object",
        "x-openddil": {"key": "/ident", "label": "/audience"},
        "properties": {"ident": {"type": "string"}, "audience": {"type": "object"}},
    }), encoding="utf-8")
    config = tmp_path / "intake.json"
    config.write_text(json.dumps([{
        "name": "releases",
        "source_destination": "system:relay-a",
        "kind": "WorkRelease",
        "poll": {"url": "http://stand-in/artifacts", "interval_s": 5.0, "items_pointer": "/items"},
        "answers": {"topic": "answers-topic", "kind": "EventR",
                    "ref_pointer": "/answers_event", "id_pointer": "/ident"},
        "approvers": {"array_pointer": "/approval_chain", "subject_field": "subject"},
        "onward_topic": "work-releases",
        "on_behalf_of_pointer": "/on_behalf_of",
    }]), encoding="utf-8")
    monkeypatch.setattr(intake, "CONFIG_PATH", str(config))
    monkeypatch.setattr(intake, "KINDS_DIR", kinds)
    monkeypatch.setattr(intake, "INTERLOCKS_DIR", str(rules_folder))
    monkeypatch.setenv("POSTGRES_DSN", "postgres://stand-in/none")

    def _no_broker(*_a, **_k):
        raise _ReachedTheBroker

    monkeypatch.setattr(intake, "require_topics", _no_broker)
    try:
        return asyncio.run(intake._main_async())
    except _ReachedTheBroker:
        return -1


def test_the_start_goes_on_with_a_folder_of_rule_files(tmp_path, monkeypatch):
    rules = tmp_path / "rules"
    rules.mkdir()
    write(rules, "variant-a.yaml", CHART)
    write(rules, ".hidden-note", MARK)
    assert _run_the_start(tmp_path, monkeypatch, rules) == -1


@pytest.mark.parametrize("make", NO_RULE_FILE, ids=lambda f: f.__name__.lstrip("_"))
def test_the_start_stops_on_a_folder_that_holds_no_rule_file(tmp_path, monkeypatch, caplog, make):
    caplog.set_level(logging.DEBUG, logger="egress.intake")
    rules = tmp_path / "rules"
    rules.mkdir()
    make(rules)
    assert _run_the_start(tmp_path, monkeypatch, rules) == 2
    errors = [r.getMessage() for r in _records(caplog, logging.ERROR)]
    assert errors == [
        f"FATAL: interlock rules failed to load: interlock rules folder {rules} holds no "
        "rule file (expected <variant>.yaml); check the folder before the next start "
        "with: python interlock.py <folder>"]
    assert MARK not in caplog.text


@pytest.mark.parametrize("unset", [None, ""])
def test_startup_with_no_folder_set_goes_on_with_no_rules(caplog, unset):
    # No folder named is the one way to run with no rule file at all, and the
    # warning for each entry with an interlock says what that means.
    caplog.set_level(logging.DEBUG, logger="egress.intake")
    assert intake.startup_interlock_rules(unset, [make_entry(), make_entry(interlock=None)]) == {}
    assert not _records(caplog, logging.ERROR)
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "refused interlock_state_unknown" in warnings[0].getMessage()


@pytest.mark.parametrize("name", ["notes.txt", "variant-a.yaml.bak", "variant-a.yaml~", "README"])
def test_the_start_stops_on_a_stray_visible_file(tmp_path, monkeypatch, caplog, name):
    caplog.set_level(logging.DEBUG, logger="egress.intake")
    rules = tmp_path / "rules"
    rules.mkdir()
    write(rules, "variant-a.yaml", CHART)
    write(rules, name, MARK)
    assert _run_the_start(tmp_path, monkeypatch, rules) == 2
    errors = [r.getMessage() for r in _records(caplog, logging.ERROR)]
    assert errors == [
        f"FATAL: interlock rules failed to load: {name}: not a rule file (expected "
        "<variant>.yaml); check the folder before the next start with: "
        "python interlock.py <folder>"]
    assert MARK not in caplog.text


def test_the_check_command_refuses_a_repeated_task_class_without_its_name(tmp_path):
    write(tmp_path, "variant-a.yaml", one_rule(
        f"- task_ref: {MARK}\n  refuse_while: [emitting]\n"
        f"- task_ref: {MARK}\n  refuse_while: [launcher_raised]\n"))
    done = _check(str(tmp_path))
    assert (done.returncode, done.stdout, done.stderr) == (
        1, "interlock rules refused: variant-a.yaml: rule 1: 'task_ref' repeats rule 0's\n", "")


@pytest.mark.parametrize("make", NO_RULE_FILE, ids=lambda f: f.__name__.lstrip("_"))
def test_the_check_command_refuses_a_folder_that_holds_no_rule_file(tmp_path, make):
    folder = make(tmp_path)
    done = _check(str(folder))
    assert (done.returncode, done.stdout, done.stderr) == (
        1, f"interlock rules refused: interlock rules folder {folder} holds no rule file "
           "(expected <variant>.yaml)\n", "")
    assert MARK not in done.stdout


@pytest.mark.parametrize("argv", [(), ("",), ("a", "b")])
def test_the_check_command_with_no_single_folder_prints_its_usage(argv):
    done = _check(*argv)
    assert (done.returncode, done.stdout, done.stderr) == (
        2, "usage: python interlock.py <folder>\n", "")


@pytest.mark.parametrize("make,message,plantable",
                         [r[1:] for r in REFUSALS], ids=[r[0] for r in REFUSALS])
def test_the_check_gives_every_refusal_the_start_gives(tmp_path, make, message, plantable):
    folder = make(tmp_path)
    assert interlock.check_folder([folder]) == (1, f"interlock rules refused: {message}")


def test_the_check_and_the_start_call_one_loader():
    # Neither has a second reading of the folder that could disagree with the other.
    assert "load_rules(argv[0])" in inspect.getsource(interlock.check_folder)
    assert "load_rules(value)" in inspect.getsource(interlock.rules_from_env)
    assert "rules_from_env(directory)" in inspect.getsource(intake.startup_interlock_rules)
