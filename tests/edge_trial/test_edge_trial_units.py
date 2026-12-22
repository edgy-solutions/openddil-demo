"""Unit tests for the edge trial harness. No broker."""
import json
import pathlib

import pytest

from edge_trial import load_json, mix, record, schedule, shares
from edge_trial.bridge import TokenBucket
from edge_trial.loadgen import hist_bucket, hist_percentile

HERE = pathlib.Path(__file__).parent
MODES = ("raw", "refined")


@pytest.fixture(scope="module")
def scenario():
    return mix.load_scenario("medium")


@pytest.fixture(scope="module")
def mapping_as_built():
    return load_json("mappings", "as-built")


@pytest.mark.parametrize("mode", MODES)
def test_counts_over_simulated_10s(scenario, mapping_as_built, mode):
    streams = schedule.build_streams(scenario, mode, mapping_as_built, 0, 1)
    counts = {s.label: 0 for s in streams}
    for _ in range(100):  # 100 ms ticks
        for s in streams:
            counts[s.label] += len(s.due(0.1, 1.0))
    for s in streams:
        want = s.rate_per_source * len(s.sources) * 10
        assert abs(counts[s.label] - want) <= 1, (mode, s.label, counts[s.label], want)
    for t in "ABC":
        spec = scenario["types"][t]
        assert abs(counts[t] - spec["sources"] * spec[mode]["rec_per_s"] * 10) <= 1


def test_sequence_numbers_are_dense_per_source(scenario, mapping_as_built):
    s = schedule.build_streams(scenario, "refined", mapping_as_built, 0, 1)[2]  # C
    seen = {}
    for _ in range(50):
        for idx, seq in s.due(0.1, 1.0):
            seen.setdefault(idx, []).append(seq)
    assert seen
    for idx, seqs in seen.items():
        assert seqs == list(range(len(seqs)))


@pytest.mark.parametrize("mode", MODES)
def test_record_sizes_are_exact(scenario, mapping_as_built, mode):
    filler = record.Filler("random", 1000)
    text = record.Filler("text", 1000)
    for s in schedule.build_streams(scenario, mode, mapping_as_built, 0, 1):
        for f in (filler, text):
            v = record.encode(s.label, 3, 9, 123, s.size, f)
            assert len(v) == s.size
    with pytest.raises(ValueError):
        record.encode("A", 0, 0, 0, 31, filler)


@pytest.mark.parametrize("workers", range(1, 8))
def test_every_source_in_exactly_one_slice(scenario, workers):
    for count in [scenario["types"][t]["sources"] for t in "ABC"] + [scenario["alarms"]["sources"]]:
        slices = [schedule.worker_slice(count, w, workers) for w in range(workers)]
        flat = sorted(i for sl in slices for i in sl)
        assert flat == list(range(count))


def test_header_round_trip():
    f = record.Filler("random", 600)
    for label in record.TYPE_CODES:
        v = record.encode(label, 4_000_000_000, 2**40 + 7, 1_800_000_000_123_456_789, 500, f)
        d = record.decode(v)
        assert d == {"version": 1, "type": label, "index": 4_000_000_000, "seq": 2**40 + 7,
                     "send_ns": 1_800_000_000_123_456_789}
        assert v[:2] == b"ET" and v[24:32] == b"\x00" * 8
    assert record.key("A", 42) == b"A-00042"
    assert record.HEADER_SIZE == 32


def test_mix_totals(scenario):
    raw = mix.totals(scenario, "raw")["total"]
    assert raw["rec_s"] == 3400
    assert round(raw["mbit_s"], 1) == 10.8
    assert round(raw["week_bytes"] / 1e9, 1) == 816.5
    ref = mix.totals(scenario, "refined")["total"]
    assert ref["rec_s"] == 700
    assert round(ref["mbit_s"], 2) == 2.48
    assert round(ref["week_bytes"] / 1e9, 1) == 187.5


def test_shares_divide_by_partitions():
    topics = {
        "p1-big": {"class": "P1", "partitions": 8},
        "p1-small": {"class": "P1", "partitions": 1},
        "p0": {"class": "P0", "partitions": 4},
        "hb": {"class": None, "partitions": 1},
    }
    disk = 512 * 10**9
    p = shares.plan(topics, disk)
    class_total = disk * 0.93 * 0.13
    assert p["p1-big"]["topic_share_bytes"] == pytest.approx(class_total / 2, abs=1)
    assert p["p1-big"]["retention_bytes"] == pytest.approx(class_total / 2 / 8, abs=1)
    assert p["p1-small"]["retention_bytes"] == pytest.approx(class_total / 2, abs=1)
    assert p["p0"]["retention_bytes"] == pytest.approx(disk * 0.93 * 0.25 / 4, abs=1)
    assert p["hb"]["retention_bytes"] is None
    # an 8-partition topic's partitions together hold its share, not eight times it
    assert 8 * p["p1-big"]["retention_bytes"] <= p["p1-big"]["topic_share_bytes"]


def test_proposed_profile_sets_p1_to_seven_days():
    topics = load_json("topics", "edge-topics")["topics"]
    cfg, plan = shares.configs(topics, "proposed", 512 * 10**9)
    assert cfg["asset-telemetry-windows"]["retention.ms"] == "604800000"
    assert cfg["trial-a"]["retention.bytes"] == str(plan["trial-a"]["retention_bytes"])
    assert shares.configs(topics, "today")[1] is None


@pytest.mark.parametrize("name", ["as-built", "planning-arithmetic"])
def test_mappings_name_only_known_topics(name):
    known = load_json("topics", "edge-topics")["topics"]
    m = load_json("mappings", name)
    for lab, by_mode in m["topics"].items():
        for mode, topic in by_mode.items():
            assert topic in known, (name, lab, mode, topic)
    for t in ("trial-a", "trial-b", "trial-c"):
        assert known[t]["partitions"] == 8
        assert known[t]["config"] == {"cleanup.policy": "delete", "retention.ms": "604800000"}


def test_topics_file_source_line():
    assert load_json("topics", "edge-topics")["source"].startswith(
        "openddil-helm openddil-demo/templates/_helpers.tpl topicInitCreateLoop, read ")


def test_token_bucket_holds_the_rate():
    now = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    b = TokenBucket(8000, clock=lambda: now[0], sleep=sleep)  # 1000 bytes/s
    for _ in range(10):
        b.take(500)
    assert 3.9 <= sum(slept) <= 4.1  # 5000 bytes, 1000 held in the bucket at the start


def test_histogram_percentiles():
    h = {}
    for ms in [1.0] * 98 + [50.0, 200.0]:
        b = hist_bucket(ms)
        h[b] = h.get(b, 0) + 1
    assert 0.9 <= hist_percentile(h, 0.5) <= 1.1
    assert 190 <= hist_percentile(h, 1.0) <= 210


def test_scenario_files_are_json():
    for p in (HERE / "scenarios").glob("*.json"):
        json.loads(p.read_text())
