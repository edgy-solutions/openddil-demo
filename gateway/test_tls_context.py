"""TLS floor: helper behaviour and repo-wide guards against bare contexts and calls given none."""
import ast
import pathlib
import re
import ssl

from tls_context import tls_context

ROOT = pathlib.Path(__file__).resolve().parents[1]
HELPERS = [ROOT / d / "tls_context.py" for d in ("gateway", "egress", "exercise")]
SKIP_DIRS = {"tests", "node_modules", ".venv", ".git"}
PATTERN = re.compile(r"ssl\.(create_default_context|SSLContext)\(")
MARKER = "# tls-minimum: set inline"


def test_helper_minimum_and_verify():
    ctx = tls_context()
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_helper_copies_identical():
    # Each deployable directory is mounted or copied alone, so each carries a copy.
    texts = {p.read_text(encoding="utf-8") for p in HELPERS}
    assert len(texts) == 1


def test_no_bare_ssl_contexts():
    bad = []
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT)
        if SKIP_DIRS & set(rel.parts) or p in HELPERS or p.name.startswith("test_"):
            continue
        lines = p.read_text(encoding="utf-8").splitlines()
        for i, ln in enumerate(lines):
            if ln.lstrip().startswith("#") or not PATTERN.search(ln):
                continue
            window = lines[max(0, i - 3): i + 4]
            marked = any(MARKER in w for w in window)
            has_min = any("minimum_version" in w and MARKER not in w for w in window)
            if not (marked and has_min):
                bad.append(f"{p.relative_to(ROOT)}:{i + 1}")
    assert not bad, f"use tls_context() or mark an inline minimum: {bad}"


# A context built by hand is one way to lose the floor; a call that is given no
# context at all is the other, and the scan above cannot see it: urlopen then
# builds Python's default context, and an opener built without an HTTPSHandler
# does the same for every request it sends. These names must be given a context.
NEEDS_CONTEXT = {"urlopen", "HTTPSHandler", "HTTPSConnection"}


def _called_name(func) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _has_context(call: ast.Call, name: str) -> bool:
    # context=None is the same as no context: Python's default is built.
    def given(v):
        return not (isinstance(v, ast.Constant) and v.value is None)
    if any(k.arg == "context" and given(k.value) for k in call.keywords):
        return True
    # HTTPSHandler(debuglevel, context) also takes it by position.
    return name == "HTTPSHandler" and len(call.args) >= 2 and given(call.args[1])


def _calls_without_tls(source: str) -> list[int]:
    """Line numbers of calls that are given no TLS settings: urlopen,
    HTTPSHandler or HTTPSConnection with no context; build_opener with no
    HTTPSHandler among its handlers; and urlopen named anywhere but as the
    callee of a call with a context (passed on, it is later called bare)."""
    tree = ast.parse(source)
    bad, given = [], set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _called_name(node.func)
        if name in NEEDS_CONTEXT:
            if _has_context(node, name):
                given.add(id(node.func))
            else:
                bad.append(node.lineno)
                given.add(id(node.func))
        elif name == "build_opener" and not any(
                isinstance(a, ast.Call) and _called_name(a.func) == "HTTPSHandler"
                for a in node.args):
            bad.append(node.lineno)
    for node in ast.walk(tree):
        if id(node) in given:
            continue
        if (isinstance(node, ast.Attribute) and node.attr == "urlopen") or (
                isinstance(node, ast.Name) and node.id == "urlopen"):
            bad.append(node.lineno)
    return sorted(set(bad))


def test_the_call_scan_sees_calls_with_no_tls_settings():
    cases = {
        "urllib.request.urlopen(req, timeout=5)": [1],
        "urllib.request.urlopen(req, timeout=5, context=tls_context())": [],
        "urllib.request.urlopen(req, context=None)": [1],
        "urllib.request.HTTPSHandler(0, None)": [1],
        "urllib.request.build_opener(_NoRedirect)": [1],
        "urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=c))": [],
        "urllib.request.build_opener(urllib.request.HTTPSHandler())": [1],
        "http.client.HTTPSConnection(host, 443)": [1],
        "http.client.HTTPSConnection(host, 443, context=c)": [],
        "f = a.open if x else urllib.request.urlopen": [1],
        "from urllib.request import urlopen\nurlopen(u)": [2],
    }
    for source, want in cases.items():
        assert _calls_without_tls(source) == want, source


def test_no_https_call_without_tls_settings():
    bad = []
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT)
        if SKIP_DIRS & set(rel.parts) or p in HELPERS or p.name.startswith("test_"):
            continue
        for line in _calls_without_tls(p.read_text(encoding="utf-8")):
            bad.append(f"{rel}:{line}")
    assert not bad, f"give these calls tls_context(): {bad}"
