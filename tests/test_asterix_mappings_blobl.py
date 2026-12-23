"""The ASTERIX CAT062, CAT048 and CAT034 mappings, run through the real Bloblang engine.

Each mapping is extracted from its YAML file (never a copy) and run with
`<binary> blobl` over hand-written envelopes of the shape the ingestor emits.
The whole output object is compared, minus the wall-clock ingest_time, to an
expected object, so a key the rules do not name fails the test.

OPENDDIL_BLOBL names the redpanda-connect binary. Unset, these tests skip,
unless OPENDDIL_BLOBL_REQUIRED=1, which makes them fail (CI sets both).
"""
import json
import os
import subprocess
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


def _cat048(bin_, items):
    return run_mapping(bin_, mapping_text("asterix-cat048-mapping.yaml", "asterix_cat048_mapping"), env(48, items))


def test_cat048_full_record(blobl):
    out = _cat048(blobl, FULL048)
    assert out == {"asset": {"asset_id": "asterix:25/201:3563", "platform_variant": "UNKNOWN"},
                   "provenance": PROV}
    assert "kinematics" not in out and "sample_time" not in out["provenance"]


@pytest.mark.parametrize("missing", [("010", "SAC"), ("010", "SIC"), ("161", "Tn")])
def test_cat048_missing_identity_item_gives_no_record(blobl, missing):
    items = json.loads(json.dumps(FULL048))
    del items[missing[0]][missing[1]]
    assert _cat048(blobl, items) is None


@pytest.mark.parametrize("whole_item", ["010", "161"])
def test_cat048_missing_whole_item_gives_no_record(blobl, whole_item):
    items = {k: v for k, v in FULL048.items() if k != whole_item}
    assert _cat048(blobl, items) is None


# ----------------------------------------------------------------------------- CAT034


def _cat034(bin_, items):
    return run_mapping(bin_, mapping_text("asterix-cat034-mapping.yaml", "asterix_cat034_mapping"), env(34, items))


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
    ("nogo_2_health_unset", _items(2, 1, 1, 1, 1), None, SCAN),
    ("nogo_2_no_mode", _items(2), None, None),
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


def test_cat034_missing_source_id_gives_no_record(blobl):
    for key in ("SAC", "SIC"):
        items = _items(0)
        del items["010"][key]
        assert _cat034(blobl, items) is None


def test_cat034_missing_nogo_gives_no_record(blobl):
    items = _items(0)
    del items["050"]["NOGO"]
    assert _cat034(blobl, items) is None
    items = _items(0)
    del items["050"]
    assert _cat034(blobl, items) is None
