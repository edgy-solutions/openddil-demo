"""region_combine: the pure combine functions. No server, no lock."""
from __future__ import annotations

import copy
import itertools
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from region_combine import (  # noqa: E402
    combine_fleet, combine_top_factors, combine_wear_trends)

COUNTS = ("nominal", "degraded", "critical", "non_operational", "destroyed",
          "deactivated", "removed", "asset_count")


def fleet_row(region="r1", observed="2026-01-02T00:00:00Z", key="lk2:aaa", **over):
    row = {"region_id": region, "releasability_class": "c", "label_key": key,
           "observed_at": observed, **{c: 1 for c in COUNTS}}
    row.update(over)
    return row


def factor_row(factors, region="r1", key="lk2:aaa", observed="2026-01-02T00:00:00Z"):
    return {"region_id": region, "label_key": key, "observed_at": observed,
            "factors": factors}


def wear_row(components, region="r1", key="lk2:aaa", observed="2026-01-02T00:00:00Z"):
    return {"region_id": region, "label_key": key, "observed_at": observed,
            "components": components}


def fac(fid, count, sev=None):
    return {"factor_id": fid, "count": count, "severity_breakdown": sev or {}}


def comp(cid, mean, n, unit="h"):
    return {"component_id": cid, "unit": unit, "mean_rul_remaining": mean,
            "asset_count": n}


# ---- fleet -------------------------------------------------------------------
def test_fleet_three_rows_of_one_region_add_up():
    rows = [fleet_row(nominal=5, asset_count=7), fleet_row(nominal=2, asset_count=3),
            fleet_row(nominal=1, asset_count=4)]
    regions, left = combine_fleet(rows)
    assert left == []
    assert len(regions) == 1
    assert regions[0]["nominal"] == 8 and regions[0]["asset_count"] == 14
    assert regions[0]["degraded"] == 3
    assert regions[0]["partial_count"] == 3


def test_fleet_entry_key_order():
    regions, _ = combine_fleet([fleet_row()])
    assert list(regions[0]) == ["region_id", *COUNTS, "observed_at", "merged_lossy",
                                "partial_count", "rows_left_out"]


def test_fleet_regions_sorted_by_code_point():
    regions, _ = combine_fleet([fleet_row("b"), fleet_row("B"), fleet_row("a")])
    assert [r["region_id"] for r in regions] == ["B", "a", "b"]


def test_fleet_string_and_int_counts_both_read():
    regions, left = combine_fleet([fleet_row(nominal="14"), fleet_row(nominal=2)])
    assert left == [] and regions[0]["nominal"] == 16


def test_fleet_absent_or_none_count_leaves_the_row_out():
    """Unknown is not 0. The store's count columns are NOT NULL, so a row
    without one is refused whole and counted on its region."""
    absent = fleet_row(nominal=900)
    del absent["destroyed"]
    regions, left = combine_fleet([fleet_row(), absent, fleet_row(removed=None, nominal=900)])
    assert left == ["destroyed:missing", "removed:missing"]
    (r,) = regions
    assert r["partial_count"] == 1 and r["rows_left_out"] == 2
    assert r["nominal"] == 1 and r["destroyed"] == 1 and r["removed"] == 1


def test_fleet_count_of_zero_is_still_a_count():
    regions, left = combine_fleet([fleet_row(destroyed=0), fleet_row(destroyed="0")])
    assert left == [] and regions[0]["destroyed"] == 0


def test_fleet_oldest_observed_at_wins():
    regions, _ = combine_fleet([fleet_row(observed="2026-03-01"),
                                fleet_row(observed="2026-02-01"),
                                fleet_row(observed="2026-04-01")])
    assert regions[0]["observed_at"] == "2026-02-01"


@pytest.mark.parametrize("fn,row", [
    (combine_fleet, fleet_row),
    (combine_top_factors, lambda **kw: factor_row([fac("a", 1, {"x": 1})], **kw)),
    (combine_wear_trends, lambda **kw: wear_row([comp("c", 1, 1)], **kw)),
])
def test_one_row_with_no_time_makes_the_regions_oldest_time_unknown(fn, row):
    # The row with no time may be older than every row that has one.
    regions, left = fn([row(observed="2026-03-01"), row(observed=None),
                        row(observed="2026-02-01")])
    assert left == []
    assert regions[0]["observed_at"] is None and regions[0]["partial_count"] == 3


