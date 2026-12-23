"""gateway/link_control.py against a fake Toxiproxy on loopback: the body
parse, the Toxiproxy adapter's reads and writes (the exact calls the fake
sees), idempotence, lift, health events, and the none adapter.

Run:  py -3 -m pytest gateway/test_link_control.py -q
"""
from __future__ import annotations

import json
import logging
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import link_control as lc  # noqa: E402

LINK = "edge-01"
PROXY = "uplink-edge-01"

fake = {"proxies": {}, "calls": [], "version_status": 200}


class FakeToxiproxy(BaseHTTPRequestHandler):
    """Just enough of Toxiproxy's API: proxies with an `enabled` flag and
    named toxics."""

    def log_message(self, *a):
        pass

    def _reply(self, status, obj=None):
        out = json.dumps(obj if obj is not None else {}).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def _serve(self, method):
        n = int(self.headers.get("Content-Length", 0) or 0)
        body = json.loads(self.rfile.read(n)) if n else None
        fake["calls"].append((method, self.path, body, self.headers.get("User-Agent")))
        parts = self.path.strip("/").split("/")
        if method == "GET" and self.path == "/proxies":
            return self._reply(200, fake["proxies"])
        if self.path == "/version":
            return self._reply(fake["version_status"], {"version": "x"})
        proxy = fake["proxies"].get(parts[1]) if len(parts) > 1 else None
        if proxy is None:
            return self._reply(404, {"error": "proxy not found"})
        if len(parts) == 2:
            if method == "POST":
                proxy["enabled"] = body["enabled"]
            return self._reply(200, proxy)
        if len(parts) == 3 and parts[2] == "toxics" and method == "POST":
            proxy["toxics"].append(body)
            return self._reply(200, body)
        if len(parts) == 4:
            hit = [t for t in proxy["toxics"] if t["name"] == parts[3]]
            if not hit:
                return self._reply(404, {"error": "toxic not found"})
            if method == "DELETE":
                proxy["toxics"].remove(hit[0])
                return self._reply(204)
            hit[0]["attributes"].update(body["attributes"])
            return self._reply(200, hit[0])
        return self._reply(400)

    def do_GET(self):  # noqa: N802
        self._serve("GET")

    def do_POST(self):  # noqa: N802
        self._serve("POST")

    def do_DELETE(self):  # noqa: N802
        self._serve("DELETE")


@pytest.fixture
def adapter():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeToxiproxy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    fake.update(proxies={PROXY: {"name": PROXY, "enabled": True, "toxics": []}},
                calls=[], version_status=200)
    yield lc.ToxiproxyAdapter(f"http://127.0.0.1:{srv.server_port}",
                              lambda link: "uplink-" + link)
    srv.shutdown()


def _calls():
    return [(m, p) for m, p, _b, _u in fake["calls"]]


def _toxic(name, **attrs):
    kind = "latency" if name == "link_latency" else "bandwidth"
    return {"name": name, "type": kind, "stream": "upstream", "toxicity": 1.0,
            "attributes": attrs}


# --- the body parse -----------------------------------------------------------

@pytest.mark.parametrize("payload, want", [
    ({"lift": True}, lc.Lift()),
    ({"sever": True}, lc.Condition(sever=True)),
    ({"delay_ms": 500}, lc.Condition(delay_ms=500)),
    ({"jitter_ms": 20}, lc.Condition(jitter_ms=20)),
    ({"rate_kb_s": 64}, lc.Condition(rate_kb_s=64)),
    ({"delay_ms": 60000, "jitter_ms": 60000, "rate_kb_s": 1000000},
     lc.Condition(delay_ms=60000, jitter_ms=60000, rate_kb_s=1000000)),
    ({"delay_ms": 0, "rate_kb_s": 8}, lc.Condition(rate_kb_s=8)),
    ({"loss_ratio": 0.25}, lc.Unsupported("loss")),
    ({"loss_ratio": 1}, lc.Unsupported("loss")),
    ({"silence": True}, lc.Unsupported("silence")),
    ({"bytes": 1000, "period_s": 60}, lc.Unsupported("budget")),
])
def test_parse_accepts(payload, want):
    assert lc.parse_links_body(payload) == want


