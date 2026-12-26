"""Bundled MS43X firmware versions: definitions, stock binaries and the transfer
of a calibration from one version to the other.

A transfer starts from the STOCK BINARY OF THE TARGET VERSION, because the program
code differs as well, and puts the calibration of the user's file into it. An item
is only taken over when the program code of both versions uses it in the same way.
Everything that is not a plain copy is listed explicitly below; each entry was
checked in both definitions and in the machine code that reads the item.
"""
import functools
import gzip
import os
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import numpy as np

from .xdf import parse_xdf_data

VERSIONS = ('MS43X002', 'MS43X001')        # newest first
SIZE, CAL, CAL_SIZE = 0x80000, 0x70000, 0x10000
VERSION_AT = 0x42                          # "43X001.DAT" inside the calibration

# (version, vehicle, engine, file) - the first one of a version and engine is the
# base of a transfer
STOCK = (
    ('MS43X002', 'M54B22', 'B22', 'Siemens_MS43_MS43X002_M54B22.bin'),
    ('MS43X002', 'M54B25', 'B25', 'Siemens_MS43_MS43X002_M54B25.bin'),
    ('MS43X002', 'M54B30', 'B30', 'Siemens_MS43_MS43X002_M54B30.bin'),
    ('MS43X001', 'E46 M54B22 EU4', 'B22', 'Siemens_MS43_MS43X001_E46_M54B22_EU4_LHD.bin'),
    ('MS43X001', 'E46 M54B25 EU4', 'B25', 'Siemens_MS43_MS43X001_E46_M54B25_EU4_LHD.bin'),
    ('MS43X001', 'E46 M54B30 EU4', 'B30', 'Siemens_MS43_MS43X001_E46_M54B30_EU4_LHD.bin'),
    ('MS43X001', 'E46 M54B30 US', 'B30', 'Siemens_MS43_MS43X001_E46_M54B30_US.bin'),
    ('MS43X001', 'E39 M54B30 EU4', 'B30', 'Siemens_MS43_MS43X001_E39_M54B30_EU4_LHD.bin'),
)

# Identical in both versions and specific to one ECU (boot sector, VIN, coding,
# production data): stays as it is in the user's file.
KEEP = ((0x0, 0x10000), (0x4FFE0, 0x50000))
# More program bytes than this differ from stock: another build (beta), not a patch.
MAX_PATCH_BYTES = 1024

# ---- MS43X001 -> MS43X002 --------------------------------------------------
# same data and meaning, new name; "<name>" -> "<name>_ron98" is handled by rule
RENAMED = {
    'c_lc_af_target_e85': 'c_lc_af_tar_e85', 'c_lc_af_target_ron98': 'c_lc_af_tar_ron98',
    'c_nls_af_target_e85': 'c_nls_af_tar_e85', 'c_nls_af_target_ron98': 'c_nls_af_tar_ron98',
    'c_ral_af_target_e85': 'c_ral_af_tar_e85', 'c_ral_af_target_ron98': 'c_ral_af_tar_ron98',
    'ip_af_target_e85__maf__n': 'ip_af_tar_e85__maf__n',
    'ip_af_target_ron98__maf__n': 'ip_af_tar_ron98__maf__n',
    'ip_bc_fixed_pwm__n': 'ip_bc_pwm_fixed__n',
    'ip_bc_pwm_d__n__map_err': 'ip_bc_pwm_d__map_err__n',
    'ip_fac_is_ivvt__tco__tco_st': 'ip_fac_is_soi__tco__tco_st',
    'ip_fac_pl_ivvt__tco__tco_st': 'ip_fac_pl_soi__tco__tco_st',
    'id_map_tab__v_saf': 'id_map_tab__v_map',
    'ldp_v_saf_1': 'ldp_v_map_1', 'ldp_v_saf_2': 'ldp_v_map_2',
}
# Same address, but 001 compares air mass and 002 pedal travel. Never copied.
FULL_LOAD = {'c_maf_fl_accin', 'id_maf_fl_ivvt__n', 'id_maf_fl_vim__n_vim',
             'c_pvs_fl_accin', 'id_pvs_fl_ivvt__n', 'id_pvs_fl_vim__n_vim'}
