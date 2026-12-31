"""CSV and XDL datalog loading and channel auto-detection."""
import collections
import csv
import hashlib
import io
import itertools
import re

import numpy as np

from .robustio import read_bytes_robust
from .xdl import parse_xdl


def _norm(s):
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', s.lower()).split())


CHANNEL_PATTERNS = {
    'rpm':       ['engine speed rpm', 'engine rpm', 'rpm', 'engine speed'],
    'map':       ['map bar', 'map kpa', 'map', 'manifold air pressure', 'manifold pressure'],
    'vetable':   ['active ve table u', 'active ve table', 've table', 'active ve'],
    'afr1':      ['downstream lambda sensor input bank 1 lsdowninput1 afr',
                  'afr 1 afr', 'afr1 afr', 'afr 1', 'afr1', 'wideband 1 afr', 'lambda 1',
                  # the MS4X ADX name; refused while it is still in volts
                  'downstream lambda sensor input bank 1',
                  'wideband afr 1', 'wideband afr', 'wideband lambda', 'wideband',
                  'afr', 'lambda'],
    'afr2':      ['downstream lambda sensor input bank 2 lsdowninput2 afr',
                  'afr 2 afr', 'afr2 afr', 'afr 2', 'afr2', 'wideband 2 afr', 'lambda 2',
                  'wideband afr 2', 'downstream lambda sensor input bank 2'],
    'afrtarget': ['air fuel ratio target', 'afr target', 'target afr', 'afr targ',
                  'lambda target', 'target lambda'],
    # additive first: 'ltft 1' would also match 'LTFT 1 add'
    'ltftadd1':  ['ltft additive bank 1', 'long term fuel trim additive bank 1', 'ltft 1 add', 'ltft1 add',
                  'ltft bank 1 add'],
    'ltftadd2':  ['ltft additive bank 2', 'long term fuel trim additive bank 2', 'ltft 2 add', 'ltft2 add',
                  'ltft bank 2 add'],
    # 'stft bank 1' / 'ltft multiplicative bank 1' are the names of the MS4X ADX
    'stft1':     ['stft 1', 'stft1', 'stft bank 1', 'short term fuel trim bank 1'],
    'stft2':     ['stft 2', 'stft2', 'stft bank 2', 'short term fuel trim bank 2'],
    'ltft1':     ['ltft 1', 'ltft1', 'ltft bank 1', 'ltft multiplicative bank 1',
                  'long term fuel trim multiplicative bank 1', 'long term fuel trim bank 1',
                  'long term fuel trim multiplicative', 'ltft multiplicative'],
    'ltft2':     ['ltft 2', 'ltft2', 'ltft bank 2', 'ltft multiplicative bank 2',
                  'long term fuel trim multiplicative bank 2', 'long term fuel trim bank 2',
                  'ltft 2 multiplicative'],
    'inj':       ['injection time', 'fuel inj ms', 'fuel inj', 'injection time ms', 'inj time'],
    'inj2':      ['injection time bank 2'],
    'lambda1':   ['lambda control 1'],
    'lambda2':   ['lambda control 2'],
    'fullload':  ['full load'],
    'fuelcut':   ['trailing throttle fuel cut'],
    'warmup':    ['engine warm up'],
    'catheat':   ['catalyst heating'],
    'misfire':   ['engine misfire'],
    'clt':       ['coolant temp c', 'coolant temp', 'coolant temperature'],
    'time':      ['timestamp ms', 'timestamp', 'time ms', 'time s', 'time', 'elapsed time',
                  'log time'],
}
CHANNEL_LABELS = {
    'rpm': 'Engine speed (RPM) *', 'map': 'Manifold pressure *',
    'vetable': 'Active VE table *', 'afr1': 'Wideband AFR bank 1',
    'afr2': 'Wideband AFR bank 2', 'afrtarget': 'AFR target *',
    'stft1': 'STFT bank 1 (%)', 'stft2': 'STFT bank 2 (%)',
    'ltft1': 'LTFT bank 1 (%)', 'ltft2': 'LTFT bank 2 (%)',
    'inj': 'Injection time (ms)', 'clt': 'Coolant temp (°C)', 'time': 'Timestamp',
    'ltftadd1': 'LTFT additive bank 1 (ms)', 'ltftadd2': 'LTFT additive bank 2 (ms)',
    'inj2': 'Injection time bank 2 (ms)', 'lambda1': 'Lambda Control 1 (flag)',
    'lambda2': 'Lambda Control 2 (flag)', 'fullload': 'Full Load (flag)',
    'fuelcut': 'Fuel cut (flag)', 'warmup': 'Engine warm up (flag)',
    'catheat': 'Catalyst heating (flag)', 'misfire': 'Engine misfire (flag)',
}

