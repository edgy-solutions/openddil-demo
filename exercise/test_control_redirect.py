"""A request that carries credentials is never redirected.

The token fetch (it sends the client secret) and every link step (they send a
Bearer token or the header-mode subject) go through an opener that refuses any
3xx. No second location ever sees the credential. A request without
credentials follows a redirect as it always did.

Pure fakes: a handler stands in for the network, so no port is bound.
"""
from __future__ import annotations

import io
import json
import urllib.request
import urllib.response
from email.message import Message

import pytest

import control

FIRST = "http://pep.internal/proxies/uplink"
ELSEWHERE = "http://elsewhere.example/landing?x=1"
TOKEN = "http://idp.internal/token"
SECRET = "s3cr3t-value-xyz"


class FakeNet(urllib.request.HTTPHandler):
    """Answers by URL from `routes` ({url: (code, location_or_body)}) and
    records every request it receives, with its headers."""

    def __init__(self, routes):
        super().__init__()
        self.routes = routes
        self.seen: list[tuple[str, dict[str, str], bytes | None]] = []

    def http_open(self, req):
        self.seen.append((req.full_url,
                          {k.lower(): v for k, v in req.header_items()}, req.data))
        code, extra = self.routes[req.full_url]
        headers = Message()
        if 300 <= code < 400:
            headers["Location"] = extra
            body = b""
        else:
            body = extra
        resp = urllib.response.addinfourl(io.BytesIO(body), headers, req.full_url, code)
        resp.msg = "fake"
        return resp


def _routes(code):
    return {FIRST: (code, ELSEWHERE), ELSEWHERE: (200, b"{}"),
            TOKEN: (code, ELSEWHERE)}


@pytest.fixture
def net(monkeypatch):
    def install(routes):
        fake = FakeNet(routes)
        monkeypatch.setattr(control, "_CREDENTIALED_OPENER",
                            urllib.request.build_opener(fake, control._NoRedirect))
        # urlopen (the uncredentialed path) uses the global opener, with the
        # stock redirect handler.
        monkeypatch.setattr(urllib.request, "_opener",
                            urllib.request.build_opener(fake))
        return fake
    return install


def _app_send(url, **kw):
    return control.AppState._send_call(url, "POST", {"enabled": False}, **kw)


def _lc(tmp_path):
    f = tmp_path / "secret"
    f.write_text(SECRET + "\n", encoding="utf-8")
    return control.LinkControl(pep_url="http://pep.internal", token_url=TOKEN,
                               client_id="c", client_secret_file=str(f))


@pytest.mark.parametrize("code", [301, 302, 307, 308])
def test_link_step_with_a_bearer_does_not_follow_a_redirect(net, code):
    fake = net(_routes(code))
    status, error = _app_send(FIRST, extra_headers={"Authorization": "Bearer tok-1"},
                              credentialed=True)
    assert status is None
    assert f"status {code}" in error and "elsewhere.example" in error
    assert "landing" not in error and "x=1" not in error  # host only
    assert [u for u, _, _ in fake.seen] == [FIRST]
    assert all("authorization" not in h for u, h, _ in fake.seen if u != FIRST)


@pytest.mark.parametrize("code", [301, 302, 307, 308])
def test_link_step_in_header_mode_does_not_follow_a_redirect(net, code):
    fake = net(_routes(code))
    status, error = _app_send(FIRST, extra_headers={"X-OpenDDIL-Subject": "svc"},
                              credentialed=True)
    assert status is None and f"status {code}" in error
    assert [u for u, _, _ in fake.seen] == [FIRST]


@pytest.mark.parametrize("code", [301, 302, 307, 308])
def test_link_step_through_the_sender_is_failed_and_never_retried(net, code, tmp_path):
    fake = net(_routes(code))
    app = control.AppState.__new__(control.AppState)
    app.link_control = control.LinkControl(pep_url="http://pep.internal", subject="svc")
    status, error = app._send_link_step(FIRST, "POST", {"enabled": False}, "alice")
    assert status is None and f"status {code}" in error and "elsewhere.example" in error
    assert len(fake.seen) == 1


@pytest.mark.parametrize("code", [301, 302, 307, 308])
def test_token_fetch_does_not_follow_a_redirect(net, code, tmp_path):
    fake = net(_routes(code))
    lc = _lc(tmp_path)
    with pytest.raises(control.LinkControlError) as exc:
        lc._fetch_token()
    msg = str(exc.value)
    assert f"status {code}" in msg and "elsewhere.example" in msg
    assert SECRET not in msg
    assert [u for u, _, _ in fake.seen] == [TOKEN]  # the secret went to one place only
    assert ELSEWHERE not in [u for u, _, _ in fake.seen]


def test_a_redirected_token_fetch_fails_the_link_step_with_no_secret(net, tmp_path):
    fake = net(_routes(302))
    app = control.AppState.__new__(control.AppState)
    app.link_control = _lc(tmp_path)
    status, error = app._send_link_step(FIRST, "POST", {}, "alice")
    assert status is None and "elsewhere.example" in error and SECRET not in error
    assert [u for u, _, _ in fake.seen] == [TOKEN]


def test_a_request_without_credentials_still_follows_a_redirect(net):
    fake = net(_routes(302))
    status, error = _app_send(FIRST)
    assert (status, error) == (200, None)
    assert [u for u, _, _ in fake.seen] == [FIRST, ELSEWHERE]


def test_a_credentialed_success_is_unchanged(net):
    fake = net({FIRST: (200, b"{}")})
    status, error = _app_send(FIRST, extra_headers={"Authorization": "Bearer t"},
                              credentialed=True)
    assert (status, error) == (200, None)
    assert fake.seen[0][1]["authorization"] == "Bearer t"
    assert json.loads(fake.seen[0][2]) == {"enabled": False}
