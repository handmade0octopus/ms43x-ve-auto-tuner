"""Wideband + stock lambda sensors: each sensor where it can be trusted.

For any sample:  needed VE / used VE = lambda measured / lambda target * (1 + trim)

Closed loop: the ECU holds lambda 1 with the stock (switching) sensors, which are
very accurate exactly there, so the trim alone is the VE error. The wideband is not
needed for these samples; it is checked against the stock sensors with them.
Open loop: the controller is not correcting, so the wideband does the measuring.
Its offset, as seen in closed loop, is only ever corrected towards more fuel, and a
negative trim is not used to take fuel away.
"""
import numpy as np

from . import trims
from .samples import shift_earlier

SETTLE_S = 0.5           # open loop this long before a reading counts
CUT_RECOVERY_S = 1.5     # ignored after a fuel cut
FROZEN_SPAN = 0.2        # % - STFT not moving within SETTLE_S: nobody is correcting
MAX_MAP_SPAN = 10.0      # kPa within SETTLE_S, else tip-in / tip-out enrichment
WB_CHECK_S = 10.0        # closed-loop seconds needed to judge the wideband
WB_WARN = 0.03           # offset from the stock sensors worth a warning
WB_REJECT = 0.08         # offset at which open-loop readings are not used
BANK_APART = 0.02        # normal difference between the banks
MAX_BOOST = 0.07         # most fuel added to open loop for the other bank
HIGH_LEAN = 3.0          # %, most fuel removed at high load per pass
CONFLICT = 0.07          # closed and open loop disagreeing in one cell
OPEN_CELL_S = 0.5        # seconds of data a cell fed by open loop needs
LEAN_LAMBDA = 0.94       # leaner than this at high load is reported

CLOSED, OPEN = 1, 2
OPEN_REASONS = ('open loop: engine not warm', 'open loop: fuel cut or just after',
                'open loop: misfire', 'open loop: STFT at its limit',
                'open loop: just entered or left', 'open loop: load changing')
REJECTED = 'wideband does not agree with the stock sensors'
# the first part are the codes of trims.condition
REASONS = trims.REASONS + OPEN_REASONS


def _count(cond, start):
    """Number of True values in cond[start[i]:i + 1] for every i."""
    total = np.concatenate(([0], np.cumsum(cond)))
    return total[np.arange(1, len(cond) + 1)] - total[start]


def open_loop(sig, t, delay_s, clt_min, inj_min, banks, seen=()):
    """(code, trim in %) per sample of ONE log. Code -1: the loop is not open,
    0: usable for the wideband, otherwise an index into REASONS.
    banks: the controlled banks; seen: those the wideband measures (their trims count)."""
    n = len(t)

    def get(key):
        v = sig.get(key)
        return None if v is None or not np.isfinite(v).any() else np.asarray(v, dtype=np.float64)

    def required(key):
        v = get(key)
        return np.full(n, np.nan) if v is None else v

    def flag(key):
        v = get(key)
        return np.zeros(n, dtype=bool) if v is None else np.nan_to_num(v) > 0.5

    start, covered = trims._windows(t, SETTLE_S)
    frozen = covered.copy()
    limit = np.zeros(n, dtype=bool)
    parts = {}
    for b in banks:
        stft = required('stft' + b)
        with np.errstate(invalid='ignore'):
            frozen &= trims._span(stft, start) < FROZEN_SPAN
        limit |= np.abs(np.nan_to_num(stft)) >= trims.STFT_LIMIT
        # only what adds fuel: whether the ECU applies a trim in open loop is not
        # logged, and ignoring a negative one can only leave the engine richer
        part = np.maximum(np.nan_to_num(stft), 0) + np.maximum(np.nan_to_num(required('ltft' + b)), 0)
        add, inj = get('ltftadd' + b), get('inj2') if b == '2' else get('inj1')
        inj = get('inj1') if inj is None else inj
        if add is not None and inj is not None:
            with np.errstate(invalid='ignore', divide='ignore'):
                part = part + np.where(inj > 0.5, np.maximum(np.nan_to_num(100.0 * add / inj), 0), 0.0)
        parts[b] = part
    trim = np.mean([parts[b] for b in ([b for b in seen if b in parts] or banks)], axis=0)

    lam_on = np.zeros(n, dtype=bool)
    for b in banks:
        lam_on |= flag('lambda' + b)
    is_open = frozen & ~lam_on

    cut = flag('fuelcut')
    with np.errstate(invalid='ignore'):
        for key in ('inj1', 'inj2'):
            if get(key) is not None:
                cut |= get(key) < inj_min
        cold = ~(required('clt') >= max(clt_min, trims.MIN_CLT)) | flag('warmup') | flag('catheat')

    code = np.where(is_open, 0, -1).astype(np.int8)

    def mark(cond, reason):
        code[(code == 0) & cond] = REASONS.index('open loop: ' + reason)

    mark(cold, 'engine not warm')
    cut_start, _ = trims._windows(t, CUT_RECOVERY_S)
    mark(_count(cut, cut_start) > 0, 'fuel cut or just after')
    mark(flag('misfire'), 'misfire')
    mark(limit, 'STFT at its limit')
    # open for the whole settle time, and still open when the reading arrives
    later = shift_earlier((is_open & ~cut).astype(float), t, delay_s)
    with np.errstate(invalid='ignore'):
        mark((_count(~is_open, start) > 0) | ~(later >= 0.999), 'just entered or left')
        mark(~(trims._span(required('mapkpa'), start) <= MAX_MAP_SPAN), 'load changing')
    return code, trim