def test_a_row_left_out_does_not_make_the_time_unknown():
    regions, _ = combine_fleet([fleet_row(observed="2026-03-01"),
                                fleet_row(observed=None, asset_count=None)])
    assert regions[0]["observed_at"] == "2026-03-01"
    assert regions[0]["rows_left_out"] == 1


def test_a_time_unknown_in_one_region_leaves_the_others_alone():
    regions, _ = combine_fleet([fleet_row(region="r1", observed=None),
                                fleet_row(region="r2", observed="2026-02-01")])
    assert [r["observed_at"] for r in regions] == [None, "2026-02-01"]


def test_fleet_observed_at_none_when_all_null():
    regions, _ = combine_fleet([fleet_row(observed=None), fleet_row(observed=None)])
    assert regions[0]["observed_at"] is None


@pytest.mark.parametrize("bad,word", [
    (True, "nominal:not-a-count"),
    (-1, "nominal:not-a-count"),
    ("-1", "nominal:not-a-count"),
    ("1.5", "nominal:not-a-count"),
    (" 3", "nominal:not-a-count"),
    ("3 ", "nominal:not-a-count"),
    ("+3", "nominal:not-a-count"),
    ("", "nominal:not-a-count"),
    (1.0, "nominal:not-a-count"),
    ([1], "nominal:not-a-count"),
])
def test_fleet_bad_count_leaves_the_row_out_whole(bad, word):
    bad_row = fleet_row(nominal=bad, degraded=900, asset_count=900)
    regions, left = combine_fleet([fleet_row(), bad_row, fleet_row()])
    assert left == [word]
    assert regions[0]["partial_count"] == 2
    assert regions[0]["nominal"] == 2
    assert regions[0]["degraded"] == 2 and regions[0]["asset_count"] == 2


def test_fleet_bad_row_alone_leaves_the_region_with_nulls():
    """A region whose rows were all left out does not vanish: it has an entry,
    null where a count would be, and says how many rows it lost."""
    regions, left = combine_fleet([fleet_row(nominal=True, observed="2026-03-03T00:00:00Z")])
    assert left == ["nominal:not-a-count"]
    (r,) = regions
    assert r["region_id"] == "r1"
    assert all(r[c] is None for c in COUNTS)
    assert r["observed_at"] is None and r["merged_lossy"] is False
    assert r["partial_count"] == 0 and r["rows_left_out"] == 1


def test_rows_left_out_is_per_region_and_a_row_with_no_region_is_only_in_the_total():
    rows = [fleet_row("r1"), fleet_row("r1", nominal=-1),
            fleet_row("r2"), fleet_row("r3", asset_count="x"),
            fleet_row("r3", observed=7), fleet_row(None)]
    regions, left = combine_fleet(rows)
    assert len(left) == 4
    assert [(r["region_id"], r["partial_count"], r["rows_left_out"]) for r in regions] == [
        ("r1", 1, 1), ("r2", 1, 0), ("r3", 0, 2)]
    assert sum(r["rows_left_out"] for r in regions) == 3   # the fourth had no region id


def test_factors_and_wear_region_with_all_rows_left_out_has_null_data():
    f, left_f = combine_top_factors([factor_row("bad")])
    w, left_w = combine_wear_trends([wear_row("bad")])
    assert left_f == ["factors:not-a-list"] and left_w == ["components:not-a-list"]
    assert f == [{"region_id": "r1", "factors": None, "observed_at": None,
                  "merged_lossy": False, "partial_count": 0, "rows_left_out": 1}]
    assert w == [{"region_id": "r1", "components": None, "observed_at": None,
                  "merged_lossy": False, "partial_count": 0, "rows_left_out": 1}]
    # a region with a row read and nothing in it is an empty list, not null
    assert combine_top_factors([factor_row([])])[0][0]["factors"] == []
    assert combine_wear_trends([wear_row([])])[0][0]["components"] == []


@pytest.mark.parametrize("over,word", [
    ({"region_id": None}, "region_id:missing"),
    ({"region_id": ""}, "region_id:not-text"),
    ({"region_id": 7}, "region_id:not-text"),
    ({"observed_at": 5}, "observed_at:not-text"),
    ({"label_key": 5}, "label_key:not-text"),
])
def test_fleet_bad_common_column_leaves_the_row_out(over, word):
    regions, left = combine_fleet([fleet_row(**over), fleet_row(nominal=4)])
    assert left == [word]
    assert [r["nominal"] for r in regions] == [4]


