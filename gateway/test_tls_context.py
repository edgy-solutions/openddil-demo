"""TLS floor: helper behaviour and a repo-wide guard against bare contexts."""
import ast
import pathlib
import ssl

from tls_context import tls_context

ROOT = pathlib.Path(__file__).resolve().parents[1]
HELPERS = [ROOT / d / "tls_context.py" for d in ("gateway", "egress", "exercise")]
SKIP_DIRS = {"tests", "node_modules", ".venv", ".git"}
CONTEXT_MAKERS = {"create_default_context", "SSLContext"}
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


def _bound_names(tree):
    """Names this file binds to the ssl module, to its context makers, and to urlopen."""
    ssl_mods, makers, openers, star = set(), set(), set(), []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "ssl":
                    ssl_mods.add(a.asname or "ssl")
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                if node.module == "ssl" and a.name == "*":
                    star.append(node.lineno)
                elif node.module == "ssl" and a.name in CONTEXT_MAKERS:
                    makers.add(a.asname or a.name)
                elif node.module == "urllib.request" and a.name == "urlopen":
                    openers.add(a.asname or a.name)
    return ssl_mods, makers, openers, star


def find_violations(source):
    """Line numbers and reasons for TLS client code that skips the floor.

    A context made without tls_context() needs the inline marker and a
    minimum_version line within three lines. This sees `ssl.X(...)`, an
    aliased module, and `from ssl import X [as Y]`. An urlopen call, however
    spelled, needs a context= keyword.
    """
    tree = ast.parse(source)
    lines = source.splitlines()
    ssl_mods, makers, openers, star = _bound_names(tree)
    found = [(n, "from ssl import *") for n in star]
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Attribute):
            is_maker = (f.attr in CONTEXT_MAKERS and isinstance(f.value, ast.Name)
                        and f.value.id in ssl_mods)
            is_open = f.attr == "urlopen"
        elif isinstance(f, ast.Name):
            is_maker = f.id in makers
            is_open = f.id in openers or f.id == "urlopen"
        else:
            continue
        if is_maker:
            i = node.lineno - 1
            window = lines[max(0, i - 3): i + 4]
            marked = any(MARKER in w for w in window)
            has_min = any("minimum_version" in w and MARKER not in w for w in window)
            if not (marked and has_min):
                found.append((node.lineno, "context without tls_context() or inline minimum"))
        elif is_open and not any(k.arg == "context" for k in node.keywords):
            found.append((node.lineno, "urlopen without context="))
    return sorted(found)


def test_guard_samples():
    ok_and_bad = {
        "import ssl\nssl.create_default_context()\n": 1,
        "import ssl as s\ns.SSLContext()\n": 1,
        "from ssl import create_default_context\ncreate_default_context()\n": 1,
        "from ssl import SSLContext as C\nC()\n": 1,
        "from ssl import *\n": 1,
        "import urllib.request\nurllib.request.urlopen(u)\n": 1,
        "from urllib.request import urlopen\nurlopen(u, timeout=3)\n": 1,
        "from urllib.request import urlopen as go\ngo(u)\n": 1,
        "import urllib.request\nurllib.request.urlopen(u, context=None)\n": 0,
        "from urllib.request import urlopen\nurlopen(u, context=c)\n": 0,
        "from ssl import create_default_context\nx = 1\n": 0,
        "import ssl\nssl.create_default_context()  # tls-minimum: set inline\n"
        "c.minimum_version = ssl.TLSVersion.TLSv1_2\n": 0,
        "from ssl import create_default_context\n"
        "c = create_default_context()  # tls-minimum: set inline\n"
        "c.minimum_version = 1\n": 0,
        "# ssl.create_default_context()\n# urlopen(u)\n": 0,
        "def urlopen(x): ...\nopen_it(urlopen)\n": 0,
    }
    for src, want in ok_and_bad.items():
        assert len(find_violations(src)) == want, src


def test_no_bare_ssl_contexts_or_urlopen():
    bad = []
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT)
        if SKIP_DIRS & set(rel.parts) or p in HELPERS or p.name.startswith("test_"):
            continue
        for lineno, why in find_violations(p.read_text(encoding="utf-8")):
            bad.append(f"{rel}:{lineno} {why}")
    assert not bad, f"use tls_context() or mark an inline minimum: {bad}"