def classify(closed_code, open_code):
    """(kind, reason code) from the closed-loop and the open-loop judgement."""
    kind = np.where(closed_code == 0, CLOSED, np.where(open_code == 0, OPEN, 0)).astype(np.int8)
    code = np.where(kind > 0, 0, np.where(open_code > 0, open_code, closed_code)).astype(np.int8)
    return kind, code


def leanest(readings, fallback, low, high):
    """The leanest plausible reading of the wideband channels, per sample."""
    stack = np.vstack(readings)
    with np.errstate(invalid='ignore'):
        ok = np.isfinite(stack) & (stack >= low) & (stack <= high)
    return np.where(ok.any(axis=0), np.where(ok, stack, -np.inf).max(axis=0), fallback)


def time_step(t):
    step = np.diff(t) if t is not None else np.zeros(0)
    step = step[(step > 0) & (step < 2.0)]
    return float(np.median(step)) if step.size else 0.0


def wideband_offset(samples, mask, params):
    """Median lambda the wideband shows while the stock sensors hold lambda 1,
    or None when the logs do not have enough steady closed loop."""
    stoich = params.get('stoich') or 14.7
    seen = samples['wb_check'][mask & (samples['kind'] == CLOSED)]
    with np.errstate(invalid='ignore'):
        seen = seen[np.isfinite(seen) & (seen >= params['afr_min']) & (seen <= params['afr_max'])]
    if len(seen) * time_step(samples.get('time')) < WB_CHECK_S:
        return None
    return float(np.median(seen) / stoich)


def correction(samples, mask, params, offset):
    """(correction factor, remaining error, facts) of the kept samples."""
    stoich = params.get('stoich') or 14.7
    kind = samples['kind'][mask]
    closed, opened = kind == CLOSED, kind == OPEN
    banks = [np.nan_to_num(samples[k][mask]) / 100.0 for k in ('trim1', 'trim2')]
    trim = np.nan_to_num(samples['trim'][mask]) / 100.0
    corr = np.ones(len(kind))
    corr[closed] = 1.0 + (banks[0][closed] + banks[1][closed]) / 2.0

    # the other bank, when the wideband does not see it
    boost = 1.0
    sees = params.get('wb_sees')            # '1', '2', 'both' or None (unknown)
    if closed.any() and sees != 'both':
        means = [float(b[closed].mean()) for b in banks]
        if abs(means[0] - means[1]) > BANK_APART:
            own = means[int(sees) - 1] if sees in ('1', '2') else sum(means) / 2.0
            boost = min(max(1.0, (1.0 + max(means)) / (1.0 + own)), 1.0 + MAX_BOOST)

    lam = samples['afr'][mask][opened] / stoich
    if offset is not None:
        lam = lam / min(offset, 1.0)        # reads rich: the engine is leaner than shown
    target = samples['target'][mask][opened] / stoich
    corr[opened] = lam / target * (1.0 + trim[opened]) * boost

    kpa = samples['mapkpa'][mask][opened]
    dt = time_step(samples.get('time'))
    facts = {
        'closed_s': float(closed.sum() * dt), 'open_s': float(opened.sum() * dt),
        'open_n': int(opened.sum()), 'boost': float(boost),
        'lean_high': int(((kpa >= params.get('lean_kpa', 85.0)) & (lam > LEAN_LAMBDA)).sum()),
    }
    return corr, corr - 1.0, facts
