"""Calibration from the two stock lambda sensors (closed loop only).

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

# what the analysis needs besides RPM, MAP and the VE table
REQUIRED = ('stft1', 'stft2', 'ltft1', 'ltft2', 'time', 'clt')

REASONS = ('', 'trim values missing', 'engine not warm', 'fuel cut', 'full load / enrichment',
           'misfire', 'lambda control off', 'STFT frozen (open loop)', 'STFT at its limit',
           'settling after an interruption', 'operating point not steady')


def _windows(t, width):
    """For every sample: first index of the window [t - width, t] inside its own
    segment, and whether the log covers that whole window."""
    start = np.arange(len(t))
    full = np.zeros(len(t), dtype=bool)
    seg = segments(t)
    for s in np.unique(seg):
        idx = np.flatnonzero(seg == s)
        ts = t[idx]
        if not np.isfinite(ts).all():
            continue
        start[idx] = idx[0] + np.searchsorted(ts, ts - width - 1e-6, side='left')
        full[idx] = ts - ts[0] >= width - 1e-6
    return start, full


def _span(v, start):
    return np.fromiter((np.ptp(v[a:i + 1]) for i, a in enumerate(start)),
                       dtype=np.float64, count=len(start))


def condition(sig, t, clt_min, inj_min, stoich):
    """(total trim bank 1, total trim bank 2, reason code) per sample, in %.

    sig: channel name -> array or None. Code 0 means usable, otherwise it is an
    index into REASONS. stft1/2, ltft1/2 and t (seconds) are required."""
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
    totals, stfts = [], []
    for b in '12':
        stft = required('stft' + b)
        total = stft + required('ltft' + b)
        add, inj = get('ltftadd' + b), get('inj2') if b == '2' else inj1
        inj = inj1 if inj is None else inj
        if add is not None and inj is not None:
            # the additive adaptation is a time on top of the pulse (matters at idle)
            with np.errstate(invalid='ignore', divide='ignore'):
                total = total + np.where(inj > 0.5, np.nan_to_num(100.0 * add / inj), 0.0)
        totals.append(total)
        stfts.append(stft)

    mark(~np.isfinite(totals[0]) | ~np.isfinite(totals[1]), 'trim values missing')
    with np.errstate(invalid='ignore'):
        warm = required('clt') >= max(clt_min, MIN_CLT)
        mark(~warm | flag('warmup') | flag('catheat'), 'engine not warm')
        cut = flag('fuelcut')
        for inj in (inj1, get('inj2')):
            if inj is not None:
                cut = cut | (inj < inj_min)
        mark(cut, 'fuel cut')
        full = flag('fullload')
        if get('target') is not None:
            full = full | (get('target') < 0.98 * stoich)
        mark(full, 'full load / enrichment')
    mark(flag('misfire'), 'misfire')
    for key in ('lambda1', 'lambda2'):
        v = get(key)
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
    return totals[0], totals[1], code
