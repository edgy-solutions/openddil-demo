"""Replay check: public ASTERIX sample captures through the real decoder and the mappings.

The samples come from the sample data folder of the open-source ASTERIX decoder
project by Croatia Control. That project is GPL-licensed, so the files are not in
this repository. Get them from that project and point OPENDDIL_ASTERIX_CAPTURES at
a folder holding cat062cat065.raw, cat048.raw and cat034.raw under those names.
Each file is checked against a pinned sha256 before it is read.

Run:
    OPENDDIL_BLOBL=<redpanda-connect binary> \
    OPENDDIL_ASTERIX_CAPTURES=<folder> \
    python -m pytest -q -p no:cacheprovider -rs tests/test_asterix_replay.py

Needs the folder, the `asterix4py` package (1.0.6) and OPENDDIL_BLOBL. If any is
missing the tests skip and the reason names it; with OPENDDIL_ASTERIX_REQUIRED=1
a missing piece is a failure. Not run in CI.
"""
import hashlib
import importlib.util
import os
from pathlib import Path

import pytest

from test_asterix_mappings_blobl import INGEST, run_one

CAPTURES = os.environ.get("OPENDDIL_ASTERIX_CAPTURES")
BLOBL = os.environ.get("OPENDDIL_BLOBL")
REQUIRED = os.environ.get("OPENDDIL_ASTERIX_REQUIRED") == "1"

# Where these values come from: they were computed with sha256 over the three
# files as downloaded from that project's sample data folder (its default branch,
# December 2026). The project does not publish them. A mismatch means the file
# differs from the one these tests were written against.
SHA256 = {
    "cat062cat065.raw": "2916c2c01ee66d316d51bf125e28f4133a38abb7b19ee5eef1a0d7f6aaf1a53d",
    "cat048.raw": "17481bd2955d046efc5aac1022b4f5879ab02456060c419503aded54bf2e5efd",
    "cat034.raw": "a5d24d471cc0fac2554924cbd6aacbf532be96204b4fb335f6275b9a1a0e5766",
}
MAPPING = {
    62: ("asterix-cat062-mapping.yaml", "asterix_cat062_mapping"),
    48: ("asterix-cat048-mapping.yaml", "asterix_cat048_mapping"),
    34: ("asterix-cat034-mapping.yaml", "asterix_cat034_mapping"),
}


def _missing(reason):
    if REQUIRED:
        pytest.fail(f"OPENDDIL_ASTERIX_REQUIRED=1 but {reason}")
    pytest.skip(reason)


@pytest.fixture(scope="module")
def env_ok():
    if not CAPTURES:
        _missing("OPENDDIL_ASTERIX_CAPTURES is not set (folder with the public sample captures)")
    if not Path(CAPTURES).is_dir():
        _missing(f"OPENDDIL_ASTERIX_CAPTURES={CAPTURES} is not a folder")
    if importlib.util.find_spec("asterix4py") is None:
        _missing("the asterix4py package is not installed")
    if not BLOBL:
        _missing("OPENDDIL_BLOBL is not set (redpanda-connect binary)")
    return BLOBL


def _read(name):
    path = Path(CAPTURES) / name
    if not path.is_file():
        _missing(f"capture file {name} is not in {CAPTURES}")
    data = path.read_bytes()
    got = hashlib.sha256(data).hexdigest()
    assert got == SHA256[name], f"{name}: sha256 {got} does not match the pinned {SHA256[name]}"
    return data


def _envelope(record: dict, record_no: int) -> dict:
    """Mirrors the ingestor's _envelope: items carried verbatim, minus `cat`."""
    return {"asterix_category": record.get("cat"), "record_index": record_no,
            "items": {k: v for k, v in record.items() if k != "cat"}, "ingest": INGEST}


def _replay(bin_, name):
    """Decode one capture as the ingestor does (AsterixParser(payload).get_result()) and map each record.

    Returns a list of (category, mapped record or None), in the ingestor's record order.
    """
    from asterix4py import AsterixParser  # noqa: PLC0415
    result = AsterixParser(_read(name)).get_result()
    out = []
    for idx, (_, rec) in enumerate(sorted(result.items(), key=lambda kv: str(kv[0]))):
        cat = rec.get("cat")
        if cat not in MAPPING:
            continue
        out.append((cat, run_one(bin_, *MAPPING[cat], _envelope(rec, idx))))
    return out


def _latlon(rec):
    w = rec["kinematics"]["position"]["wgs84"]
    assert w["lat"]["unit"] == "deg" and w["lon"]["unit"] == "deg"
    return w["lat"]["value"], w["lon"]["value"]


def test_cat062_known_tracks(env_ok):
    mapped = {r["asset"]["asset_id"]: r for c, r in _replay(env_ok, "cat062cat065.raw") if r}
    for asset_id, lat, lon in [("asterix:25/100:4980", 44.73441302776337, 13.0415278673172),
                               ("asterix:25/100:7977", 45.40080785751343, 15.13318419456482)]:
        got = _latlon(mapped[asset_id])
        assert got == pytest.approx((lat, lon), abs=1e-9)


def test_known_gap_cat062_record_without_track_number(env_ok):
    # KNOWN GAP: the third CAT062 record has no track number (item 040) and a
    # zero latitude; the mapping should drop it, or at least not invent an id.
    # Today it emits asset id asterix:25/100:-1 with that position.
    mapped = [r for c, r in _replay(env_ok, "cat062cat065.raw")]
    assert len(mapped) == 3
    assert mapped[2]["asset"]["asset_id"] == "asterix:25/100:-1"


def test_cat048_sample(env_ok):
    # cat048.raw holds one target report with a track number: source 25/201, Tn 3563.
    mapped = _replay(env_ok, "cat048.raw")
    assert [c for c, _ in mapped] == [48]
    rec = mapped[0][1]
    assert rec["asset"]["asset_id"] == "asterix:25/201:3563"
    assert "kinematics" not in rec


def test_known_gap_cat034_capture_decodes_to_nothing(env_ok):
    # KNOWN GAP: category 34 is not wired into the decoder, so the CAT034 capture
    # decodes to no CAT034 record and test_cat034_sample can only skip. Once the
    # decoder returns a record for it this test fails: delete it, so that
    # test_cat034_sample asserts for real.
    assert _replay(env_ok, "cat034.raw") == []


def test_cat034_sample(env_ok):
    mapped = _replay(env_ok, "cat034.raw")
    if not mapped:
        pytest.skip("the decoder returns no CAT034 record: category 34 is not wired in")
    (cat, rec), = mapped
    assert cat == 34
    assert rec["asset"]["asset_id"] == "asterix:25/14"
    assert rec["operational_state"]["health_state"] == "HEALTH_STATE_NOMINAL"
    assert rec["operational_state"]["functional_mode"] == "FUNCTIONAL_MODE_SCAN"
