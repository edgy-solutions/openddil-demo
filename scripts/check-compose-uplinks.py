#!/usr/bin/env python3
"""Check the compose uplink topology files agree (reads files, starts nothing).

One toxiproxy proxy per edge uplink (ADR-0021): uplink-edge-0N listens on
18400+N-1 and forwards to the matching redpanda-hq listener uplink_N-1,
which advertises toxiproxy:<port>. Exits non-zero, one line per failure.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT_BASE = 18400
EDGES = ("edge-01", "edge-02", "edge-03")
PROXIES = {f"uplink-{e}": PORT_BASE + i for i, e in enumerate(EDGES)}

errors: list[str] = []


def fail(msg: str) -> None:
    errors.append(msg)


def read(name: str) -> str:
    try:
        return (ROOT / name).read_text()
    except OSError as e:
        fail(f"{name}: unreadable: {e}")
        return ""


def port_of(addr: str) -> int | None:
    m = re.search(r":(\d+)$", addr)
    return int(m.group(1)) if m else None


def check_toxiproxy() -> None:
    raw = read("toxiproxy.json")
    if not raw:
        return
    try:
        entries = json.loads(raw)
    except json.JSONDecodeError as e:
        fail(f"toxiproxy.json: invalid JSON: {e}")
        return
    names = sorted(e.get("name", "") for e in entries)
    if names != sorted(PROXIES):
        fail(f"toxiproxy.json: proxies are {names}, expected {sorted(PROXIES)}")
    for e in entries:
        name = e.get("name", "")
        lp, up = port_of(e.get("listen", "")), port_of(e.get("upstream", ""))
        if lp != up:
            fail(f"toxiproxy.json: {name} listen port {lp} != upstream port {up}")
        if name in PROXIES and lp != PROXIES[name]:
            fail(f"toxiproxy.json: {name} listens on {lp}, expected {PROXIES[name]}")


def check_connect() -> None:
    for edge, port in zip(EDGES, PROXIES.values()):
        name = f"redpanda-connect-{edge}.yaml"
        text = read(name)
        m = re.search(r"output:\s*\n\s+kafka:\s*\n\s+addresses:\s*\n\s+-\s*(\S+)", text)
        want = f"toxiproxy:{port}"
        if not m:
            fail(f"{name}: no output kafka address found")
        elif m.group(1) != want:
            fail(f"{name}: output address {m.group(1)}, expected {want}")


def check_broker() -> None:
    text = read("docker-compose.yml")
    m = re.search(r"^  redpanda-hq:\n(.*?)(?=^  \S)", text, re.S | re.M)
    if not m:
        fail("docker-compose.yml: no redpanda-hq service")
        return
    block = m.group(1)
    if "PLAINTEXT://redpanda-hq:19092" not in block:
        fail("docker-compose.yml: redpanda-hq PLAINTEXT does not advertise redpanda-hq:19092")
    for i, port in enumerate(PROXIES.values()):
        if f"uplink_{i}://0.0.0.0:{port}" not in block:
            fail(f"docker-compose.yml: redpanda-hq has no uplink_{i} listener on {port}")
        if f"uplink_{i}://toxiproxy:{port}" not in block:
            fail(f"docker-compose.yml: redpanda-hq uplink_{i} does not advertise toxiproxy:{port}")


def check_stale() -> None:
    files = ["docker-compose.yml", "toxiproxy.json", "redpanda-connect.yaml"]
    files += [f"redpanda-connect-{e}.yaml" for e in EDGES]
    for name in files:
        text = read(name)
        for needle in ("hq-link", "toxiproxy:8474"):
            if needle in text:
                fail(f"{name}: still mentions {needle}")


def main() -> int:
    check_toxiproxy()
    check_connect()
    check_broker()
    check_stale()
    for e in errors:
        print(e)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
