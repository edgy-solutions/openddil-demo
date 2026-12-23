"""Each gateway call site that opens a URL hands urlopen the floor context.

No network: urlopen is replaced and records the context it is given.
"""
import ast
import importlib
import pathlib
import sys

import pytest
import ssl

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


@pytest.fixture
def pep(monkeypatch):
    monkeypatch.setenv("OPENDDIL_ELECTRIC_URL", "http://electric.invalid")
    monkeypatch.setenv("OPENDDIL_TOPAZ_URL", "http://topaz.invalid")
    monkeypatch.delenv("OPENDDIL_OIDC_ISSUER", raising=False)
    saved = sys.modules.pop("pep", None)
    mod = importlib.import_module("pep")
    yield mod
    sys.modules.pop("pep", None)
    if saved is not None:
        sys.modules["pep"] = saved


def test_oidc_http_json(monkeypatch):
    import oidc
    seen = _capture(monkeypatch, oidc)
    _call(oidc._http_json, "https://idp.invalid/jwks")
    _assert_floor(seen)


def test_manual_qa_ask_upstream(monkeypatch):
    import manual_qa
    seen = _capture(monkeypatch, manual_qa)
    _call(manual_qa.ask_upstream, "https://qa.invalid/ask", question="q", dmcs=[],
          on_behalf_of="u", token=None, timeout=1)
    _assert_floor(seen)


def test_pep_ask_topaz(pep, monkeypatch):
    seen = _capture(monkeypatch, pep)
    _call(pep.ask_topaz, "someone")
    _assert_floor(seen)


def test_pep_delete_handle_upstream(pep, monkeypatch):
    seen = _capture(monkeypatch, pep)
    _call(pep._delete_handle_upstream, "h1")
    _assert_floor(seen)


def test_pep_wan_upstream(pep, monkeypatch):
    monkeypatch.setattr(pep, "WAN_CONTROL_URL", "https://wan.invalid")
    seen = _capture(monkeypatch, pep)
    _call(pep._wan_upstream, "GET", "/x")
    _assert_floor(seen)


def test_pep_reports_pane(pep, monkeypatch):
    monkeypatch.setattr(pep, "EGRESS_PANE", "https://pane.invalid")
    seen = _capture(monkeypatch, pep)
    _call(pep._reports_pane, ["a1"])
    _assert_floor(seen)


# The remaining pep sites sit inside request handlers that need a running
# server to reach; they are pinned one by one by reading the call itself.
@pytest.mark.parametrize("name", ["pep.py", "oidc.py", "manual_qa.py"])
def test_every_urlopen_site_passes_the_helper(name):
    path = HERE / name
    for idx in range(len(_urlopen_calls(path))):
        _check_site(path, idx)