def test_missing_region_id_key_is_left_out():
    row = fleet_row()
    del row["region_id"]
    assert combine_fleet([row]) == ([], ["region_id:missing"])


def test_shape_word_holds_no_value_from_the_row():
    secret = "SECRET-VALUE-9"
    for rows, fn in [
        ([fleet_row(nominal=secret, region="reg-" + secret)], combine_fleet),
        ([factor_row([fac(secret, secret)], region="reg-" + secret)], combine_top_factors),
        ([wear_row([comp(secret, secret, 1, secret)])], combine_wear_trends),
        ([fleet_row(observed=[secret])], combine_fleet),
        ([fleet_row(label_key=[secret])], combine_fleet),
    ]:
        _regions, left = fn(rows)
        assert left, rows
        assert all(secret not in w for w in left)


def test_non_dict_row_is_left_out():
    assert combine_fleet(["x", None]) == ([], ["row:not-an-object"] * 2)


# ---- top factors ---------------------------------------------------------------
def test_factors_ranking_is_made_after_adding():
    rows = [factor_row([fac("a", 10), fac("b", 9)]),
            factor_row([fac("c", 10), fac("b", 9)])]
    regions, left = combine_top_factors(rows)
    assert left == []
    assert [f["factor_id"] for f in regions[0]["factors"]] == ["b", "a", "c"]
    assert regions[0]["factors"][0]["count"] == 18


def test_factors_ties_broken_by_factor_id():
    regions, _ = combine_top_factors([factor_row([fac("z", 3), fac("B", 3), fac("a", 3)])])
    assert [f["factor_id"] for f in regions[0]["factors"]] == ["B", "a", "z"]


def test_factors_same_rows_in_either_order_give_the_same_answer():
    rows = [factor_row([fac("a", 2), fac("b", 2)]), factor_row([fac("b", 1), fac("c", 3)])]
    assert combine_top_factors(rows) == combine_top_factors(rows[::-1])


def test_factors_severity_names_added_and_sorted():
    rows = [factor_row([fac("a", 3, {"minor": 2, "major": 1})]),
            factor_row([fac("a", 2, {"major": 1, "crit": 1})])]
    regions, _ = combine_top_factors(rows)
    f = regions[0]["factors"][0]
    assert f["severity_breakdown"] == {"crit": 1, "major": 2, "minor": 2}
    assert list(f["severity_breakdown"]) == ["crit", "major", "minor"]
    assert list(f) == ["factor_id", "count", "severity_breakdown"]


def test_factors_camel_case_keys_and_string_counts_accepted():
    rows = [factor_row([{"factorId": "a", "count": "4",
                         "severityBreakdown": {"x": "2"}}])]
    regions, left = combine_top_factors(rows)
    assert left == []
    assert regions[0]["factors"] == [
        {"factor_id": "a", "count": 4, "severity_breakdown": {"x": 2}}]


def test_factors_json_string_column_is_read():
    rows = [factor_row(json.dumps([{"factor_id": "a", "count": 1,
                                    "severity_breakdown": {"x": 1}}]))]
    regions, left = combine_top_factors(rows)
    assert left == [] and regions[0]["factors"] == [
        {"factor_id": "a", "count": 1, "severity_breakdown": {"x": 1}}]


@pytest.mark.parametrize("entry", [
    {"factor_id": "a", "count": 2},
    {"factor_id": "a", "count": 2, "severity_breakdown": None},
    {"factorId": "a", "count": 2, "severityBreakdown": None},
])
def test_factors_no_breakdown_for_a_count_is_null_and_never_empty(entry):
    regions, left = combine_top_factors([factor_row([entry])])
    assert left == []
    assert regions[0]["factors"] == [
        {"factor_id": "a", "count": 2, "severity_breakdown": None}]


