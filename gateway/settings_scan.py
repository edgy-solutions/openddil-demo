"""List the environment settings the gateway source reads.

`scan(gateway_dir)` parses every Python file under the gateway folder with
`ast` (nothing is imported or executed) and returns the settings it reads,
plus a list of environment uses it could not resolve to a fixed name.
`gateway/settings.json` is that result, committed; `test_settings_list.py`
fails when the file and the source disagree. Standard library only.

    python gateway/settings_scan.py --write    rewrite gateway/settings.json
    python gateway/settings_scan.py --check    exit 1 when it is out of date
"""
from __future__ import annotations

import ast
import json
import os
import sys

SCHEMA = 1
LIST_FILE = "settings.json"
_SELF = "settings_scan.py"
_OTHER_OS_ATTRS = {"environb", "getenvb", "putenv", "unsetenv"}
_LITERALS = (str, int, float, bool, type(None))


def _py_files(root):
    found = []
    for base, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in ("testdata", "__pycache__"))
        for n in sorted(names):
            if not n.endswith(".py"):
                continue
            if n == "conftest.py" or n.startswith("test_"):
                continue
            rel = os.path.relpath(os.path.join(base, n), root).replace(os.sep, "/")
            if rel == _SELF:
                continue
            found.append(rel)
    return sorted(found)


def _default(node):
    """(default, default_source) for a default-argument node or None."""
    if node is None:
        return None, "none"
    if isinstance(node, ast.Constant) and type(node.value) in _LITERALS:
        return node.value, "literal"
    return ast.unparse(node), "expression"


