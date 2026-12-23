"""Each egress call site that opens a URL hands urlopen the floor context.

No network: urlopen is replaced and records the context it is given.
"""
import ast
import pathlib
import ssl
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

class _Stop(Exception):
    """Raised by the fake urlopen once it has seen the context."""


def _capture(monkeypatch, module):
    seen = []

    def fake_urlopen(req, timeout=None, context=None, **kw):
        seen.append(context)
        raise _Stop()

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)
    return seen


def _call(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except BaseException as exc:  # noqa: BLE001 -- the fake stops the call; swallowing paths are fine
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise


def _assert_floor(seen):
    assert len(seen) == 1, "the call must reach urlopen exactly once"
    ctx = seen[0]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def _urlopen_calls(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute) and n.func.attr == "urlopen"]


def _site_ids(path):
    return [f"{path.name}:{n.lineno}" for n in _urlopen_calls(path)]


def _check_site(path, idx):
    node = _urlopen_calls(path)[idx]
    kw = {k.arg: k.value for k in node.keywords}
    assert "context" in kw, "urlopen without context="
    v = kw["context"]
    helper = (isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "tls_context")
    # a name is allowed only where the module builds it with tls_context() itself
    named = isinstance(v, ast.Name) and f"{v.id} = tls_context(" in path.read_text(encoding="utf-8").replace("ctx = None", "")
    assert helper or named, ast.unparse(v)


def test_client_credentials_default_post(monkeypatch):
    import client_credentials
    seen = _capture(monkeypatch, client_credentials)
    _call(client_credentials._default_post, "https://idp.invalid/t", b"x", {})
    _assert_floor(seen)


def test_forwarder_default_post(monkeypatch):
    import forwarder
    seen = _capture(monkeypatch, forwarder)
    _call(forwarder._default_post, "https://sink.invalid/t", b"x", {})
    _assert_floor(seen)


def test_gate_ask_topaz(monkeypatch):
    import gate
    seen = _capture(monkeypatch, gate)
    _call(gate.ask_topaz, "dest")
    _assert_floor(seen)


def test_intake_http_fetch(monkeypatch):
    import intake
    seen = _capture(monkeypatch, intake)
    _call(intake.http_fetch, "https://hub.invalid/x")
    _assert_floor(seen)


def test_intake_http_fetch_status(monkeypatch):
    import intake
    seen = _capture(monkeypatch, intake)
    _call(intake.http_fetch_status, "https://hub.invalid/x")
    _assert_floor(seen)


@pytest.mark.parametrize("name", ["client_credentials.py", "forwarder.py", "gate.py", "intake.py"])
def test_every_urlopen_site_passes_the_helper(name):
    path = HERE / name
    for idx in range(len(_urlopen_calls(path))):
        _check_site(path, idx)
