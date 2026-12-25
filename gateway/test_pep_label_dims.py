"""The PEP reads every declared dimension: a data rights holder, end to end.

The chain fixture is the contracts library's own (byte copy, hash pinned
here). Its four viewers are mapped to four subjects of a fake Topaz, its
labelled cases form the registry, and the gateway is driven over HTTP and
directly. Nothing here carries a holds value into a log line: test 11 reads
the log.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
CHAIN = HERE / "testdata" / "first_dimension_chain.json"
POLICY_JSON = HERE / "testdata" / "policy-first-dimension.json"
VENDOR = HERE / "vendor" / "openddil_labels"

CHAIN_SHA256 = "23d8bb60760c3cf1da132c1a603f7bb6c2152a0b1c424099be67f66dc3f2f853"

state: dict = {}


def _chain() -> dict:
    return json.loads(CHAIN.read_text(encoding="utf-8"))


VIEWERS = {v["name"]: v for v in _chain()["viewers"]}
CASES = {c["name"]: c for c in _chain()["cases"]}
KEYED = {n: c for n, c in CASES.items() if "label_key" in c["expect"]}
KEY = {n: c["expect"]["label_key"] for n, c in KEYED.items()}
H1_KEY, REL_KEY = KEY["h1_only"], KEY["release_bdr_no_holder"]
SUBJECT = {name: f"s-{name}" for name in VIEWERS}
BY_SUBJECT = {SUBJECT[name]: v["viewer"] for name, v in VIEWERS.items()}


class FakeTopaz(BaseHTTPRequestHandler):
    """The four chain viewers: nations from the viewer's nation, holds from
    the rest of it, role supervisor. `state["bindings"]`, when set, replaces
    the answer's bindings outright (the malformed-holds cases)."""

    def log_message(self, *a):
        pass

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        subject = json.loads(body["input"])["subject"]
        viewer = BY_SUBJECT.get(subject)
        if state.get("bindings") is not None:
            x = state["bindings"]
        else:
            nations = viewer["nation"] if viewer else []
            x = {"allow": bool(nations), "allowed_nations": nations,
                 "holds": {k: v for k, v in (viewer or {}).items() if k != "nation"},
                 "subject_known": viewer is not None, "policy_version": "p1",
                 "corpus_version": "c1", "role": "supervisor"}
        out = json.dumps({"response": {"result": [{"bindings": {"x": x}}]}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class FakeElectric(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query,
                                  keep_blank_values=True)
        state["electric_seen"].append({k: v for k, v in q.items()})
        out = json.dumps([{"headers": {"control": "up-to-date"}}]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("electric-handle", "h-1")
        self.send_header("electric-offset", "0_0")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def _serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture(scope="module")
def rig():
    topaz, electric = _serve(FakeTopaz), _serve(FakeElectric)
    os.environ["OPENDDIL_ELECTRIC_URL"] = f"http://127.0.0.1:{electric.server_port}"
    os.environ["OPENDDIL_TOPAZ_URL"] = f"http://127.0.0.1:{topaz.server_port}"
    os.environ.pop("OPENDDIL_OIDC_ISSUER", None)
    sys.path.insert(0, str(HERE))
    sys.modules.pop("pep", None)
    import pep  # noqa: PLC0415 -- must follow the env above

    pep.AUTH_MODE = "header"
    front = _serve(pep.Pep)
    yield pep, f"http://127.0.0.1:{front.server_port}"
    for s in (front, topaz, electric):
        s.shutdown()


TEL_ROW = {"asset_id": "dis:1:1:7", "edge_id": "edge-a", "platform_variant": "SENTRY",
           "region_id": "reg-1", "kinematics": '{"position": {"lat": 1.5, "lon": 2.5}}',
           "last_sample_at": "2026-10-15T12:00:00Z", "label_key": H1_KEY}


def _episode(episode_id, key, filed_by):
    return {"episode_id": episode_id, "detected_at": "2026-11-01 10:00:00+00",
            "asset_id": "asset-a", "component": "c1", "fault_code": "F-1",
            "cleared_at": "2026-11-01 11:00:00+00", "cleared_by": "x", "resolution": "r",
            "sources": json.dumps([{"reported_by": filed_by, "source": "manual",
                                    "reported_at": "2026-11-01T09:00:00Z"}]),
            "originator_nation": "ATL", "releasable_to": "{}",
            "edge_id": "edge-t", "region_id": None, "label_key": key}


def _fake_shape(table, where, columns, default_key):
    state["shape_reads"].append({"table": table, "where": where, "columns": columns})
    if table == "label_registry":
        return [dict(r) for r in state["registry"]]
    if table == "telemetry_latest_state":
        # The row carries the h1_only key: visible only to a filter naming it.
        return [dict(TEL_ROW)] if f"'{H1_KEY}'" in where else []
    if table == "failure_episodes":
        return [dict(r) for r in state["episodes"]]
    return []


def _registry_rows() -> list[dict]:
    return [{"label_key": c["expect"]["label_key"], "label": json.dumps(c["expect"]["body"])}
            for c in CASES.values() if "label_key" in c["expect"]]


@pytest.fixture
def env(rig, monkeypatch, tmp_path):
    pep, base = rig
    state.update(shape_reads=[], electric_seen=[], registry=_registry_rows(),
                 episodes=[], bindings=None, base=base)
    monkeypatch.setattr(pep, "_label_registry_cache", None)
    monkeypatch.setattr(pep, "_label_registry_failures", 0)
    monkeypatch.setattr(pep, "_label_registry_next_try", 0.0)
    monkeypatch.setattr(pep, "LABEL_REGISTRY_REFRESH_S", 0.0)
    monkeypatch.setattr(pep, "LABEL_REGISTRY_MAX_STALE_S", 0.0)
    monkeypatch.setattr(pep, "_follow_shape", _fake_shape)
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", True)
    monkeypatch.setattr(pep, "LABEL_POLICY", pep._load_label_policy(str(POLICY_JSON)))
    monkeypatch.setattr(pep, "LABEL_POLICIES", None)
    monkeypatch.setattr(pep, "PEP_TIER", "hub")
    monkeypatch.setattr(pep, "LABELED_TABLES", set(pep.LABELED_TABLES) | {"telemetry_latest_state"})
    bdir = tmp_path / "baselines"
    bdir.mkdir()
    rel = tmp_path / "releasability.yaml"
    rel.write_text("# c\nnations:\n  ATL:\n    name: Atlantia\n  BDR:\n    name: Borduria\n"
                   "default_originator_nation: null\nassets: {}\n")
    monkeypatch.setattr(pep, "RELEASABILITY_FILE", str(rel))
    monkeypatch.setattr(pep, "BASELINES_DIRS", str(bdir))
    pep._reports_cache.clear()
    monkeypatch.setattr(pep, "REPORTS_CACHE_S", 0.0)
    return pep


def _call(url, subject):
    req = urllib.request.Request(url)
    req.add_header("X-OpenDDIL-Subject", subject)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _shape_wheres():
    return [w for q in state["electric_seen"] for w in q.get("where", [])]


# ---- 1. admission per viewer ------------------------------------------------
@pytest.mark.parametrize("name", sorted(VIEWERS))
def test_admitted_keys_match_the_chain_for_every_viewer(env, name):
    want = sorted(KEY[n] for n in VIEWERS[name]["admitted"])
    assert env._admitted_keys(VIEWERS[name]["viewer"]) == want


# ---- 2. the red case: a labelled read over HTTP -------------------------------
def test_a_read_for_a_viewer_with_no_hold_omits_the_held_key(env):
    status, _ = _call(f"{state['base']}/v1/shape?table=telemetry_latest_state&offset=-1",
                      SUBJECT["atl_no_holder"])
    assert status == 200
    wheres = _shape_wheres()
    assert wheres and all(REL_KEY in w and H1_KEY not in w for w in wheres)


def test_a_read_for_a_holder_gets_both_keys(env):
    status, _ = _call(f"{state['base']}/v1/shape?table=telemetry_latest_state&offset=-1",
                      SUBJECT["atl_h1"])
    assert status == 200
    wheres = _shape_wheres()
    assert wheres and all(REL_KEY in w and H1_KEY in w for w in wheres)


# ---- 3. read_visible_row ----------------------------------------------------
def test_read_visible_row_sends_the_viewers_own_filter(env):
    no_holder = VIEWERS["atl_no_holder"]["viewer"]
    state["shape_reads"].clear()
    assert env.read_visible_row("telemetry_latest_state", "dis:1:1:7", no_holder) is None
    where = [r["where"] for r in state["shape_reads"] if r["table"] == "telemetry_latest_state"][0]
    assert REL_KEY in where and H1_KEY not in where
    holder = VIEWERS["atl_h1"]["viewer"]
    assert env.read_visible_row("telemetry_latest_state", "dis:1:1:7", holder) is not None


# ---- 4. /reports/mine ---------------------------------------------------------
def test_reports_mine_withholds_a_held_episode_from_a_viewer_without_the_hold(env):
    state["episodes"] = [_episode("E-H1", H1_KEY, SUBJECT["atl_no_holder"]),
                         _episode("E-OPEN", REL_KEY, SUBJECT["atl_no_holder"])]
    status, raw = _call(f"{state['base']}/reports/mine", SUBJECT["atl_no_holder"])
    assert status == 200
    reports = json.loads(raw)["reports"]
    withheld = [r for r in reports
                if [x["state"] for x in r["states"]] == ["report withheld"]]
    assert len(withheld) == 1
    assert [r["episode_id"] for r in reports if r not in withheld] == ["E-OPEN"]
    assert "E-H1" not in raw.decode()


def test_reports_mine_shows_a_held_episode_to_the_holder(env):
    state["episodes"] = [_episode("E-H1", H1_KEY, SUBJECT["atl_h1"])]
    status, raw = _call(f"{state['base']}/reports/mine", SUBJECT["atl_h1"])
    assert status == 200
    assert [r["episode_id"] for r in json.loads(raw)["reports"]] == ["E-H1"]


# ---- 5. no policy loaded ------------------------------------------------------
NATION_ONLY_KEY = "lk1:" + "1" * 64
EXTRA_DIM_KEY = "lk1:" + "2" * 64


def test_without_a_policy_a_body_with_an_undeclared_dimension_is_admitted_for_nobody(env, monkeypatch):
    monkeypatch.setattr(env, "LABEL_POLICY", None)
    state["registry"] = _registry_rows() + [{
        "label_key": NATION_ONLY_KEY,
        "label": json.dumps({"dims": {"nation": {"author": "ATL", "release": ["BDR"]}}})}, {
        "label_key": EXTRA_DIM_KEY,
        "label": json.dumps({"dims": {"nation": {"author": "ATL", "release": ["BDR"]},
                                      "data_rights_holder": ["H1"]}})}]
    got = {n: env._admitted_keys(v["viewer"]) for n, v in VIEWERS.items()}
    assert all(k not in ks for ks in got.values() for k in (H1_KEY, REL_KEY, EXTRA_DIM_KEY))
    assert got["atl_h1"] == got["atl_no_holder"] == got["bdr_h1"] == [NATION_ONLY_KEY]
    assert got["crd_h1"] == []


# ---- 6. ask_topaz holds -------------------------------------------------------
def _bindings(**extra):
    b = {"allow": True, "allowed_nations": ["ATL"], "subject_known": True,
         "policy_version": "p1"}
    b.update(extra)
    return b


def test_absent_holds_read_as_none(env):
    state["bindings"] = _bindings()
    assert env.ask_topaz("anyone")["holds"] == {}


def test_holds_are_sorted_and_deduplicated(env):
    state["bindings"] = _bindings(holds={"z": ["B", "A", "B"], "a": ["Q"]})
    got = env.ask_topaz("anyone")["holds"]
    assert list(got) == ["a", "z"] and got["z"] == ["A", "B"]


MALFORMED = {
    "not_a_dict": ["SECRETHOLD"],
    "nation_key": {"nation": ["SECRETHOLD"]},
    "non_list_value": {"dim": "SECRETHOLD"},
    "non_str_member": {"dim": ["SECRETHOLD", 7]},
    "empty_key": {"": ["SECRETHOLD"]},
}


@pytest.mark.parametrize("case", sorted(MALFORMED))
def test_malformed_holds_are_an_unavailable_pdp_and_never_quoted(env, case):
    state["bindings"] = _bindings(holds=MALFORMED[case])
    with pytest.raises(env.AuthzUnavailable) as exc:
        env.ask_topaz("anyone")
    assert str(exc.value) == "unparseable topaz answer: holds"
    assert "SECRETHOLD" not in str(exc.value)


# ---- 7. _load_label_policy ----------------------------------------------------
def test_the_good_policy_file_loads(env):
    p = env._load_label_policy(str(POLICY_JSON))
    assert p.policy_id == "urn:oid:1.3.6.1.4.1.32473.2"
    assert [d.name for d in p.declaration.dimensions] == ["nation", "data_rights_holder"]


def _refused(env, path, *absent):
    with pytest.raises(env.LabelPolicyError) as exc:
        env._load_label_policy(str(path))
    msg = str(exc.value)
    assert msg
    for v in absent:
        assert v not in msg
    return msg


def test_a_missing_file_is_refused_with_a_code(env, tmp_path):
    assert _refused(env, tmp_path / "nope.json") == "file_unreadable"


def test_bad_json_is_refused_with_a_code(env, tmp_path):
    f = tmp_path / "p.json"
    f.write_text('{"policy": SECRETVAL', encoding="utf-8")
    assert _refused(env, f, "SECRETVAL") == "json_malformed"


def test_bad_utf8_is_refused_with_a_code(env, tmp_path):
    f = tmp_path / "p.json"
    f.write_bytes(b'{"policy": "\xff\xfe"}')
    assert _refused(env, f) == "file_not_utf8"


def test_a_duplicate_key_is_refused_with_a_code(env, tmp_path):
    f = tmp_path / "p.json"
    f.write_text('{"policy": {"id": "SECRETONE", "id": "SECRETTWO"}}', encoding="utf-8")
    assert _refused(env, f, "SECRETONE", "SECRETTWO") == "duplicate_key"


def test_a_file_that_fails_validation_is_refused_with_member_and_reason_only(env, tmp_path):
    doc = json.loads(POLICY_JSON.read_text(encoding="utf-8"))
    del doc["policy"]["dimensions"][1]["vocabulary"]
    f = tmp_path / "p.json"
    f.write_text(json.dumps(doc), encoding="utf-8")
    msg = _refused(env, f, "H1", "H2", "rights-steward", "data_rights_holder")
    assert ": " in msg


# ---- 8. main() ----------------------------------------------------------------
class _NoThread:
    def __init__(self, *a, **k):
        pass

    def start(self):
        pass


@pytest.fixture
def quiet_main(env, monkeypatch):
    """main() with nothing able to bind or start a thread."""
    served = []

    class _Server:
        def __init__(self, *a, **k):
            served.append(a)

        def serve_forever(self):
            pass

    monkeypatch.setattr(env, "_PepHTTPServer", _Server)
    monkeypatch.setattr(env, "start_metrics_server", lambda: None)
    monkeypatch.setattr(env.threading, "Thread", _NoThread)
    monkeypatch.setattr(env, "HANDLE_STATE_FILE", "")
    monkeypatch.setattr(env, "LABEL_POLICY", None)
    return env, served


def test_main_with_a_bad_policy_file_exits_before_serving(quiet_main, monkeypatch, tmp_path, caplog):
    pep, served = quiet_main
    f = tmp_path / "p.json"
    f.write_text('{"policy": SECRETVAL', encoding="utf-8")
    monkeypatch.setattr(pep, "LABEL_POLICY_FILE", str(f))
    with caplog.at_level(logging.DEBUG), pytest.raises(SystemExit) as exc:
        pep.main()
    assert exc.value.code not in (0, None)
    assert served == [] and pep.LABEL_POLICY is None
    assert "json_malformed" in caplog.text and "SECRETVAL" not in caplog.text


def test_main_with_a_good_policy_file_loads_it_and_logs_names_only(quiet_main, monkeypatch, caplog):
    pep, served = quiet_main
    monkeypatch.setattr(pep, "LABEL_POLICY_FILE", str(POLICY_JSON))
    with caplog.at_level(logging.DEBUG):
        pep.main()
    assert pep.LABEL_POLICY is not None and len(served) == 1
    line = [r.getMessage() for r in caplog.records if "label policy: loaded" in r.getMessage()]
    assert len(line) == 1
    assert "urn:oid:1.3.6.1.4.1.32473.2" in line[0] and "data_rights_holder" in line[0]
    assert "H1" not in caplog.text


def test_main_with_the_switch_off_does_not_read_the_file(quiet_main, monkeypatch, caplog):
    pep, served = quiet_main
    read = []
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", False)
    monkeypatch.setattr(pep, "LABEL_POLICY_FILE", "/no/such/file.json")
    monkeypatch.setattr(pep, "_load_label_policy", lambda p: read.append(p))
    with caplog.at_level(logging.DEBUG):
        pep.main()
    assert read == [] and pep.LABEL_POLICY is None and len(served) == 1
    assert sum("ignored" in r.getMessage() and "OPENDDIL_LABEL_POLICY_FILE" in r.getMessage()
               for r in caplog.records) == 1


# ---- 9. hashes ----------------------------------------------------------------
def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _unlisted(folder: Path, listed) -> list:
    """Every entry under `folder` that SOURCE.md does not list, whatever its
    kind: a file of any type, a folder, a link. A listed name passes only as
    a file that is not a link. One exception, because an ordinary test run
    makes it: the interpreter's cache folder, holding nothing but compiled
    files of listed modules."""
    out = []
    for p in sorted(folder.rglob("*")):
        rel = p.relative_to(folder).as_posix()
        parts = rel.split("/")
        if (len(parts) == 1 and rel in listed and p.is_file()
                and not p.is_symlink()):
            continue
        if parts[0] == "__pycache__" and not p.is_symlink():
            if len(parts) == 1 and p.is_dir():
                continue
            if (len(parts) == 2 and p.is_file() and parts[1].endswith(".pyc")
                    and parts[1].split(".", 1)[0] + ".py" in listed):
                continue
        out.append(rel)
    return out


def test_vendored_files_match_source_md_and_the_set_is_the_listed_set():
    text = (HERE / "vendor" / "SOURCE.md").read_text(encoding="utf-8")
    listed = dict(re.findall(r"^- (\S+\.py) ([0-9a-f]{64})$", text, re.M))
    assert listed
    assert sorted(p.name for p in VENDOR.glob("*.py")) == sorted(listed)
    assert _unlisted(VENDOR, listed) == []
    for name, digest in listed.items():
        assert _sha(VENDOR / name) == digest, name


def _file(rel):
    def make(d):
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_bytes(b"")
    return make


def _folder(rel):
    return lambda d: (d / rel).mkdir(parents=True)


def _folder_in_place_of(rel):
    def make(d):
        (d / rel).unlink()
        (d / rel).mkdir()
    return make


def _link(rel, target):
    return lambda d: (d / rel).symlink_to(d / target)


def _link_in_place_of(rel):
    def make(d):
        elsewhere = d.parent / "same-bytes"
        elsewhere.write_bytes((d / rel).read_bytes())
        (d / rel).unlink()
        (d / rel).symlink_to(elsewhere)
    return make


def _cache_link(d):
    elsewhere = d.parent / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "policy.cpython-311.pyc").write_bytes(b"")
    (d / "__pycache__").symlink_to(elsewhere)


UNLISTED_CASES = {
    "nothing added": (lambda d: None, []),
    "a text file": (_file("notes.txt"), ["notes.txt"]),
    "a module the note does not list": (_file("extra.py"), ["extra.py"]),
    "a compiled file beside the sources": (_file("policy.pyc"), ["policy.pyc"]),
    "a compiled file of no listed module, beside the sources": (_file("extra.pyc"), ["extra.pyc"]),
    "a shared object": (_file("fast.so"), ["fast.so"]),
    "a hidden file": (_file(".hidden"), [".hidden"]),
    "a data folder": (_file("vectors/chain.json"), ["vectors", "vectors/chain.json"]),
    "a package in a subfolder": (_file("sub/__init__.py"), ["sub", "sub/__init__.py"]),
    "a listed name in a subfolder": (_file("sub/policy.py"), ["sub", "sub/policy.py"]),
    "an empty folder": (_folder("empty"), ["empty"]),
    "a folder in place of a listed file": (_folder_in_place_of("policy.py"), ["policy.py"]),
    "a link to a listed file": (_link("link.py", "policy.py"), ["link.py"]),
    "a listed name as a link to the same bytes": (
        _link_in_place_of("policy.py"), ["policy.py"]),
    "the cache of a listed module": (_file("__pycache__/policy.cpython-311.pyc"), []),
    "the optimised cache of a listed module": (_file("__pycache__/__init__.cpython-312.opt-1.pyc"), []),
    "an empty cache folder": (_folder("__pycache__"), []),
    "the cache of a module the note does not list": (
        _file("__pycache__/extra.cpython-311.pyc"), ["__pycache__/extra.cpython-311.pyc"]),
    "a text file in the cache folder": (_file("__pycache__/notes.txt"), ["__pycache__/notes.txt"]),
    "a source file in the cache folder": (_file("__pycache__/policy.py"), ["__pycache__/policy.py"]),
    "a folder in the cache folder": (
        _file("__pycache__/sub/policy.cpython-311.pyc"),
        ["__pycache__/sub", "__pycache__/sub/policy.cpython-311.pyc"]),
    "a folder named as the cache file of a listed module": (
        _file("__pycache__/policy.cpython-311.pyc/inner"),
        ["__pycache__/policy.cpython-311.pyc", "__pycache__/policy.cpython-311.pyc/inner"]),
    "a file named as the cache folder": (_file("__pycache__"), ["__pycache__"]),
    "a link named as the cache folder": (_cache_link, ["__pycache__"]),
}


@pytest.mark.parametrize("case", sorted(UNLISTED_CASES))
def test_any_entry_the_note_does_not_list_is_found_whatever_its_kind(tmp_path, case):
    make, expected = UNLISTED_CASES[case]
    listed = {"__init__.py": "", "policy.py": ""}
    folder = tmp_path / "openddil_labels"
    folder.mkdir()
    for name in listed:
        (folder / name).write_bytes(b"")
    make(folder)
    assert _unlisted(folder, listed) == expected


def test_the_chain_fixture_is_pinned():
    assert _sha(CHAIN) == CHAIN_SHA256


def test_the_policy_fixture_is_the_recorded_conversion():
    text = (HERE / "vendor" / "SOURCE.md").read_text(encoding="utf-8")
    assert _sha(POLICY_JSON) in text


# ---- 10. call sites -----------------------------------------------------------
SIX = ("row_filter", "_admitted_keys", "admitted_key_count", "_key_fields",
       "read_visible_row", "read_cm_visibility_row")
CALL_SITES = 24


def _call_sites():
    src = (HERE / "pep.py").read_text(encoding="utf-8")
    found = []
    for m in re.finditer(r"(?<![\w.])(" + "|".join(SIX) + r")\(", src):
        line_start = src.rfind("\n", 0, m.start()) + 1
        if src[line_start:m.start()].strip() == "def":
            continue
        depth, i = 1, m.end()
        while depth:
            depth += {"(": 1, ")": -1}.get(src[i], 0)
            i += 1
        found.append((m.group(1), src[m.end():i - 1]))
    return found


def test_every_call_site_passes_a_viewer_never_a_nation_list():
    sites = _call_sites()
    assert len(sites) == CALL_SITES
    for fn, args in sites:
        last = args.split(",")[-1].strip()
        assert last in ("viewer", "_viewer(decision)"), (fn, args)
        assert not re.search(r"\b(nations|allowed|allowed_nations)\b", args.replace(
            '"allowed_nations"', "")), (fn, args)


@pytest.mark.parametrize("fn", SIX)
@pytest.mark.parametrize("bad", [["ATL"], ("ATL",)])
def test_the_six_refuse_a_nation_list(env, fn, bad):
    args = {"row_filter": (bad,), "_admitted_keys": (bad,), "admitted_key_count": (bad,),
            "_key_fields": (bad,), "read_visible_row": ("telemetry_latest_state", "a", bad),
            "read_cm_visibility_row": ("a", bad)}[fn]
    with pytest.raises(TypeError):
        getattr(env, fn)(*args)


def test_switch_off_row_filter_is_the_nation_predicate(env, monkeypatch):
    monkeypatch.setattr(env, "LABEL_KEY_FILTER", False)
    v = VIEWERS["atl_h1"]["viewer"]
    assert env.row_filter(v) == env.policy_predicate(["ATL"])


# ---- 11. no hold in any log record ---------------------------------------------
def test_reads_one_to_three_log_no_hold_and_no_dimension_name(env, caplog):
    with caplog.at_level(logging.DEBUG):
        env._admitted_keys(VIEWERS["atl_h1"]["viewer"])
        _call(f"{state['base']}/v1/shape?table=telemetry_latest_state&offset=-1",
              SUBJECT["atl_h1"])
        env.read_visible_row("telemetry_latest_state", "dis:1:1:7", VIEWERS["atl_h1"]["viewer"])
    assert caplog.records
    for r in caplog.records:
        text = r.getMessage() + " " + str(r.args)
        assert "H1" not in text and "data_rights_holder" not in text


# ---- a hierarchical dimension is held at one level ------------------------------
def _hier_policy(env, tmp_path):
    doc = json.loads(POLICY_JSON.read_text())
    doc["policy"]["dimensions"].append({
        "name": "level", "type": "hierarchical", "author": False,
        "vocabulary": ["L1", "L2", "L3"], "owner": "level-steward"})
    p = tmp_path / "policy-hier.json"
    p.write_text(json.dumps(doc))
    return env._load_label_policy(str(p))


def _policy_viewer(env, pol, levels):
    return env._policy_viewer(
        env._viewer({"allowed_nations": ["ATL"], "holds": {"level": levels}}), pol)


def test_a_hierarchical_hold_is_passed_as_its_one_level(env, monkeypatch, tmp_path):
    from openddil_labels.stamp import Stamped, declared_from_row, stamp  # noqa: PLC0415

    pol = _hier_policy(env, tmp_path)
    monkeypatch.setattr(env, "LABEL_POLICY", pol)
    st = stamp(declared_from_row("ATL", [], {"data_rights_holder": [], "level": "L2"}),
               pol, life=None)
    assert isinstance(st, Stamped)
    state["registry"] = [{"label_key": st.label_key, "label": json.dumps(st.body)}]

    def keys(levels):
        holds = {} if levels is None else {"level": levels}
        return env._admitted_keys(env._viewer({"allowed_nations": ["ATL"], "holds": holds}))

    assert _policy_viewer(env, pol, ["L3"])["level"] == "L3"
    assert keys(["L3"]) == [st.label_key]
    assert keys(["L2"]) == [st.label_key]
    assert keys(["L1"]) == []
    assert keys(None) == []
    # Two levels are ambiguous: dropped, so nothing under that dimension admits.
    assert "level" not in _policy_viewer(env, pol, ["L1", "L3"])
    assert keys(["L1", "L3"]) == []


# ---- a dropped hierarchical hold is counted and logged ---------------------------
def _drop_count(env):
    with env._hold_drop_lock:
        return env._hold_dropped.get("level", 0)


def _viewer_with_level(env, levels):
    return env._viewer({"allowed_nations": ["ATL"], "holds": {"level": levels}})


def test_a_two_level_hold_is_counted_and_logged_without_a_level_value(
        env, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(env, "LABEL_POLICY", _hier_policy(env, tmp_path))
    before = _drop_count(env)
    with caplog.at_level(logging.WARNING, logger=env.log.name):
        _viewer_with_level(env, ["L1", "L3"])
    assert _drop_count(env) == before + 1
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1
    msg = warns[0].getMessage()
    assert "level" in msg and "2" in msg
    assert all(v not in r.getMessage() for r in caplog.records for v in ("L1", "L3"))


def test_a_zero_level_hold_is_counted_and_logged(env, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(env, "LABEL_POLICY", _hier_policy(env, tmp_path))
    before = _drop_count(env)
    with caplog.at_level(logging.WARNING, logger=env.log.name):
        viewer = _viewer_with_level(env, [])
    assert "level" not in env._policy_viewer(viewer, env.LABEL_POLICY)
    assert _drop_count(env) == before + 1
    assert any("0 levels" in r.getMessage() for r in caplog.records)


def test_a_one_level_hold_is_not_counted_and_not_logged(env, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(env, "LABEL_POLICY", _hier_policy(env, tmp_path))
    before = _drop_count(env)
    with caplog.at_level(logging.WARNING, logger=env.log.name):
        viewer = _viewer_with_level(env, ["L2"])
    assert env._policy_viewer(viewer, env.LABEL_POLICY)["level"] == "L2"
    assert _drop_count(env) == before
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


def test_metrics_text_carries_the_dropped_hold_counter(env, monkeypatch, tmp_path):
    monkeypatch.setattr(env, "LABEL_POLICY", _hier_policy(env, tmp_path))
    _viewer_with_level(env, ["L1", "L3"])
    n = _drop_count(env)
    text = env.element_metrics_text()
    assert "# TYPE openddil_pep_label_hold_dropped_total counter" in text
    assert (f'openddil_pep_label_hold_dropped_total{{tier="hub",dimension="level"}} {n}'
            in text.splitlines())


# ---- a report's ledger rows follow the key rule when the switch is on -------------
ATL_NATION = {"originator_nation": "ATL", "releasable_to": []}


def _rec_labels(key, **nation):
    """Labels as the pane carries them. `key` None is a row with no key."""
    return {**(nation or ATL_NATION), "label_key": key}


def _pane_for_ledger(released=(), records=(), unmatched=()):
    ep = _episode("E-LEDGER", REL_KEY, SUBJECT["atl_no_holder"])
    row = {"route": "to-case-desk", "event_id": "ev-1", "outcome": "delivered",
           "http_status": 202, "case_id": "case-1", "episode_id": "egress-1",
           "recorded_at": "2026-11-01T10:05:00+00:00",
           "first_recorded_at": "2026-11-01T10:05:00+00:00", "case_id_mismatch": False}
    return ep, {"faults": [{
        "asset_id": ep["asset_id"], "component": ep["component"],
        "fault_code": ep["fault_code"], "ledger": [row], "released": list(released),
        "completion": {"declared": True, "records": list(records)},
        "unmatched_completions": list(unmatched)}], "unkeyed_ledger": 0}


def _rel(key, labels=None):
    return {"kind": "ActionRecord", "key": f"act-{key}", "case_id": "case-1",
            "decided_at": "2026-11-01T10:20:00+00:00", "allowed": True, "reason": None,
            "labels": labels if labels is not None else _rec_labels(key)}


def _done(key, labels=None, completes="act-1"):
    return {"kind": "Completion", "key": f"done-{key}", "completes": completes,
            "decided_at": "2026-11-01T10:30:00+00:00", "allowed": True, "reason": None,
            "outcome": "done", "episode_id_carried": "egress-1",
            "labels": labels if labels is not None else _rec_labels(key)}


def _mine_with_pane(env, monkeypatch, pane, subject="atl_no_holder"):
    ep = state["episodes"][0]
    monkeypatch.setattr(env, "_reports_pane", lambda ids: (env.reports_view.DOOR_OK, pane))
    logged: list[dict] = []
    real = env.record_decision
    monkeypatch.setattr(env, "record_decision", lambda **f: (logged.append(f), real(**f))[1])
    status, raw = _call(f"{state['base']}/reports/mine", SUBJECT[subject])
    assert status == 200
    body = json.loads(raw)
    # `withheld` is in the decision record and not in the body.
    body["withheld"] = [f for f in logged if "withheld" in f][-1]["withheld"]
    [rep] = [r for r in body["reports"] if r["episode_id"] == ep["episode_id"]]
    return rep, body


def _states_named(rep, prefix):
    return [s for s in rep["states"] if s["state"].startswith(prefix)]


def test_switch_on_a_released_record_follows_the_key_rule(env, monkeypatch):
    ep, pane = _pane_for_ledger(released=[
        _rel(REL_KEY), _rel(H1_KEY), _rel(None, labels=_rec_labels(None))])
    state["episodes"] = [ep]
    rep, body = _mine_with_pane(env, monkeypatch, pane)
    shown = _states_named(rep, "released")
    withheld = _states_named(rep, "disposition withheld")
    assert [s["detail"]["key"] for s in shown] == [f"act-{REL_KEY}"]
    assert len(withheld) == 2
    assert body["withheld"] == 2


def test_switch_on_a_work_record_follows_the_key_rule(env, monkeypatch):
    ep, pane = _pane_for_ledger(
        released=[_rel(REL_KEY)],
        records=[_done(REL_KEY), _done(H1_KEY), _done(None)])
    state["episodes"] = [ep]
    rep, body = _mine_with_pane(env, monkeypatch, pane)
    assert [s["detail"]["key"] for s in _states_named(rep, "work recorded")] == [
        f"done-{REL_KEY}"]
    assert len(_states_named(rep, "work record withheld")) == 2
    assert body["withheld"] == 2


def test_switch_on_an_unmatched_completion_follows_the_key_rule(env, monkeypatch):
    ep, pane = _pane_for_ledger(
        released=[_rel(REL_KEY)],
        unmatched=[_done(REL_KEY, completes="x"), _done(H1_KEY, completes="x"),
                   _done(None, completes="x")])
    state["episodes"] = [ep]
    rep, body = _mine_with_pane(env, monkeypatch, pane)
    got = rep["unmatched"]
    assert got[0]["key"] == f"done-{REL_KEY}"
    assert got[1] == {"withheld": True} and got[2] == {"withheld": True}
    assert body["withheld"] == 2


def test_switch_on_the_withheld_count_adds_up_across_the_three_kinds(env, monkeypatch):
    ep, pane = _pane_for_ledger(
        released=[_rel(REL_KEY), _rel(H1_KEY), _rel(None)],
        records=[_done(H1_KEY), _done(None)],
        unmatched=[_done(H1_KEY, completes="x")])
    state["episodes"] = [ep]
    _, body = _mine_with_pane(env, monkeypatch, pane)
    assert body["withheld"] == 2 + 2 + 1


def test_switch_on_a_key_less_record_is_withheld_though_its_nation_would_admit(
        env, monkeypatch):
    ep, pane = _pane_for_ledger(released=[_rel(None, labels=dict(ATL_NATION))])
    state["episodes"] = [ep]
    rep, body = _mine_with_pane(env, monkeypatch, pane)
    assert _states_named(rep, "released") == []
    assert len(_states_named(rep, "disposition withheld")) == 1


def test_switch_off_a_record_with_a_non_admitted_key_is_shown_by_its_nation(
        env, monkeypatch):
    monkeypatch.setattr(env, "LABEL_KEY_FILTER", False)
    ep, pane = _pane_for_ledger(released=[_rel(H1_KEY)])
    state["episodes"] = [ep]
    rep, body = _mine_with_pane(env, monkeypatch, pane)
    assert len(_states_named(rep, "released")) == 1
    assert _states_named(rep, "disposition withheld") == []
    assert body["withheld"] == 0


# ---- 27 extended: a send or case row is shown only when its parent is admitted
def _at(ep, detected, cleared):
    return {**ep, "detected_at": f"2026-11-01 {detected}:00+00",
            "cleared_at": f"2026-11-01 {cleared}:00+00" if cleared else None}


def _send(case, first):
    return {"route": "to-case-desk", "event_id": f"ev-{case}", "outcome": "delivered",
            "http_status": 202, "case_id": case, "episode_id": f"egress-{case}",
            "recorded_at": f"2026-11-01T{first}:00+00:00",
            "first_recorded_at": f"2026-11-01T{first}:00+00:00", "case_id_mismatch": False}


def _two_parents(env, monkeypatch, ledger, *, subject="atl_no_holder", route="mine",
                 open_span=("10:00", "11:00"), held_span=("12:00", "13:00")):
    """One fault, two episodes: E-OPEN (admitted) and E-H1 (held). Returns the
    raw body, {episode: [case ids shown]} and the body."""
    filer = SUBJECT[subject]
    state["episodes"] = [_at(_episode("E-OPEN", REL_KEY, filer), *open_span),
                         _at(_episode("E-H1", H1_KEY, filer), *held_span)]
    _, pane = _pane_for_ledger()
    pane["faults"][0]["ledger"] = list(ledger)
    monkeypatch.setattr(env, "_reports_pane", lambda ids: (env.reports_view.DOOR_OK, pane))
    status, raw = _call(f"{state['base']}/reports/{route}", filer)
    assert status == 200
    body = json.loads(raw)
    cases = {r["episode_id"]: [s["detail"]["case_id"] for s in r["states"]
                               if s["state"] == "case opened"] for r in body["reports"]}
    return raw.decode(), cases, body


TWO_ROWS = [_send("case-open", "10:30"), _send("case-held", "12:30")]


def test_a_held_episodes_send_and_case_rows_are_not_shown_without_the_hold(env, monkeypatch):
    raw, cases, body = _two_parents(env, monkeypatch, TWO_ROWS)
    assert cases["E-OPEN"] == ["case-open"]
    assert "case-held" not in raw and "E-H1" not in raw
    assert body["unmatched_ledger"] == []


def test_the_holder_is_shown_both_episodes_rows(env, monkeypatch):
    _, cases, _ = _two_parents(env, monkeypatch, TWO_ROWS, subject="atl_h1")
    assert cases == {"E-OPEN": ["case-open"], "E-H1": ["case-held"]}


@pytest.mark.parametrize("subject", ["atl_no_holder", "atl_h1"])
def test_a_row_that_fits_no_episode_is_withheld_and_counted(env, monkeypatch, subject):
    raw, _, body = _two_parents(env, monkeypatch, [_send("case-gap", "11:30")], subject=subject)
    assert body["unmatched_ledger"] == [{"withheld": True}]
    assert "case-gap" not in raw


def test_a_row_that_fits_two_episodes_is_read_as_the_held_ones(env, monkeypatch):
    spans = {"open_span": ("10:00", "13:00"), "held_span": ("10:00", "13:00")}
    row = [_send("case-either", "10:30")]
    raw, cases, _ = _two_parents(env, monkeypatch, row, **spans)
    assert cases["E-OPEN"] == [] and "case-either" not in raw
    _, cases, _ = _two_parents(env, monkeypatch, row, subject="atl_h1", **spans)
    assert sorted(sum(cases.values(), [])) == ["case-either"]


def test_switch_off_the_same_rows_are_shown_by_nation(env, monkeypatch):
    monkeypatch.setattr(env, "LABEL_KEY_FILTER", False)
    rows = [*TWO_ROWS, _send("case-gap", "11:30")]
    _, cases, body = _two_parents(env, monkeypatch, rows)
    assert cases == {"E-OPEN": ["case-open"], "E-H1": ["case-held"]}
    assert [u["case_id"] for u in body["unmatched_ledger"]] == ["case-gap"]