class _File:
    def __init__(self, rel, source):
        self.rel = rel
        self.tree = ast.parse(source, filename=rel)
        self.parents = {}
        for p in ast.walk(self.tree):
            for c in ast.iter_child_nodes(p):
                self.parents[c] = p
        self.os_names, self.getenv_names, self.environ_names = set(), set(), set()
        self.other_names = set()
        self.reads = []        # (line, col, name, kind, default, source)
        self.unresolved = []   # (line, col, source)
        self.helpers = {}      # function name -> helper description
        self._imports()

    # -- imports ---------------------------------------------------------
    def _imports(self):
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    if a.name == "os":
                        self.os_names.add(a.asname or "os")
                    elif a.name.startswith("os.") and not a.asname:
                        self.os_names.add("os")
            elif isinstance(n, ast.ImportFrom) and n.module == "os" and not n.level:
                for a in n.names:
                    bound = a.asname or a.name
                    if a.name == "getenv":
                        self.getenv_names.add(bound)
                    elif a.name == "environ":
                        self.environ_names.add(bound)
                    elif a.name in _OTHER_OS_ATTRS:
                        self.other_names.add(bound)
                    elif a.name == "*":
                        self.unresolve(n, n)

    # -- helpers ---------------------------------------------------------
    def unresolve(self, anchor, shown):
        self.unresolved.append((anchor.lineno, anchor.col_offset, ast.unparse(shown)))

    def _read(self, node, name, kind, default_node):
        d, src = _default(default_node)
        self.reads.append((node.lineno, node.col_offset, name, kind, d, src))

    def _is_os_attr(self, node, attrs):
        return (isinstance(node, ast.Attribute) and node.attr in attrs
                and isinstance(node.value, ast.Name) and node.value.id in self.os_names)

    def _function_of(self, node):
        p = self.parents.get(node)
        while p is not None and not isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef)):
            p = self.parents.get(p)
        return p

    def _stmt_of(self, node):
        p = node
        while p is not None and not isinstance(p, ast.stmt):
            p = self.parents.get(p)
        return p or node

    @staticmethod
    def _params(fn):
        a = fn.args
        return [x.arg for x in a.posonlyargs + a.args] + [x.arg for x in a.kwonlyargs]

    def _call_args(self, call, positional_names):
        """Map the argument names of a call; None when it cannot be mapped."""
        if any(isinstance(a, ast.Starred) for a in call.args):
            return None
        if any(k.arg is None for k in call.keywords):
            return None
        out = {}
        for i, a in enumerate(call.args):
            if i >= len(positional_names):
                return None
            out[positional_names[i]] = a
        for k in call.keywords:
            if k.arg in out:
                return None
            out[k.arg] = k.value
        return out

    # -- one read form ---------------------------------------------------
    def _name_arg(self, node, call, name_node, kind, default_node, shown):
        if isinstance(name_node, ast.Constant) and isinstance(name_node.value, str):
            self._read(node, name_node.value, kind, default_node)
            return
        if isinstance(name_node, ast.Name) and kind in ("optional", "required"):
            fn = self._function_of(node)
            if (fn is not None and name_node.id in self._params(fn)
                    and not isinstance(self.parents.get(fn), ast.ClassDef)
                    and shown is not None):
                self.helpers[fn.name] = (fn, name_node.id, kind, default_node)
                return
        self.unresolve(node, shown if shown is not None else node)

    def _call_read(self, node, call, how):
        names = ["key", "default"]
        mapped = self._call_args(call, names)
        if mapped is None or "key" not in mapped or set(mapped) - set(names):
            self.unresolve(node, call)
            return
        if how == "pop" or how == "setdefault" or how == "get" or how == "getenv":
            self._name_arg(node, call, mapped["key"], "optional", mapped.get("default"), call)

    def scan_env(self):
        for node in ast.walk(self.tree):
            parent = self.parents.get(node)
            if isinstance(node, ast.Attribute) or (
                    isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)):
                if self._is_os_attr(node, {"getenv"}) or (
                        isinstance(node, ast.Name) and node.id in self.getenv_names):
                    if isinstance(parent, ast.Call) and parent.func is node:
                        self._call_read(node, parent, "getenv")
                    else:
                        self.unresolve(node, parent if isinstance(parent, ast.expr) else node)
                elif self._is_os_attr(node, {"environ"}) or (
                        isinstance(node, ast.Name) and node.id in self.environ_names):
                    self._environ(node, parent)
                elif self._is_os_attr(node, _OTHER_OS_ATTRS) or (
                        isinstance(node, ast.Name) and node.id in self.other_names):
                    shown = parent if isinstance(parent, ast.Call) and parent.func is node else node
                    self.unresolve(node, shown)

    def _environ(self, node, parent):
        gp = self.parents.get(parent)
        if isinstance(parent, ast.Attribute) and parent.value is node:
            if isinstance(gp, ast.Call) and gp.func is parent:
                if parent.attr in ("get", "setdefault", "pop"):
                    self._call_read(node, gp, parent.attr)
                else:
                    self.unresolve(node, gp)
            else:
                self.unresolve(node, parent)
        elif isinstance(parent, ast.Subscript) and parent.value is node:
            if isinstance(parent.ctx, ast.Load):
                self._name_arg(node, None, parent.slice, "required", None, parent)
            else:
                self.unresolve(node, self._stmt_of(parent))
        elif isinstance(parent, ast.Compare) and node in parent.comparators:
            i = parent.comparators.index(node)
            if isinstance(parent.ops[i], (ast.In, ast.NotIn)):
                needle = parent.left if i == 0 else parent.comparators[i - 1]
                if isinstance(needle, ast.Constant) and isinstance(needle.value, str):
                    self._read(node, needle.value, "presence", None)
                else:
                    self.unresolve(node, parent)
            else:
                self.unresolve(node, parent)
        elif isinstance(parent, ast.Call):
            self.unresolve(node, parent)
        else:
            self.unresolve(node, parent if isinstance(parent, ast.expr) else node)

    # -- reader helpers --------------------------------------------------
    def scan_helper_calls(self):
        for node in ast.walk(self.tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in self.helpers):
                continue
            fn, pname, kind, inner_default = self.helpers[node.func.id]
            a = fn.args
            positional = [x.arg for x in a.posonlyargs + a.args]
            mapped = self._call_args(node, positional)
            if mapped is None or pname not in mapped:
                self.unresolve(node, node)
                continue
            name_node = mapped[pname]
            if not (isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)):
                self.unresolve(node, node)
                continue
            if isinstance(inner_default, ast.Name) and inner_default.id in self._params(fn):
                p = inner_default.id
                if p in mapped:
                    d_node = mapped[p]
                else:
                    d_node = self._signature_default(fn, p)
                self._read(node, name_node.value, kind, d_node)
            elif inner_default is None:
                self._read(node, name_node.value, kind, None)
            else:
                self.reads.append((node.lineno, node.col_offset, name_node.value, kind,
                                   ast.unparse(inner_default), "expression"))

    @staticmethod
    def _signature_default(fn, p):
        a = fn.args
        pos = a.posonlyargs + a.args
        names = [x.arg for x in pos]
        if p in names:
            k = names.index(p) - (len(pos) - len(a.defaults))
            return a.defaults[k] if k >= 0 else None
        for x, d in zip(a.kwonlyargs, a.kw_defaults):
            if x.arg == p:
                return d
        return None


