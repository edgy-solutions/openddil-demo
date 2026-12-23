"""Startup check of OPENDDIL_EGRESS_FORMAT_MODE in main.py. No Kafka, no port.

A bad value stops `main()` before it imports the Kafka client or reads any
route, so `main()` is called directly; the good and unset cases are checked
on the extracted `_format_mode_ok`, since `main()` would go on to connect.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import main as main_mod  # noqa: E402

ENV = "OPENDDIL_EGRESS_FORMAT_MODE"


@pytest.mark.parametrize("kinds_dir_exists", [True, False])
def test_bad_mode_stops_main_with_exit_2(kinds_dir_exists, tmp_path, monkeypatch, caplog):
    kinds = tmp_path / "kinds"
    if kinds_dir_exists:
        kinds.mkdir()
        (kinds / "KindT.schema.json").write_text(
            '{"type": "object", "properties": {"ts": {"type": "string"}}}')
    monkeypatch.setattr(main_mod, "KINDS_DIR", kinds)
    monkeypatch.setenv(ENV, "strict" + "x" * 100)
    with caplog.at_level(logging.ERROR, logger="egress"):
        assert main_mod.main() == 2
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    msg = errors[0].getMessage()
    assert ENV in msg and "'off', 'report', 'enforce'" in msg
    assert "strict" + "x" * 34 in msg
    assert "x" * 35 not in msg


@pytest.mark.parametrize("value", ["off", "report", "enforce"])
def test_good_mode_passes_the_check(value, monkeypatch, caplog):
    monkeypatch.setenv(ENV, value)
    assert main_mod._format_mode_ok() is True
    assert not caplog.records


def test_unset_mode_passes_the_check(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    assert main_mod._format_mode_ok() is True