@pytest.mark.parametrize("payload", [
    None, [], "sever", 3, {},
    {"lift": False}, {"lift": 1}, {"lift": True, "sever": True}, {"lift": True, "x": 1},
    {"sever": False}, {"sever": "true"}, {"sever": 1}, {"sever": True, "delay_ms": 5},
    {"delay_ms": 0}, {"delay_ms": 0, "jitter_ms": 0, "rate_kb_s": 0},
    {"delay_ms": True}, {"delay_ms": 1.5}, {"delay_ms": "5"}, {"delay_ms": None},
    {"delay_ms": -1}, {"delay_ms": 60001}, {"jitter_ms": 60001}, {"rate_kb_s": 1000001},
    {"delay_ms": 5, "extra": 1},
    {"loss_ratio": -0.1}, {"loss_ratio": 1.1}, {"loss_ratio": "0.5"}, {"loss_ratio": True},
    {"loss_ratio": 0.5, "delay_ms": 5},
    {"silence": False}, {"silence": 1},
    {"bytes": 10}, {"period_s": 10}, {"bytes": 0, "period_s": 5},
    {"bytes": 10, "period_s": -1}, {"bytes": 1.5, "period_s": 5},
    {"bytes": 10, "period_s": 5, "x": 1},
    {"enabled": False}, {"toxics": {}},
])
def test_parse_refuses(payload):
    with pytest.raises(ValueError):
        lc.parse_links_body(payload)


def test_condition_names():
    assert lc.Condition().names() == ()
    assert lc.Condition(jitter_ms=1).names() == ("delay",)
    assert lc.Condition(sever=True, delay_ms=1, rate_kb_s=1).names() == (
        "delay", "sever", "throttle")


# --- reading ------------------------------------------------------------------

def test_capabilities(adapter):
    assert adapter.capabilities(LINK) == {"sever", "delay", "throttle"}
    assert adapter.name == "toxiproxy"


def test_current_clear_and_unknown(adapter):
    assert adapter.current(LINK) == lc.Condition()
    assert adapter.current("nowhere") is None
    assert fake["calls"][0][3] == "openddil-pep"


def test_current_shows_a_change_made_outside_the_adapter(adapter):
    assert adapter.current(LINK) == lc.Condition()
    proxy = fake["proxies"][PROXY]
    proxy["enabled"] = False
    proxy["toxics"] += [_toxic("link_latency", latency=900, jitter=50),
                        _toxic("link_bandwidth", rate=64),
                        _toxic("someone_elses", latency=7)]
    assert adapter.current(LINK) == lc.Condition(
        sever=True, delay_ms=900, jitter_ms=50, rate_kb_s=64)


def test_current_connection_fault(adapter):
    dead = lc.ToxiproxyAdapter("http://127.0.0.1:1", lambda link: link)
    with pytest.raises(lc.AdapterUnavailable):
        dead.current(LINK)
    with pytest.raises(lc.AdapterUnavailable):
        dead.apply(LINK, lc.Condition(sever=True))


# --- apply --------------------------------------------------------------------

def test_apply_sever_disables_and_leaves_toxics(adapter):
    fake["proxies"][PROXY]["toxics"].append(_toxic("link_latency", latency=300, jitter=0))
    result = adapter.apply(LINK, lc.Condition(sever=True))
    assert isinstance(result, lc.Applied)
    assert _calls() == [("GET", "/proxies/" + PROXY), ("POST", "/proxies/" + PROXY)]
    assert fake["calls"][1][2] == {"enabled": False}
    assert fake["proxies"][PROXY]["toxics"][0]["attributes"]["latency"] == 300
    assert adapter.current(LINK) == lc.Condition(sever=True, delay_ms=300)