def test_factors_one_row_with_no_breakdown_makes_the_added_breakdown_unknown():
    # The names of the second row alone would add up to 1 of a count of 3.
    rows = [factor_row([{"factor_id": "a", "count": 2},
                        fac("b", 1, {"minor": 1})]),
            factor_row([fac("a", 1, {"major": 1})])]
    for order in (rows, rows[::-1]):
        regions, left = combine_top_factors(order)
        assert left == []
        assert regions[0]["factors"] == [
            {"factor_id": "a", "count": 3, "severity_breakdown": None},
            {"factor_id": "b", "count": 1, "severity_breakdown": {"minor": 1}}]


def test_factors_a_written_empty_breakdown_stays_empty():
    # Written as written: whether the names add up to the count is not checked.
    regions, _ = combine_top_factors([factor_row([fac("a", 2, {})])])
    assert regions[0]["factors"][0]["severity_breakdown"] == {}


def test_factors_no_breakdown_with_a_count_of_zero_is_empty():
    regions, left = combine_top_factors([factor_row([{"factor_id": "a", "count": 0}])])
    assert left == [] and regions[0]["factors"] == [
        {"factor_id": "a", "count": 0, "severity_breakdown": {}}]


def test_factors_no_cut_is_applied():
    regions, _ = combine_top_factors([factor_row([fac(f"f{i:03}", 1) for i in range(60)])])
    assert len(regions[0]["factors"]) == 60


def test_factors_entry_keys():
    regions, _ = combine_top_factors([factor_row([])])
    assert list(regions[0]) == ["region_id", "factors", "observed_at",
                                "merged_lossy", "partial_count", "rows_left_out"]


@pytest.mark.parametrize("col,word", [
    (7, "factors:not-a-list"),
    ("7", "factors:not-a-list"),
    ("not json", "factors:not-a-list"),
    ('{"a": 1}', "factors:not-a-list"),
    (None, "factors:not-a-list"),
    ([5], "factors[]:not-an-object"),
    ([{"count": 1}], "factors[]:factor_id:missing"),
    ([{"factor_id": "", "count": 1}], "factors[]:factor_id:missing"),
    ([{"factor_id": "a", "count": True}], "factors[]:count:not-a-count"),
    ([{"factor_id": "a", "count": -2}], "factors[]:count:not-a-count"),
    ([{"factor_id": "a", "count": "1.5"}], "factors[]:count:not-a-count"),
    ([{"factor_id": "a", "count": " 3"}], "factors[]:count:not-a-count"),
    ([{"factor_id": "a"}], "factors[]:count:not-a-count"),
    ([{"factor_id": "a", "count": 1, "severity_breakdown": 3}],
     "factors[]:severity_breakdown:not-an-object"),
    ([{"factor_id": "a", "count": 1, "severity_breakdown": {"x": -1}}],
     "factors[]:severity_breakdown:not-a-count"),
])
def test_factors_bad_row_left_out_whole(col, word):
    good = factor_row([fac("a", 5)])
    # a good factor before the bad one in the same row must not be half used
    bad = factor_row(col if not isinstance(col, list) else [fac("a", 100), *col])
    regions, left = combine_top_factors([good, bad])
    assert left == [word]
    assert regions[0]["partial_count"] == 1
    assert regions[0]["factors"] == [fac("a", 5)]


def test_factors_missing_region_id_left_out():
    row = factor_row([fac("a", 1)])
    row["region_id"] = None
    assert combine_top_factors([row]) == ([], ["region_id:missing"])


# ---- wear trends ----------------------------------------------------------------
def test_wear_same_component_in_two_units_stays_two_entries():
    rows = [wear_row([comp("rotor", 100.0, 2, "h")]), wear_row([comp("rotor", 50.0, 2, "cycles")])]
    regions, _ = combine_wear_trends(rows)
    got = [(c["component_id"], c["unit"], c["mean_rul_remaining"]) for c in regions[0]["components"]]
    assert got == [("rotor", "cycles", 50.0), ("rotor", "h", 100.0)]


def test_wear_weighted_mean_worked_number():
    # (100*1 + 40*3) / 4 = 55
    rows = [wear_row([comp("rotor", 100, 1)]), wear_row([comp("rotor", "40", 3)])]
    regions, left = combine_wear_trends(rows)
    assert left == []
    c = regions[0]["components"][0]
    assert c == {"component_id": "rotor", "unit": "h", "mean_rul_remaining": 55.0,
                 "asset_count": 4}
    assert list(c) == ["component_id", "unit", "mean_rul_remaining", "asset_count"]


