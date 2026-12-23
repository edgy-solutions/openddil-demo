"""The relay's consumer groups keep their pre-rename values.

The relay services and configs were renamed from Connect to relay, but a
consumer group is the broker's record of what the relay has read. Renaming one
would start the relay over from its configured offset and leave the old group
behind. These values are literals; this test fails if a rename reaches them.
"""
from __future__ import annotations

import pathlib

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]

PINNED = [
    ("openddil-base-connect.yaml", "connect-dis-mapper"),
    ("relay.yaml", "bridge-group"),
    ("relay-edge-01.yaml", "bridge-group-edge-01"),
    ("relay-edge-02.yaml", "bridge-group-edge-02"),
    ("relay-edge-03.yaml", "bridge-group-edge-03"),
]


def _find(node, key):
    """Every value under `key` anywhere in a parsed YAML tree."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                yield v
            yield from _find(v, key)
    elif isinstance(node, list):
        for v in node:
            yield from _find(v, key)


@pytest.mark.parametrize("path,expected", PINNED, ids=[p[0] for p in PINNED])
def test_consumer_group_is_unchanged(path, expected):
    doc = yaml.safe_load((ROOT / path).read_text())
    assert list(_find(doc, "consumer_group")) == [expected]
