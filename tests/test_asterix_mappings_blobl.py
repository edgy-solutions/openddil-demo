"""The ASTERIX CAT062, CAT048 and CAT034 mappings, run through the real Bloblang engine.

The CAT062 mapping is extracted from its YAML file (never a copy) and run with
`<binary> blobl`. The CAT048 and CAT034 resources are a `switch` (drop arms that
count, then the mapping), so they are run whole: a small config on the real
binary reads envelopes from stdin, runs the resource by label (`-r <file>`) and
prints to stdout. The HTTP server is disabled, so no port is bound. The drop
counter is read from the `logger` metrics type, which logs each counter once at
shutdown. That output carries the counter's name and value but not its labels,
so the labels are asserted from the resource's structure and from the DEBUG log
line, which sits in the same arm and names category and reason.
In every case the whole output object is compared, minus the wall-clock
ingest_time, to an expected object, so a key the rules do not name fails.

OPENDDIL_BLOBL names the redpanda-connect binary. Unset, these tests skip,
unless OPENDDIL_BLOBL_REQUIRED=1, which makes them fail (CI sets both).
"""
import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
MAPPINGS = ROOT / "dynamic-mappings"
BLOBL = os.environ.get("OPENDDIL_BLOBL")
REQUIRED = os.environ.get("OPENDDIL_BLOBL_REQUIRED") == "1"

INGEST = {"edge_id": "edge-a", "region_id": "region-a", "source_protocol": "EUROCONTROL-ASTERIX",
          "decoder": "asterix4py", "received_at_ns": 1}
PROV = {"producer_id": "asterix-ingestor", "source_protocol": "EUROCONTROL-ASTERIX",
        "edge_id": "edge-a", "region_id": "region-a"}


@pytest.fixture
def blobl():
    if not BLOBL:
        if REQUIRED:
            pytest.fail("OPENDDIL_BLOBL_REQUIRED=1 but OPENDDIL_BLOBL is not set")
        pytest.skip("set OPENDDIL_BLOBL to the redpanda-connect binary to execute the mapping")
    return BLOBL


def mapping_text(filename: str, label: str) -> str:
    doc = yaml.safe_load((MAPPINGS / filename).read_text(encoding="utf-8"))
    (res,) = doc["processor_resources"]
    assert res["label"] == label and set(res) == {"label", "mapping"}
    return res["mapping"]


def run_mapping(bin_, text: str, envelope: dict):
    """The mapped record without ingest_time, or None when the mapping deletes the record."""
    r = subprocess.run([bin_, "blobl", text], input=json.dumps(envelope), text=True,
                       encoding="utf-8", capture_output=True, timeout=120)
    assert r.returncode == 0 and not r.stderr.strip(), r.stderr[:2000]
    # A deleted record comes out of `blobl` as one empty line.
    lines = r.stdout.splitlines()
    if not r.stdout.strip():
        return None
    assert len(lines) == 1
    out = json.loads(lines[0])
    assert out["provenance"].pop("ingest_time")
    return out


COUNTER = "asterix_ingress_dropped"
_CONFIG = """\
http: {enabled: false}
input: {stdin: {}}
pipeline:
  processors:
    - resource: %s
output: {stdout: {}}
metrics: {logger: {push_interval: 1h, flush_metrics: true}}
logger: {level: DEBUG, format: json}
"""


class Run:
    def __init__(self, records, counters, drop_logs):
        self.records = records        # mapped records, without ingest_time
        self.counters = counters      # one value per counter series, sorted
        self.drop_logs = drop_logs    # DEBUG drop lines, in order


