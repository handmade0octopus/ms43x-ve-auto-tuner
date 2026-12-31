"""The 3D-histogram VE tuner.

Accumulates log evidence into a weighted 3D histogram over
(VE table / VANOS blend) x (MAP kPa) x (RPM), then derives per-cell
correction factors and new VE values.

Correction modes:
  'afr'      corr = AFR / AFR target                      (wideband only)
  'afr+trim' corr = (AFR / AFR target) * (1 + trim%/100)
             (the wideband reads the mixture AFTER the trims were applied, so
             the trim is the part of the VE error the ECU already hides and
             AFR/target is the part that is still left; a neutral trim
             contributes a factor of 1). With 'kind' in the samples
             (core/hybrid.py) closed loop is taken from the stock sensors and
             open loop from the wideband.
  'trim'     corr = 1 + trim%/100                          (lambda disabled,
             classic trim-based tuning; no AFR/target needed). core/trims.py
             can restrict it to steady closed-loop samples ('trim_code').
"""
import hashlib

import numpy as np

from . import hybrid
from .samples import slew
from .hybrid import REASONS

# Absolute manifold pressure of a running engine. Wider than any real log: it is there
# to catch a wrong unit or a voltage channel (100 kPa read as mbar is 10), not to judge
# samples.
MAP_KPA = (10.5, 450.0)
# The ECU numbers its VE tables from 1 (ip_nr_ip_ve__vo); allow for rounding only.
TABLE_TOLERANCE = 0.05
# A neighbour cell counts fully in the smoothing from this many samples on.
SMOOTH_FULL = 50.0


# Trims-only calibration: no wideband confirms the result, so it is limited further.
# Defaults of the settings:
MAX_LEAN = 5.0           # %, most fuel removed from a cell per pass
LEAN_KPA = 85.0          # cells from here up are never leaned
BANK_SPLIT = 7.0         # %, banks disagreeing more: the cell is left alone
# fixed:
BANK_TOLERANCE = 0.02    # normal difference between the banks
MAX_SPREAD = 0.08        # steady samples disagreeing more: the cell is left alone
MIN_CELL_S = 1.0         # seconds of steady data a cell needs