# Boost controller duty cycle (002 names): 100% is 6250 in 001 and 32768 in 002.
DUTY = {'c_bc_pwm_min', 'c_bc_pwm_max', 'ip_bc_pwm_fixed__n', 'ip_bc_pwm_pilot__map_req__n',
        'ip_bc_pwm_p__n', 'ip_bc_pwm_i__n', 'ip_bc_pwm_d__map_err__n'}
DUTY_SCALE = 32768 / 6250
# 002 compares duty cycles as SIGNED words: 0x8000 would be the smallest number, and a
# c_bc_pwm_max of 0x8000 makes the limiter return 100% whatever the controller wants.
DUTY_MAX = 0x7FFF
TRANSPOSED = {'ip_bc_pwm_pilot__map_req__n'}
# The 001 definition points this axis to a wrong address; both programs read 0x49D2.
WRONG_ADDRESS = {'ldp_toil__toil_pl_mres': 0x49D2}
# describes the file itself, not the calibration
FILE_ITEMS = {'-----Softwareversion-----', 'cal_cks'}


class FirmwareError(ValueError):
    """The file cannot be transferred; the message says why."""


@dataclass(frozen=True)
class Item:
    title: str
    addr: int                              # relative to the calibration
    bits: int
    rows: int
    cols: int
    text: str

    @property
    def size(self):
        return self.bits // 8 * self.rows * self.cols

    @property
    def span(self):
        return slice(self.addr, self.addr + self.size)


@dataclass
class Transfer:
    """Result of transfer(). Lists hold (title, description) pairs."""
    data: bytes
    source: str
    target: str
    engine: str                            # stock file the target is based on
    copied: int = 0                        # items taken over, converted ones included
    changed: list = field(default_factory=list)      # taken over and different from stock
    converted: list = field(default_factory=list)    # stored in another unit or order
    limited: list = field(default_factory=list)      # value did not fit
    restocked: list = field(default_factory=list)    # untouched, but the target ships other values
    new: list = field(default_factory=list)          # only in the target: stock values
    dropped: list = field(default_factory=list)      # only in the source, changed by the user
    patches: list = field(default_factory=list)      # (start, end) of program changes left behind
    boost: int = 0                         # c_conf_bc of the source
    flex: bool = False                     # flex fuel sensor configured


# -----------------------------------------------------------------------------
# bundled files
# -----------------------------------------------------------------------------
def _path(name):
    base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(base, 'firmware', name + '.gz')


def read_file(name):
    with gzip.open(_path(name), 'rb') as f:
        return f.read()


@functools.lru_cache(maxsize=None)
def stock_binary(name):
    return read_file(name)


def _xdf(version):
    return read_file(f'Siemens_MS43_{version}_512K.xdf')


@functools.lru_cache(maxsize=None)
def definition(version, small=False):
    """(base offset, tables) of a bundled definition. small: for 64K files, which
    hold the calibration only. The result is shared - treat it as read-only."""
    data = _xdf(version)
    if small:                              # the official 64K file differs in nothing else
        data = re.sub(rb'<BASEOFFSET offset="\d+"', b'<BASEOFFSET offset="0"', data, count=1)
    return parse_xdf_data(data)


@functools.lru_cache(maxsize=None)
def items(version):
    """Every table and constant of a definition."""
    out = []
    for el in ET.fromstring(_xdf(version)):
        if el.tag not in ('XDFTABLE', 'XDFCONSTANT'):
            continue
        z = el.find('XDFAXIS[@id="z"]') if el.tag == 'XDFTABLE' else el
        ed = z.find('EMBEDDEDDATA') if z is not None else None
        if ed is None or ed.get('mmedaddress') is None:
            continue
        out.append(Item((el.findtext('title') or '').strip(), int(ed.get('mmedaddress'), 16),
                        int(ed.get('mmedelementsizebits') or 8), int(ed.get('mmedrowcount') or 1),
                        int(ed.get('mmedcolcount') or 1),
                        ((el.findtext('description') or '').strip().splitlines() or [''])[0].strip()))
    return out


