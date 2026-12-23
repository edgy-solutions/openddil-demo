"""
Run record for the hero scenario suite.

`run_all.py` prints a summary and exits; nothing it prints can be cited later.
This module builds one structured record per run (per-test outcome, duration,
skip reason, plus the versions the run was made against) and writes it as JSON.

Standard library only. It must not import `_helpers` or `run_all`, so a pure
unit test can load it with nothing installed.

Anything the record cannot know is recorded as unknown with a short reason:
`{"value": None, "unknown_because": "<reason>"}`. It is never left out and
never guessed.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

SCHEMA = 1
SUITE = "hero_scenario_v3"
OUTCOMES = ("PASS", "SKIP", "FAIL", "TIMEOUT", "NOT_RUN")


def utc(ts: float) -> str:
    """`YYYY-MM-DDTHH:MM:SSZ` from an epoch time."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def skip_reason(outcome: str, last_line: str) -> str | None:
    """Text after the leading `SKIP:` for a SKIP, else None."""
    if outcome != "SKIP":
        return None
    line = last_line.strip()
    if line.startswith("SKIP:"):
        line = line[len("SKIP:"):]
    return line.strip()


def entry_for(name: str, outcome: str, last_line: str,
              duration_s: float | None) -> dict:
    """One per-test entry. (Not named `test_*`, so pytest never collects it.)"""
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome: {outcome!r}")
    return {
        "name": name,
        "outcome": outcome,
        "duration_s": None if duration_s is None else round(float(duration_s), 3),
        "skip_reason": skip_reason(outcome, last_line),
        "last_line": last_line,
    }


def build_record(*, started_at: float, finished_at: float, gate: dict,
                 tests: list[dict], timeout_s: int, exit_code: int,
                 versions: dict) -> dict:
    counts = {o: 0 for o in OUTCOMES}
    for t in tests:
        counts[t["outcome"]] += 1
    return {
        "schema": SCHEMA,
        "suite": SUITE,
        "started_at": utc(started_at),
        "finished_at": utc(finished_at),
        "duration_s": round(finished_at - started_at, 3),
        "exit_code": exit_code,
        "timeout_s": timeout_s,
        "gate": gate,
        "counts": counts,
        "tests": list(tests),
        "versions": versions,
    }


# --------------------------------------------------------------------------
# Versions
# --------------------------------------------------------------------------
def run(cmd: list[str], cwd) -> tuple[int, str]:
    """Default command runner: (return code, stdout)."""
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                          timeout=30)
    return proc.returncode, proc.stdout


def _known(value) -> dict:
    return {"value": value, "unknown_because": None}


def _unknown(reason: str) -> dict:
    return {"value": None, "unknown_because": reason}


def _try(runner, cmd, cwd):
    """(stdout, None) on success, (None, reason) otherwise."""
    try:
        code, out = runner(cmd, cwd)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, type(exc).__name__
    if code != 0:
        return None, f"exit {code}"
    return out, None


def _parse_images(out: str):
    """List of image dicts, or None when the output is not recognised."""
    text = out.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
        objs = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                objs.append(json.loads(line))
            except ValueError:
                return None
        parsed = objs
    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list) or not all(isinstance(o, dict) for o in parsed):
        return None

    def s(o, key):
        v = o.get(key)
        return None if v is None else str(v)

    images = [{"container": s(o, "ContainerName"), "repository": s(o, "Repository"),
               "tag": s(o, "Tag"), "id": s(o, "ID")} for o in parsed]
    images.sort(key=lambda i: (i["container"] or "", i["repository"] or ""))
    return images


def collect_versions(*, repo_dir, compose_dir, env, run=run) -> dict:
    out, why = _try(run, ["git", "rev-parse", "HEAD"], repo_dir)
    commit = _unknown(why) if why else _known(out.strip())

    out, why = _try(run, ["git", "status", "--porcelain"], repo_dir)
    dirty = _unknown(why) if why else _known(bool(out.strip()))

    chart = env.get("HERO_CHART_VERSION")
    chart_v = _known(chart) if chart else _unknown("HERO_CHART_VERSION not set")

    out, why = _try(run, ["docker", "compose", "images", "--format", "json"],
                    compose_dir)
    if why:
        images = _unknown(why)
    else:
        parsed = _parse_images(out)
        images = _unknown("unrecognised output") if parsed is None else _known(parsed)

    # The helpers run compose in a folder they work out for themselves. When
    # that is another checkout than the one holding this runner, the commit
    # above is the tests' and not the composition's, and the record says so.
    try:
        same = _known(Path(compose_dir).resolve() == Path(repo_dir).resolve())
    except OSError as exc:
        same = _unknown(type(exc).__name__)

    return {"repo_commit": commit, "repo_dirty": dirty,
            "compose_dir_is_repo_dir": same,
            "chart_version": chart_v, "images": images}


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------
def write_record(record: dict, directory, *, name: str | None = None) -> Path:
    """Write the record atomically; OSError propagates, no temp file is left."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if name is None:
        stamp = record["started_at"].replace(":", "").replace("-", "")
        name = f"hero-run-{stamp}-{os.getpid()}.json"
    target = directory / name
    text = json.dumps(record, indent=2, sort_keys=True) + "\n"
    # An ordinary create, not mkstemp: the record is meant to be read by
    # whoever cites it, so it gets the permissions any new file gets here.
    tmp = directory / f".{name}.{os.getpid()}.tmp"
    try:
        with open(tmp, "x", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target