def test_apply_delay_creates_the_toxic(adapter):
    adapter.apply(LINK, lc.Condition(delay_ms=500, jitter_ms=40))
    assert _calls() == [("GET", "/proxies/" + PROXY), ("POST", f"/proxies/{PROXY}/toxics")]
    assert fake["calls"][1][2] == {
        "name": "link_latency", "type": "latency", "stream": "upstream",
        "toxicity": 1.0, "attributes": {"latency": 500, "jitter": 40}}
    assert all(c[3] == "openddil-pep" for c in fake["calls"])


def test_apply_throttle_creates_the_toxic(adapter):
    adapter.apply(LINK, lc.Condition(rate_kb_s=64))
    assert _calls()[-1] == ("POST", f"/proxies/{PROXY}/toxics")
    assert fake["calls"][-1][2] == {
        "name": "link_bandwidth", "type": "bandwidth", "stream": "upstream",
        "toxicity": 1.0, "attributes": {"rate": 64}}


def test_apply_is_the_complete_state(adapter):
    fake["proxies"][PROXY]["toxics"].append(_toxic("link_latency", latency=900, jitter=50))
    adapter.apply(LINK, lc.Condition(rate_kb_s=32))
    assert _calls() == [("GET", "/proxies/" + PROXY),
                        ("DELETE", f"/proxies/{PROXY}/toxics/link_latency"),
                        ("POST", f"/proxies/{PROXY}/toxics")]
    assert adapter.current(LINK) == lc.Condition(rate_kb_s=32)


def test_apply_updates_a_changed_toxic(adapter):
    fake["proxies"][PROXY]["toxics"].append(_toxic("link_latency", latency=900, jitter=50))
    adapter.apply(LINK, lc.Condition(delay_ms=500, jitter_ms=100))
    assert _calls()[1:] == [("POST", f"/proxies/{PROXY}/toxics/link_latency")]
    assert fake["calls"][1][2] == {"attributes": {"latency": 500, "jitter": 100}}


def test_apply_a_condition_over_a_sever_re_enables(adapter):
    fake["proxies"][PROXY]["enabled"] = False
    adapter.apply(LINK, lc.Condition(delay_ms=100))
    # Toxics first, then the proxy comes back up already carrying them.
    assert _calls() == [("GET", "/proxies/" + PROXY), ("POST", f"/proxies/{PROXY}/toxics"),
                        ("POST", "/proxies/" + PROXY)]
    assert fake["calls"][-1][2] == {"enabled": True}


def test_apply_twice_makes_no_second_change(adapter):
    for condition in (lc.Condition(sever=True), lc.Condition(delay_ms=500, jitter_ms=5),
                      lc.Condition(rate_kb_s=64), lc.Condition(sever=True)):
        adapter.apply(LINK, condition)
        fake["calls"].clear()
        assert isinstance(adapter.apply(LINK, condition), lc.Applied)
        assert _calls() == [("GET", "/proxies/" + PROXY)]


def test_first_non_2xx_stops_the_sequence(adapter):
    # The fake answers 404 for a proxy it lacks: the read is refused, and
    # nothing after it is attempted.
    refused = adapter.apply("nowhere", lc.Condition(sever=True))
    assert isinstance(refused, lc.Refused) and refused.status == 404
    assert json.loads(refused.body) == {"error": "proxy not found"}
    assert _calls() == [("GET", "/proxies/uplink-nowhere")]


# --- lift ---------------------------------------------------------------------