# -----------------------------------------------------------------------------
# recognising a file
# -----------------------------------------------------------------------------
def version_of(data):
    """Firmware version named in a 512K or 64K file, or None."""
    base = {SIZE: CAL, CAL_SIZE: 0}.get(len(data))
    if base is None:
        return None
    name = 'MS' + data[base + VERSION_AT:base + VERSION_AT + 6].decode('latin-1')
    return name if name in VERSIONS else None


def _calibration(data):
    return np.frombuffer(data, np.uint8)[CAL:]


def nearest_stock(data):
    """(vehicle, engine, file) of the stock calibration a 512K file started from."""
    cal, version = _calibration(data), version_of(data)
    return min((s for s in STOCK if s[0] == version),
               key=lambda s: int(np.count_nonzero(cal != _calibration(stock_binary(s[3])))))[1:]


def program_changes(data):
    """[(start, end)] where the program code differs from the stock firmware."""
    ref = next(s[3] for s in STOCK if s[0] == version_of(data))
    differs = np.frombuffer(data, np.uint8)[:CAL] != np.frombuffer(stock_binary(ref), np.uint8)[:CAL]
    for a, b in KEEP:
        differs[a:b] = False
    at = np.flatnonzero(differs)
    if not at.size:
        return []
    if at.size > MAX_PATCH_BYTES:
        raise FirmwareError(f'its program code is not the released {version_of(data)} '
                            f'({at.size:,} bytes differ). This looks like a beta version')
    cut = np.flatnonzero(np.diff(at) > 16) + 1
    return [(int(g[0]), int(g[-1]) + 1) for g in np.split(at, cut)]


# -----------------------------------------------------------------------------
# transfer
# -----------------------------------------------------------------------------
def _defined(entries):
    mask = np.zeros(CAL_SIZE, bool)
    for it in entries:
        mask[it.span] = True
    return mask


def _same_in_stock(version_a, version_b):
    """Calibration bytes that are equal in the stock files of both versions, for
    every engine: the same data lies there in both."""
    same = np.ones(CAL_SIZE, bool)
    for engine in ('B22', 'B25', 'B30'):
        a, b = (_calibration(stock_binary(_base_file(v, engine))) for v in (version_a, version_b))
        same &= a == b
    return same


def _base_file(version, engine):
    return next(f for v, _, e, f in STOCK if (v, e) == (version, engine))


def _convert_duty(raw, it, up):
    """Duty cycles between the two scales; returns (raw values, any limited)."""
    vals = raw.astype(np.float64).reshape(it.rows, it.cols)
    if it.title in TRANSPOSED:
        vals = vals.T
    vals = np.rint(vals * DUTY_SCALE if up else vals / DUTY_SCALE)
    top = DUTY_MAX if up else 0xFFFF
    # 100% itself ends up one step lower; that is not worth a remark
    return np.minimum(vals, top).astype('<u2').ravel(), bool((vals > top + 1).any())