# These must only match an exact column name: bare 'afr' would also grab
# 'AFR target' or 'AFR 2', bare 'time' would grab 'Injection Time Bank 1'.
_EXACT_ONLY = {'afr', 'lambda', 'wideband', 'wideband afr', 'wideband lambda',
               'time', 'time s', 'time ms',
               # without a bank number: must not pick the column of bank 2
               'long term fuel trim multiplicative', 'ltft multiplicative',
               # status flags: 'LUT Full Load' is something else
               'lambda control 1', 'lambda control 2', 'full load', 'trailing throttle fuel cut',
               'engine warm up', 'catalyst heating', 'engine misfire'}


# "MAP Sensor Voltage" or "MAP setpoint" is not the pressure in the manifold
_NOT_PRESSURE = {'voltage', 'volt', 'volts', 'v', 'mv', 'target', 'setpoint', 'requested',
                 'request', 'req', 'error', 'err', 'deviation'}

# unit key -> (label, factor to kPa)
MAP_UNITS = {'bar': ('Bar', 100.0), 'kpa': ('kPa', 1.0), 'mbar': ('mbar', 0.1),
             'psi': ('psi', 6.894757)}


def _matches(pattern, normed, unitn, exact_only):
    """Find a column by name (header first, then the units row if present)."""
    hit = next((i for i, nh in enumerate(normed) if nh == pattern), None)
    if hit is None and unitn:
        hit = next((i for i, uh in enumerate(unitn) if uh == pattern), None)
    if hit is not None or exact_only:
        return hit
    # whole words only, so 'afr 1' cannot match 'afr 10'
    pat = f' {pattern} '
    hit = next((i for i, nh in enumerate(normed) if pat in f' {nh} '), None)
    if hit is None and unitn:
        hit = next((i for i, uh in enumerate(unitn) if pat in f' {uh} '), None)
    return hit


def find_column(header, name):
    """Index of the column called ``name``, tolerating unit suffixes and longer
    spellings ('accelerator pedal (%)' ~ 'Accelerator Pedal Position'); None if
    there is no such column."""
    want = _norm(name)
    if not want:
        return None
    normed = [_norm(h) for h in header]
    if want in normed:
        return normed.index(want)
    close = []
    for i, nh in enumerate(normed):
        short, long_ = sorted((want, nh), key=len)
        # one word is too little evidence: 'afr' is not 'afr target'
        if len(short.split()) >= 2 and f' {short} ' in f' {long_} ':
            close.append((len(long_) - len(short), i))
    return min(close)[1] if close else None


def guess_channels(header, units=None):
    """Auto-map known channel names. ``units`` (optional) is the units row that
    TunerPro exports under the header; it helps when names lack unit suffixes."""
    normed = [_norm(h) for h in header]
    unitn = [_norm(u) for u in units] if units else []
    if len(unitn) != len(normed):
        unitn = []
    found = {}
    no_map = {i for names in (normed, unitn) for i, n in enumerate(names)
              if _NOT_PRESSURE & set(n.split())}
    for key, pats in CHANNEL_PATTERNS.items():
        names, unames = normed, unitn
        if key == 'map':
            names, unames = (['' if i in no_map else n for i, n in enumerate(ns)] for ns in (normed, unitn))
        for p in pats:
            hit = _matches(p, names, unames, p in _EXACT_ONLY)
            if hit is not None and hit not in found.values():
                found[key] = hit
                break
    # keep ltft multiplicative, drop 'add' variants
    for k in ('ltft1', 'ltft2'):
        if k in found and 'add' in normed[found[k]]:
            alt = next((i for i, nh in enumerate(normed)
                        if _norm(CHANNEL_PATTERNS[k][0]) in nh and 'add' not in nh), None)
            if alt is not None and alt not in found.values():
                found[k] = alt
            else:
                found.pop(k)
    return found


def _named_unit(text):
    """Pressure unit named in a column header or units cell, or None."""
    u = _norm(text)
    for key, pattern in (('kpa', 'kpa'), ('mbar', 'mbar|millibar|hpa'), ('psi', 'psi'),
                         ('bar', 'bar(?!o)')):       # not "barometric"
        if re.search(pattern, u):
            return key
    return None


def guess_map_scale(header, col, units=None, values=None):
    """Factor to kPa: from the name or units row, otherwise from the values."""
    if col is None:
        return 100.0
    for names in (header, units or []):
        key = _named_unit(names[col]) if col < len(names) else None
        if key:
            return MAP_UNITS[key][1]
    v = np.asarray(values if values is not None else [], dtype=np.float64)
    v = v[np.isfinite(v) & (v > 0)]
    if not len(v):
        return 100.0
    high = np.percentile(v, 95)            # bar stays below 6, mbar is in the hundreds
    return MAP_UNITS['bar' if high < 6 else 'mbar' if high > 450 else 'kpa'][1]