def test_wear_summed_count_zero_gives_a_null_mean():
    """No asset behind the component: the mean is not known. 0.0 would read
    as no life left."""
    rows = [wear_row([comp("rotor", 90, 0)]), wear_row([comp("rotor", 10, 0)])]
    regions, left = combine_wear_trends(rows)
    c = regions[0]["components"][0]
    assert left == [] and c["mean_rul_remaining"] is None and c["asset_count"] == 0


def test_wear_a_zero_count_partial_adds_nothing_to_a_known_mean():
    rows = [wear_row([comp("rotor", 90, 0)]), wear_row([comp("rotor", 10, 4)])]
    c = combine_wear_trends(rows)[0][0]["components"][0]
    assert c["mean_rul_remaining"] == 10.0 and c["asset_count"] == 4


def test_wear_no_unit_is_null_however_it_was_written_and_camel_keys_read():
    # Absent, null and empty are one thing: the rows' writer leaves an empty
    # unit out of the stored JSON.
    rows = [wear_row([{"componentId": "r", "meanRulRemaining": 4, "assetCount": 2}]),
            wear_row([{"component_id": "r", "unit": None, "mean_rul_remaining": 10,
                       "asset_count": 2}]),
            wear_row([comp("r", 13, 2, unit="")])]
    regions, left = combine_wear_trends(rows)
    assert left == []
    assert regions[0]["components"] == [
        {"component_id": "r", "unit": None, "mean_rul_remaining": 9.0, "asset_count": 6}]


def test_wear_no_unit_is_its_own_entry_and_sorts_first():
    rows = [wear_row([comp("r", 10, 1, unit="h"), comp("r", 4, 1, unit=""),
                      comp("a", 1, 1, unit="%")])]
    regions, _ = combine_wear_trends(rows)
    assert [(c["component_id"], c["unit"], c["mean_rul_remaining"])
            for c in regions[0]["components"]] == [
        ("a", "%", 1.0), ("r", None, 4.0), ("r", "h", 10.0)]


def test_wear_absent_mean_leaves_the_row_out_as_today():
    # Pins today's behaviour; it is not a statement that it is right. The
    # rows' writer leaves a number that is exactly 0 out of the stored JSON,
    # so a component whose mean is 0.0 arrives with no mean at all, and its
    # whole row is left out and counted. An open question for the project
    # owner (see the pull request).
    row = wear_row([{"component_id": "c", "unit": "h", "asset_count": 1}])
    regions, left = combine_wear_trends([row])
    assert left == ["components[]:mean_rul_remaining:not-a-finite-number"]
    assert regions[0]["components"] is None and regions[0]["rows_left_out"] == 1


def test_wear_absent_asset_count_leaves_the_row_out_as_today():
    # Pins today's behaviour; it is not a statement that it is right. The
    # same writer rule would leave an asset count of exactly 0 out of the
    # stored JSON. The aggregator writes no such component today (a
    # component is made from at least one asset), so this row is not known
    # to occur. If one did, its whole row is left out and counted.
    row = wear_row([{"component_id": "c", "unit": "h", "mean_rul_remaining": 4.0}])
    regions, left = combine_wear_trends([row])
    assert left == ["components[]:asset_count:not-a-count"]
    assert regions[0]["components"] is None and regions[0]["rows_left_out"] == 1


def test_wear_written_zero_asset_count_is_read_and_its_mean_is_null():
    # The other side of the pin above: a 0 that is written is a count, and
    # a component with no asset behind it has a mean that is not known.
    regions, left = combine_wear_trends([wear_row([comp("c", 4.0, 0)])])
    assert left == []
    assert regions[0]["components"] == [
        {"component_id": "c", "unit": "h", "mean_rul_remaining": None, "asset_count": 0}]


def test_factors_absent_count_leaves_the_row_out_as_today():
    # Pins today's behaviour; it is not a statement that it is right. The
    # same writer rule would leave a factor's count of exactly 0 out of the
    # stored JSON. The aggregator writes no such factor today (a factor is
    # made by counting its first asset), so this row is not known to occur.
    # If one did, its whole row is left out and counted.
    row = factor_row([{"factor_id": "a", "severity_breakdown": {"HIGH": 1}}])
    regions, left = combine_top_factors([row])
    assert left == ["factors[]:count:not-a-count"]
    assert regions[0]["factors"] is None and regions[0]["rows_left_out"] == 1


