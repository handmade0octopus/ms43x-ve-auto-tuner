"""Calibration from the stock lambda sensors (closed loop only).

The ECU's own controller is the measuring instrument: in steady closed-loop
operation STFT + LTFT is what it has to add to reach lambda 1, so it is the
error of the VE cell. Every situation where that is not true is left out.

Everything here works on the arrays of ONE log.
"""
import numpy as np

from .samples import segments

ACTIVE_S = 1.5           # STFT must move within this time, or the loop is open
MIN_ACTIVE_SPAN = 0.7    # % (one logged step is 0.39 %)
RECOVERY_S = 2.0         # undisturbed closed loop needed before a sample counts
DWELL_S = 1.5            # the operating point has to be steady this long
MAX_RPM_SPAN = 300.0
MAX_MAP_SPAN = 6.0       # kPa
MAX_TABLE_SPAN = 0.5     # VANOS blend between two VE tables
STFT_LIMIT = 24.0        # % - a controller at its stop measures nothing
MIN_CLT = 75.0           # °C, whatever the general filter is set to


def required_channels(banks):
    """What the analysis needs besides RPM, MAP and the VE table."""
    return [k + b for k in ('stft', 'ltft') for b in banks] + ['time', 'clt']


REASONS = ('', 'trim values missing', 'engine not warm', 'fuel cut', 'full load / enrichment',
           'misfire', 'lambda control off', 'STFT frozen (open loop)', 'STFT at its limit',
           'settling after an interruption', 'operating point not steady')


def _windows(t, width):
    """For every sample: first index of the window [t - width, t] inside its own
    segment, and whether the log covers that whole window."""
    if not len(t):
        return np.zeros(0, dtype=int), np.zeros(0, dtype=bool)
    brk = np.diff(segments(t), prepend=0) != 0
    # one rising clock for the whole log, with segments too far apart to share a window
    clock = np.cumsum(np.where(brk, 10.0 + width, np.diff(t, prepend=t[:1])))
    first = np.maximum.accumulate(np.where(brk, np.arange(len(t)), 0))
    return (np.searchsorted(clock, clock - width - 1e-6, side='left'),
            clock - clock[first] >= width - 1e-6)


def _span(v, start):
    """max - min of v[start[i]:i + 1] for every i; NaN if a value in there is missing.

    Two overlapping blocks of a power-of-two length cover any window, so a large log
    costs a few array operations instead of a Python loop over its rows."""
    out = np.empty(len(v))
    if not len(v):
        return out
    end = np.arange(len(v))
    length = end - start + 1
    lo = hi = np.asarray(v, dtype=np.float64)      # min / max of the block starting there
    size = 1
    while size <= length.max():
        sel = (length >= size) & (length < 2 * size)
        a, b = start[sel], end[sel] - size + 1
        out[sel] = np.maximum(hi[a], hi[b]) - np.minimum(lo[a], lo[b])
        hi = np.concatenate((np.maximum(hi[:-size], hi[size:]), hi[-size:]))
        lo = np.concatenate((np.minimum(lo[:-size], lo[size:]), lo[-size:]))
        size *= 2
    return out


def moves(stft):
    """False for the STFT of a bank without a sensor: the ECU logs a constant then."""
    v = np.asarray(stft, dtype=np.float64)
    v = v[np.isfinite(v)]
    return bool(len(v) and np.ptp(v) >= MIN_ACTIVE_SPAN)


def condition(sig, t, clt_min, inj_min, stoich, banks=('1', '2')):
    """([total trim in % of every bank in ``banks``], reason code) per sample.

    sig: channel name -> array or None. Code 0 means usable, otherwise it is an
    index into REASONS. STFT and LTFT of these banks and t (seconds) are required."""
    n = len(t)
    code = np.zeros(n, dtype=np.int8)

    def get(key):
        v = sig.get(key)
        return None if v is None or not np.isfinite(v).any() else np.asarray(v, dtype=np.float64)

    def required(key):
        v = get(key)
        return np.full(n, np.nan) if v is None else v

    def flag(key):
        v = get(key)
        return np.zeros(n, dtype=bool) if v is None else np.nan_to_num(v) > 0.5

    def mark(cond, reason):
        code[(code == 0) & cond] = REASONS.index(reason)

    inj1 = get('inj1')
    totals, stfts, injs = [], [], []
    for b in banks:
        stft = required('stft' + b)
        total = stft + required('ltft' + b)
        add, inj = get('ltftadd' + b), get('inj2') if b == '2' else inj1
        inj = inj1 if inj is None else inj
        injs.append(inj)
        if add is not None and inj is not None:
            # the additive adaptation is a time on top of the pulse (matters at idle)
            with np.errstate(invalid='ignore', divide='ignore'):
                total = total + np.where(inj > 0.5, np.nan_to_num(100.0 * add / inj), 0.0)
        totals.append(total)
        stfts.append(stft)

    mark(~np.isfinite(totals).all(axis=0), 'trim values missing')
    with np.errstate(invalid='ignore'):
        warm = required('clt') >= max(clt_min, MIN_CLT)
        mark(~warm | flag('warmup') | flag('catheat'), 'engine not warm')
        cut = flag('fuelcut')
        for inj in injs:
            if inj is not None:
                cut = cut | (inj < inj_min)
        mark(cut, 'fuel cut')
        full = flag('fullload')
        if get('target') is not None:
            full = full | (get('target') < 0.98 * stoich)
        mark(full, 'full load / enrichment')
    mark(flag('misfire'), 'misfire')
    for b in banks:
        v = get('lambda' + b)
        if v is not None:
            mark(~(np.nan_to_num(v) > 0.5), 'lambda control off')

    start, covered = _windows(t, ACTIVE_S)
    for stft in stfts:
        mark(covered & ~(_span(stft, start) >= MIN_ACTIVE_SPAN), 'STFT frozen (open loop)')
    for stft in stfts:
        mark(np.abs(np.nan_to_num(stft)) >= STFT_LIMIT, 'STFT at its limit')

    start, covered = _windows(t, RECOVERY_S)
    count = np.concatenate(([0], np.cumsum(code != 0)))
    recent = count[np.arange(1, n + 1)] - count[start] > 0
    mark(~covered | recent, 'settling after an interruption')

    start, covered = _windows(t, DWELL_S)
    steady = covered
    for key, limit in (('rpm', MAX_RPM_SPAN), ('mapkpa', MAX_MAP_SPAN), ('avt', MAX_TABLE_SPAN)):
        steady = steady & (_span(required(key), start) <= limit)
    mark(~steady, 'operating point not steady')
    return totals, code
