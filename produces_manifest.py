"""Expand produces.yaml topic templates. Stdlib + PyYAML only; self-contained so
other checkers can vendor it. Grammar: ${VAR}, ${VAR:-default} (default may nest
${...}), ${VAR|us} ('-' becomes '_'). An unset variable with no default raises."""
from __future__ import annotations

import yaml


def load(path) -> dict:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)["workloads"]


def _close(s: str, i: int) -> int:
    """Index of the '}' closing the '${' whose body starts at i."""
    depth = 1
    while i < len(s):
        if s.startswith("${", i):
            depth += 1
            i += 2
            continue
        if s[i] == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError(f"unterminated ${{ in {s!r}")


def expand(template: str, env: dict) -> str:
    out, i = [], 0
    while i < len(template):
        if not template.startswith("${", i):
            out.append(template[i])
            i += 1
            continue
        end = _close(template, i + 2)
        body = template[i + 2:end]
        i = end + 1
        name, sep, default = body.partition(":-")
        if sep:
            out.append(env[name] if env.get(name) else expand(default, env))
            continue
        name, bar, flt = body.partition("|")
        if bar and flt != "us":
            raise ValueError(f"unknown filter {flt!r} in {template!r}")
        if not env.get(name):
            raise KeyError(f"undefined ${{{name}}} with no default in {template!r}")
        out.append(env[name].replace("-", "_") if bar else env[name])
    return "".join(out)


# ---- added in openddil-demo (the rest is copied byte for byte from openddil-cm-service) ----
def expand_all(template: str, env: dict, config: dict | None = None) -> list[str]:
    """Every name a template stands for. '@config:<KEY>.<field>' takes <field> from each entry of the config
    list the chart passes in env var / file <KEY> (config[KEY]); any other template is one name via expand().
    A field may be optional per entry (a route's handoff_topic is set only on one-way routes): an entry without
    it gives no name, and a list in which no entry has it is an error."""
    if not template.startswith("@config:"):
        return [expand(template, env)]
    key, dot, field = template[len("@config:"):].partition(".")
    if not dot or not field:
        raise ValueError(f"bad config template {template!r}: want @config:<KEY>.<field>")
    if key not in (config or {}):
        raise KeyError(f"no fixture config for {key!r} in {template!r}")
    names = [str(entry[field]) for entry in config[key] if entry.get(field)]
    if not names:
        raise KeyError(f"no entry of fixture config {key!r} has {field!r} in {template!r}")
    return names
