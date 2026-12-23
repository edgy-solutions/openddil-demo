"""NATION_RULE_TABLES is exactly the labelled tables with no `label_key` column.

The list in pep.py is hard-coded: a table that gains the column must come off
it in the same change, and a new labelled table without the column must go on
it. This reads the labelled-table list from the chart values and the columns
from the store's migrations, both in sibling checkouts (the directory holding
openddil-demo also holds openddil-helm and openddil-stack, as in
egress/test_forwarder_kafka.py). Each skips with its reason when its checkout
is absent. No service, no port.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
VALUES = REPO / "openddil-helm" / "openddil-demo" / "values.yaml"
MIGRATIONS = REPO / "openddil-stack" / "schema" / "migrations"


def _nation_rule_tables() -> frozenset[str]:
    tree = ast.parse((HERE / "pep.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "NATION_RULE_TABLES" for t in node.targets):
            return frozenset(ast.literal_eval(node.value.args[0]))
    raise AssertionError("NATION_RULE_TABLES not found in pep.py")


def _labelled_tables() -> list[str]:
    out, inside = [], False
    for line in VALUES.read_text().splitlines():
        if re.match(r"^  labeledTables:\s*$", line):
            inside = True
            continue
        if inside:
            m = re.match(r"^    - ([a-z_0-9]+)\s*$", line)
            if m:
                out.append(m.group(1))
            elif re.match(r"^\s{0,3}\S", line) and not line.lstrip().startswith("#"):
                break
    return out


def _tables_with_label_key() -> set[str]:
    """Tables a migration creates with, or alters to add, a `label_key` column."""
    have: set[str] = set()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        text = "\n".join(l for l in path.read_text().splitlines()
                         if not l.lstrip().startswith("--"))
        for stmt in text.split(";"):
            m = re.search(r'(?is)\b(?:ALTER|CREATE)\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?'
                          r'(?:ONLY\s+)?(?:"?public"?\.)?"?(\w+)"?', stmt)
            if m and re.search(r'(?i)\blabel_key"?\s+text', stmt):
                have.add(m.group(1))
    return have


@pytest.fixture(scope="module")
def schema():
    if not VALUES.is_file():
        pytest.skip(f"openddil-helm is not beside this checkout ({VALUES}): check by hand")
    if not MIGRATIONS.is_dir() or not any(MIGRATIONS.glob("*.sql")):
        pytest.skip(f"openddil-stack is not beside this checkout ({MIGRATIONS}): check by hand")
    labelled = _labelled_tables()
    assert labelled, "no labeledTables read from the chart values"
    return labelled, _tables_with_label_key()


def test_the_list_is_exactly_the_labelled_tables_without_the_key(schema):
    labelled, have = schema
    keyless = {t for t in labelled if t not in have}
    assert _nation_rule_tables() == keyless


def test_every_other_labelled_table_has_the_key_column(schema):
    labelled, have = schema
    listed = _nation_rule_tables()
    missing = [t for t in labelled if t not in listed and t not in have]
    assert not missing, f"labelled tables with no label_key column and not listed: {missing}"


def test_the_listed_tables_are_labelled_tables(schema):
    labelled, _ = schema
    assert _nation_rule_tables() <= set(labelled)