@functools.lru_cache(maxsize=None)
def _plan(source, target):
    """[(target item, source item or None, how)] and the mask of undefined bytes
    that are carried over by address."""
    up = target == 'MS43X002'
    src, dst = items(source), items(target)
    old_name = {b: a for a, b in RENAMED.items()} if up else RENAMED
    by_title = {}
    for it in src:
        by_title.setdefault(it.title, []).append(it)
    src_mask, same = _defined(src), _same_in_stock(source, target)
    steps = []
    for it in dst:
        if it.title in FILE_ITEMS:
            steps.append((it, None, 'file'))
            continue
        if it.title in WRONG_ADDRESS:
            at = WRONG_ADDRESS[it.title]
            steps.append((it, Item(it.title, at, it.bits, it.rows, it.cols, it.text), 'copy')
                         if it.addr == at else (it, None, 'file'))
            continue
        names = [it.title, old_name.get(it.title)]
        names += [it.title.replace('_ron98', '')] if up else [_with_ron98(it.title, by_title)]
        found = [s for n in names if n for s in by_title.get(n, [])]
        found = [s for s in found if s.addr == it.addr] or found
        if found and it.title not in FULL_LOAD:
            s = found[0]
            duty = (it.title if up else RENAMED.get(it.title, it.title)) in DUTY
            if (s.bits, s.rows * s.cols) != (it.bits, it.rows * it.cols):
                raise AssertionError(f'{it.title}: layout differs between the versions')
            steps.append((it, s, 'duty' if duty else 'copy'))
        elif not src_mask[it.span].any() and same[it.span].all():
            # not new, only documented for the first time
            steps.append((it, Item(it.title, it.addr, it.bits, it.rows, it.cols, it.text), 'copy'))
        else:
            steps.append((it, None, 'new'))
    # Both programs read some bytes no definition covers (0xDF1, for example). Data that
    # did not move is carried over; the file header and the unused end are not.
    loose = same & ~src_mask & ~_defined(dst)
    loose[:VERSION_AT + 10] = False
    loose[max(it.addr + it.size for it in dst):] = False
    return steps, loose


def _with_ron98(title, by_title):
    """002 name of a map that was split into ron98 and e85."""
    head, sep, rest = title.partition('__')
    return next((n for n in (f'{head}_ron98{sep}{rest}',) if n in by_title), None)


def transfer(data, target):
    """Move the calibration of a 512K file to another firmware version."""
    if len(data) != SIZE:
        raise FirmwareError('the full 512 KB file is needed, because the program code changes as well')
    source = version_of(data)
    if source is None or target not in VERSIONS or source == target:
        raise FirmwareError('it is not a known MS43X version')
    patches = program_changes(data)
    _, engine, stock_name = nearest_stock(data)
    base_name = _base_file(target, engine)
    out = bytearray(stock_binary(base_name))
    for a, b in KEEP:
        out[a:b] = data[a:b]
    cal = np.frombuffer(data, np.uint8)[CAL:]
    ref = _calibration(stock_binary(stock_name))
    new = np.frombuffer(out, np.uint8)[CAL:].copy()
    ref_base = _calibration(stock_binary(_base_file(source, engine)))
    res = Transfer(b'', source, target, 'M54' + engine, patches=patches)

    steps, loose = _plan(source, target)
    used = np.zeros(CAL_SIZE, bool)
    for it, s, how in steps:
        if s is None:
            if how == 'new':
                res.new.append((it.title, it.text))
            continue
        used[s.span] = True
        raw = cal[s.span]
        if how == 'duty':
            vals, limited = _convert_duty(raw.view('<u2'), s, target == 'MS43X002')
            raw = vals.view(np.uint8)
            res.converted.append((it.title, it.text))
            if limited:
                res.limited.append((it.title, it.text))
        if not np.array_equal(cal[s.span], ref[s.span]):
            res.changed.append((it.title, it.text))
        elif how == 'copy' and not np.array_equal(ref_base[s.span], new[it.span]):
            res.restocked.append((it.title, it.text))
        new[it.span] = raw
        res.copied += 1
    new[loose] = cal[loose]
    for it in items(source):
        if (not used[it.span].all() and it.title not in FILE_ITEMS
                and not np.array_equal(cal[it.span], ref[it.span])):
            res.dropped.append((it.title, it.text))
    out[CAL:] = new.tobytes()
    res.data = bytes(out)

    def constant(title):
        return int(cal[next(it.addr for it in items(source) if it.title == title)])
    res.boost, res.flex = constant('c_conf_bc'), constant('c_conf_ff') == 1
    return res