class Tuner:
    def __init__(self):
        self.tables = []          # list[TableDef]
        self.rpm_ax = None        # np.ndarray breakpoints
        self.map_ax = None
        self.big = False
        self.orig = []            # list[np.ndarray] scaled values
        self.orig_raw = []        # list[np.ndarray] int
        self.W = None             # (nt, r, c) effective sample weight  <- 3D histogram
        self.C = None             # weighted correction factor sums
        self.E = None             # weighted afr-error sums (no trim)
        self.C1 = self.C2 = self.Csq = None   # closed loop: per bank sums
        self.Wc = self.Wo = self.Co = None    # hybrid: closed / open loop evidence
        self.hit = None           # list[np.ndarray] cells apply() may change
        self.new = None           # list[np.ndarray] scaled new values
        self.new_raw = []
        self.stats = {}
        self.table_stats = []
        self.stored = None        # binning of the last analysis (parameter views)
        self.nt = 0
        self.reverted = False     # the original tables were put back by the user

    # ---- binary ----
    def read_tables(self, bindata, tables, xaxis, yaxis):
        for ax, what in ((xaxis, 'RPM'), (yaxis, 'MAP')):
            if ax.addr is None or ax.n < 2:
                raise ValueError(f'the definition has no {what} axis stored in the binary')
            if ax.addr < 0 or ax.addr + 2 * ax.n > len(bindata):
                raise ValueError(f'the {what} axis lies outside the binary')
        endians = []
        for cand in (False, True):
            dt = np.dtype(('>' if cand else '<') + 'u2')
            vals = np.frombuffer(bindata[xaxis.addr:xaxis.addr + 2 * xaxis.n],
                                 dtype=dt).astype(np.float64)
            if np.all(np.diff(vals) > 0) and vals.max() <= 10000.5:
                endians.append(cand)
        if not endians:
            raise ValueError('no valid RPM axis at the address given by the definition - '
                             'XDF and binary do not belong together')
        self.big = endians[0]
        self.tables = tables

        dt = np.dtype(('>' if self.big else '<') + 'u2')
        self.rpm_ax = np.frombuffer(bindata[xaxis.addr:xaxis.addr + 2 * xaxis.n],
                                    dtype=dt).astype(np.float64) * xaxis.scale
        self.map_ax = np.frombuffer(bindata[yaxis.addr:yaxis.addr + 2 * yaxis.n],
                                    dtype=dt).astype(np.float64) * yaxis.scale
        if not np.all(np.diff(self.map_ax) > 0):
            raise ValueError('the MAP axis is not ascending - '
                             'XDF and binary do not belong together')
        self.orig_raw = []
        self.orig = []
        for td in tables:
            raw = np.frombuffer(bindata[td.addr:td.addr + td.nbytes], dtype=dt).astype(np.int64)
            self.orig_raw.append(raw.reshape(td.rows, td.cols).copy())
            self.orig.append(raw.reshape(td.rows, td.cols).astype(np.float64) * td.scale)
        self.nt = len(tables)

    def raw_bounds(self, td):
        lo = 0 if td.vmin is None else int(np.ceil(td.vmin / td.scale))
        hi = 65535 if td.vmax is None else int(np.floor(td.vmax / td.scale))
        return max(0, lo), min(65535, hi)

    # ---- analysis: build the 3D histogram ----
    def filter_samples(self, samples, params):
        """Boolean mask of the usable samples + {reason: rejected count}."""
        rpm = samples['rpm']; mp = samples['mapkpa']; avt = samples['avt']
        afr = samples.get('afr'); tgt = samples.get('target')
        mode = params.get('corr_mode', 'afr')
        use_afr = mode in ('afr', 'afr+trim')
        kind = samples.get('kind') if mode == 'afr+trim' else None

        reasons = {}
        mask = np.isfinite(rpm) & np.isfinite(mp) & np.isfinite(avt)
        if use_afr and kind is None:
            mask &= np.isfinite(afr) & np.isfinite(tgt)
        reasons['missing values'] = int((~mask).sum())
        with np.errstate(invalid='ignore'):
            m2 = mask & (rpm >= params['rpm_min']) & (rpm <= params['rpm_max'])
        reasons['RPM out of range'] = int((mask & ~m2).sum()); mask = m2
        with np.errstate(invalid='ignore'):
            m2 = mask & (mp >= MAP_KPA[0]) & (mp <= MAP_KPA[1])
            reasons['MAP implausible'] = int((mask & ~m2).sum()); mask = m2
            m2 = mask & (avt >= 1 - TABLE_TOLERANCE) & (avt <= self.nt + TABLE_TOLERANCE)
        reasons['VE table out of range'] = int((mask & ~m2).sum()); mask = m2
        if use_afr:
            # with the hybrid, closed-loop samples do not need the wideband
            unused = np.zeros(len(rpm), dtype=bool) if kind is None else kind != hybrid.OPEN
            with np.errstate(invalid='ignore'):
                m2 = mask & (unused | ((afr >= params['afr_min']) & (afr <= params['afr_max'])))
                reasons['AFR implausible'] = int((mask & ~m2).sum()); mask = m2
                # 0.61 ... 1.23 lambda (9 ... 18 AFR on gasoline), scaled so that
                # ethanol blends are judged by the same standard
                st = params.get('stoich') or 14.7
                m2 = mask & (unused | ((tgt >= 0.61 * st) & (tgt <= 1.23 * st)))
            reasons['target implausible'] = int((mask & ~m2).sum()); mask = m2
        code = samples.get('trim_code')
        if (mode == 'trim' or kind is not None) and code is not None:
            for k in range(1, len(REASONS)):
                m2 = mask & (code != k)
                reasons[REASONS[k]] = int((mask & ~m2).sum()); mask = m2
        for rule in params.get('rules', []):
            vals = rule.get('vals')
            if vals is None or len(vals) != len(rpm):
                continue
            v = float(rule['value'])
            op = rule['op']
            with np.errstate(invalid='ignore'):
                if op == '<':
                    ok = vals < v
                elif op == '<=':
                    ok = vals <= v
                elif op == '>':
                    ok = vals > v
                elif op == '>=':
                    ok = vals >= v
                elif op == '==':
                    ok = vals == v
                elif op == '!=':
                    ok = vals != v
                else:
                    continue
            ok = ok & np.isfinite(vals)     # NaN never passes a rule
            m2 = mask & ok
            reasons[f"rule {rule['name']} {op} {v:g}"] = int((mask & ~m2).sum())
            mask = m2
        if params.get('use_clt') and samples.get('clt') is not None:
            clt = samples['clt']
            m2 = mask & np.where(np.isfinite(clt), clt >= params['clt_min'], True)
            reasons['engine cold'] = int((mask & ~m2).sum()); mask = m2
        if params.get('use_dfco') and samples.get('inj') is not None:
            inj = samples['inj']
            with np.errstate(invalid='ignore'):
                m2 = mask & ~(np.isfinite(inj) & (inj < params['inj_min']))
            reasons['fuel cut'] = reasons.get('fuel cut', 0) + int((mask & ~m2).sum()); mask = m2
        ts = samples.get('time')            # seconds
        if params.get('use_transient') and ts is not None:
            lid = samples.get('log_id')
            if lid is None:
                lid = np.zeros(len(rpm), dtype=int)
            ok = np.ones(len(rpm), dtype=bool)
            for k in np.unique(lid):        # never compare samples of two logs
                sel = lid == k
                ok[sel] = ((slew(rpm[sel], ts[sel]) <= params['trans_rpm'] * 1000)
                           & (slew(mp[sel], ts[sel]) <= params['trans_map']))
            m2 = mask & ok
            reasons['transient (rpm/map slew)'] = int((mask & ~m2).sum()); mask = m2
        return mask, reasons

    @staticmethod
    def correction(samples, mask, mode):
        """(correction factor, remaining mixture error) of the kept samples."""
        trim = samples.get('trim')
        trim = np.zeros(int(mask.sum())) if trim is None else np.nan_to_num(trim[mask])
        if mode == 'trim':
            return 1.0 + trim / 100.0, trim / 100.0
        corr = samples['afr'][mask] / samples['target'][mask]
        err = corr - 1.0
        if mode == 'afr+trim':
            # the wideband sees the mixture the trims already corrected
            corr = corr * (1.0 + trim / 100.0)
        return corr, err

    def analyze(self, samples, params):
        """samples: dict of np arrays (rpm, mapkpa, avt, afr, target, trim).
        'time' is in seconds, 'log_id' tells the logs apart.
        params: filter + mode options.  Fills W/C/E and stats."""
        nt = self.nt
        r = self.rpm_ax
        m = self.map_ax
        self.stored = None
        self.W = np.zeros((nt, len(m), len(r)))
        self.C = np.zeros_like(self.W)
        self.E = np.zeros_like(self.W)
        self.C1 = self.C2 = self.Csq = None      # per bank, closed loop only
        self.Wc = self.Wo = self.Co = None
        self.hit = None

        rpm = samples['rpm']; mp = samples['mapkpa']; avt = samples['avt']
        afr = samples.get('afr'); tgt = samples.get('target')
        mode = params.get('corr_mode', 'afr')
        use_afr = mode in ('afr', 'afr+trim')
        mask, reasons = self.filter_samples(samples, params)
        self.stats = {
            'total': int(len(rpm)),
            'used': int(mask.sum()),
            'reasons': reasons,
            'corr_mode': mode,
            'steady': mode == 'trim' and samples.get('trim_code') is not None,
            'hybrid': mode == 'afr+trim' and samples.get('kind') is not None,
        }
        offset = None
        if self.stats['hybrid']:
            offset = hybrid.wideband_offset(samples, mask, params)
            if offset is not None and abs(offset - 1.0) > hybrid.WB_REJECT:
                m2 = mask & (samples['kind'] != hybrid.OPEN)
                reasons[hybrid.REJECTED] = int((mask & ~m2).sum()); mask = m2
                self.stats['used'] = int(mask.sum())
            self.stats['wb_offset'] = offset
        if not mask.any():
            return

        tvc = np.clip(avt[mask], 1.0, float(nt))     # continuous 1..nt (VANOS blend)
        tlo = np.clip(np.floor(tvc).astype(int) - 1, 0, nt - 1)   # 0-based lower table
        frac = tvc - np.floor(tvc)          # blend weight of the upper table
        thi = np.clip(tlo + 1, 0, nt - 1)
        if not params.get('blend_tables', True):
            # attribute each sample wholly to the nearest table
            tlo = np.clip(np.rint(tvc).astype(int) - 1, 0, nt - 1)
            thi, frac = tlo, np.zeros_like(frac)

        x = np.clip(rpm[mask], r[0], r[-1])
        y = np.clip(mp[mask], m[0], m[-1])

        banks = closed = None
        if self.stats['hybrid']:
            corr, err, facts = hybrid.correction(samples, mask, params, offset)
            self.stats.update(facts)
            closed = samples['kind'][mask] == hybrid.CLOSED
        else:
            corr, err = self.correction(samples, mask, mode)
        if (mode == 'trim' or closed is not None) and samples.get('trim1') is not None:
            banks = [1.0 + np.nan_to_num(samples[k][mask]) / 100.0 for k in ('trim1', 'trim2')]
            self.C1, self.C2, self.Csq = (np.zeros_like(self.W) for _ in range(3))
            self.stats['dt'] = hybrid.time_step(samples.get('time'))
            seen = banks if closed is None else [b[closed] for b in banks]
            self.stats['bank_means'] = [float(100.0 * (b.mean() - 1.0)) if len(b) else 0.0 for b in seen]
        if closed is not None:
            self.Wc, self.Wo, self.Co = (np.zeros_like(self.W) for _ in range(3))

        jx = np.clip(np.searchsorted(r, x, side='right') - 1, 0, len(r) - 2)
        fx = (x - r[jx]) / (r[np.minimum(jx + 1, len(r) - 1)] - r[jx])
        fx = np.clip(np.nan_to_num(fx), 0, 1)
        jy = np.clip(np.searchsorted(m, y, side='right') - 1, 0, len(m) - 2)
        fy = (y - m[jy]) / (m[np.minimum(jy + 1, len(m) - 1)] - m[jy])
        fy = np.clip(np.nan_to_num(fy), 0, 1)

        # table blend (floor/ceil) x bilinear MAP/RPM: up to 8 cells per sample
        for tt, tw in ((tlo, 1.0 - frac), (thi, frac)):
            if not np.any(tw > 0):
                continue
            for jr, wy in ((jy, 1 - fy), (jy + 1, fy)):
                for jc, wx in ((jx, 1 - fx), (jx + 1, fx)):
                    w = tw * wy * wx
                    np.add.at(self.W, (tt, jr, jc), w)
                    np.add.at(self.C, (tt, jr, jc), w * corr)
                    np.add.at(self.E, (tt, jr, jc), w * err)
                    if banks is not None:
                        own = w if closed is None else w * closed
                        np.add.at(self.C1, (tt, jr, jc), own * banks[0])
                        np.add.at(self.C2, (tt, jr, jc), own * banks[1])
                        np.add.at(self.Csq, (tt, jr, jc), w * corr * corr)
                    if closed is not None:
                        np.add.at(self.Wc, (tt, jr, jc), w * closed)
                        np.add.at(self.Wo, (tt, jr, jc), w * ~closed)
                        np.add.at(self.Co, (tt, jr, jc), w * ~closed * corr)

        # keep the histogram binning for per-parameter cell views
        self.stored = {
            'tlo': tlo, 'thi': thi, 'frac': frac,
            'jx': jx, 'jy': jy, 'fx': fx, 'fy': fy,
            # a closed-loop sample may lack a reading: show the target there
            'afr': np.where(np.isfinite(afr[mask]), afr[mask], tgt[mask]) if use_afr else None,
            'target': tgt[mask] if use_afr else None,
            'mask': mask,
        }

    def param_means(self, values):
        """Weighted per-cell mean of an arbitrary per-sample value array.

        values: np.ndarray aligned with the kept samples (len == mask.sum()).
        Returns (mean, weight) arrays shaped (nt, rows, cols)."""
        nt = self.nt
        mean = np.zeros_like(self.W)
        weight = np.zeros_like(self.W)
        if self.stored is None:
            return mean, weight
        tlo, thi = self.stored['tlo'], self.stored['thi']
        frac = self.stored['frac']
        jx, jy, fx, fy = self.stored['jx'], self.stored['jy'], self.stored['fx'], self.stored['fy']
        vals = np.asarray(values, dtype=np.float64)
        if len(vals) != len(tlo):
            return mean, weight
        for tt, tw in ((tlo, 1.0 - frac), (thi, frac)):
            if not np.any(tw > 0):
                continue
            for jr, wy in ((jy, 1 - fy), (jy + 1, fy)):
                for jc, wx in ((jx, 1 - fx), (jx + 1, fx)):
                    w = tw * wy * wx
                    np.add.at(weight, (tt, jr, jc), w)
                    np.add.at(mean, (tt, jr, jc), w * vals)
        with np.errstate(invalid="ignore", divide="ignore"):
            mean = np.where(weight > 0, mean / np.maximum(weight, 1e-9), 0.0)
        return mean, weight

    def factors(self, smoothing=0):
        """Weighted-mean correction factor field per table (1.0 = no data)."""
        out = []
        for t in range(self.nt):
            hit = self.W[t] > 0
            f = np.where(hit, self.C[t] / np.maximum(self.W[t], 1e-9), 1.0)
            if smoothing > 0 and hit.any():
                # 4-neighbour weighted average with edge padding (no wrap-around).
                # A neighbour with less evidence than the cell itself counts less,
                # so a single stray sample cannot move a well covered cell.
                fp = np.pad(f, 1, mode='edge')
                hp = np.pad(self.W[t], 1, mode='constant')
                own = np.clip(self.W[t], 1e-9, SMOOTH_FULL)
                acc = f * hit * 2.0
                wacc = hit.astype(float) * 2.0
                for sf, sh in ((fp[2:, 1:-1], hp[2:, 1:-1]),
                               (fp[:-2, 1:-1], hp[:-2, 1:-1]),
                               (fp[1:-1, 2:], hp[1:-1, 2:]),
                               (fp[1:-1, :-2], hp[1:-1, :-2])):
                    trust = np.minimum(1.0, sh / own)
                    acc = acc + sf * trust
                    wacc = wacc + trust
                smooth = np.where(wacc > 0, acc / np.maximum(wacc, 1e-9), f)
                a = smoothing / 100.0
                f = np.where(hit, (1 - a) * f + a * smooth, f)
            out.append(f)
        return out

    def apply(self, params):
        """Compute new table values from the 3D histogram and tuning params."""
        strength = params['strength'] / 100.0
        maxd = params['max_change'] / 100.0
        mins = params['min_samples']
        factors = self.factors(params.get('smoothing', 0))
        trims = self.stats.get('corr_mode') == 'trim' and self.C1 is not None
        steady = trims and self.stats.get('steady')
        if steady and self.stats.get('dt'):
            # the controller oscillates: average over enough time, not rows
            mins = max(mins, MIN_CELL_S / self.stats['dt'])
        mixed = bool(self.stats.get('hybrid')) and self.Wo is not None
        dt = self.stats.get('dt') or 0.0
        self.hit = []
        self.new = []
        self.new_raw = []
        self.table_stats = []
        self.reverted = False
        for t, td in enumerate(self.tables):
            old = self.orig[t]
            raw = self.orig_raw[t]
            hit = self.W[t] >= mins
            f = factors[t]
            split = noisy = conflict = np.zeros_like(hit)
            floor = np.full(f.shape, 1.0 - maxd)
            high = np.zeros_like(hit)           # rows that must not get leaner
            if trims:
                w = np.maximum(self.W[t], 1e-9)
                b1, b2 = self.C1[t] / w, self.C2[t] / w
                spread = np.sqrt(np.maximum(self.Csq[t] / w - (self.C[t] / w) ** 2, 0.0))
                split = hit & (np.abs(b1 - b2) > params.get('bank_split', BANK_SPLIT) / 100.0 + 1e-9)
                if steady:
                    noisy = hit & ~split & (spread > MAX_SPREAD)
                hit = hit & ~split & ~noisy
                # banks really apart: remove only what the one needing more fuel can spare
                apart = np.abs(b1 - b2) > BANK_TOLERANCE
                f = np.where(apart & (f < 1.0), np.maximum(f, np.minimum(1.0, np.maximum(b1, b2))), f)
                floor[:] = 1.0 - min(maxd, params.get('max_lean', MAX_LEAN) / 100.0)
                high[self.map_ax >= params.get('lean_kpa', LEAN_KPA) - 1e-6] = True
                floor[high] = 1.0
            if mixed:
                w = np.maximum(self.W[t], 1e-9)
                wc = np.maximum(self.Wc[t], 1e-9)
                share = self.Wo[t] / w                    # part of the cell from open loop
                if dt:
                    need = np.where(share >= 0.5, hybrid.OPEN_CELL_S, MIN_CELL_S) / dt
                    hit = self.W[t] >= np.maximum(mins, need) - 1e-9
                b1, b2 = self.C1[t] / wc, self.C2[t] / wc
                known = self.Wc[t] * dt >= hybrid.OPEN_CELL_S
                spread = np.sqrt(np.maximum(self.Csq[t] / w - (self.C[t] / w) ** 2, 0.0))
                split = hit & known & (np.abs(b1 - b2) > params.get('bank_split', BANK_SPLIT) / 100.0 + 1e-9)
                both = known & (self.Wo[t] * dt >= hybrid.OPEN_CELL_S)
                gap = np.abs((b1 + b2) / 2.0 - self.Co[t] / np.maximum(self.Wo[t], 1e-9))
                conflict = hit & ~split & both & (gap > hybrid.CONFLICT)
                noisy = hit & ~split & ~conflict & (spread > MAX_SPREAD)
                hit = hit & ~split & ~conflict & ~noisy
                apart = known & (share < 0.5) & (np.abs(b1 - b2) > BANK_TOLERANCE)
                f = np.where(apart & (f < 1.0), np.maximum(f, np.minimum(1.0, np.maximum(b1, b2))), f)
                lean = min(maxd, params.get('max_lean', MAX_LEAN) / 100.0)
                floor[:] = 1.0 - lean
                offset = self.stats.get('wb_offset')
                if offset is None:                        # unchecked wideband: only add
                    floor[share >= 0.5] = 1.0
                trusted = offset is not None and abs(offset - 1.0) <= hybrid.WB_WARN
                high[self.map_ax >= params.get('lean_kpa', LEAN_KPA) - 1e-6] = True
                # at high load only a checked wideband may take fuel away, and little
                least = 1.0 - min(lean, hybrid.HIGH_LEAN / 100.0) if trusted else 1.0
                floor = np.where(high, np.where(share >= 0.5, least, 1.0), floor)
            self.hit.append(hit)
            wanted = 1.0 + strength * (f - 1.0)
            adj = np.minimum(np.maximum(wanted, floor), 1.0 + maxd)
            lo, hi = self.raw_bounds(td)
            # clamp the rounded raw result too, so the written delta never
            # exceeds max_change even after 1/1024 quantisation
            rlo = np.ceil(raw * floor - 1e-9).astype(np.int64)
            rhi = np.floor(raw * (1.0 + maxd) + 1e-9).astype(np.int64)
            # The range of the definition limits the result, but never forces a
            # value: a cell already outside it may stay or move back towards it.
            # rlo <= raw <= rhi holds in any case.
            rlo = np.maximum(rlo, np.minimum(lo, raw))
            rhi = np.minimum(rhi, np.maximum(hi, raw))
            newraw = np.where(hit, np.clip(np.rint(raw * adj), rlo, rhi), raw).astype(np.int64)
            self.new_raw.append(newraw)
            self.new.append(newraw * td.scale)
            # half a raw step is rounding, more was held back by one of the limits
            limited = hit & (np.abs(raw * wanted - newraw) > 0.5 + 1e-6)
            d = np.where(hit & (raw > 0), (newraw / np.maximum(raw, 1)) - 1.0, 0.0)
            hh = self.W[t] > 0
            self.table_stats.append({
                'hit': int(hh.sum()),
                'tuned': int(hit.sum()),
                'split': int(split.sum()),
                'noisy': int(noisy.sum()),
                'conflict': int(conflict.sum()),
                'limited': int(limited.sum()),
                'held': int((limited & high & (wanted < 1.0)).sum()),
                'samples': float(self.W[t][hh].sum()) if hh.any() else 0.0,
                'fac_mean': float(f[hh].mean()) if hh.any() else 1.0,
                'dmin': float(d.min()) if hit.any() else 0.0,
                'dmax': float(d.max()) if hit.any() else 0.0,
            })

    def revert(self):
        """Put the original tables back; the histogram stays for inspection."""
        self.new_raw = [r.copy() for r in self.orig_raw]
        self.new = [o.copy() for o in self.orig]
        self.reverted = True
        for ts in self.table_stats:
            ts.update(tuned=0, limited=0, held=0, dmin=0.0, dmax=0.0)

    def ve_hash(self, bindata):
        """Fingerprint of the VE tables only (other edits do not matter)."""
        h = hashlib.sha256()
        for td in self.tables:
            h.update(bindata[td.addr:td.addr + td.nbytes])
        return h.hexdigest()[:16]

    def write_binary(self, orig_bytes):
        out = bytearray(orig_bytes)
        for t, td in enumerate(self.tables):
            blob = self.new_raw[t].astype(f"{'>' if self.big else '<'}u2").tobytes()
            out[td.addr:td.addr + td.nbytes] = blob
        return bytes(out)
