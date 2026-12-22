"""The scenario's totals: rec/s, bytes/s, Mbit/s and bytes a week, raw and refined."""
from . import load_json

WEEK_S = 7 * 24 * 3600
TYPES = ("A", "B", "C")


def load_scenario(name):
    return load_json("scenarios", name)


def totals(scenario, mode):
    """Per type and total. D and the heartbeat are excluded, as the sizing model counts."""
    out = {}
    for t in TYPES:
        spec = scenario["types"][t]
        rec_s = spec["sources"] * spec[mode]["rec_per_s"]
        bytes_s = rec_s * spec[mode]["bytes"]
        out[t] = _row(rec_s, bytes_s)
    out["total"] = _row(sum(out[t]["rec_s"] for t in TYPES), sum(out[t]["bytes_s"] for t in TYPES))
    return out


def _row(rec_s, bytes_s):
    return {"rec_s": rec_s, "bytes_s": bytes_s, "mbit_s": bytes_s * 8 / 1e6, "week_bytes": bytes_s * WEEK_S}


def table(scenario):
    lines = []
    for mode in ("raw", "refined"):
        tot = totals(scenario, mode)
        lines.append(f"{scenario['name']} {mode} (D and heartbeat excluded)")
        lines.append(f"  {'type':<6}{'rec/s':>10}{'bytes/s':>12}{'Mbit/s':>9}{'GB/week':>10}")
        for k in (*TYPES, "total"):
            r = tot[k]
            lines.append(f"  {k:<6}{r['rec_s']:>10,.0f}{r['bytes_s']:>12,.0f}{r['mbit_s']:>9.2f}{r['week_bytes'] / 1e9:>10.1f}")
    return "\n".join(lines)
