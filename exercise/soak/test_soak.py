"""Tests for make_sequences.py and soak_check.py.

Run:  python3 -m pytest exercise/soak/test_soak.py -q
Pure (no ports):   -k Pure          Stub servers bind loopback ports.
The container test needs OPENDDIL_TEST_DOCKER=1 (and starts a container).
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import control  # noqa: E402
import make_sequences as ms  # noqa: E402
import soak_check as sc  # noqa: E402
import soak_params  # noqa: E402

EXAMPLE = json.loads((HERE / "params.example.json").read_text())


def params(**over) -> dict:
    p = copy.deepcopy(EXAMPLE)
    p.update(over)
    return p


def link(proxy, **prof):
    base = {"mechanism": "toxiproxy-timeout", "loss_rate": 0.1, "latency_ms": 20,
            "jitter_ms": 5, "bandwidth_kbps": 64}
    base.update(prof)
    return {"proxy": proxy, "profile": base}


class TestMakeSequencesPure:
    def test_two_links_on_and_off(self):
        p = params(links=[link("uplink-a", latency_ms=0, bandwidth_kbps=0),
                          link("uplink-b", latency_ms=0, bandwidth_kbps=0)])
        seqs = ms.build(p, "rel-toxiproxy", 8475)
        assert list(seqs) == ["haulon", "hauloff"]
        on, off = seqs["haulon"]["steps"], seqs["hauloff"]["steps"]
        assert [s["method"] for s in on] == ["POST", "POST"]
        assert on[0]["url"] == "http://rel-toxiproxy:8475/proxies/uplink-a/toxics"
        assert on[1]["url"] == "http://rel-toxiproxy:8475/proxies/uplink-b/toxics"
        assert on[0]["body"] == {"name": "soak-timeout", "type": "timeout", "stream": "upstream",
                                 "toxicity": 0.1, "attributes": {"timeout": 0}}
        assert [(s["method"], s["url"]) for s in off] == [
            ("DELETE", "http://rel-toxiproxy:8475/proxies/uplink-a/toxics/soak-timeout"),
            ("DELETE", "http://rel-toxiproxy:8475/proxies/uplink-b/toxics/soak-timeout")]
        assert not any("wait_s" in s for s in on + off)

    def test_extra_toxics(self):
        t = ms.toxics_for(link("uplink-a", mechanism="toxiproxy-reset-peer")["profile"])
        assert [x["name"] for x in t] == ["soak-reset-peer", "soak-latency", "soak-bandwidth"]
        assert t[2]["attributes"] == {"rate": 8}
        assert t[1]["attributes"] == {"latency": 20, "jitter": 5}

    def test_output_loads_with_controls_own_loader(self, tmp_path):
        seqs = ms.build(params(), "h", 8475)
        f = tmp_path / "sequences.json"
        f.write_text(json.dumps(seqs))
        loaded = control.load_sequences(f)
        assert set(loaded) == {"haulon", "hauloff"}

    def test_yaml_fragment_parses_to_the_same_sequences(self):
        yaml = pytest.importorskip("yaml")
        seqs = ms.build(params(), "h", 8475)
        got = yaml.safe_load(ms.render_yaml(seqs))["exerciseControl"]["sequences"]
        assert got == seqs

    def test_33_steps_refused_naming_links(self):
        p = params(links=[link(f"uplink-{i}") for i in range(11)])  # 11 x 3 toxics
        with pytest.raises(soak_params.ParamError) as e:
            ms.build(p, "h", 8475)
        assert e.value.field == "links"

    def test_32_steps_accepted(self):
        p = params(links=[link(f"uplink-{i}", bandwidth_kbps=0) for i in range(16)])
        assert len(ms.build(p, "h", 8475)["haulon"]["steps"]) == 32

    def test_bad_name_refused_naming_name(self):
        with pytest.raises(soak_params.ParamError) as e:
            soak_params.validate(params(name="Bad"))
        assert e.value.field == "name"
        with pytest.raises(soak_params.ParamError) as e:
            ms.check_sequences({"Bad1": {"steps": []}})
        assert e.value.field == "name"

    @pytest.mark.parametrize("bad", ["reset", "run", "stop", "pause", "resume", "restart"])
    def test_builtin_name_refused_naming_name(self, bad):
        with pytest.raises(soak_params.ParamError) as e:
            ms.check_sequences({bad: {"steps": []}})
        assert e.value.field == "name"

    def test_at_in_url_refused_naming_host(self):
        with pytest.raises(soak_params.ParamError) as e:
            ms.build(params(), "user@host", 8475)
        assert e.value.field == "--toxiproxy-host"

    def test_loss_rate_on_slicer_refused(self):
        p = params(links=[link("uplink-a", mechanism="toxiproxy-slicer")])
        with pytest.raises(soak_params.ParamError) as e:
            ms.build(p, "h", 8475)
        assert e.value.field == "links[0].profile.loss_rate"

    def test_netem_exits_3_with_no_steps(self, tmp_path, capsys):
        p = params(links=[link("uplink-a", mechanism="netem", loss_rate=0.05)])
        f = tmp_path / "p.json"
        f.write_text(json.dumps(p))
        assert ms.main([str(f)]) == 3
        cap = capsys.readouterr()
        assert cap.out == ""
        assert "netem is a node write, outside the chart; no sequence emitted" in cap.err

    def test_main_refusal_is_exit_2_naming_the_field(self, tmp_path, capsys):
        f = tmp_path / "p.json"
        f.write_text(json.dumps(params(labels={"keyFilter": False, "policySetIndex": "i"})))
        assert ms.main([str(f)]) == 2
        assert "labels.keyFilter" in capsys.readouterr().err

    def test_main_prints_default_host(self, tmp_path, capsys):
        f = tmp_path / "p.json"
        f.write_text(json.dumps(params()))
        assert ms.main([str(f), "--release", "r1", "--format", "json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["haulon"]["steps"][0]["url"].startswith("http://r1-toxiproxy:8475/")


# --- the checker against stub servers ----------------------------------------------

class Stub:
    """Loopback HTTP server: path -> (delay_s, body str), body may be a callable."""

    def __init__(self, routes):
        self.routes, self.hits = routes, []
        stub = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                stub.hits.append(self.path)
                delay, body = stub.routes[self.path]
                time.sleep(delay)
                data = (body() if callable(body) else body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def stub_factory():
    made = []

    def make(routes):
        s = Stub(routes)
        made.append(s)
        return s
    yield make
    for s in made:
        s.close()


def chk_params(**over):
    p = params(duration_s=0.3, read_interval_s=0.1, read_timeout_s=0.3,
               broker_volume_size_bytes=1000,
               stops={"broker_volume_share_max": 0.8, "case_record_ids": []},
               pass_marks={"delivery": 0.9, "relay_lag_s": 10, "relay_restarts": None},
               links=[link("uplink-a")], kinds=["telemetry"])
    p.update(over)
    return p


def sources_for(stub, **srcs):
    m = {k: None for k in sc.SOURCE_KEYS}
    for k, (path, parse) in srcs.items():
        m[k] = {"url": stub.url + path, "parse": parse}
    return {k: v for k, v in m.items()}


def jl(out):
    return [json.loads(x) for x in (out / "reads.jsonl").read_text().splitlines()]


PROM_LAG = {"type": "prom", "metric": "lag"}


class TestPredictionStub:
    def test_no_baseline(self, tmp_path):
        out = tmp_path / "o"
        out.mkdir()
        sc.write_prediction(chk_params(baseline=None), out, {})
        text = (out / "prediction.md").read_text()
        assert "duration_s: 0.3" in text and "uplink-a: toxiproxy-timeout, loss_rate 0.1" in text
        assert "- duration_s: NO-BASELINE" in text
        assert "SAME" not in text and "DIFFERENT" not in text

    def test_same_and_different(self, tmp_path):
        p = chk_params()
        base = {k: v for k, v in copy.deepcopy(p).items() if k not in ("name", "baseline")}
        base["links"][0]["profile"]["loss_rate"] = 0.02
        base["duration_s"] = 99
        p["baseline"] = base
        out = tmp_path / "o"
        out.mkdir()
        sc.write_prediction(p, out, {})
        lines = (out / "prediction.md").read_text().splitlines()
        assert "- links.uplink-a.loss_rate: DIFFERENT params=0.1 baseline=0.02" in lines
        assert "- duration_s: DIFFERENT params=0.3 baseline=99" in lines
        assert "- links.uplink-a.latency_ms: SAME (20)" in lines
        assert "- kinds: SAME ([\"telemetry\"])" in lines


class TestSoakCheckStub:
    def test_slow_source_is_a_timeout_and_the_round_goes_on(self, tmp_path, stub_factory):
        s = stub_factory({"/slow": (1.0, "lag 1\n"), "/ok": (0, "restarts 0\n")})
        src = sources_for(s, relay_lag_s=("/slow", {"type": "prom", "metric": "lag"}),
                          relay_restarts=("/ok", {"type": "prom", "metric": "restarts"}))
        out = tmp_path / "o"
        sc.run(chk_params(), src, out)
        recs = jl(out)
        slow = [r for r in recs if r["source"] == "relay_lag_s"]
        assert slow and all(r["error"] == "timeout" for r in slow)
        ok = [r for r in recs if r["source"] == "relay_restarts"]
        assert len(ok) >= 2 and all(r["value"] == 0.0 for r in ok)
        assert {r["round"] for r in recs} >= {1, 2}
        assert all(r["t"].endswith("Z") for r in recs)

    def test_broker_share_over_limit_stops_with_4(self, tmp_path, stub_factory):
        s = stub_factory({"/d": (0, "used 900\n")})
        src = sources_for(s, broker_volume_used_bytes=("/d", {"type": "prom", "metric": "used"}))
        out = tmp_path / "o"
        assert sc.run(chk_params(), src, out) == 4
        stop = (out / "stop.md").read_text()
        assert "round 1" in stop and "0.9000" in stop
        assert len(s.hits) == 1  # stopped after the first round
        assert (out / "summary.md").exists()

    def test_case_record_changed_state_stops(self, tmp_path, stub_factory):
        states = iter([{"c1": "open"}, {"c1": "open"}, {"c1": "closed"}, {"c1": "closed"}])
        s = stub_factory({"/c": (0, lambda: json.dumps({"states": next(states)}))})
        src = sources_for(s, case_states=("/c", {"type": "json", "path": "states"}))
        p = chk_params(stops={"broker_volume_share_max": 0.8, "case_record_ids": ["c1"]},
                       duration_s=5)
        out = tmp_path / "o"
        assert sc.run(p, src, out) == 4
        assert "case record c1 changed state" in (out / "stop.md").read_text()
        assert "round 3" in (out / "stop.md").read_text()

    def test_pass_summary_and_no_source_listed(self, tmp_path, stub_factory):
        s = stub_factory({"/sent": (0, 'sent{kind="t"} 100\n'), "/proj": (0, 'proj{kind="t"} 95\n'),
                          "/lag": (0, "lag 3\n")})
        src = sources_for(s,
                          delivery_sent=("/sent", {"type": "prom", "metric": "sent", "by": "kind"}),
                          delivery_projected=("/proj", {"type": "prom", "metric": "proj", "by": "kind"}),
                          relay_lag_s=("/lag", PROM_LAG))
        out = tmp_path / "o"
        assert sc.run(chk_params(), src, out) == 0
        summ = (out / "summary.md").read_text()
        assert "| delivery | {\"t\": 0.95} | 0.9 | PASS |" in summ
        assert "| relay_lag_s | 3.0 | 10 | PASS |" in summ
        assert "| relay_restarts | NO-SOURCE | none | NO-SOURCE |" in summ
        assert "| held_rows | NO-SOURCE" in summ
        assert any(r.get("status") == "NO-SOURCE" and r["source"] == "held_rows" for r in jl(out))

    def test_fail_summary_exit_1(self, tmp_path, stub_factory):
        s = stub_factory({"/lag": (0, "lag 50\n")})
        src = sources_for(s, relay_lag_s=("/lag", PROM_LAG))
        out = tmp_path / "o"
        assert sc.run(chk_params(), src, out) == 1
        assert "| relay_lag_s | 50.0 | 10 | FAIL |" in (out / "summary.md").read_text()

    def test_main_is_get_only_and_writes_three_files(self, tmp_path, stub_factory):
        s = stub_factory({"/lag": (0, "lag 1\n")})
        pf, sf = tmp_path / "p.json", tmp_path / "s.json"
        pf.write_text(json.dumps(chk_params()))
        sf.write_text(json.dumps({"measures": sources_for(s, relay_lag_s=("/lag", PROM_LAG))}))
        out = tmp_path / "o"
        assert sc.main([str(pf), "--sources", str(sf), "--out", str(out)]) == 0
        assert sorted(x.name for x in out.iterdir()) == ["prediction.md", "reads.jsonl", "summary.md"]


# --- the real toxiproxy, opt-in ---------------------------------------------------

def _free_port() -> int:
    import socket
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        return so.getsockname()[1]


def _call(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


@pytest.mark.skipif(os.environ.get("OPENDDIL_TEST_DOCKER") != "1",
                    reason="starts a container; set OPENDDIL_TEST_DOCKER=1")
class TestToxiproxyContainer:
    def test_on_steps_add_toxics_and_off_steps_remove_them(self):
        name = os.environ.get("SOAK_TEST_TOXIPROXY_NAME") or f"soak-test-toxiproxy-{os.getpid()}"
        port = _free_port()
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)
        try:
            subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8474",
                            "ghcr.io/shopify/toxiproxy:2.12.0"], check=True, capture_output=True)
            base = f"http://127.0.0.1:{port}"
            for _ in range(50):
                try:
                    _call("GET", f"{base}/version")
                    break
                except Exception:
                    time.sleep(0.2)
            _call("POST", f"{base}/proxies", {"name": "uplink-test", "listen": "0.0.0.0:18400",
                                              "upstream": "127.0.0.1:1"})
            p = params(links=[link("uplink-test")])  # timeout + latency + bandwidth
            seqs = ms.build(p, "127.0.0.1", port)
            for s in seqs["haulon"]["steps"]:
                _call(s["method"], s["url"], s["body"])
            names = sorted(t["name"] for t in _call("GET", f"{base}/proxies/uplink-test/toxics"))
            assert names == ["soak-bandwidth", "soak-latency", "soak-timeout"]
            for s in seqs["hauloff"]["steps"]:
                _call(s["method"], s["url"])
            assert _call("GET", f"{base}/proxies/uplink-test/toxics") == []
        finally:
            subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)
