"""GET /links/, GET/POST /links/uplink and /links/<child id>, run through the
real PEP handler against a fake Toxiproxy on loopback.

The routes speak in conditions (sever, delay, throttle, lift), share one gate
with /proxies/ (route, shape checks, principal, Topaz, role or the
link_control grant, the record), and answer with the link as the adapter
reads it back afterwards. /proxies/ is an alias onto the same adapter, so
both views agree.

Harness as test_pep_wan_control.py: Topaz and the fake mechanism are fakes
on loopback started before the import, and the PEP runs in header mode.

Run:  py -3 -m pytest gateway/test_pep_links.py -q
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_link_control as tlc  # noqa: E402
from test_pep_wan_control import FakeTopaz, _get, _post, _serve  # noqa: E402

fake = tlc.fake
UPLINK = "uplink-region-east"
EDGE = "uplink-edge-01"


@pytest.fixture(scope="module")
def pep_factory():
    topaz = _serve(FakeTopaz)
    wan = _serve(tlc.FakeToxiproxy)
    os.environ["OPENDDIL_ELECTRIC_URL"] = "http://127.0.0.1:1"
    os.environ["OPENDDIL_TOPAZ_URL"] = f"http://127.0.0.1:{topaz.server_port}"
    os.environ["OPENDDIL_WAN_CONTROL_URL"] = f"http://127.0.0.1:{wan.server_port}"
    os.environ.pop("OPENDDIL_OIDC_ISSUER", None)
    os.environ.pop("OPENDDIL_LINK_CONTROL_ADAPTER", None)
    sys.path.insert(0, str(HERE))
    sys.modules.pop("pep", None)
    import pep  # noqa: PLC0415 -- must follow the env above

    pep.AUTH_MODE = "header"
    servers = []

    def start():
        srv = _serve(pep.Pep)
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_port}"

    yield start
    for s in servers + [topaz, wan]:
        s.shutdown()
    os.environ.pop("OPENDDIL_WAN_CONTROL_URL", None)


def _reset():
    fake.update(proxies={n: {"name": n, "enabled": True, "toxics": []}
                         for n in (UPLINK, EDGE, "uplink-edge-02",
                                   "uplink-edge-03")},
                calls=[], version_status=200)


@pytest.fixture
def root_url(pep_factory, monkeypatch):
    import pep  # noqa: PLC0415
    monkeypatch.setattr(pep, "WAN_UPLINK", "")
    monkeypatch.setattr(pep, "WAN_UPLINK_PARENT", "")
    monkeypatch.setattr(pep, "WAN_CHILDREN", ("edge-03", "region-east"))
    _reset()
    return pep_factory()


@pytest.fixture
def tier_url(pep_factory, monkeypatch):
    import pep  # noqa: PLC0415
    monkeypatch.setattr(pep, "WAN_UPLINK", UPLINK)
    monkeypatch.setattr(pep, "WAN_UPLINK_PARENT", "hq")
    monkeypatch.setattr(pep, "WAN_CHILDREN", ("edge-01", "edge-02"))
    _reset()
    return pep_factory()


def _mutations():
    return [c for c in fake["calls"] if c[0] != "GET"]


def _decisions(caplog) -> list[dict]:
    out = []
    for r in caplog.records:
        msg = r.getMessage()
        if msg.startswith("DECISION "):
            out.append(json.loads(msg[len("DECISION "):]))
    return out


def _events(caplog, name: str) -> list[dict]:
    out = []
    for r in caplog.records:
        msg = r.getMessage()
        if r.name == "openddil.link" and msg.startswith("openddil.link." + name + " "):
            out.append(json.loads(msg.split(" ", 1)[1]))
    return out


def _element(link_id, imposed, caps=("delay", "sever", "throttle")):
    return {"link_id": link_id, "capabilities": list(caps), "imposed": imposed,
            "read": True}


# --- the route table ----------------------------------------------------------

def test_root_table(root_url):
    assert _get(root_url + "/links/uplink", "supervisor.1")[0] == 404
    assert _get(root_url + "/links/edge-01", "supervisor.1")[0] == 404
    code, body = _get(root_url + "/links/region-east", "supervisor.1")
    assert code == 200 and json.loads(body)["link_id"] == "region-east"
    assert [c[1] for c in fake["calls"]] == ["/proxies/uplink-region-east"]


def test_tier_table(tier_url):
    for link in ("uplink", "edge-01", "edge-02"):
        code, body = _get(tier_url + "/links/" + link, "supervisor.1")
        assert code == 200 and json.loads(body)["link_id"] == link
    for path in ("/links/edge-03", "/links/region-east", "/links/uplink-edge-01",
                 "/links/edge-01/toxics", "/links/uplink/", "/links/x/y"):
        fake["calls"].clear()
        assert _get(tier_url + path, "supervisor.1")[0] == 404, path
        assert _post(tier_url + path, "supervisor.1", {"sever": True})[0] == 404, path
        assert fake["calls"] == []


def test_post_listing_is_404(tier_url):
    assert _post(tier_url + "/links/", "supervisor.1", {"sever": True})[0] == 404


def test_uplink_resolves_to_own_proxy(tier_url):
    assert _post(tier_url + "/links/uplink", "supervisor.1", {"sever": True})[0] == 200
    assert fake["proxies"][UPLINK]["enabled"] is False


# --- the gate, in order -------------------------------------------------------

def test_no_subject_is_401(tier_url):
    assert _get(tier_url + "/links/", None)[0] == 401
    assert _get(tier_url + "/links/edge-01", None)[0] == 401
    assert _post(tier_url + "/links/edge-01", None, {"sever": True})[0] == 401
    assert fake["calls"] == []


def test_pdp_down_is_503(tier_url):
    assert _get(tier_url + "/links/", "pdp-down")[0] == 503
    assert _post(tier_url + "/links/edge-01", "pdp-down", {"sever": True})[0] == 503
    assert fake["calls"] == []


def test_unknown_subject_is_403(tier_url):
    assert _get(tier_url + "/links/", "stranger")[0] == 403
    assert _get(tier_url + "/links/edge-01", "stranger")[0] == 403
    assert _post(tier_url + "/links/edge-01", "stranger", {"sever": True})[0] == 403
    assert fake["calls"] == []


def test_post_without_role_or_grant_is_403_and_recorded(tier_url, caplog):
    with caplog.at_level("INFO"):
        code, _ = _post(tier_url + "/links/edge-01", "observer.1", {"sever": True})
    assert code == 403
    assert fake["calls"] == []
    recs = _decisions(caplog)
    assert len(recs) == 1
    assert recs[0]["outcome"] == "deny"
    assert recs[0]["cause"] == "role not permitted to change a link"
    assert recs[0]["action"] == "link.sever" and recs[0]["link_id"] == "edge-01"
    assert _events(caplog, "condition_imposed") == []


def test_read_is_open_to_a_known_subject_without_the_role(tier_url):
    assert _get(tier_url + "/links/", "observer.1")[0] == 200
    assert _get(tier_url + "/links/edge-01", "observer.1")[0] == 200


def test_link_control_grant_is_admitted(tier_url, caplog):
    with caplog.at_level("INFO"):
        code, _ = _post(tier_url + "/links/edge-01", "granted.1", {"delay_ms": 100})
    assert code == 200
    recs = _decisions(caplog)
    assert recs[0]["outcome"] == "allow" and recs[0]["allowed_by"] == "grant:link_control"


def test_unrelated_grant_is_not_admitted(tier_url):
    assert _post(tier_url + "/links/edge-01", "observer.2", {"sever": True})[0] == 403


def test_shape_checks_come_before_the_pdp(tier_url):
    url = tier_url + "/links/edge-01"
    # A subject the PDP is down for still gets the shape answer first.
    assert _post(url, "pdp-down", {"sever": True}, content_type="text/plain")[0] == 415
    assert _post(url, "pdp-down", {"sever": True}, origin="http://evil.example")[0] == 403
    import pep  # noqa: PLC0415
    big = b'{"sever": true, "pad": "' + b"x" * (pep.MAX_WAN_CONTROL_BODY_BYTES + 1) + b'"}'
    assert _post(url, "pdp-down", big)[0] == 413
    assert _post(url, "pdp-down", b"{not json")[0] == 400
    assert _post(url, "pdp-down", {"sever": "true"})[0] == 400
    assert _post(url, "pdp-down", {})[0] == 400
    assert fake["calls"] == []


# --- the listing --------------------------------------------------------------

def test_listing_shape_for_a_tier(tier_url):
    fake["proxies"][EDGE]["enabled"] = False
    fake["proxies"][EDGE]["toxics"].append(tlc._toxic("link_bandwidth", rate=64))
    code, body = _get(tier_url + "/links/", "observer.1")
    assert code == 200
    assert json.loads(body) == {
        "adapter": "toxiproxy", "health": "ok",
        "links": [
            _element("uplink", None),
            _element("edge-01", {"conditions": ["sever", "throttle"], "sever": True,
                                 "delay_ms": 0, "jitter_ms": 0, "rate_kb_s": 64,
                                 "source": "toxiproxy"}),
            _element("edge-02", None)]}


def test_listing_for_a_root_has_no_uplink(root_url):
    code, body = _get(root_url + "/links/", "supervisor.1")
    assert [e["link_id"] for e in json.loads(body)["links"]] == ["edge-03", "region-east"]


def test_listing_when_the_adapter_is_lost_still_answers(tier_url):
    fake["version_status"] = 503
    code, body = _get(tier_url + "/links/", "supervisor.1")
    out = json.loads(body)
    assert code == 200 and out["health"] == "lost"
    assert [e["imposed"] for e in out["links"]] == [None, None, None]
    assert [e["read"] for e in out["links"]] == [False, False, False]
    assert len(out["links"]) == 3


def test_one_link_reads_from_the_adapter_each_time(tier_url):
    assert json.loads(_get(tier_url + "/links/edge-01", "supervisor.1")[1]) == _element(
        "edge-01", None)
    fake["proxies"][EDGE]["enabled"] = False  # changed outside the PEP
    out = json.loads(_get(tier_url + "/links/edge-01", "supervisor.1")[1])
    assert out["imposed"]["sever"] is True and out["imposed"]["conditions"] == ["sever"]


# --- the conditions -----------------------------------------------------------

def test_sever_and_read_back(tier_url):
    code, body = _post(tier_url + "/links/edge-01", "supervisor.1", {"sever": True})
    assert code == 200
    assert json.loads(body) == _element("edge-01", {
        "conditions": ["sever"], "sever": True, "delay_ms": 0, "jitter_ms": 0,
        "rate_kb_s": 0, "source": "toxiproxy"})
    assert fake["proxies"][EDGE]["enabled"] is False


def test_delay_and_read_back(tier_url):
    code, body = _post(tier_url + "/links/edge-01", "supervisor.1",
                       {"delay_ms": 800, "jitter_ms": 30})
    assert code == 200
    assert json.loads(body)["imposed"] == {
        "conditions": ["delay"], "sever": False, "delay_ms": 800, "jitter_ms": 30,
        "rate_kb_s": 0, "source": "toxiproxy"}


def test_throttle_and_read_back(tier_url):
    code, body = _post(tier_url + "/links/edge-01", "supervisor.1", {"rate_kb_s": 64})
    assert code == 200
    assert json.loads(body)["imposed"]["conditions"] == ["throttle"]
    assert json.loads(body)["imposed"]["rate_kb_s"] == 64


def test_delay_with_throttle_in_one_body(tier_url):
    code, body = _post(tier_url + "/links/edge-01", "supervisor.1",
                       {"delay_ms": 10, "rate_kb_s": 5})
    assert json.loads(body)["imposed"]["conditions"] == ["delay", "throttle"]


def test_lift_clears_everything(tier_url):
    _post(tier_url + "/links/edge-01", "supervisor.1", {"delay_ms": 100, "rate_kb_s": 5})
    _post(tier_url + "/links/edge-01", "supervisor.1", {"sever": True})
    code, body = _post(tier_url + "/links/edge-01", "supervisor.1", {"lift": True})
    assert code == 200
    assert json.loads(body) == _element("edge-01", None)
    assert fake["proxies"][EDGE]["enabled"] is True and fake["proxies"][EDGE]["toxics"] == []


def test_the_answer_is_the_read_back_not_the_request(tier_url, monkeypatch):
    # A mechanism that does not take the change: the answer shows what is
    # imposed, which is nothing.
    import pep  # noqa: PLC0415
    real = pep._link_adapter()

    class Ignoring(type(real)):
        def apply(self, link_id, condition):
            return pep.link_control.Applied(200, b"{}")

    monkeypatch.setattr(pep, "_link_adapter",
                        lambda: Ignoring(real.base_url, real.proxy_name_for))
    code, body = _post(tier_url + "/links/edge-01", "supervisor.1", {"sever": True})
    assert code == 200 and json.loads(body)["imposed"] is None


@pytest.mark.parametrize("payload, name", [
    ({"loss_ratio": 0.2}, "loss"),
    ({"silence": True}, "silence"),
    ({"bytes": 100, "period_s": 10}, "budget"),
])
def test_unsupported_conditions_are_422(tier_url, caplog, payload, name):
    with caplog.at_level("INFO"):
        code, body = _post(tier_url + "/links/edge-01", "supervisor.1", payload)
    assert code == 422
    assert json.loads(body) == {"error": "condition not supported here", "condition": name,
                                "capabilities": ["delay", "sever", "throttle"]}
    assert fake["calls"] == []
    recs = _decisions(caplog)
    assert len(recs) == 1
    assert recs[0]["outcome"] == "deny" and recs[0]["cause"] == "condition not supported"
    assert recs[0]["conditions"] == [name]


def test_unsupported_is_after_the_role_gate(tier_url):
    assert _post(tier_url + "/links/edge-01", "observer.1", {"silence": True})[0] == 403
    assert _post(tier_url + "/links/edge-01", "stranger", {"silence": True})[0] == 403


def test_a_condition_outside_the_capabilities_is_422(tier_url, monkeypatch):
    import pep  # noqa: PLC0415
    real = pep._link_adapter()

    class NoThrottle(type(real)):
        def capabilities(self, link_id):
            return frozenset({"sever", "delay"})

    monkeypatch.setattr(pep, "_link_adapter",
                        lambda: NoThrottle(real.base_url, real.proxy_name_for))
    code, body = _post(tier_url + "/links/edge-01", "supervisor.1", {"rate_kb_s": 5})
    assert code == 422
    assert json.loads(body) == {"error": "condition not supported here",
                                "condition": "throttle", "capabilities": ["delay", "sever"]}
    assert fake["calls"] == []


def test_a_refusal_from_the_mechanism_is_relayed(tier_url, caplog):
    del fake["proxies"][EDGE]
    with caplog.at_level("INFO"):
        code, body = _post(tier_url + "/links/edge-01", "supervisor.1", {"sever": True})
    assert code == 404 and json.loads(body) == {"error": "proxy not found"}
    recs = _decisions(caplog)
    assert len(recs) == 1 and recs[0]["upstream_status"] == 404
    assert _events(caplog, "condition_imposed") == []


# --- the none adapter ---------------------------------------------------------

def test_none_adapter(tier_url, monkeypatch):
    import pep  # noqa: PLC0415
    monkeypatch.setattr(pep, "LINK_CONTROL_ADAPTER", "none")
    code, body = _get(tier_url + "/links/", "supervisor.1")
    assert code == 200
    assert json.loads(body) == {"adapter": "none", "health": "ok", "links": []}
    assert _get(tier_url + "/links/", "stranger")[0] == 403
    code, body = _post(tier_url + "/links/edge-01", "supervisor.1", {"sever": True})
    assert code == 404 and json.loads(body) == {"error": "no link control at this tier"}
    assert _get(tier_url + "/links/edge-01", "supervisor.1")[0] == 404
    assert fake["calls"] == []


def test_unset_url_means_none(tier_url, monkeypatch):
    import pep  # noqa: PLC0415
    monkeypatch.setattr(pep, "WAN_CONTROL_URL", "")
    assert json.loads(_get(tier_url + "/links/", "supervisor.1")[1])["adapter"] == "none"
    assert _post(tier_url + "/links/edge-01", "supervisor.1", {"sever": True})[0] == 404


# --- a mechanism that is down -------------------------------------------------

def test_fake_down_is_502_and_recorded(tier_url, monkeypatch, caplog):
    import pep  # noqa: PLC0415
    monkeypatch.setattr(pep, "WAN_CONTROL_URL", "http://127.0.0.1:1")
    with caplog.at_level("INFO"):
        code, body = _post(tier_url + "/links/edge-01", "supervisor.1", {"sever": True})
        assert code == 502
        assert json.loads(body) == {"error": "wan control upstream unavailable"}
        assert _get(tier_url + "/links/edge-01", "supervisor.1")[0] == 502
    recs = _decisions(caplog)
    assert len(recs) == 1
    assert recs[0]["outcome"] == "allow" and recs[0]["upstream_error"] == "upstream unavailable"
    assert _events(caplog, "condition_imposed") == []
    code, body = _get(tier_url + "/links/", "supervisor.1")
    assert code == 200 and json.loads(body)["health"] == "lost"


def _break_proxy(kind):
    p = fake["proxies"][EDGE]
    if kind == "toxics_number":
        p["toxics"] = 5
    elif kind == "toxics_string":
        p["toxics"] = "nope"
    elif kind == "toxics_object":
        p["toxics"] = {"link_latency": {}}
    elif kind == "attributes_string":
        p["toxics"] = [{"name": "link_latency", "attributes": "nope"}]
    elif kind == "name_number":
        p["toxics"] = [{"name": 5, "attributes": {"latency": 300}}]
    elif kind == "toxics_null":
        p["toxics"] = None
    elif kind == "toxics_missing":
        del p["toxics"]
    elif kind == "answer_list":
        fake["proxies"][EDGE] = []


_BROKEN = ["toxics_number", "toxics_string", "toxics_object", "attributes_string",
           "name_number", "answer_list"]


@pytest.mark.parametrize("kind", _BROKEN)
def test_malformed_proxy_answer_on_a_post_is_502_and_recorded(tier_url, caplog, kind):
    _break_proxy(kind)
    with caplog.at_level("INFO"):
        code, body = _post(tier_url + "/links/edge-01", "supervisor.1", {"delay_ms": 5})
    assert code == 502
    assert json.loads(body) == {"error": "wan control upstream unavailable"}
    recs = _decisions(caplog)
    assert len(recs) == 1
    assert recs[0]["outcome"] == "allow" and recs[0]["upstream_error"] == "upstream unavailable"
    assert _events(caplog, "condition_imposed") == []
    assert [c[:2] for c in fake["calls"]] == [("GET", "/proxies/" + EDGE)]


@pytest.mark.parametrize("kind", _BROKEN)
def test_malformed_proxy_answer_on_a_get_is_502(tier_url, kind):
    _break_proxy(kind)
    code, body = _get(tier_url + "/links/edge-01", "supervisor.1")
    assert code == 502
    assert json.loads(body) == {"error": "wan control upstream unavailable"}
    assert [c[:2] for c in fake["calls"]] == [("GET", "/proxies/" + EDGE)]


def _unread_series(link_id, cause="answer"):
    import pep  # noqa: PLC0415
    prefix = "openddil_pep_link_listing_unread_total{"
    for line in pep.element_metrics_text().splitlines():
        if (line.startswith(prefix) and f'link_id="{link_id}"' in line
                and f'cause="{cause}"' in line):
            return int(line.rsplit(" ", 1)[1])
    return 0


@pytest.mark.parametrize("kind", _BROKEN + ["toxics_missing", "toxics_null"])
def test_malformed_proxy_answer_on_the_listing_blanks_that_link_only(tier_url, caplog, kind):
    """The listing still answers 200, with health "partial". The link whose
    answer was unreadable shows `read` false and `imposed` null; that is not
    the same as a link with nothing imposed (`read` true, `imposed` null).
    The other links are read as usual. One error line names the type of the
    bad value, never the value, and the per-link counter moves by one."""
    fake["proxies"]["uplink-edge-02"]["toxics"].append(tlc._toxic("link_bandwidth", rate=64))
    _break_proxy(kind)
    before = {k: _unread_series(k) for k in ("edge-01", "edge-02")}
    lost_before = _unread_series("edge-01", "adapter_lost")
    with caplog.at_level("ERROR"):
        code, body = _get(tier_url + "/links/", "observer.1")
    assert code == 200
    out = json.loads(body)
    assert out["adapter"] == "toxiproxy" and out["health"] == "partial"
    by_id = {e["link_id"]: e for e in out["links"]}
    assert list(by_id) == ["uplink", "edge-01", "edge-02"]
    assert by_id["edge-01"]["read"] is False and by_id["edge-01"]["imposed"] is None
    assert by_id["uplink"]["read"] is True and by_id["uplink"]["imposed"] is None
    assert by_id["edge-02"]["read"] is True
    assert by_id["edge-02"]["imposed"]["conditions"] == ["throttle"]
    assert by_id["edge-02"]["imposed"]["rate_kb_s"] == 64
    assert _unread_series("edge-01") == before["edge-01"] + 1
    assert _unread_series("edge-02") == before["edge-02"]
    assert _unread_series("edge-01", "adapter_lost") == lost_before
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("wan control listing error")]
    assert len(lines) == 1 and "unreadable proxy" in lines[0]
    assert "nope" not in lines[0] and "link_latency" not in lines[0]


def test_a_readable_link_with_nothing_imposed_is_read_and_ok(tier_url):
    before = _unread_series("edge-01")
    code, body = _get(tier_url + "/links/", "observer.1")
    out = json.loads(body)
    assert code == 200 and out["health"] == "ok"
    assert [(e["read"], e["imposed"]) for e in out["links"]] == [(True, None)] * 3
    assert _unread_series("edge-01") == before


def test_a_lost_adapter_lists_every_link_unread_and_counts_each_as_adapter_lost(tier_url):
    """Every link a listing leaves unread is counted. With the adapter lost
    the cause is the adapter, not the link's answer, so the two series stay
    apart and neither hides the other."""
    import pep  # noqa: PLC0415
    fake["version_status"] = 503
    ids = ("uplink", "edge-01", "edge-02")
    answer = {k: _unread_series(k) for k in ids}
    lost = {k: _unread_series(k, "adapter_lost") for k in ids}
    out = json.loads(_get(tier_url + "/links/", "observer.1")[1])
    assert out["health"] == "lost"
    assert all(e["read"] is False and e["imposed"] is None for e in out["links"])
    assert {k: _unread_series(k, "adapter_lost") for k in ids} == {k: lost[k] + 1 for k in ids}
    assert {k: _unread_series(k) for k in ids} == answer
    text = pep.element_metrics_text()
    assert "# TYPE openddil_pep_link_listing_unread_total counter" in text
    assert 'link_id="edge-01",cause="adapter_lost"}' in text


@pytest.mark.parametrize("kind", ["toxics_missing", "toxics_null"])
def test_an_answer_with_no_toxics_list_is_502_on_the_read_and_the_change(tier_url, kind):
    # The real proxy answers [] for no toxics (measured), so neither a
    # missing key nor null reads as "none".
    _break_proxy(kind)
    code, body = _get(tier_url + "/links/edge-01", "supervisor.1")
    assert code == 502 and json.loads(body) == {"error": "wan control upstream unavailable"}
    code, body = _post(tier_url + "/links/edge-01", "supervisor.1", {"delay_ms": 5})
    assert code == 502 and json.loads(body) == {"error": "wan control upstream unavailable"}
    assert _mutations() == []


# --- the record and the event -------------------------------------------------

@pytest.mark.parametrize("payload, action, names", [
    ({"sever": True}, "link.sever", ["sever"]),
    ({"delay_ms": 5}, "link.set", ["delay"]),
    ({"rate_kb_s": 5}, "link.set", ["throttle"]),
    ({"lift": True}, "link.lift", []),
])
def test_one_record_per_post_and_the_event_shares_its_id(tier_url, caplog, payload,
                                                         action, names):
    with caplog.at_level("INFO"):
        code, _ = _post(tier_url + "/links/edge-02", "supervisor.1", payload)
    assert code == 200
    recs = _decisions(caplog)
    assert len(recs) == 1
    rec = recs[0]
    assert rec["action"] == action and rec["link_id"] == "edge-02"
    assert rec["conditions"] == names and rec["adapter"] == "toxiproxy"
    assert rec["outcome"] == "allow" and rec["resource"] == "/links/edge-02"
    kind = "condition_lifted" if "lift" in payload else "condition_imposed"
    events = _events(caplog, kind)
    assert len(events) == 1
    assert events[0]["decision_id"] == rec["decision_id"]
    assert events[0]["link_id"] == "edge-02" and events[0]["conditions"] == names
    assert events[0]["source"] == "toxiproxy"


def test_gate_refusals_are_one_record_each(tier_url, caplog):
    with caplog.at_level("INFO"):
        _post(tier_url + "/links/edge-01", None, {"sever": True})
        _post(tier_url + "/links/edge-01", "observer.1", {"sever": True})
        _post(tier_url + "/links/edge-01", "supervisor.1", {"silence": True})
    assert [r["outcome"] for r in _decisions(caplog)] == ["deny", "deny", "deny"]


# --- the alias agrees ---------------------------------------------------------

def test_proxies_alias_shows_a_links_sever(tier_url):
    assert _post(tier_url + "/links/edge-01", "supervisor.1", {"sever": True})[0] == 200
    code, body = _get(tier_url + "/proxies/edge-01", "supervisor.1")
    assert code == 200 and json.loads(body)["enabled"] is False
    code, body = _get(tier_url + "/proxies/", "supervisor.1")
    assert json.loads(body)["children"][0] == {
        "id": "edge-01", "proxy": EDGE, "enabled": False,
        "toxics": {"latency_ms": 0, "jitter_ms": 0, "bandwidth_kb_s": 0}}


def test_links_shows_an_alias_change(tier_url):
    assert _post(tier_url + "/proxies/edge-01", "supervisor.1", {"enabled": False})[0] == 200
    assert _post(tier_url + "/proxies/edge-01", "supervisor.1",
                 {"toxics": {"latency_ms": 70}})[0] == 200
    out = json.loads(_get(tier_url + "/links/edge-01", "supervisor.1")[1])
    assert out["imposed"]["conditions"] == ["delay", "sever"]
    assert fake["proxies"][EDGE]["enabled"] is False  # the toxics change kept the sever


# --- the setting --------------------------------------------------------------

def _import_pep(**extra):
    env = dict(os.environ, OPENDDIL_ELECTRIC_URL="http://127.0.0.1:9",
               OPENDDIL_TOPAZ_URL="http://127.0.0.1:9", **extra)
    return subprocess.run([sys.executable, "-c", "import pep"], cwd=HERE, env=env,
                          capture_output=True, text=True, timeout=60)


def test_invalid_adapter_setting_refuses_at_import():
    r = _import_pep(OPENDDIL_LINK_CONTROL_ADAPTER="toxyproxy")
    assert r.returncode != 0
    assert "OPENDDIL_LINK_CONTROL_ADAPTER" in r.stderr and "toxyproxy" in r.stderr


@pytest.mark.parametrize("value", ["none", "toxiproxy", ""])
def test_valid_adapter_setting_imports(value):
    r = _import_pep(OPENDDIL_LINK_CONTROL_ADAPTER=value)
    assert r.returncode == 0, r.stderr
