"""Per-sample signal conditioning: time base, lambda detection, sensor delay, banks.

Everything here works on plain numpy arrays of ONE log at a time, so nothing
can leak across the boundary between two recordings.
"""
import re

import numpy as np

# a pause longer than this (or time running backwards) starts a new segment;
# delay shifting and slew rates never look across it
MAX_GAP_S = 2.0

LAMBDA_MAX_MEDIAN = 2.5      # AFR never sits this low, lambda never this high


def time_to_seconds(values, name='', unit=''):
    """Normalise a timestamp column to seconds.

    The column name / units row decides when it is explicit ("Timestamp (ms)",
    "Seconds"); otherwise the median step does: loggers sample many times per
    second, so a typical step above 2 can only be milliseconds."""
    t = np.asarray(values, dtype=np.float64)
    words = set(re.sub(r'[^a-z]+', ' ', f'{name} {unit}'.lower()).split())
    if words & {'ms', 'msec', 'millis', 'milliseconds'}:
        return t / 1000.0
    if words & {'s', 'sec', 'secs', 'seconds'}:
        return t
    d = np.diff(t)
    d = d[np.isfinite(d) & (d > 0)]
    if len(d) and np.median(d) > 2.0:
        return t / 1000.0
    return t


def looks_like_lambda(values):
    """True / False when the channel is clearly lambda / AFR, None if unknown."""
    v = np.asarray(values, dtype=np.float64)
    v = v[np.isfinite(v) & (v > 0.3)]
    if not len(v):
        return None
    return bool(np.median(v) < LAMBDA_MAX_MEDIAN)


def segments(t):
    """Integer segment id per sample; changes at gaps and backward jumps."""
    dt = np.diff(t, prepend=t[:1])
    with np.errstate(invalid='ignore'):
        brk = ~np.isfinite(dt) | (dt < 0) | (dt > MAX_GAP_S)
    return np.cumsum(brk)


def shift_earlier(values, t, delay_s):
    """Value the sensor will show ``delay_s`` later, for every sample.

    Exhaust gas needs time to reach the wideband and the sensor needs time to
    respond, so the reading belonging to the fuel injected at t is recorded at
    t + delay. Returns NaN where the log ends (or pauses) before that."""
    v = np.asarray(values, dtype=np.float64)
    if delay_s <= 0 or len(v) < 2:
        return v.copy()
    out = np.full(len(v), np.nan)
    seg = segments(t)
    for s in np.unique(seg):
        idx = np.flatnonzero((seg == s) & np.isfinite(t))
        if len(idx) < 2:
            continue
        ts, vs = t[idx], v[idx]
        keep = np.concatenate(([True], np.diff(ts) > 0))     # interp needs increasing x
        if keep.sum() < 2:
            continue
        # the microsecond absorbs rounding at the very last sample
        out[idx] = np.interp(ts + delay_s - 1e-6, ts[keep], vs[keep], left=np.nan, right=np.nan)
    return out


def slew(values, t):
    """|d value / dt| per second; 0 at the first sample of every segment."""
    v = np.asarray(values, dtype=np.float64)
    out = np.zeros(len(v))
    if len(v) < 2:
        return out
    seg = segments(t)
    dt = np.diff(t)
    with np.errstate(invalid='ignore', divide='ignore'):
        rate = np.abs(np.diff(v)) / dt
    ok = np.isfinite(rate) & (dt > 1e-4) & (seg[1:] == seg[:-1])
    out[1:][ok] = rate[ok]
    return out


def combine_banks(afrs, trims, afr_min, afr_max):
    """Merge the selected banks into one (afr, trim) pair per sample.

    afrs / trims: equally long lists; an entry may be None (not logged).
    A bank whose reading is outside the plausible window is left out for that
    sample - averaging a railed or cold sensor with a healthy one would give a
    believable but wrong mixture. Where every bank is implausible, the raw
    reading is passed on so the caller can count the rejection."""
    have = [(a, tr) for a, tr in zip(afrs, trims) if a is not None]
    known = [np.nan_to_num(tr) for tr in trims if tr is not None]
    mean_trim = np.mean(np.vstack(known), axis=0) if known else None
    if not have:
        return None, mean_trim

    stack = np.vstack([a for a, _ in have])
    with np.errstate(invalid='ignore'):
        ok = np.isfinite(stack) & (stack >= afr_min) & (stack <= afr_max)
    n_ok = ok.sum(axis=0)
    afr = np.where(ok, stack, 0.0).sum(axis=0) / np.maximum(n_ok, 1)
    bad = n_ok == 0
    if bad.any():
        raw = np.full(stack.shape[1], np.nan)
        for row in stack[::-1]:
            raw = np.where(np.isfinite(row), row, raw)
        afr = np.where(bad, raw, afr)

    if mean_trim is None:
        return afr, None
    # the trim has to describe the same bank(s) as the reading it corrects
    tstack = np.vstack([np.nan_to_num(tr) if tr is not None else mean_trim for _, tr in have])
    trim = np.where(ok, tstack, 0.0).sum(axis=0) / np.maximum(n_ok, 1)
    return afr, np.where(bad, mean_trim, trim)


def in_cell_scatter(corr, cells):
    """RMS deviation of the correction from the mean of its own map cell.

    The right sensor delay is the one that makes samples of the same operating
    point agree with each other best."""
    if len(corr) == 0:
        return float('nan')
    _, inv = np.unique(cells, return_inverse=True)
    n = np.bincount(inv)
    mean = np.bincount(inv, corr) / n
    return float(np.sqrt(np.mean((corr - mean[inv]) ** 2)))