def test_lift(adapter):
    fake["proxies"][PROXY]["enabled"] = False
    fake["proxies"][PROXY]["toxics"] += [_toxic("link_latency", latency=9, jitter=0),
                                         _toxic("link_bandwidth", rate=9)]
    assert isinstance(adapter.lift(LINK), lc.Applied)
    assert _calls() == [("GET", "/proxies/" + PROXY),
                        ("DELETE", f"/proxies/{PROXY}/toxics/link_latency"),
                        ("DELETE", f"/proxies/{PROXY}/toxics/link_bandwidth"),
                        ("POST", "/proxies/" + PROXY)]
    assert adapter.current(LINK) == lc.Condition()
    fake["calls"].clear()
    adapter.lift(LINK)
    assert _calls() == [("GET", "/proxies/" + PROXY)]


# --- the alias helpers --------------------------------------------------------

def test_set_enabled_is_one_post_relayed(adapter):
    result = adapter.set_enabled(LINK, False)
    assert isinstance(result, lc.Applied)
    assert _calls() == [("POST", "/proxies/" + PROXY)]
    refused = adapter.set_enabled("nowhere", False)
    assert isinstance(refused, lc.Refused) and refused.status == 404


def test_set_toxics_leaves_enabled_alone(adapter):
    fake["proxies"][PROXY]["enabled"] = False
    adapter.set_toxics(LINK, lc.Condition(delay_ms=10))
    assert fake["proxies"][PROXY]["enabled"] is False
    assert ("POST", "/proxies/" + PROXY) not in _calls()


# --- health and its events ----------------------------------------------------

def _health_events(caplog):
    return [r.getMessage().split(" ", 1)[0] for r in caplog.records
            if r.name == "openddil.link"]


def test_health_lost_and_found_log_once_per_change(adapter, caplog):
    key = adapter.base_url
    with caplog.at_level(logging.INFO, logger="openddil.link"):
        assert isinstance(lc.check_health(adapter, key), lc.Healthy)
        assert isinstance(lc.check_health(adapter, key), lc.Healthy)
        assert _health_events(caplog) == []
        fake["version_status"] = 503
        for _ in range(3):
            assert isinstance(lc.check_health(adapter, key), lc.Lost)
        fake["version_status"] = 200
        for _ in range(2):
            assert isinstance(lc.check_health(adapter, key), lc.Healthy)
    assert _health_events(caplog) == ["openddil.link.adapter_lost",
                                      "openddil.link.adapter_found"]
    lost = [r.getMessage() for r in caplog.records if "adapter_lost" in r.getMessage()][0]
    assert json.loads(lost.split(" ", 1)[1])["reason"]


def test_health_lost_when_nothing_listens(caplog):
    dead = lc.ToxiproxyAdapter("http://127.0.0.1:1", lambda link: link)
    with caplog.at_level(logging.INFO, logger="openddil.link"):
        assert isinstance(lc.check_health(dead, "dead"), lc.Lost)
        assert isinstance(lc.check_health(dead, "dead"), lc.Lost)
    assert _health_events(caplog) == ["openddil.link.adapter_lost"]


def test_condition_event(caplog):
    with caplog.at_level(logging.INFO, logger="openddil.link"):
        lc.log_condition_event("imposed", decision_id="d1", link_id=LINK,
                               condition=lc.Condition(delay_ms=5), source="toxiproxy")
    name, payload = caplog.records[0].getMessage().split(" ", 1)
    assert name == "openddil.link.condition_imposed"
    assert json.loads(payload) == {
        "decision_id": "d1", "link_id": LINK, "conditions": ["delay"], "sever": False,
        "delay_ms": 5, "jitter_ms": 0, "rate_kb_s": 0, "source": "toxiproxy"}


# --- the none adapter ---------------------------------------------------------

def test_none_adapter():
    none = lc.NoneAdapter()
    assert none.name == "none"
    assert none.capabilities(LINK) == frozenset()
    assert none.current(LINK) is None
    assert isinstance(none.apply(LINK, lc.Condition(sever=True)), lc.Refused)
    assert isinstance(none.lift(LINK), lc.Refused)
    assert isinstance(none.health(), lc.Healthy)