def test_factors_written_zero_count_is_read():
    regions, left = combine_top_factors([factor_row([fac("a", 0)])])
    assert left == []
    assert regions[0]["factors"] == [
        {"factor_id": "a", "count": 0, "severity_breakdown": {}}]


@pytest.mark.parametrize("mean,count", [
    (1e308, 10),                # the product is past the largest float
    ("1e308", "10"),
    (1.0, "9" * 400),           # the count is past the largest float
    (0, int("9" * 400)),
])
def test_wear_weighted_sum_not_finite_leaves_the_row_out(mean, count):
    good = wear_row([comp("c", 10, 2)])
    bad = wear_row([comp("c", 999, 50), comp("d", mean, count)])
    regions, left = combine_wear_trends([good, bad])
    assert left == ["components[]:weighted-sum:not-a-finite-number"]
    assert regions[0]["components"] == [
        {"component_id": "c", "unit": "h", "mean_rul_remaining": 10.0, "asset_count": 2}]
    json.dumps(regions, allow_nan=False)


def test_wear_sums_of_two_rows_past_a_float_give_a_null_mean():
    rows = [wear_row([comp("c", 1e308, 1)]), wear_row([comp("c", 1e308, 1)])]
    regions, left = combine_wear_trends(rows)
    assert left == []
    assert regions[0]["components"] == [
        {"component_id": "c", "unit": "h", "mean_rul_remaining": None, "asset_count": 2}]
    json.dumps(regions, allow_nan=False)


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
def test_wear_sums_past_a_float_give_a_null_mean_in_any_row_order(order):
    # Means of one sign: the null does not depend on the order of the rows.
    rows = [wear_row([comp("c", 1e308, 1)]), wear_row([comp("c", 1e308, 1)]),
            wear_row([comp("c", 5, 2)])]
    regions, left = combine_wear_trends([rows[i] for i in order])
    assert left == []
    assert regions[0]["components"][0]["mean_rul_remaining"] is None
    assert regions[0]["components"][0]["asset_count"] == 4


def test_wear_means_of_both_signs_near_the_largest_float_depend_on_row_order_as_today():
    # Pins today's behaviour; it is not a statement that it is right. The
    # sums are added as the rows come. With means of both signs whose size
    # is near the largest float, one order passes the bound on the way and
    # gives null, and another does not and gives a number.
    up, up2, down = (wear_row([comp("c", 1.7e308, 1)]), wear_row([comp("c", 1.7e308, 1)]),
                     wear_row([comp("c", -1.7e308, 1)]))
    first, _ = combine_wear_trends([up, up2, down])
    second, _ = combine_wear_trends([up, down, up2])
    assert first[0]["components"][0]["mean_rul_remaining"] is None
    assert second[0]["components"][0]["mean_rul_remaining"] == pytest.approx(1.7e308 / 3)


def test_wear_components_sorted_by_id_then_unit():
    regions, _ = combine_wear_trends([wear_row([
        comp("b", 1, 1, "x"), comp("a", 1, 1, "z"), comp("a", 1, 1, "y")])])
    assert [(c["component_id"], c["unit"]) for c in regions[0]["components"]] == [
        ("a", "y"), ("a", "z"), ("b", "x")]


def test_wear_entry_keys():
    regions, _ = combine_wear_trends([wear_row([])])
    assert list(regions[0]) == ["region_id", "components", "observed_at",
                                "merged_lossy", "partial_count", "rows_left_out"]


