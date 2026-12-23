"""Each exercise call site that opens a URL hands urlopen the floor context.

No network: urlopen is replaced and records the context it is given.
"""
import ast
import pathlib
import ssl
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import control  # noqa: E402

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



def test_scrape_one_context(monkeypatch):
    seen = _capture(monkeypatch, control)
    _call(control._scrape_one, "https://m.invalid/metrics")
    _assert_floor(seen)


def test_count_open(monkeypatch):
    seen = _capture(monkeypatch, control)
    _call(control.count_open, "https://restate.invalid")
    _assert_floor(seen)


def test_send_call(monkeypatch):
    seen = _capture(monkeypatch, control)
    _call(control.AppState._send_call, "https://x.invalid/c", "POST", {})
    _assert_floor(seen)


def test_loop_sampler_fetch(monkeypatch):
    seen = _capture(monkeypatch, control)
    _call(control.LoopSampler([], [])._fetch, "https://m.invalid/metrics", "m", ("a", "b"))
    _assert_floor(seen)


def test_kube_api_request_in_cluster_builds_ca_context(monkeypatch, tmp_path):
    (tmp_path / "token").write_text("t")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "kube.invalid")
    built = []
    real = control.tls_context

    def spy(cafile=None):
        built.append(cafile)
        return real()  # the CA file is not a real PEM; the floor is what is under test

    monkeypatch.setattr(control, "tls_context", spy)
    seen = _capture(monkeypatch, control)
    _call(control.KubeApi(sa_dir=tmp_path)._request, "GET", "/api")
    assert built == [str(tmp_path / "ca.crt")]
    _assert_floor(seen)


def test_every_urlopen_site_passes_the_helper():
    path = HERE / "control.py"
    for idx in range(len(_urlopen_calls(path))):
        _check_site(path, idx)
