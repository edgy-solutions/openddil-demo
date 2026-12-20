"""A container's cgroup v2 files. The parsers take text, so tests can feed recorded files."""
import pathlib
import subprocess

ROOT = pathlib.Path("/sys/fs/cgroup")


def parse_proc_cgroup(text):
    """The v2 path from /proc/<pid>/cgroup, e.g. /system.slice/docker-<id>.scope."""
    for line in text.splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3 and parts[0] == "0":
            return parts[2].strip()
    raise ValueError("no cgroup v2 line (0::path) in the text")


def parse_flat_keyed(text):
    """'key value' lines to {key: int}. Lines that do not parse are skipped."""
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                pass
    return out


def parse_memory_stat(text):
    """anon and file are kept apart; the whole table is returned as well."""
    d = parse_flat_keyed(text)
    return {"anon": d.get("anon"), "file": d.get("file"), "all": d}


def parse_cpu_stat(text):
    return parse_flat_keyed(text).get("usage_usec")


def parse_cpu_max(text):
    """(quota_us or None for 'max', period_us)."""
    q, p = text.split()
    return (None if q == "max" else int(q)), int(p)


def parse_memory_max(text):
    t = text.strip()
    return None if t == "max" else int(t)


def parse_int(text):
    return int(text.strip())


def cgroup_dir(container):
    pid = subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}}", container],
                         capture_output=True, text=True, check=True).stdout.strip()
    if not pid or pid == "0":
        raise RuntimeError(f"{container} is not running")
    path = parse_proc_cgroup(pathlib.Path(f"/proc/{pid}/cgroup").read_text())
    return ROOT / path.lstrip("/")


def read(container, d=None):
    """One reading: memory.current, anon, file, usage_usec, and the limits."""
    d = d or cgroup_dir(container)
    ms = parse_memory_stat((d / "memory.stat").read_text())
    q, p = parse_cpu_max((d / "cpu.max").read_text())
    return {"memory_current": parse_int((d / "memory.current").read_text()),
            "anon": ms["anon"], "file": ms["file"],
            "usage_usec": parse_cpu_stat((d / "cpu.stat").read_text()),
            "memory_max": parse_memory_max((d / "memory.max").read_text()),
            "cpu_quota_us": q, "cpu_period_us": p}