def _is_data(row):
    """At least half of the filled cells are numbers (of either decimal style)."""
    cells = [c for c in row if c.strip()]
    return len(cells) >= 2 and 2 * sum(np.isfinite(_num(c, True)) for c in cells) >= len(cells)


def _delimiter(lines):
    """Comma, or the semicolon / tab used by exports with a decimal comma. Decided by
    the data rows: a title such as "recorded on Sunday, December 27" has commas too."""
    for d in ('\t', ';'):
        rows = list(csv.reader(lines, delimiter=d))
        width, n = collections.Counter(map(len, rows[-20:])).most_common(1)[0] if rows else (0, 0)
        # both column names and numbers have to come out, or it is a ; inside some text
        kinds = {_is_data(r) for r in rows if len(r) > 1}
        if width > 1 and 2 * n >= len(rows[-20:]) and kinds == {True, False}:
            return d
    return ','


def _header_index(rows):
    """Row with the column names: the first one above the data that is about as wide as
    the widest there. Exporters write title lines before it, with or without commas."""
    filled = []
    for row in rows[:HEAD_ROWS]:
        if _is_data(row):
            break
        filled.append(sum(1 for c in row if c.strip()))
    if max(filled, default=0) >= 2:
        return next(i for i, n in enumerate(filled) if n >= max(2, 0.75 * max(filled)))
    return next((i for i, r in enumerate(rows) if sum(1 for c in r if c.strip()) >= 2), None)


def _fit(row, n):
    return (row + [''] * (n - len(row)))[:n]


def _num(text, decimal_comma=False):
    text = text.strip()
    if decimal_comma:
        text = text.replace(',', '.')
    try:
        return float(text) if text else np.nan
    except ValueError:            # status flags are exported as ON / OFF
        return {'on': 1.0, 'off': 0.0}.get(text.lower(), np.nan)


def _column(cells, decimal_comma=False):
    try:
        return np.fromiter(map(float, cells), dtype=np.float64, count=len(cells))
    except ValueError:            # blanks, text or decimal commas in this column
        return np.fromiter((_num(c, decimal_comma) for c in cells),
                           dtype=np.float64, count=len(cells))


HEAD_ROWS = 200           # titles and column names are looked for in here


class LogFile:
    """One parsed datalog: numeric columns cached as float arrays."""
    def __init__(self, path=None, *, name=None, data=None):
        """Desktop: path on disk. Web: pass name + data (bytes, never stored)."""
        self.path = name if name is not None else path
        self._bytes = data
        self.header = []
        self.units = []           # optional units row (TunerPro exports one)
        self.rows = 0
        self.data = None          # dict col_idx -> np.ndarray
        self.error = None
        self.digest = None        # content fingerprint (duplicates, tune history)
        self.mtime = None         # last modified, seconds since epoch (if known)
        self._parse()
        self._bytes = None        # only the parsed columns are needed from here on

    def _parse(self):
        try:
            raw = self._bytes if self._bytes is not None else read_bytes_robust(self.path)
            self.digest = hashlib.sha256(raw).hexdigest()[:16]
            if str(self.path).lower().endswith('.xdl'):
                self.header, self.data = parse_xdl(raw)
                self.rows = len(self.data[0])
                return
            try:
                text = raw.decode('utf-8-sig')
            except UnicodeDecodeError:       # TunerPro writes the Windows codepage
                text = raw.decode('cp1252', errors='replace')
            start = itertools.islice(io.StringIO(text), HEAD_ROWS)
            delim = _delimiter([ln for ln in start if ln.strip()])
            rows = [r for r in csv.reader(io.StringIO(text, newline=''), delimiter=delim)
                    if any(c.strip() for c in r)]
            at = _header_index(rows)
            if at is None:
                raise ValueError('no row with column names found')
            self.header = [c.strip() for c in rows[at]]
            ncols = len(self.header)
            body = rows[at + 1:]
            # A units row directly under the header has no numbers.
            comma = delim != ','
            if body and not any(np.isfinite(_num(c, comma)) for c in body[0]):
                self.units = [c.strip() for c in _fit(body.pop(0), ncols)]
            body = [_fit(r, ncols) for r in body]
            cols = [_column(c, comma) for c in zip(*body)] if body else []
            if cols:
                numeric = np.any([np.isfinite(c) for c in cols], axis=0)
                cols = [c[numeric] for c in cols]
            self.rows = len(cols[0]) if cols else 0
            self.data = dict(enumerate(cols))
        except Exception as e:  # noqa: BLE001
            self.error = str(e)

    def col(self, idx):
        return self.data.get(idx)

    def header_matches(self, other):
        return [h.strip() for h in self.header] == [h.strip() for h in other.header]
