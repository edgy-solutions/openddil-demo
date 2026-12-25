"""The forwarder test runs only when asked for by name.

A plain run of the egress tests must never start a container. These cases run
the forwarder test file in a child pytest with a stand-in `docker` first on
the PATH, which records each call and fails. Pure tests: no container and no
port.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
KAFKA_TEST = HERE / "test_forwarder_kafka.py"


def _run(tmp_path: Path, **switches: str) -> tuple[subprocess.CompletedProcess, Path]:
    calls = tmp_path / "docker-calls"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "docker"
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\nexit 1\n')
    fake.chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if k != "EGRESS_TEST_KAFKA"}
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    env.update(switches)
    out = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider",
         str(KAFKA_TEST)],
        cwd=HERE, env=env, capture_output=True, text=True, timeout=300)
    return out, calls


def test_a_plain_run_skips_the_file_and_never_calls_docker(tmp_path):
    out, calls = _run(tmp_path)
    # A module-level skip collects nothing, which pytest reports as exit 5.
    assert out.returncode in (0, 5), out.stdout[-2000:]
    assert out.stdout.rstrip().splitlines()[-1].startswith("1 skipped")
    assert "set EGRESS_TEST_KAFKA=1 to run it" in out.stdout
    assert not calls.exists(), calls.read_text()


@pytest.mark.parametrize("value", ["0", "", "yes"])
def test_a_switch_other_than_1_is_not_asking(tmp_path, value):
    out, calls = _run(tmp_path, EGRESS_TEST_KAFKA=value)
    assert "set EGRESS_TEST_KAFKA=1 to run it" in out.stdout
    assert not calls.exists(), calls.read_text()


def test_the_switch_lets_the_file_reach_docker(tmp_path):
    pytest.importorskip("confluent_kafka")
    pytest.importorskip("asyncpg")
    out, calls = _run(tmp_path, EGRESS_TEST_KAFKA="1")
    assert "docker is not available" in out.stdout, out.stdout[-2000:]
    assert calls.read_text().split("\n")[0] == "info"