def run_resource(bin_, filename: str, label: str, envelopes: list) -> Run:
    """Run the whole resource on the real binary over the envelopes, one per stdin line."""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "config.yaml"
        cfg.write_text(_CONFIG % label, encoding="utf-8")
        r = subprocess.run([bin_, "-c", str(cfg), "-r", str(MAPPINGS / filename)],
                           input="".join(json.dumps(e) + "\n" for e in envelopes), text=True,
                           encoding="utf-8", capture_output=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    records = []
    for line in r.stdout.splitlines():
        out = json.loads(line)
        assert out["provenance"].pop("ingest_time")
        records.append(out)
    counters, drop_logs = [], []
    for line in r.stderr.splitlines():
        entry = json.loads(line)
        assert entry["level"] not in ("error", "warning"), line
        if entry.get("msg") == "Counter metric" and entry.get("name") == COUNTER:
            counters.append(int(entry["value"]))
        elif str(entry.get("msg", "")).startswith(label + " dropped"):
            drop_logs.append(entry["msg"])
    return Run(records, sorted(counters), drop_logs)


def run_one(bin_, filename: str, label: str, envelope: dict):
    """The mapped record, or None when the resource drops it."""
    run = run_resource(bin_, filename, label, [envelope])
    assert len(run.records) <= 1
    return run.records[0] if run.records else None


def env(category, items):
    return {"asterix_category": category, "record_index": 0, "items": items, "ingest": INGEST}


# ----------------------------------------------------------------------------- CAT062


def _cat062(bin_, items):
    return run_mapping(bin_, mapping_text("asterix-cat062-mapping.yaml", "asterix_cat062_mapping"), env(62, items))


def test_cat062_track(blobl):
    out = _cat062(blobl, {"010": {"SAC": 25, "SIC": 100}, "040": {"TrkN": 4980},
                          "105": {"Lat": 44.73441302776337, "Lon": 13.0415278673172},
                          "136": {"MFL": 330.0}, "070": {"ToT": 100.5}})
    assert out == {
        "asset": {"asset_id": "asterix:25/100:4980", "platform_variant": "UNKNOWN"},
        "kinematics": {"position": {"wgs84": {"lat": {"unit": "deg", "value": 44.73441302776337},
                                              "lon": {"unit": "deg", "value": 13.0415278673172}}}},
        "provenance": PROV,
    }


def test_cat062_without_item_010(blobl):
    # Pins today's behaviour: a missing source id does not drop the record, it is
    # namespaced with -1/-1, so two unknown sources share one id space.
    out = _cat062(blobl, {"040": {"TrkN": 4980}, "105": {"Lat": 1.0, "Lon": 2.0}})
    assert out["asset"]["asset_id"] == "asterix:-1/-1:4980"
    assert out["kinematics"]["position"]["wgs84"]["lat"] == {"unit": "deg", "value": 1.0}


# ----------------------------------------------------------------------------- CAT048

FULL048 = {"010": {"SAC": 25, "SIC": 201}, "161": {"Tn": 3563},
           "040": {"RHO": 197.68359375, "THETA": 340.13671875}, "090": {"V": 0, "G": 0, "FL": 330.0},
           "140": {"ToD": 27354.6015625}, "070": {"Mode3A": "1000"}, "240": {"TId": "DLH65A  "}}


CAT048_FILE, CAT048_LABEL = "asterix-cat048-mapping.yaml", "asterix_cat048_mapping"


def _cat048(bin_, items):
    return run_one(bin_, CAT048_FILE, CAT048_LABEL, env(48, items))


def test_cat048_full_record(blobl):
    out = _cat048(blobl, FULL048)
    assert out == {"asset": {"asset_id": "asterix:25/201:3563", "platform_variant": "UNKNOWN"},
                   "provenance": PROV}
    assert "kinematics" not in out and "sample_time" not in out["provenance"]


def _without(item, key=None):
    items = json.loads(json.dumps(FULL048))
    if key is None:
        del items[item]
    else:
        del items[item][key]
    return items


def _with(item, value):
    items = json.loads(json.dumps(FULL048))
    items[item] = value
    return items


NO_SRC, NO_TN = "no_source_id", "no_track_number"
# (name, items, reason). Present-but-null reads the same as absent.
CAT048_DROPS = [
    ("sac_missing", _without("010", "SAC"), NO_SRC),
    ("sic_missing", _without("010", "SIC"), NO_SRC),
    ("tn_missing", _without("161", "Tn"), NO_TN),
    ("item_010_absent", _without("010"), NO_SRC),
    ("item_161_absent", _without("161"), NO_TN),
    ("item_010_null", _with("010", None), NO_SRC),
    ("item_161_null", _with("161", None), NO_TN),
    ("tn_null", _with("161", {"Tn": None}), NO_TN),
    ("sac_null", _with("010", {"SAC": None, "SIC": 201}), NO_SRC),
    ("both_missing_counts_as_source", _without("010", "SAC") | {"161": {}}, NO_SRC),
]
CAT048_IDS = [c[0] for c in CAT048_DROPS]


@pytest.mark.parametrize("name,items,reason", CAT048_DROPS, ids=CAT048_IDS)
def test_cat048_drop_is_counted_once_under_its_reason(blobl, name, items, reason):
    run = run_resource(blobl, CAT048_FILE, CAT048_LABEL, [env(48, items)])
    assert run.records == []
    assert run.counters == [1]
    assert run.drop_logs == [f"asterix_cat048_mapping dropped category=48 reason={reason}"]


def test_cat048_counts_by_number_of_dropped_records(blobl):
    envs = ([env(48, _without("010", "SAC"))] * 3 + [env(48, _without("161", "Tn"))] * 2
            + [env(48, FULL048)])
    run = run_resource(blobl, CAT048_FILE, CAT048_LABEL, envs)
    assert len(run.records) == 1
    assert run.counters == [2, 3]        # two series: no_track_number 2, no_source_id 3
    assert sorted(run.drop_logs) == sorted(
        ["asterix_cat048_mapping dropped category=48 reason=no_source_id"] * 3
        + ["asterix_cat048_mapping dropped category=48 reason=no_track_number"] * 2)


def test_cat048_kept_record_raises_nothing(blobl):
    run = run_resource(blobl, CAT048_FILE, CAT048_LABEL, [env(48, FULL048)] * 2)
    assert len(run.records) == 2 and run.counters == [] and run.drop_logs == []


# ----------------------------------------------------------------------------- CAT034


CAT034_FILE, CAT034_LABEL = "asterix-cat034-mapping.yaml", "asterix_cat034_mapping"


def _cat034(bin_, items):
    return run_one(bin_, CAT034_FILE, CAT034_LABEL, env(34, items))


def _items(nogo=0, rdp=None, xmt=None, tsv=None, msgtyp=None, extra=None):
    s050 = {"NOGO": nogo, "RDPC": 1, "RDPR": 1, "MSC": 1}
    for k, v in (("OVL RDP", rdp), ("OVL XMT", xmt), ("TSV", tsv)):
        if v is not None:
            s050[k] = v
    items = {"010": {"SAC": 25, "SIC": 14}, "050": s050}
    if msgtyp is not None:
        items["444"] = {"MsgTyp": msgtyp}
    return items


F, D, N = "HEALTH_STATE_FAULT", "HEALTH_STATE_DEGRADED", "HEALTH_STATE_NOMINAL"
SCAN = "FUNCTIONAL_MODE_SCAN"

# (name, items, expected health or None, expected mode or None)
CAT034_CASES = [
    ("nominal_all_zero", _items(0, 0, 0, 0, 1), N, SCAN),
    ("nominal_missing_overload_keys", _items(0), N, None),
    ("nogo_fault", _items(1, 0, 0, 0, 1), F, SCAN),
    ("nogo_fault_beats_overload", _items(1, 1, 1, 1, 2), F, SCAN),
    ("ovl_rdp_degraded", _items(0, 1, 0, 0), D, None),
    ("ovl_xmt_degraded", _items(0, 0, 1, 0), D, None),
    ("tsv_degraded", _items(0, 0, 0, 1), D, None),
    ("ovl_rdp_only_key_present", _items(0, rdp=1), D, None),
    ("tsv_only_key_present", _items(0, tsv=1), D, None),
    ("msgtyp_1_scan", _items(0, msgtyp=1), N, SCAN),
    ("msgtyp_2_scan", _items(0, msgtyp=2), N, SCAN),
    ("msgtyp_3_unset", _items(0, msgtyp=3), N, None),
    ("msgtyp_absent_unset", _items(0), N, None),
]


@pytest.mark.parametrize("name,items,health,mode", CAT034_CASES, ids=[c[0] for c in CAT034_CASES])
def test_cat034_table(blobl, name, items, health, mode):
    state = {}
    if health:
        state["health_state"] = health
    if mode:
        state["functional_mode"] = mode
    expected = {"asset": {"asset_id": "asterix:25/14", "platform_variant": "UNKNOWN"}, "provenance": PROV}
    if state:
        expected["operational_state"] = state
    out = _cat034(blobl, items)
    assert out == expected
    assert "power_state" not in out.get("operational_state", {})


def test_cat034_no_444_item_at_all(blobl):
    items = _items(0)
    assert "444" not in items
    assert "functional_mode" not in _cat034(blobl, items).get("operational_state", {})


def _drop034(items):
    out = _items(0)
    out.update(items)
    return out


NO_STATUS = "no_status"
BAD_STATUS = "status_not_integer"
OUT_OF_RANGE = "status_out_of_range"


def _nogo(value):
    items = _items(0, msgtyp=1)
    items["050"]["NOGO"] = value
    return items


def _no_sac():
    items = _items(0)
    del items["010"]["SAC"]
    return items


def _no_sic():
    items = _items(0)
    del items["010"]["SIC"]
    return items


def _no_nogo():
    items = _items(0)
    del items["050"]["NOGO"]
    return items


def _no_050():
    items = _items(0)
    del items["050"]
    return items


CAT034_DROPS = [
    ("sac_missing", _no_sac(), NO_SRC),
    ("sic_missing", _no_sic(), NO_SRC),
    ("item_010_absent", {k: v for k, v in _items(0).items() if k != "010"}, NO_SRC),
    ("item_010_null", _drop034({"010": None}), NO_SRC),
    ("nogo_missing", _no_nogo(), NO_STATUS),
    ("item_050_absent", _no_050(), NO_STATUS),
    ("item_050_null", _drop034({"050": None}), NO_STATUS),
    ("nogo_null", _nogo(None), NO_STATUS),
    ("nogo_str_1", _nogo("1"), BAD_STATUS),
    ("nogo_str_0", _nogo("0"), BAD_STATUS),
    ("nogo_float_1_5", _nogo(1.5), BAD_STATUS),
    ("nogo_bool_true", _nogo(True), BAD_STATUS),
    ("nogo_bool_false", _nogo(False), BAD_STATUS),
    ("nogo_object", _nogo({"v": 1}), BAD_STATUS),
    ("nogo_list", _nogo([1]), BAD_STATUS),
    ("nogo_int_2", _nogo(2), OUT_OF_RANGE),
    ("nogo_int_minus_1", _nogo(-1), OUT_OF_RANGE),
    ("nogo_int_255", _nogo(255), OUT_OF_RANGE),
    ("nogo_2_with_overload_flags", _items(2, 1, 1, 1, 1), OUT_OF_RANGE),
    ("both_missing_counts_as_source", {"050": {}}, NO_SRC),
]


@pytest.mark.parametrize("name,items,reason", CAT034_DROPS, ids=[c[0] for c in CAT034_DROPS])
def test_cat034_drop_is_counted_once_under_its_reason(blobl, name, items, reason):
    run = run_resource(blobl, CAT034_FILE, CAT034_LABEL, [env(34, items)])
    assert run.records == []
    assert run.counters == [1]
    assert run.drop_logs == [f"asterix_cat034_mapping dropped category=34 reason={reason}"]


def test_cat034_counts_by_number_of_dropped_records(blobl):
    envs = [env(34, _no_sac())] * 4 + [env(34, _no_nogo())] * 1 + [env(34, _items(0))]
    run = run_resource(blobl, CAT034_FILE, CAT034_LABEL, envs)
    assert len(run.records) == 1
    assert run.counters == [1, 4]        # no_status 1, no_source_id 4
    assert sorted(run.drop_logs) == sorted(
        ["asterix_cat034_mapping dropped category=34 reason=no_source_id"] * 4
        + ["asterix_cat034_mapping dropped category=34 reason=no_status"])


def test_cat034_kept_record_raises_nothing(blobl):
    run = run_resource(blobl, CAT034_FILE, CAT034_LABEL, [env(34, _items(0, msgtyp=1))] * 2)
    assert len(run.records) == 2 and run.counters == [] and run.drop_logs == []


@pytest.mark.parametrize("nogo", ["1", "0", 1.5], ids=["str_1", "str_0", "float_1_5"])
def test_cat034_nogo_of_another_type_drops_the_whole_record(blobl, nogo):
    # Not an integer: the whole record is dropped and counted under its own
    # reason. Nothing from it is mapped, not even the functional mode.
    run = run_resource(blobl, CAT034_FILE, CAT034_LABEL, [env(34, _nogo(nogo))])
    assert run.records == []
    assert run.counters == [1]
    assert run.drop_logs == [f"asterix_cat034_mapping dropped category=34 reason={BAD_STATUS}"]


@pytest.mark.parametrize("nogo", [True, False], ids=["bool_true", "bool_false"])
def test_cat034_boolean_nogo_is_not_read_as_a_number(blobl, nogo):
    # A boolean is not an integer 0 or 1, though bloblang compares true == 1
    # and false == 0 as equal: it is dropped like any other non-integer.
    run = run_resource(blobl, CAT034_FILE, CAT034_LABEL, [env(34, _nogo(nogo))])
    assert run.records == []
    assert run.counters == [1]
    assert run.drop_logs == [f"asterix_cat034_mapping dropped category=34 reason={BAD_STATUS}"]


@pytest.mark.parametrize("nogo,health", [(0, "HEALTH_STATE_NOMINAL"), (1, "HEALTH_STATE_FAULT")],
                         ids=["int_0", "int_1"])
def test_cat034_integer_nogo_is_still_mapped(blobl, nogo, health):
    run = run_resource(blobl, CAT034_FILE, CAT034_LABEL, [env(34, _nogo(nogo))])
    assert run.counters == [] and run.drop_logs == []
    (out,) = run.records
    assert out["operational_state"] == {"functional_mode": SCAN, "health_state": health}


@pytest.mark.parametrize("nogo", [2, -1, 255], ids=["int_2", "int_minus_1", "int_255"])
def test_cat034_integer_nogo_out_of_range_drops_the_whole_record(blobl, nogo):
    # An integer the item does not define is dropped whole under its own
    # reason, not kept with its health unset. Nothing from it is mapped, not
    # even the functional mode.
    run = run_resource(blobl, CAT034_FILE, CAT034_LABEL, [env(34, _nogo(nogo))])
    assert run.records == []
    assert run.counters == [1]
    assert run.drop_logs == [f"asterix_cat034_mapping dropped category=34 reason={OUT_OF_RANGE}"]


def test_cat034_counts_each_reason_apart(blobl):
    envs = ([env(34, _nogo("1"))] * 3 + [env(34, _no_nogo())] * 2 + [env(34, _nogo(2))]
            + [env(34, _items(0))])
    run = run_resource(blobl, CAT034_FILE, CAT034_LABEL, envs)
    assert len(run.records) == 1
    assert sorted(run.counters) == [1, 2, 3]
    assert sorted(run.drop_logs) == sorted(
        [f"asterix_cat034_mapping dropped category=34 reason={BAD_STATUS}"] * 3
        + [f"asterix_cat034_mapping dropped category=34 reason={NO_STATUS}"] * 2
        + [f"asterix_cat034_mapping dropped category=34 reason={OUT_OF_RANGE}"])


@pytest.mark.parametrize("nogo", [True, False], ids=["bool_true", "bool_false"])
def test_cat034_boolean_nogo_gives_the_same_result_as_a_string(blobl, nogo):
    # Each run holds a kept record on either side of the one under test, so the
    # two results compare records, not two empty lists. A boolean read as 1 or
    # 0 would add a third record to one side only.
    kept = env(34, _items(0, msgtyp=1))
    a = run_resource(blobl, CAT034_FILE, CAT034_LABEL, [kept, env(34, _nogo(nogo)), kept])
    b = run_resource(blobl, CAT034_FILE, CAT034_LABEL, [kept, env(34, _nogo("1")), kept])
    assert len(a.records) == 2 and a.counters == [1], (a.records, a.counters)
    assert a.records == b.records and a.counters == b.counters and a.drop_logs == b.drop_logs


# ----------------------------------------------------------------------------- structure
# The counter itself cannot show its labels (see the module docstring), so the
# drop arms are checked as written: counter before the delete, fixed labels, a
# DEBUG line naming the same category and reason, and a mapping arm that does
# not repeat a drop condition.

REASONS = {"48": {NO_SRC, NO_TN}, "34": {NO_SRC, NO_STATUS, BAD_STATUS, OUT_OF_RANGE}}


def _arms(filename, label):
    doc = yaml.safe_load((MAPPINGS / filename).read_text(encoding="utf-8"))
    (res,) = doc["processor_resources"]
    assert res["label"] == label and set(res) == {"label", "switch"}
    return res["switch"]


@pytest.mark.parametrize("filename,label,cat", [(CAT048_FILE, CAT048_LABEL, "48"), (CAT034_FILE, CAT034_LABEL, "34")])
def test_drop_arms_count_before_they_delete(filename, label, cat):
    *drops, last = _arms(filename, label)
    assert {a["processors"][0]["metric"]["labels"]["reason"] for a in drops} == REASONS[cat]
    for arm in drops:
        metric, log, delete = arm["processors"]
        assert delete == {"mapping": "root = deleted()"}
        m = metric["metric"]
        assert m["type"] == "counter" and m["name"] == COUNTER
        assert m["labels"] == {"category": cat, "reason": m["labels"]["reason"]}
        assert m["labels"]["reason"] in REASONS[cat]
        assert log["log"]["level"] == "DEBUG"
        assert log["log"]["message"] == f"{label} dropped category={cat} reason={m['labels']['reason']}"
        assert "check" in arm and "${" not in json.dumps(arm["processors"])   # nothing taken from the record
    # The mapping arm has no check and no drop condition of its own.
    assert "check" not in last and len(last["processors"]) == 1
    text = last["processors"][0]["mapping"]
    assert "null" not in text and "deleted()" not in text.replace("_ => deleted()", "")