def scan(gateway_dir):
    """Return {"schema", "settings", "unresolved"} for the source under gateway_dir."""
    settings = {}
    unresolved = []
    for rel in _py_files(gateway_dir):
        with open(os.path.join(gateway_dir, rel), encoding="utf-8") as fh:
            f = _File(rel, fh.read())
        f.scan_env()
        f.scan_helper_calls()
        seen = set()
        for line, col, name, kind, d, src in sorted(f.reads, key=lambda r: (r[0], r[1])):
            key = (name, kind, json.dumps(d), src)
            if key in seen:
                continue
            seen.add(key)
            settings.setdefault(name, []).append(
                {"file": rel, "kind": kind, "default": d, "default_source": src})
        for line, col, source in sorted(f.unresolved):
            unresolved.append({"file": rel, "line": line, "source": source})
    return {
        "schema": SCHEMA,
        "settings": [{"name": n, "reads": settings[n]} for n in sorted(settings)],
        "unresolved": unresolved,
    }


def to_written(result):
    """The form stored in settings.json: unresolved entries without line numbers."""
    return {
        "schema": result["schema"],
        "settings": result["settings"],
        "unresolved": [{"file": u["file"], "source": u["source"]} for u in result["unresolved"]],
    }


def render(result):
    return json.dumps(to_written(result), indent=2, sort_keys=False, ensure_ascii=True) + "\n"


def compare(listed, fresh):
    """Differences between the committed list and a fresh scan, by class."""
    fresh = to_written(fresh)
    a = {s["name"]: s["reads"] for s in listed.get("settings", [])}
    b = {s["name"]: s["reads"] for s in fresh["settings"]}
    return {
        "not_listed": sorted(set(b) - set(a)),
        "no_reader": sorted(set(a) - set(b)),
        "differs": {n: (a[n], b[n]) for n in sorted(set(a) & set(b)) if a[n] != b[n]},
        "unresolved": (listed.get("unresolved", []), fresh["unresolved"])
        if listed.get("unresolved", []) != fresh["unresolved"] else None,
        "schema": (listed.get("schema"), fresh["schema"])
        if listed.get("schema") != fresh["schema"] else None,
    }


def describe(diff):
    """Short text for a non-empty `compare` result ('' when there is none)."""
    out = []
    if diff["not_listed"]:
        out.append("read in the source but not on the list: " + ", ".join(diff["not_listed"]))
    if diff["no_reader"]:
        out.append("listed but nothing reads it: " + ", ".join(diff["no_reader"]))
    for n, (old, new) in diff["differs"].items():
        out.append(f"entry differs for {n}: listed {json.dumps(old)} but source has {json.dumps(new)}")
    if diff["unresolved"]:
        old, new = diff["unresolved"]
        out.append(f"unresolved reads differ: listed {json.dumps(old)} but source has {json.dumps(new)}")
    if diff["schema"]:
        out.append(f"schema differs: listed {diff['schema'][0]} but scanner writes {diff['schema'][1]}")
    return "\n".join(out)


def _here():
    return os.path.dirname(os.path.abspath(__file__))


def main(argv):
    if len(argv) != 2 or argv[1] not in ("--write", "--check"):
        print("usage: settings_scan.py --write | --check", file=sys.stderr)
        return 2
    path = os.path.join(_here(), LIST_FILE)
    fresh = scan(_here())
    if argv[1] == "--write":
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(render(fresh))
        return 0
    with open(path, encoding="utf-8") as fh:
        listed = json.load(fh)
    text = describe(compare(listed, fresh))
    if text:
        print(text)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