@pytest.mark.parametrize("col,word", [
    (7, "components:not-a-list"),
    ("nope", "components:not-a-list"),
    ([5], "components[]:not-an-object"),
    ([{"unit": "h", "mean_rul_remaining": 1, "asset_count": 1}],
     "components[]:component_id:missing"),
    ([comp("c", "nan", 1)], "components[]:mean_rul_remaining:not-a-finite-number"),
    ([comp("c", "inf", 1)], "components[]:mean_rul_remaining:not-a-finite-number"),
    ([comp("c", float("inf"), 1)], "components[]:mean_rul_remaining:not-a-finite-number"),
    ([comp("c", float("nan"), 1)], "components[]:mean_rul_remaining:not-a-finite-number"),
    ([comp("c", True, 1)], "components[]:mean_rul_remaining:not-a-finite-number"),
    ([comp("c", "abc", 1)], "components[]:mean_rul_remaining:not-a-finite-number"),
    ([comp("c", 1, True)], "components[]:asset_count:not-a-count"),
    ([comp("c", 1, -1)], "components[]:asset_count:not-a-count"),
    ([comp("c", 1, "1.5")], "components[]:asset_count:not-a-count"),
    ([comp("c", 1, " 3")], "components[]:asset_count:not-a-count"),
    ([{"component_id": "c", "unit": 5, "mean_rul_remaining": 1, "asset_count": 1}],
     "components[]:unit:not-text"),
])
def test_wear_bad_row_left_out_whole(col, word):
    good = wear_row([comp("c", 10, 2)])
    bad = wear_row(col if not isinstance(col, list) else [comp("c", 999, 50), *col])
    regions, left = combine_wear_trends([good, bad])
    assert left == [word]
    assert regions[0]["partial_count"] == 1
    assert regions[0]["components"] == [
        {"component_id": "c", "unit": "h", "mean_rul_remaining": 10.0, "asset_count": 2}]


# ---- merged_lossy ----------------------------------------------------------------
@pytest.mark.parametrize("keys,expected", [
    (["k1", "k2"], False),
    (["k1", None], True),
    ([None, None], True),
    ([None], False),
    (["k1"], False),
])
def test_merged_lossy(keys, expected):
    frows = [factor_row([fac("a", 1)], key=k) for k in keys]
    wrows = [wear_row([comp("c", 1, 1)], key=k) for k in keys]
    # fleet counts too: a keyless row is not known to be disjoint from the rest
    assert combine_fleet([fleet_row(key=k) for k in keys])[0][0]["merged_lossy"] is expected
    assert combine_top_factors(frows)[0][0]["merged_lossy"] is expected
    assert combine_wear_trends(wrows)[0][0]["merged_lossy"] is expected


def test_merged_lossy_counts_only_rows_read_whole():
    rows = [factor_row([fac("a", 1)], key="k1"),
            factor_row("bad", key=None)]
    regions, left = combine_top_factors(rows)
    assert left and regions[0]["merged_lossy"] is False
    assert regions[0]["rows_left_out"] == 1


def test_merged_lossy_is_per_region():
    rows = [factor_row([fac("a", 1)], region="r1", key=None),
            factor_row([fac("a", 1)], region="r2", key="k"),
            factor_row([fac("a", 1)], region="r2", key="k")]
    regions, _ = combine_top_factors(rows)
    assert [(r["region_id"], r["merged_lossy"]) for r in regions] == [("r1", False), ("r2", False)]


# ---- the label key never leaves, input never changes --------------------------------
def _walk(x):
    if isinstance(x, dict):
        for k, v in x.items():
            yield k
            yield from _walk(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _walk(v)
    else:
        yield x


def _cases():
    return [
        (combine_fleet, [fleet_row(key="lk2:SECRETKEY1"), fleet_row(key=None)]),
        (combine_top_factors, [factor_row([fac("a", 1)], key="lk2:SECRETKEY1"),
                               factor_row([fac("a", 1)], key=None)]),
        (combine_wear_trends, [wear_row([comp("c", 1, 1)], key="lk2:SECRETKEY1"),
                               wear_row([comp("c", 1, 1)], key=None)]),
    ]


@pytest.mark.parametrize("fn,rows", _cases())
def test_label_key_appears_nowhere_in_the_output(fn, rows):
    regions, left = fn(rows)
    leaves = list(_walk(regions)) + list(_walk(left))
    assert "label_key" not in leaves and "releasability_class" not in leaves
    assert not any(isinstance(v, str) and "SECRETKEY1" in v for v in leaves)


@pytest.mark.parametrize("fn,rows", _cases())
def test_input_is_not_changed(fn, rows):
    rows.append(fleet_row(nominal=-1) if fn is combine_fleet else {"region_id": None})
    before = copy.deepcopy(rows)
    fn(rows)
    assert rows == before


def test_input_not_changed_when_json_string_column_is_parsed():
    rows = [factor_row(json.dumps([{"factor_id": "a", "count": 1}]))]
    before = copy.deepcopy(rows)
    combine_top_factors(rows)
    assert rows == before
