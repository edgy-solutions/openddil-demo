"""Keeps gateway/settings.json true to the source.

The file lists every environment setting the gateway source reads, generated
by `python gateway/settings_scan.py --write`. These tests fail when the file
and the source disagree in either direction. Pure: parses source text with
`ast`, imports no gateway module, binds nothing.

Run:  python -m pytest gateway/test_settings_list.py -q
"""
from __future__ import annotations

import ast
import json
import os
import re

import pytest

import settings_scan

HERE = os.path.dirname(os.path.abspath(__file__))
LIST_PATH = os.path.join(HERE, "settings.json")


def _listed():
    with open(LIST_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def _tree(tmp_path, files):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return str(tmp_path)


def _reads(tmp_path, source, name="m.py"):
    """Scan one source string; return {setting name: reads}."""
    res = settings_scan.scan(_tree(tmp_path, {name: source}))
    return {s["name"]: s["reads"] for s in res["settings"]}


def _one(tmp_path, source):
    got = _reads(tmp_path, source)
    assert list(got) == ["X"], got
    assert len(got["X"]) == 1, got
    r = got["X"][0]
    return r["kind"], r["default"], r["default_source"]


# -- the committed file against the source ---------------------------------

def test_list_matches_the_source():
    diff = settings_scan.compare(_listed(), settings_scan.scan(HERE))
    text = settings_scan.describe(diff)
    assert not text, (
        "gateway/settings.json is out of date; run "
        "`python gateway/settings_scan.py --write` and review the diff:\n" + text)


FIXTURE = {
    "a.py": 'import os\nA = os.getenv("KEEP_A", "1")\n',
    "b.py": 'import os\nB = os.getenv("KEEP_B")\n',
}


def test_a_read_not_on_the_list_fails(tmp_path):
    listed = settings_scan.to_written(settings_scan.scan(_tree(tmp_path, FIXTURE)))
    (tmp_path / "b.py").write_text(
        FIXTURE["b.py"] + 'C = os.getenv("NEW_READ", "x")\n', encoding="utf-8")
    diff = settings_scan.compare(listed, settings_scan.scan(str(tmp_path)))
    assert diff["not_listed"] == ["NEW_READ"]
    assert diff["no_reader"] == [] and diff["differs"] == {}
    assert "not on the list: NEW_READ" in settings_scan.describe(diff)


def test_a_listed_setting_nothing_reads_fails(tmp_path):
    listed = settings_scan.to_written(settings_scan.scan(_tree(tmp_path, FIXTURE)))
    (tmp_path / "b.py").write_text("import os\n", encoding="utf-8")
    diff = settings_scan.compare(listed, settings_scan.scan(str(tmp_path)))
    assert diff["no_reader"] == ["KEEP_B"]
    assert diff["not_listed"] == [] and diff["differs"] == {}
    assert "nothing reads it: KEEP_B" in settings_scan.describe(diff)


def test_a_changed_default_is_an_entry_that_differs(tmp_path):
    listed = settings_scan.to_written(settings_scan.scan(_tree(tmp_path, FIXTURE)))
    (tmp_path / "a.py").write_text('import os\nA = os.getenv("KEEP_A", "2")\n', encoding="utf-8")
    diff = settings_scan.compare(listed, settings_scan.scan(str(tmp_path)))
    assert list(diff["differs"]) == ["KEEP_A"]
    assert diff["not_listed"] == [] and diff["no_reader"] == []
    assert "entry differs for KEEP_A" in settings_scan.describe(diff)


def test_no_unresolved_reads_beyond_the_reviewed_ones():
    fresh = settings_scan.scan(HERE)["unresolved"]
    reviewed = _listed()["unresolved"]
    assert [{"file": u["file"], "source": u["source"]} for u in fresh] == reviewed, (
        "environment uses with no fixed name changed; each one is reviewed in "
        "gateway/settings.json under `unresolved`. Found: " + json.dumps(fresh))


ALLOWED_DEFAULT_NAMES = {"str", "int", "float", "bool", "Path", "__file__"}


def _expression_default_names(written, allowed=ALLOWED_DEFAULT_NAMES):
    """Check every expression default in a written list.

    Returns (how many were checked, problems). A problem is a message for one
    setting whose default text reads a name outside `allowed`.
    """
    checked, problems = 0, []
    for s in written["settings"]:
        for r in s["reads"]:
            if r.get("default_source") != "expression":
                continue
            checked += 1
            found = sorted({n.id for n in ast.walk(ast.parse(r["default"], mode="eval"))
                            if isinstance(n, ast.Name)})
            extra = [n for n in found if n not in allowed]
            if extra:
                problems.append(
                    f"{s['name']} ({r['file']}): default {r['default']!r} reads {extra}. "
                    "A default read from a name can change without the list changing: "
                    "either make the default a literal, or widen the allowed set on review.")
    return checked, problems


def test_no_expression_default_reads_a_name_of_the_gateway():
    checked, problems = _expression_default_names(_listed())
    assert checked > 0, "no expression default was checked; the test would pass on nothing"
    assert problems == [], "\n".join(problems)


def test_the_expression_default_guard_fires_on_a_constant(tmp_path):
    src = 'import os\nMAX = 5\nX = os.getenv("KEEP_M", str(MAX))\n'
    written = settings_scan.to_written(settings_scan.scan(_tree(tmp_path, {"m.py": src})))
    checked, problems = _expression_default_names(written)
    assert checked == 1
    assert len(problems) == 1 and "KEEP_M" in problems[0] and "['MAX']" in problems[0]


def test_every_listed_name_is_a_plain_string():
    for s in _listed()["settings"]:
        assert isinstance(s["name"], str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s["name"]), s["name"]


def test_written_file_is_stable():
    fresh = settings_scan.scan(HERE)
    assert settings_scan.render(fresh) == settings_scan.render(settings_scan.scan(HERE))
    with open(LIST_PATH, "rb") as fh:
        raw = fh.read()
    assert raw.endswith(b"\n") and not raw.endswith(b"\n\n")
    assert raw.decode("ascii") == settings_scan.render(fresh)


# -- the scanner on small sources -------------------------------------------

@pytest.mark.parametrize("source, expected", [
    ('import os\nX = os.getenv("X")\n', ("optional", None, "none")),
    ('import os\nX = os.getenv("X", "d")\n', ("optional", "d", "literal")),
    ('import os\nX = os.getenv("X", default=5)\n', ("optional", 5, "literal")),
    ('import os\nX = os.getenv("X", True)\n', ("optional", True, "literal")),
    ('import os\nX = os.getenv("X", None)\n', ("optional", None, "literal")),
    ('import os\nX = os.getenv("X", str(8 * 1024))\n', ("optional", "str(8 * 1024)", "expression")),
    ('import os\nX = os.getenv("X", -1)\n', ("optional", "-1", "expression")),
    ('import os\nX = os.environ.get("X")\n', ("optional", None, "none")),
    ('import os\nX = os.environ.get("X", "d")\n', ("optional", "d", "literal")),
    ('import os\nX = os.environ["X"]\n', ("required", None, "none")),
    ('import os\nX = "X" in os.environ\n', ("presence", None, "none")),
    ('import os\nX = "X" not in os.environ\n', ("presence", None, "none")),
    ('import os\nos.environ.setdefault("X", "d")\n', ("optional", "d", "literal")),
    ('import os\nos.environ.pop("X")\n', ("optional", None, "none")),
    ('import os\nos.environ.pop("X", 3)\n', ("optional", 3, "literal")),
    ('import os as x\nA = x.getenv("X", "d")\n', ("optional", "d", "literal")),
    ('import os as x\nA = x.environ["X"]\n', ("required", None, "none")),
    ('from os import getenv\nA = getenv("X", "d")\n', ("optional", "d", "literal")),
    ('from os import getenv as g, environ as e\nA = g("X")\n', ("optional", None, "none")),
    ('from os import getenv as g, environ as e\nA = e["X"]\n', ("required", None, "none")),
    ('from os import getenv as g, environ as e\nA = e.get("X", "d")\n', ("optional", "d", "literal")),
    ('from os import environ\nA = "X" in environ\n', ("presence", None, "none")),
])
def test_read_forms(tmp_path, source, expected):
    assert _one(tmp_path, source) == expected


@pytest.mark.parametrize("source", [
    'import os\nv = "A"\nX = os.getenv(v)\n',
    'import os\nv = "A"\nX = os.getenv(f"P_{v}")\n',
    'import os\nv = "A"\nX = os.getenv("P_" + v)\n',
    'import os\nv = "A"\nX = os.environ[v]\n',
    'import os\nX = os.environ.items()\n',
    'import os\nX = dict(os.environ)\n',
    'import os\nprint(os.environ)\n',
    'import os\nenv = os.environ\n',
    'import os\nos.environ["X"] = "1"\n',
    'import os\ndel os.environ["X"]\n',
    'import os\nos.putenv("X", "1")\n',
    'import os\nos.unsetenv("X")\n',
    'import os\nX = os.environb\n',
    'import os\nX = os.getenvb(b"X")\n',
    'from os import getenv\nX = map(getenv, ["A"])\n',
    'from os import *\n',
])
def test_unresolved_forms(tmp_path, source):
    res = settings_scan.scan(_tree(tmp_path, {"m.py": source}))
    assert res["settings"] == []
    assert len(res["unresolved"]) == 1, res["unresolved"]
    u = res["unresolved"][0]
    assert u["file"] == "m.py" and u["line"] >= 1 and u["source"]


def test_a_store_is_not_a_read_of_the_name(tmp_path):
    res = settings_scan.scan(_tree(tmp_path, {"m.py": 'import os\nos.environ["X"] = "1"\n'}))
    assert res["settings"] == []
    assert res["unresolved"][0]["source"] == "os.environ['X'] = '1'"


HELPER = '''
import os

def _env_int(name, default):
    return int(os.getenv(name, default))

def _need(name):
    return os.environ[name]

def _plain(name, other="z"):
    return os.getenv(name, "fixed")

A = _env_int("H_A", 5)
B = _env_int(default=7, name="H_B")
C = _need("H_C")
D = _plain("H_D")
E = _env_int("H_E", str(2 * 3))
'''


def test_reader_helper_calls_are_reads(tmp_path):
    res = settings_scan.scan(_tree(tmp_path, {"m.py": HELPER}))
    got = {s["name"]: (s["reads"][0]["kind"], s["reads"][0]["default"],
                       s["reads"][0]["default_source"]) for s in res["settings"]}
    assert got == {
        "H_A": ("optional", 5, "literal"),
        "H_B": ("optional", 7, "literal"),
        "H_C": ("required", None, "none"),
        "H_D": ("optional", "'fixed'", "expression"),
        "H_E": ("optional", "str(2 * 3)", "expression"),
    }
    assert res["unresolved"] == []


def test_reader_helper_with_a_dynamic_name_is_unresolved(tmp_path):
    src = HELPER + 'v = "Q"\nF = _env_int(v, 1)\n'
    res = settings_scan.scan(_tree(tmp_path, {"m.py": src}))
    assert [u["source"] for u in res["unresolved"]] == ["_env_int(v, 1)"]
    assert "H_A" in {s["name"] for s in res["settings"]}


@pytest.mark.parametrize("rel, scanned", [
    ("m.py", True),
    ("test_m.py", False),
    ("conftest.py", False),
    ("sub/conftest.py", False),
    ("sub/test_x.py", False),
    ("testdata/m.py", False),
    ("sub/testdata/m.py", False),
    ("settings_scan.py", False),
    ("vendor/lib/m.py", True),
])
def test_which_files_are_scanned(tmp_path, rel, scanned):
    res = settings_scan.scan(_tree(tmp_path, {rel: 'import os\nX = os.getenv("X")\n'}))
    assert [s["name"] for s in res["settings"]] == (["X"] if scanned else [])
    if scanned:
        assert res["settings"][0]["reads"][0]["file"] == rel


def test_a_name_read_in_two_files_gives_two_reads(tmp_path):
    src = 'import os\nX = os.getenv("X", "1")\n'
    res = settings_scan.scan(_tree(tmp_path, {"b.py": src, "a/c.py": src}))
    assert [r["file"] for r in res["settings"][0]["reads"]] == ["a/c.py", "b.py"]


def test_the_same_read_twice_in_one_file_collapses(tmp_path):
    src = 'import os\nX = os.getenv("X", "1")\nY = os.getenv("X", "1")\n'
    assert len(_reads(tmp_path, src)["X"]) == 1


def test_differing_reads_in_one_file_are_kept(tmp_path):
    src = 'import os\nX = os.getenv("X", "1")\nY = os.getenv("X", "2")\nZ = os.environ["X"]\n'
    assert [(r["kind"], r["default"]) for r in _reads(tmp_path, src)["X"]] == [
        ("optional", "1"), ("optional", "2"), ("required", None)]


def test_text_that_looks_like_a_read_is_not_a_read(tmp_path):
    src = ('import os\n# os.getenv("X")\n"""os.environ["X"]"""\n'
           'S = \'os.environ.get("X")\'\n')
    res = settings_scan.scan(_tree(tmp_path, {"m.py": src}))
    assert res["settings"] == [] and res["unresolved"] == []


def test_a_local_named_environ_is_not_os_environ(tmp_path):
    src = 'import os\nenviron = {}\nX = environ.get("X")\nY = environ["Y"]\n'
    res = settings_scan.scan(_tree(tmp_path, {"m.py": src}))
    assert res["settings"] == [] and res["unresolved"] == []


def test_a_syntax_error_raises(tmp_path):
    with pytest.raises(SyntaxError):
        settings_scan.scan(_tree(tmp_path, {"m.py": "def (:\n"}))
