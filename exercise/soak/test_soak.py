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
GATEWAY = HERE.parent.parent / "gateway"
sys.path.insert(0, str(GATEWAY))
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
    base = {"mechanism": "link-route", "loss_rate": 0, "latency_ms": 20,
            "jitter_ms": 5, "bandwidth_kbps": 64}
    base.update(prof)
    return {"proxy": proxy, "profile": base}


PEP = "http://rel-pep:8080"
LINK_STEPS_REF = "origin/fix/exercise-link-steps-via-pep"


def _env_for_pep():
    os.environ.setdefault("OPENDDIL_ELECTRIC_URL", "http://127.0.0.1:1")
    os.environ.setdefault("OPENDDIL_TOPAZ_URL", "http://topaz.invalid:9")


@pytest.fixture(scope="module")
def pep():
    _env_for_pep()
    import pep as pep_mod  # gateway/pep.py, read only
    return pep_mod


def _link_step_control(tmp_path_factory):
    """control.py of demo fix/exercise-link-steps-via-pep (86794c1), or None."""
    for clone in (Path.home() / "git/openddil/openddil-demo", HERE.parents[1]):
        r = subprocess.run(["git", "-C", str(clone), "show", f"{LINK_STEPS_REF}:exercise/control.py"],
                           capture_output=True)
        if r.returncode == 0:
            d = tmp_path_factory.mktemp("linkctl")
            (d / "control.py").write_bytes(r.stdout)
            import importlib.util
            spec = importlib.util.spec_from_file_location("control_link_steps", d / "control.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules["control_link_steps"] = mod
            spec.loader.exec_module(mod)
            return mod
    return None


@pytest.fixture(scope="module")
def ctl_link(tmp_path_factory):
    mod = _link_step_control(tmp_path_factory)
    if mod is None:
        pytest.skip(f"{LINK_STEPS_REF} is not present in a local clone")
    return mod


def write_seqs(tmp_path, seqs):
    f = tmp_path / "sequences.json"
    f.write_text(json.dumps(seqs))
    return f


def all_steps(seqs):
    return seqs["haulon"]["steps"] + seqs["hauloff"]["steps"]


class TestMakeSequencesPure:
    def test_two_links_on_and_off(self):
        p = params(links=[link("uplink-a", bandwidth_kbps=0), link("uplink-b", bandwidth_kbps=0)],
                   pep_children=["a", "b"])
        seqs = ms.build(p, PEP)
        assert list(seqs) == ["haulon", "hauloff"]
        on, off = seqs["haulon"]["steps"], seqs["hauloff"]["steps"]
        assert [(s["method"], s["url"]) for s in on] == [
            ("POST", f"{PEP}/proxies/a"), ("POST", f"{PEP}/proxies/b")]
        assert [s["url"] for s in off] == [s["url"] for s in on]
        assert on[0]["body"] == {"toxics": {"latency_ms": 20, "jitter_ms": 5, "bandwidth_kb_s": 0}}
        assert all(s["body"] == {"toxics": {}} for s in off)
        assert not any("wait_s" in s for s in on + off)

    def test_bandwidth_is_kilobytes_and_at_least_one(self):
        p = params(links=[link("uplink-a", bandwidth_kbps=64), link("uplink-b", bandwidth_kbps=1, latency_ms=0)],
                   pep_children=["a", "b"])
        on = ms.build(p, PEP)["haulon"]["steps"]
        assert on[0]["body"]["toxics"]["bandwidth_kb_s"] == 8
        assert on[1]["body"]["toxics"]["bandwidth_kb_s"] == 1

    def test_pep_uplink_maps_to_proxies_uplink(self):
        p = params(links=[link("uplink-a"), link("uplink-b")])
        on = ms.build(p, PEP, "uplink-a", ["b"])["haulon"]["steps"]
        assert [s["url"] for s in on] == [f"{PEP}/proxies/uplink", f"{PEP}/proxies/b"]

    def test_unreachable_link_refused_naming_proxy(self):
        p = params(links=[link("uplink-a"), link("uplink-z")], pep_children=["a"])
        with pytest.raises(soak_params.ParamError) as e:
            ms.build(p, PEP)
        assert e.value.field == "links[1].proxy"
        assert "--pep-url" in str(e.value) and "--pep-uplink" in str(e.value)

    def test_no_children_and_no_uplink_refuses_every_link(self):
        with pytest.raises(soak_params.ParamError) as e:
            ms.build(params(links=[link("uplink-a")]), PEP)
        assert e.value.field == "links[0].proxy"

    def test_steps_carry_no_credential(self):
        seqs = ms.build(params(), PEP)
        for s in all_steps(seqs):
            assert set(s) == {"method", "url", "body", "name"}
            assert "@" not in s["url"] and "-toxiproxy" not in s["url"]
            assert "Authorization" not in json.dumps(s)

    def test_bounds_refused_naming_the_field(self, pep):
        assert ms.BOUNDS == pep.WAN_TOXIC_BOUNDS
        for field, val in (("latency_ms", 60001), ("jitter_ms", 60001), ("bandwidth_kbps", 8000009)):
            with pytest.raises(soak_params.ParamError) as e:
                ms.build(params(links=[link("uplink-region-a", **{field: val})]), PEP)
            assert e.value.field == f"links[0].profile.{field}"
        ok = ms.build(params(links=[link("uplink-region-a", latency_ms=60000, jitter_ms=60000,
                                         bandwidth_kbps=8000000)]), PEP)
        assert ok["haulon"]["steps"][0]["body"]["toxics"]["bandwidth_kb_s"] == 1000000

    def test_fractional_latency_refused(self):
        with pytest.raises(soak_params.ParamError) as e:
            ms.build(params(links=[link("uplink-region-a", latency_ms=1.5)]), PEP)
        assert e.value.field == "links[0].profile.latency_ms"

    @pytest.mark.parametrize("old", ["toxiproxy-timeout", "toxiproxy-reset-peer",
                                     "toxiproxy-slicer", "toxiproxy-latency-only"])
    def test_old_mechanisms_refused_naming_the_field(self, old):
        with pytest.raises(soak_params.ParamError) as e:
            soak_params.validate(params(links=[link("uplink-a", mechanism=old)]))
        assert e.value.field == "links[0].profile.mechanism"
        assert "loss" in str(e.value)

    def test_loss_rate_above_zero_refused(self):
        with pytest.raises(soak_params.ParamError) as e:
            soak_params.validate(params(links=[link("uplink-a", loss_rate=0.05)]))
        assert e.value.field == "links[0].profile.loss_rate"
        assert "follow-up" in str(e.value)

    def test_link_route_needs_latency_or_bandwidth(self):
        with pytest.raises(soak_params.ParamError) as e:
            soak_params.validate(params(links=[link("uplink-a", latency_ms=0, bandwidth_kbps=0)]))
        assert e.value.field == "links[0].profile"

    def test_bad_proxy_and_pep_children_refused(self):
        with pytest.raises(soak_params.ParamError) as e:
            soak_params.validate(params(links=[link("uplink-Bad_1")]))
        assert e.value.field == "links[0].proxy"
        with pytest.raises(soak_params.ParamError) as e:
            soak_params.validate(params(pep_children=["ok", "Bad"]))
        assert e.value.field == "pep_children"

    @pytest.mark.parametrize("url", ["http://rel-pep:8080/x", "http://u@rel-pep:8080",
                                     "http://rel-pep:8080?a=1", "https://rel-pep:8080",
                                     "http://rel-toxiproxy:8475", "http://rel-pep-toxiproxy:8080"])
    def test_bad_pep_url_refused(self, url):
        with pytest.raises(soak_params.ParamError) as e:
            ms.build(params(), url)
        assert e.value.field == "--pep-url"

    def test_bodies_pass_the_gateways_parser_and_route_to_their_link(self, pep, monkeypatch):
        p = params(links=[link("uplink-region-a"), link("uplink-region-b"),
                          link("uplink-region-c", latency_ms=0, jitter_ms=0)],
                   pep_children=["region-b", "region-c"])
        seqs = ms.build(p, PEP, "uplink-region-a")
        monkeypatch.setattr(pep, "WAN_UPLINK", "uplink-region-a")
        monkeypatch.setattr(pep, "WAN_CHILDREN", ("region-b", "region-c"))
        names = [l["proxy"] for l in p["links"]]
        for seq in seqs.values():
            for step, want in zip(seq["steps"], names):
                kind, value = pep._parse_wan_control_body(step["body"])
                assert kind == "toxics"
                path = step["url"][len(PEP):]
                assert pep._resolve_wan_route(path, "POST") == ("link", want)
                if seq is seqs["hauloff"]:
                    assert value == {"latency_ms": 0, "jitter_ms": 0, "bandwidth_kb_s": 0}
        on_values = [pep._parse_wan_control_body(s["body"])[1] for s in seqs["haulon"]["steps"]]
        assert on_values[0] == {"latency_ms": 20, "jitter_ms": 5, "bandwidth_kb_s": 8}

    def test_sequences_load_with_the_link_step_loader(self, ctl_link, tmp_path):
        seqs = ms.build(params(), PEP)
        f = write_seqs(tmp_path, seqs)
        ok = ctl_link.LinkControl(pep_url=PEP, subject="soak-test")
        assert set(ctl_link.load_sequences(f, ok)) == {"haulon", "hauloff"}
        other = ctl_link.LinkControl(pep_url="http://other-pep:8080", subject="soak-test")
        with pytest.raises(ctl_link.AdapterConfigError):
            ctl_link.load_sequences(f, other)
        with pytest.raises(ctl_link.AdapterConfigError):
            ctl_link.load_sequences(f, ctl_link.LinkControl(pep_url=PEP))

    def test_build_passes_the_loader_in_this_tree(self):
        assert set(ms.build(params(), PEP)) == {"haulon", "hauloff"}

    def test_yaml_fragment_parses_to_the_same_sequences(self):
        yaml = pytest.importorskip("yaml")
        seqs = ms.build(params(), PEP)
        got = yaml.safe_load(ms.render_yaml(seqs))["exerciseControl"]["sequences"]
        assert got == seqs

    def test_example_values_fragment_is_the_generated_one(self):
        yaml = pytest.importorskip("yaml")
        seqs = ms.build(EXAMPLE, "http://release-pep:8080")
        doc = yaml.safe_load((HERE / "values.example.yaml").read_text())
        assert doc["exerciseControl"]["sequences"] == seqs
        lc = doc["exerciseControl"]["linkControl"]
        assert lc == {"enabled": True, "pepTier": ""}
        text = (HERE / "values.example.yaml").read_text()
        assert "sequenceEgress" not in text and "8475" not in text

    def test_33_steps_refused_naming_links(self):
        ids = [str(i) for i in range(33)]
        p = params(links=[link(f"uplink-{i}") for i in ids], pep_children=ids)
        with pytest.raises(soak_params.ParamError) as e:
            ms.build(p, PEP)
        assert e.value.field == "links"

    def test_32_steps_accepted(self):
        ids = [str(i) for i in range(32)]
        p = params(links=[link(f"uplink-{i}") for i in ids], pep_children=ids)
        assert len(ms.build(p, PEP)["haulon"]["steps"]) == 32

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

    @pytest.mark.parametrize("opt", [["--toxiproxy-host", "h"], ["--port", "8475"]])
    def test_toxiproxy_options_refused(self, tmp_path, capsys, opt):
        f = tmp_path / "p.json"
        f.write_text(json.dumps(params()))
        assert ms.main([str(f)] + opt) == 2
        cap = capsys.readouterr()
        assert cap.out == "" and opt[0] in cap.err and "link route" in cap.err

    def test_main_default_pep_url_uses_release(self, tmp_path, capsys):
        f = tmp_path / "p.json"
        f.write_text(json.dumps(params()))
        assert ms.main([str(f), "--release", "r1", "--format", "json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["haulon"]["steps"][0]["url"] == "http://r1-pep:8080/proxies/region-a"

    def test_main_options(self, tmp_path, capsys):
        f = tmp_path / "p.json"
        p = params(links=[link("uplink-east"), link("uplink-x")])
        p.pop("pep_children", None)
        f.write_text(json.dumps(p))
        assert ms.main([str(f), "--pep-url", "http://tier-pep:8080", "--pep-uplink", "uplink-east",
                        "--pep-children", "x", "--format", "json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert [s["url"] for s in out["haulon"]["steps"]] == [
            "http://tier-pep:8080/proxies/uplink", "http://tier-pep:8080/proxies/x"]
        assert ms.main([str(f), "--pep-uplink", "uplink-east"]) == 2
        assert "links[1].proxy" in capsys.readouterr().err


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
        assert "duration_s: 0.3" in text
        assert ("- uplink-a: link-route, latency 20 ms, jitter 5 ms, bandwidth 64 kbps; "
                "loss: none (no loss setting on the link route; a follow-up)") in text
        assert sc.NO_LOSS_LINE in text.splitlines()[:6]
        assert "- duration_s: NO-BASELINE" in text
        assert "SAME" not in text and "DIFFERENT" not in text

    def test_same_and_different(self, tmp_path):
        p = chk_params()
        base = {k: v for k, v in copy.deepcopy(p).items() if k not in ("name", "baseline")}
        base["links"][0]["profile"]["loss_rate"] = 0.05
        base["duration_s"] = 99
        p["baseline"] = base
        out = tmp_path / "o"
        out.mkdir()
        sc.write_prediction(p, out, {})
        lines = (out / "prediction.md").read_text().splitlines()
        assert "- links.uplink-a.loss_rate: DIFFERENT params=0 baseline=0.05" in lines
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
        assert sc.NO_LOSS_LINE in summ.splitlines()[:4]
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
    """The bodies the sequences carry, run through the gateway's own
    pep._apply_link_toxics against a real toxiproxy. The session (who may call
    the route) is outside this test: the route's caller check is not run."""

    def test_on_and_off_bodies_set_and_clear_the_link_toxics(self, pep, monkeypatch):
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
            _call("POST", f"{base}/proxies", {"name": "uplink-region-a", "listen": "0.0.0.0:18400",
                                              "upstream": "127.0.0.1:1"})
            monkeypatch.setattr(pep, "WAN_CONTROL_URL", base)
            p = params(links=[link("uplink-region-a")], pep_children=["region-a"])  # latency + bandwidth
            seqs = ms.build(p, PEP)
            on = pep._parse_wan_control_body(seqs["haulon"]["steps"][0]["body"])[1]
            status, _ = pep._apply_link_toxics("uplink-region-a", on)
            assert status == 200
            toxics = {t["name"]: t for t in _call("GET", f"{base}/proxies/uplink-region-a/toxics")}
            assert sorted(toxics) == ["link_bandwidth", "link_latency"]
            assert toxics["link_latency"]["attributes"] == {"latency": 20, "jitter": 5}
            assert toxics["link_latency"]["stream"] == "upstream"
            assert toxics["link_bandwidth"]["attributes"] == {"rate": 8}
            off = pep._parse_wan_control_body(seqs["hauloff"]["steps"][0]["body"])[1]
            status, _ = pep._apply_link_toxics("uplink-region-a", off)
            assert status == 200
            assert _call("GET", f"{base}/proxies/uplink-region-a/toxics") == []
        finally:
            subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)
