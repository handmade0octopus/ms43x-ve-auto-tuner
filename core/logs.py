"""CSV and XDL datalog loading and channel auto-detection."""
import csv
import hashlib
import io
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
                  'wideband afr 1', 'wideband afr', 'wideband lambda', 'wideband',
                  'afr', 'lambda'],
    'afr2':      ['downstream lambda sensor input bank 2 lsdowninput2 afr',
                  'afr 2 afr', 'afr2 afr', 'afr 2', 'afr2', 'wideband 2 afr', 'lambda 2',
                  'wideband afr 2'],
    'afrtarget': ['air fuel ratio target', 'afr target', 'target afr', 'afr targ',
                  'lambda target', 'target lambda'],
    'stft1':     ['stft 1', 'stft1', 'short term fuel trim bank 1'],
    'stft2':     ['stft 2', 'stft2', 'short term fuel trim bank 2'],
    'ltft1':     ['ltft 1', 'ltft1', 'long term fuel trim bank 1',
                  'long term fuel trim multiplicative', 'ltft multiplicative'],
    'ltft2':     ['ltft 2', 'ltft2', 'long term fuel trim multiplicative bank 2',
                  'ltft 2 multiplicative'],
    'inj':       ['injection time', 'fuel inj ms', 'fuel inj', 'injection time ms', 'inj time'],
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
}

# These must only match an exact column name: bare 'afr' would also grab
# 'AFR target' or 'AFR 2', bare 'time' would grab 'Injection Time Bank 1'.
_EXACT_ONLY = {'afr', 'lambda', 'wideband', 'wideband afr', 'wideband lambda',
               'time', 'time s', 'time ms'}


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
    for key, pats in CHANNEL_PATTERNS.items():
        for p in pats:
            hit = _matches(p, normed, unitn, p in _EXACT_ONLY)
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


def guess_map_scale(header, col, units=None):
    if col is None:
        return 100.0

    def scale(text):
        u = _norm(text)
        if 'kpa' in u:
            return 1.0
        if 'bar' in u:
            return 100.0
        return None

    if col < len(header):
        s = scale(header[col])
        if s is not None:
            return s
    if units and col < len(units):
        s = scale(units[col])
        if s is not None:
            return s
    return 100.0


def _delimiter(text):
    """Comma, or the semicolon / tab used by exports with a decimal comma."""
    for line in text.splitlines()[:20]:
        counts = {d: line.count(d) for d in (',', ';', '\t')}
        best = max(counts, key=counts.get)
        if counts[best]:
            return best
    return ','


def _fit(row, n):
    return (row + [''] * (n - len(row)))[:n]


def _num(text, decimal_comma=False):
    text = text.strip()
    if decimal_comma:
        text = text.replace(',', '.')
    try:
        return float(text) if text else np.nan
    except ValueError:
        return np.nan


def _column(cells, decimal_comma=False):
    try:
        return np.fromiter(map(float, cells), dtype=np.float64, count=len(cells))
    except ValueError:            # blanks, text or decimal commas in this column
        return np.fromiter((_num(c, decimal_comma) for c in cells),
                           dtype=np.float64, count=len(cells))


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
            delim = _delimiter(text)
            rows = iter(csv.reader(io.StringIO(text, newline=''), delimiter=delim))
            # Some exporters (TunerPro) write a free-text title line before the
            # real header, e.g. "TunerPro Engine data log recorded on ...".
            # The header is the first row with at least two non-empty cells.
            for row in rows:
                if sum(1 for c in row if c.strip()) >= 2:
                    self.header = [c.strip() for c in row]
                    break
            ncols = len(self.header)
            body = [r for r in rows if any(c.strip() for c in r)]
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
