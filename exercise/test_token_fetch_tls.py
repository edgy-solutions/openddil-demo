"""The link-control token fetch opens its URL with the floor context.

No network, no port: urlopen is replaced and records the context it is given.
"""
import io
import pathlib
import ssl
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import control  # noqa: E402


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_token_fetch_context_has_floor_and_checks_certificates(tmp_path, monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None, context=None):
        seen.append(context)
        return _Resp(b'{"access_token": "t", "expires_in": 300}')

    secret = tmp_path / "secret"
    secret.write_text("s3cr3t-value-xyz\n", encoding="utf-8")
    monkeypatch.setattr(control.urllib.request, "urlopen", fake_urlopen)
    lc = control.LinkControl(pep_url="https://pep.invalid", token_url="https://idp.invalid/t",
                             client_id="c", client_secret_file=str(secret))
    token, _ttl = lc._fetch_token()
    assert token == "t"
    assert len(seen) == 1
    ctx = seen[0]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
