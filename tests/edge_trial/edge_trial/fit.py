"""Least squares and a window median, standard library only."""


def linear_fit(xs, ys):
    """slope, intercept, r2 and n. Raises ValueError for fewer than two points or all-equal x."""
    n = len(xs)
    if n != len(ys):
        raise ValueError("xs and ys differ in length")
    if n < 2:
        raise ValueError("a fit needs at least two points")
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        raise ValueError("all x values are equal; no slope")
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    r2 = 1.0 if ss_tot == 0 else 1.0 - ss_res / ss_tot
    return {"slope": slope, "intercept": intercept, "r2": r2, "n": n}


def median(values):
    v = sorted(values)
    if not v:
        raise ValueError("median of nothing")
    m = len(v) // 2
    return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2.0


def window_median(samples, window_s, end=None):
    """samples: [(t, value)]. Median of the values with t in (end - window_s, end]; end defaults to the last t."""
    if not samples:
        raise ValueError("no samples")
    end = samples[-1][0] if end is None else end
    vals = [v for t, v in samples if end - window_s < t <= end and v is not None]
    return median(vals)
