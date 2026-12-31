#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MS43X VE auto-tuner — local web app (DATASTAR frontend, FastAPI backend).

Run:  python server.py   ->  opens http://127.0.0.1:<port> in your browser.
Build: pyinstaller --onefile server.py -n MS43XVEAutoTuner --add-data "web;web"

The 8 VE tables are treated as one 3D histogram (VANOS table blend x MAP x RPM);
log samples are accumulated into it and per-cell corrections derived.
"""
import asyncio
import collections
import contextvars
import csv
import functools
import hashlib
import html
import io
import json
import math
import os
import re
import secrets
import shutil
import sys
import threading
import time
import webbrowser
from urllib.parse import quote

import numpy as np
from fastapi import FastAPI, Depends, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.formparsers import MultiPartParser

from datastar_py import ServerSentEventGenerator as SSE
from datastar_py.fastapi import DatastarResponse, read_signals

from core import (parse_xdf_data, find_ve_family, resolve_axis, LogFile,
                  guess_channels, guess_map_scale, find_column, Tuner,
                  read_bytes_robust, write_bytes_robust, CHANNEL_LABELS, MAP_UNITS,
                  firmware, unsupported_equation)
from core import trims as lambda_trims
from core import hybrid as wb_hybrid
from core.logs import _norm
from core.samples import (combine_banks, in_cell_scatter, looks_like_lambda,
                          shift_earlier, time_to_seconds)
from core.tuner import BANK_SPLIT, LEAN_KPA, MAP_KPA, MAX_LEAN

APP_NAME = "MS43X VE auto-tuner"
APP_VERSION = "0.3.3"
APP_SUMMARY = ("Free tool that corrects the VE tables of the MS43X custom firmware (BMW Siemens MS43, M54) "
               "from your datalogs. Load the binary and a log, check the changes, save a corrected file. "
               "Also moves tunes between MS43X001 and MS43X002.")

# -----------------------------------------------------------------------------
# colors (heatmap)
# -----------------------------------------------------------------------------
HEAT_LEAN = (0xd2, 0x4b, 0x3e)     # needs more fuel (was lean)
HEAT_RICH = (0x38, 0x8d, 0xdb)     # needs less fuel (was rich)
HEAT_NONE = (0x1b, 0x20, 0x28)
HEAT_COUNT = (0x2e, 0xa0, 0x43)


def lerp(c1, c2, t):
    return tuple(int(a + (b - a) * t) for a, b in zip(c1, c2))


def heat_bg(delta, vmax):
    """Background tint for a cell: red = was lean (fuel added), blue = was rich.
    Any non-zero change gets a clearly visible minimum tint, scaling up to full
    colour at vmax."""
    if delta is None or not np.isfinite(delta) or abs(delta) < 1e-9:
        return HEAT_NONE
    t = min(1.0, abs(delta) / max(vmax, 1e-9))
    tgt = HEAT_LEAN if delta > 0 else HEAT_RICH
    return lerp(HEAT_NONE, tgt, 0.45 + 0.55 * t)


def css(c):
    return '#%02x%02x%02x' % c


def esc(s):
    return html.escape(str(s), quote=True)


VIEW_MODES = ['tuned', 'orig', 'delta', 'factor', 'samples']
VIEW_LABELS = ['Tuned VE', 'Original', 'Change %', 'Factor', 'Samples']
CORR_MODES = ('afr', 'afr+trim', 'trim')
OVERVIEW, ALL_TABLES = -1, 0           # show_table values; 1..N = one VE table

PARAM_DEFAULTS = {
    'rpmMin': 300, 'rpmMax': 7500,
    'lamMin': 0.68, 'lamMax': 1.29,        # 10 ... 19 AFR on gasoline, valid for any fuel
    'useClt': True, 'cltMin': 60.0,
    'useDfco': True, 'injMin': 0.5,
    'useTrans': False, 'transRpm': 2.0, 'transMap': 200.0,
    'afrDelay': 0,
    'strength': 100, 'maxChange': 15.0, 'minSamples': 5.0,
    'smoothing': 0.0, 'blend': True, 'stoich': 14.7,
    # wideband + stock sensors: each one where it is accurate (core/hybrid.py)
    'hybrid': True,
    # fuel trims only
    'steady': True, 'maxLean': MAX_LEAN, 'leanMap': LEAN_KPA, 'bankSplit': BANK_SPLIT,
}
PARAM_LIMITS = {
    'rpmMin': (0, 12000), 'rpmMax': (100, 12000), 'lamMin': (0.3, 3), 'lamMax': (0.3, 3),
    'cltMin': (-40, 150), 'injMin': (0, 10), 'transRpm': (0.1, 100), 'transMap': (1, 10000),
    'afrDelay': (0, 1500), 'strength': (0, 100), 'maxChange': (0, 50),
    'minSamples': (0.5, 100000), 'smoothing': (0, 100), 'stoich': (5, 20),
    'maxLean': (0, 50), 'leanMap': (0, 1000), 'bankSplit': (0, 100),
}

CHANNEL_KEYS = ['rpm', 'map', 'vetable', 'afrtarget', 'afr1', 'afr2',
                'stft1', 'stft2', 'ltft1', 'ltft2', 'inj', 'clt', 'time']
# only used, and only shown, for the steady closed-loop samples of "Fuel trims only"
STEADY_KEYS = ['ltftadd1', 'ltftadd2', 'inj2', 'lambda1', 'lambda2', 'fullload',
               'fuelcut', 'warmup', 'catheat', 'misfire']
CHANNEL_KEYS += STEADY_KEYS

# Web deployment mode (--web / VE_WEB=1): no native dialogs or app window;
# files come in through browser uploads / drag & drop and results are
# downloaded through the browser instead of native Save As dialogs.
WEB_MODE = bool(os.environ.get('VE_WEB') or '--web' in sys.argv[1:])
# Address of a public instance. Only then may search engines list it and do shared
# links get a preview; private instances and the desktop app stay unlisted.
# (docker run --env-file keeps quotes, Compose removes them)
PUBLIC_URL = os.environ.get('VE_PUBLIC_URL', '').strip(' "\'').rstrip('/') if WEB_MODE else ''
MB = 1024 * 1024
# total upload size accepted by /api/upload (guard for public deployments)
MAX_UPLOAD = int(os.environ.get('VE_MAX_UPLOAD_MB', '256')) * MB
if WEB_MODE:
    # Starlette moves uploads above 1 MB to a temporary file; keep them in memory
    # (the second name is the one older versions use)
    MultiPartParser.spool_max_size = MultiPartParser.max_file_size = MAX_UPLOAD + MB
# web mode memory guards: parsed logs of one session / of all sessions together
MAX_SESSION_BYTES = int(os.environ.get('VE_MAX_SESSION_MB', '384')) * MB
MAX_TOTAL_BYTES = int(os.environ.get('VE_MAX_TOTAL_MB', '1024')) * MB


def resource_path(rel):
    base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


def state_store_path():
    d = (os.environ.get('VE_DATA_DIR')
         or os.path.join(os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'),
                         'MS4X-VE-AutoTune'))
    try:
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, 'state.json')
    except OSError:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'state.json')


# -----------------------------------------------------------------------------
# application state — one instance per browser session (web) or a single
# instance for the local desktop user. Web sessions live in RAM only: nothing
# is ever written to disk.
# -----------------------------------------------------------------------------
class AppState:
    def __init__(self):
        self.messages = []
        self.toasts = []                   # errors not yet shown as pop-ups
        self.alock = asyncio.Lock()        # one state change at a time per session
        # definition / binary
        self.builtin = firmware.VERSIONS[0]    # bundled definition in use, None = own XDF
        self.xdf_path = self.builtin
        self.xdf_base, self.xdf_tables = firmware.definition(self.builtin)
        self.ve_tables = find_ve_family(self.xdf_tables)
        self.bin_path = None
        self.bin_data = None
        self.bin_mtime = None
        self.bin_recent = True             # the binary exists as a file of the user
        self.pending_bin = None            # binary that needs another definition
        self.update = None                 # firmware.Transfer waiting to be saved
        self.tuner = Tuner()
        # logs
        self.logs = []                     # list[LogFile]
        self.channels = {}                 # key -> column index or None
        self.map_scale = 100.0
        # analysis
        self.params = dict(PARAM_DEFAULTS)
        self.analysis_valid = False
        self.live = False                  # settings changes re-run the analysis
        self.notes = []                    # [(level, html)] about the last analysis
        self.delay_info = ''
        self.delay_auto = False            # afrDelay was estimated, not typed
        # view / session options
        self.view_mode = 'delta'
        self.show_table = OVERVIEW
        self.corr_mode = 'afr'         # 'afr' | 'afr+trim' | 'trim'
        self.afr_src = 'avg'           # 'avg' | 'b1' | 'b2'
        self.units = 'afr'             # wideband logged as 'afr' or 'lambda'
        self.param_view = None         # None | 'afr' | 'target' | 'lambda' | ('col', idx)
        # tune history: which log already shaped which binary (hashes only)
        self.ledger = []                   # [{'log', 've_in', 've_out', 'bin'}]
        self.reuse_ack = False
        self.version_ack = False           # binary of an unknown firmware version accepted
        # persistence (desktop only — web sessions keep everything in memory)
        self.store = None if WEB_MODE else state_store_path()
        self.recent = {'xdf': [], 'bin': [], 'log': []}
        self.mem_files = {'xdf': [], 'bin': [], 'log': []}   # (name, bytes, mtime)
        self.dirs = {'xdf': '', 'bin': '', 'log': ''}
        self.rules = []                  # custom filter rules
        self.rules_seeded = False
        self.rules_seed_ver = 2          # v2 = '>' throttle-on defaults
        self.last_error = ''
        self._load_store()

    # ---- persistence (desktop; no-ops in web mode) ----
    def _recent_key(self, name):
        """Canonical identity for dedupe: case-insensitive paths on Windows."""
        if not WEB_MODE:
            name = os.path.realpath(os.path.abspath(name))
        return os.path.normcase(name)

    def uploads_dir(self):
        """Desktop: copies of dropped files, one folder per content."""
        return os.path.join(os.path.dirname(os.path.abspath(self.store)), 'uploads')

    def _load_store(self):
        if WEB_MODE or not self.store:
            return
        try:
            data = json.loads(read_bytes_robust(self.store).decode('utf-8'))
            recent = {}
            for k in ('xdf', 'bin', 'log'):
                seen, vals = set(), []
                for p in data.get('recent', {}).get(k, []):
                    if not isinstance(p, str):
                        continue
                    key = self._recent_key(p)
                    if key in seen:
                        continue
                    seen.add(key)
                    vals.append(p)
                    if len(vals) == 10:
                        break
                recent[k] = vals
            self.recent = recent
            self.dirs = {k: data.get('dirs', {}).get(k, '') for k in ('xdf', 'bin', 'log')}
            self.ledger = [e for e in data.get('ledger', []) if isinstance(e, dict)
                           and all(isinstance(e.get(k), str) for k in ('log', 've_in', 've_out'))]
            rules = data.get('rules', [])
            self.rules = [{'col': int(r['col']), 'op': str(r.get('op', '<')),
                           'value': float(r.get('value', 0)), 'name': str(r.get('name', ''))}
                          for r in rules
                          if isinstance(r, dict) and 'col' in r]
            self.rules_seeded = bool(data.get('rules_seeded', False))
            # v1 seeded '<' cut rules; v2 seeds '>' throttle-on rules — retire old defaults
            ver = int(data.get('rules_seed_ver', 1 if self.rules_seeded else 2))
            if (ver < 2 and self.rules and len(self.rules) <= 2
                    and all(r['op'] == '<' and r['value'] in (0.5, 1.0, 2.0)
                            for r in self.rules)):
                self.rules = []
                self.rules_seeded = False
            self.rules_seed_ver = 2
        except OSError:                    # first start
            pass
        except (ValueError, TypeError, KeyError, AttributeError):
            # keep the damaged file: the next save would overwrite it for good
            try:
                os.replace(self.store, self.store + '.damaged')
            except OSError:
                pass
            self.log("!! The stored settings could not be read. Recent files, filter rules and the record of "
                     "logs already used start empty, so check yourself that no log is applied twice.")

    def save_store(self):
        if WEB_MODE or not self.store:
            return
        blob = json.dumps({'recent': self.recent, 'dirs': self.dirs,
                           'rules': self.rules, 'rules_seeded': self.rules_seeded,
                           'rules_seed_ver': self.rules_seed_ver,
                           'ledger': self.ledger[-300:]}, indent=1)
        try:
            write_bytes_robust(self.store, blob.encode('utf-8'))
        except OSError:
            pass

    MEM_FILE_BUDGET = 64 * MB     # per-session cap for remembered uploads

    def push_recent(self, kind, name):
        if not WEB_MODE:
            name = os.path.abspath(name)
        key = self._recent_key(name)
        lst = self.recent.setdefault(kind, [])
        # Drop every spelling of the same file (case/symlink variants), so a
        # stale store can't keep showing it several times.
        lst[:] = [name] + [p for p in lst if self._recent_key(p) != key]
        del lst[10:]
        if not WEB_MODE:
            d = os.path.dirname(name)
            # the folder of a stored copy is no place to open or save files in
            if d and not (self._recent_key(d) + os.sep).startswith(self._recent_key(self.uploads_dir()) + os.sep):
                self.dirs[kind] = d
            self.save_store()

    def remember_file(self, kind, name, data, mtime=None):
        """Web mode: keep uploaded bytes in RAM so recents work within the session."""
        if not WEB_MODE or not data:
            return
        mem = [e for e in self.mem_files.setdefault(kind, []) if e[0] != name]
        mem.insert(0, (name, data, mtime))
        kept, total = [], 0
        for e in mem:
            if total + len(e[1]) <= self.MEM_FILE_BUDGET:
                kept.append(e)
                total += len(e[1])
        self.mem_files[kind] = kept

    def session_file(self, kind, name):
        """(bytes, mtime) of a file uploaded earlier in this session, or None."""
        for n, d, m in self.mem_files.get(kind, []):
            if n == name:
                return d, m
        return None

    def has_data(self):
        return bool(self.logs or not self.builtin or self.bin_data is not None
                    or self.pending_bin)

    def log_bytes(self):
        return sum(c.nbytes for lg in self.logs for c in lg.data.values())

    def mem_bytes(self):
        return (self.log_bytes() + len(self.bin_data or b'')
                + (len(self.update.data) if self.update else 0)
                + sum(len(e[1]) for lst in self.mem_files.values() for e in lst))

    def log(self, msg):
        self.messages.append(msg)
        del self.messages[:-200]
        if msg.startswith('!!'):
            self.toasts.append(msg[2:].strip())
            del self.toasts[:-4]


_DEFAULT_STATE = AppState()
_STATE_CTX = contextvars.ContextVar('ve_session_state', default=None)


class _StateProxy:
    """Routes STATE access to the current browser session (web mode) or to the
    single desktop instance when no session context is active."""
    def __getattr__(self, name):
        st = _STATE_CTX.get()
        return getattr(st if st is not None else _DEFAULT_STATE, name)

    def __setattr__(self, name, value):
        st = _STATE_CTX.get()
        setattr(st if st is not None else _DEFAULT_STATE, name, value)


STATE = _StateProxy()


# -----------------------------------------------------------------------------
# native file dialog: runs in a short-lived SUBPROCESS so the dialog always has
# its own main thread (works identically in windowed/terminal/dev modes).
# -----------------------------------------------------------------------------
def _dialog_process(args):
    """Run this program as a dialog process. Returns the chosen paths; empty after
    cancel and after an error, which is reported."""
    import subprocess
    import tempfile
    outfile = os.path.join(tempfile.gettempdir(), f"ve_dialog_{os.getpid()}_{time.time_ns()}.json")
    cmd = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(__file__)]
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.run(cmd + args + ["--out", outfile], timeout=1800, creationflags=flags,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not os.path.exists(outfile):
            raise RuntimeError(f"the dialog ended unexpectedly (code {proc.returncode})")
        with open(outfile, "r", encoding="utf-8") as f:
            res = json.load(f)
        if isinstance(res, dict):
            raise RuntimeError(res["error"])
        return [str(p) for p in res if p]
    except Exception as e:  # noqa: BLE001
        STATE.log(f"!! {'Saving failed' if '--save' in args else 'File dialog error'}: {e}")
        return []
    finally:
        try:
            os.remove(outfile)
        except OSError:
            pass


def _pick_via_subprocess(kind, initial_dir):
    return _dialog_process(["--pick", kind, "--dir", initial_dir or ""])


def request_files(kind):
    """Blocking call (worker thread) that opens the native dialog via subprocess."""
    return _pick_via_subprocess(kind, STATE.dirs.get(kind, ""))


def pick_files(kind):
    """Open the native Windows file dialog (runs in the child process's MAIN thread).

    Returns a list of selected paths (empty on cancel)."""
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    root.lift()
    root.update_idletasks()
    try:
        if kind == "logs":
            paths = filedialog.askopenfilenames(
                parent=root, title="Select CSV or XDL datalogs",
                initialdir=STATE.dirs.get("log") or None,
                filetypes=[("Datalogs", ("*.csv", "*.xdl")), ("All files", "*.*")])
            result = list(paths)
        else:
            p = filedialog.askopenfilename(
                parent=root,
                title="Select XDF definition" if kind == "xdf" else "Select binary",
                initialdir=STATE.dirs.get(kind) or None,
                filetypes=([("XDF definitions", "*.xdf"), ("All files", "*.*")]
                           if kind == "xdf" else
                           [("Binaries", "*.bin"), ("All files", "*.*")]))
            result = [p] if p else []
    finally:
        root.destroy()
    return result


# -----------------------------------------------------------------------------
# helpers: loading, validation
# -----------------------------------------------------------------------------
def _inputs_changed():
    """Files changed: old results no longer belong to what is loaded."""
    STATE.analysis_valid = False
    STATE.live = False
    STATE.reuse_ack = False
    STATE.last_error = ''


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def load_xdf(path=None, *, name=None, data=None, mtime=None):
    """Load the definition from disk (desktop) or from in-memory bytes (web)."""
    disp = name or path
    base_name = os.path.basename(disp)
    if data is None:
        try:
            data = read_bytes_robust(path)
        except OSError as e:
            STATE.log(f"!! Could not read XDF: {e}")
            return False
    try:
        base, tables = parse_xdf_data(data)
    except Exception as e:  # noqa: BLE001
        STATE.log(f"!! Could not parse XDF {base_name}: {e}")
        return False
    family = find_ve_family(tables)
    if not family:
        STATE.log(f"!! {base_name} has no MAP-based VE tables (ve_1 … ve_8). "
                  "Use a definition of the MS43X firmware.")
        return False
    bad = unsupported_equation(family, tables)
    if bad:
        STATE.log(f"!! {base_name} cannot be used: the equation \"{bad[1]}\" of {bad[0]} is not a plain "
                  "scale such as 0.5*X or X/1024.")
        return False
    STATE.push_recent('xdf', disp)
    STATE.remember_file('xdf', disp, data, mtime)
    STATE.log(f"XDF loaded: {base_name} ({len(tables)} tables, "
              f"base offset 0x{base & 0xFFFFFFFF:X}, {len(family)} VE tables)")
    _use_definition(disp, base, tables, family)
    return True


def use_builtin(version):
    """Switch to a bundled definition; load_bin() picks its 64K or 512K layout."""
    base, tables = firmware.definition(version)
    STATE.log(f"Definition: {version} (built in)")
    _use_definition(version, base, tables, find_ve_family(tables), version)


def _use_definition(disp, base, tables, family, builtin=None):
    """Put a definition into use and (re)read the binary with it."""
    STATE.builtin = builtin
    STATE.xdf_path = disp
    STATE.xdf_base = base
    STATE.xdf_tables = tables
    STATE.ve_tables = family
    _inputs_changed()
    if STATE.pending_bin:
        pend, STATE.pending_bin = STATE.pending_bin, None
        load_bin(**pend, match=False)
    elif STATE.bin_data is not None:
        kept = {'path': STATE.bin_path, 'data': STATE.bin_data, 'mtime': STATE.bin_mtime}
        STATE.bin_path = STATE.bin_data = None
        STATE.tuner = Tuner()
        load_bin(**kept, match=False, recent=STATE.bin_recent)


def load_bin(path=None, *, name=None, data=None, mtime=None, match=True, recent=True):
    """Load the binary from disk (desktop) or from in-memory bytes (web).
    match: let a bundled definition follow the version named in the file.
    recent: False for data that does not exist as a file of the user."""
    disp = name or path
    base_name = os.path.basename(disp)
    if data is None:
        try:
            data = read_bytes_robust(path)
        except OSError as e:
            STATE.log(f"!! Could not read binary: {e}")
            return False
        mtime = _mtime(path)
    builtin, base, tables, family = STATE.builtin, STATE.xdf_base, STATE.xdf_tables, STATE.ve_tables
    if builtin:                            # follow the version and size of the file
        builtin = match and firmware.version_of(data) or builtin
        base, tables = firmware.definition(builtin, len(data) == firmware.CAL_SIZE)
        family = find_ve_family(tables)
    maxend = max(td.addr + td.nbytes for td in family)
    tuner = Tuner()
    try:
        if maxend > len(data) or min(td.addr for td in family) < 0:
            raise ValueError(f"needs 0x{maxend:X} bytes, has 0x{len(data):X}. "
                             "Mixed up the 64K and 512K definitions?")
        tuner.read_tables(data, family, resolve_axis(family[0].axes['x'], tables),
                          resolve_axis(family[0].axes['y'], tables))
    except ValueError as e:
        if builtin:
            return _wait_for_definition(path, name, data, mtime)
        STATE.log(f"!! {base_name} does not fit this XDF: {e}")
        return False
    if builtin:
        if builtin != STATE.builtin:
            STATE.log(f"{base_name} is {builtin} — switched to that definition.")
        STATE.builtin = STATE.xdf_path = builtin
        STATE.xdf_base, STATE.xdf_tables, STATE.ve_tables = base, tables, family
    STATE.tuner = tuner
    STATE.version_ack = False
    STATE.pending_bin = STATE.update = None
    STATE.bin_recent = recent
    STATE.bin_path = disp
    STATE.bin_data = data
    STATE.bin_mtime = mtime
    if STATE.show_table > len(STATE.ve_tables):
        STATE.show_table = OVERVIEW
    _inputs_changed()
    if recent:
        STATE.push_recent('bin', disp)
        STATE.remember_file('bin', disp, data, mtime)
    t = tuner
    STATE.log(f"Binary loaded: {base_name} ({len(data)//1024} KB, "
              f"{'big' if t.big else 'little'}-endian, MAP {t.map_ax.min():.0f}-{t.map_ax.max():.0f} kPa, "
              f"RPM {t.rpm_ax.min():.0f}-{t.rpm_ax.max():.0f})")
    if version_unknown():
        STATE.log(f"!! {base_name} does not name a known MS43X version. It is read with the {builtin} definition, "
                  "which may be the wrong one.")
    return True


def version_unknown():
    """A bundled definition reads a binary that does not say it belongs to it."""
    return bool(STATE.builtin and STATE.bin_data is not None
                and firmware.version_of(STATE.bin_data) is None)


def _wait_for_definition(path, name, data, mtime):
    """No bundled definition fits: keep the file until the user adds the right XDF."""
    base_name = os.path.basename(name or path)
    if STATE.bin_data is not None:
        STATE.log(f"!! {base_name} is not an MS43X binary the built-in definitions can read. "
                  "Add its own XDF first.")
        return False
    STATE.pending_bin = {'path': path, 'name': name, 'data': data, 'mtime': mtime}
    STATE.log(f"!! {base_name} does not fit the built-in definitions. Add its XDF to read it.")
    return True


def add_log_paths(paths):
    """Desktop: add logs from file paths."""
    paths = [p.strip().strip('"') for p in paths]
    return _add_logs([(p, None, _mtime(p)) for p in paths if p])


def add_log_files(files):
    """Web: add logs from (name, bytes, mtime) tuples — nothing touches disk."""
    return _add_logs(list(files))


def _add_logs(items):
    added = rejected = 0
    for disp, data, mtime in items:
        base_name = os.path.basename(disp)
        lf = LogFile(disp) if data is None else LogFile(None, name=disp, data=data)
        lf.mtime = mtime
        if lf.error or not lf.rows:
            STATE.log(f"!! Could not read log {base_name}: {lf.error or 'no data rows'}")
            rejected += 1
            continue
        if any(lg.digest == lf.digest for lg in STATE.logs):
            STATE.log(f"{base_name} is already loaded — skipped.")
            continue
        if STATE.logs and not STATE.logs[0].header_matches(lf):
            STATE.log(f"!! Rejected {base_name}: its columns differ from "
                      f"{os.path.basename(STATE.logs[0].path)} — all logs must share identical columns.")
            rejected += 1
            continue
        if WEB_MODE and STATE.log_bytes() + sum(c.nbytes for c in lf.data.values()) > MAX_SESSION_BYTES:
            STATE.log(f"!! {base_name} does not fit: a session can hold "
                      f"{MAX_SESSION_BYTES // MB} MB of log data. Remove a log first.")
            rejected += 1
            continue
        first = not STATE.logs
        STATE.logs.append(lf)
        if first:
            _new_log_layout()
        STATE.push_recent('log', disp)
        STATE.remember_file('log', disp, data or b'', mtime)
        STATE.log(f"Log added: {base_name} ({lf.rows:,} rows, {len(lf.header)} columns)")
        added += 1
    if added:
        _inputs_changed()
    return added, rejected


def _new_log_layout():
    """First log of a set: detect channels and units, re-attach the filter rules.
    Further logs share its columns, so manual mapping survives adding them."""
    lg = STATE.logs[0]
    STATE.channels = guess_channels(lg.header, lg.units)
    _detect_map_scale()
    STATE.param_view = None
    if STATE.delay_auto:                   # estimated for another logger
        STATE.params['afrDelay'] = 0
        STATE.delay_auto = False
    STATE.delay_info = ''
    _detect_units()
    _bind_rules()
    _seed_rules()


def _detect_map_scale():
    lg, ci = STATE.logs[0], STATE.channels.get('map')
    STATE.map_scale = guess_map_scale(lg.header, ci, lg.units,
                                      _column_values(ci) if ci is not None else None)


def _detect_units():
    """Switch between AFR and lambda according to what the wideband channel holds."""
    for k in ('afr1', 'afr2'):
        ci = STATE.channels.get(k)
        lam = looks_like_lambda(_column_values(ci)) if ci is not None else None
        if lam is None:
            continue
        units = 'lambda' if lam else 'afr'
        if units != STATE.units:
            STATE.units = units
            STATE.log(f"Wideband channel reads {'lambda' if lam else 'AFR'} — unit switched automatically.")
        return


def _bind_rules():
    """Rules belong to a column NAME. Re-resolve their indices for this log
    layout, so 'pedal > 1' can never turn into some other column."""
    header = STATE.logs[0].header
    for r in STATE.rules:
        if not r.get('name'):                  # rule stored by an old version
            if 0 <= r['col'] < len(header):
                r['name'] = header[r['col']].strip()
            continue
        idx = find_column(header, r['name'])
        if idx is None:
            r['col'] = -1
            STATE.log(f"!! Filter rule \"{r['name']} {r['op']} {r['value']:g}\" is inactive: "
                      "this log has no such column.")
        else:
            r['col'] = idx


def _new_rule(col, op, value):
    STATE.rules.append({'col': int(col), 'op': op, 'value': float(value),
                        'name': STATE.logs[0].header[int(col)].strip()})


def _seed_rules():
    """First-ever log load: seed a default throttle filter — keep only samples
    where the driver is actually on the gas (pedal/TPS above a threshold)."""
    if STATE.rules_seeded or STATE.rules or not STATE.logs:
        return
    STATE.rules_seeded = True
    nh = [_norm(h) for h in STATE.logs[0].header]
    seeds = [('accelerator pedal', '>', 1.0), ('accel pedal', '>', 1.0), ('tps', '>', 0.5)]
    for needle, op, value in seeds:
        idx = next((i for i, n in enumerate(nh) if needle in n), None)
        if idx is not None:
            _new_rule(idx, op, value)
            STATE.log(f"Default filter rule: {STATE.logs[0].header[idx].strip()} {op} {value} "
                      "(keep only throttle-on samples — edit in Sample filters)")
            break
    STATE.save_store()


def steady_only():
    """Fuel trims only, restricted to steady closed-loop samples."""
    return STATE.corr_mode == 'trim' and STATE.params['steady']


def trim_banks():
    """Banks whose trims are used in trims-only mode. An engine with one upstream sensor
    logs a constant for the other bank; averaging it in would halve the correction."""
    chosen = {'b1': ('1',), 'b2': ('2',)}.get(STATE.afr_src, ('1', '2'))

    def logged(b):
        return any(STATE.channels.get(k + b) is not None for k in ('stft', 'ltft'))

    def moving(b):
        ci = STATE.channels.get('stft' + b)
        return ci is not None and any(lambda_trims.moves(lg.data[ci]) for lg in STATE.logs if ci in lg.data)
    have = tuple(b for b in chosen if logged(b)) or tuple(b for b in ('1', '2') if logged(b)) or chosen
    if len(have) == 2:
        have = tuple(b for b in have if moving(b)) or have
    return have


def shown_channels():
    return [k for k in CHANNEL_KEYS if steady_only() or hybrid_on() or k not in STEADY_KEYS]


def hybrid_on():
    """Wideband + stock sensors, told apart into closed and open loop."""
    return STATE.corr_mode == 'afr+trim' and STATE.params['hybrid']


def stock_banks():
    """Banks the ECU really controls. The wideband's bank selection does not apply."""
    def moving(b):
        ci = STATE.channels.get('stft' + b)
        return ci is not None and any(lambda_trims.moves(lg.data[ci]) for lg in STATE.logs if ci in lg.data)
    logged = tuple(b for b in ('1', '2') if STATE.channels.get('stft' + b) is not None)
    return tuple(b for b in logged if moving(b)) or logged or ('1', '2')


def wideband_in_volts():
    """True when a mapped wideband channel holds the input voltage, not a mixture
    (the MS4X ADX logs the lambda inputs in volts until its conversion is changed)."""
    for key in ('afr1', 'afr2'):
        ci = STATE.channels.get(key)
        if ci is None:
            continue
        for lg in STATE.logs:
            if ci not in lg.data:
                continue
            name = _norm(lg.header[ci]).split()
            unit = (lg.units[ci] if ci < len(lg.units) else '').strip().lower()
            raw = 'downstream' in name and 'afr' not in name       # the ADX channel name
            volts = raw or lg.header[ci].strip().lower().endswith('(v)') or unit in ('v', 'volt', 'volts')
            values = lg.col(ci)
            values = values[np.isfinite(values)]
            if volts and len(values) and values.max() <= 5.05:
                return True
    return False


def missing_channels():
    """Human-readable list of what the current correction mode still needs."""
    ch = STATE.channels
    out = [CHANNEL_LABELS[k].rstrip(' *') for k in ('rpm', 'map', 'vetable')
           if ch.get(k) is None]
    if STATE.corr_mode in ('afr', 'afr+trim'):
        if ch.get('afrtarget') is None:
            out.append(CHANNEL_LABELS['afrtarget'].rstrip(' *'))
        if ch.get('afr1') is None and ch.get('afr2') is None:
            out.append('Wideband AFR (either bank)')
        elif wideband_in_volts():
            out.append('Wideband as AFR or lambda (the mapped channel is in volts: '
                       'change its conversion in the logger)')
        if hybrid_on():
            out += [CHANNEL_LABELS[k] for k in lambda_trims.required_channels(stock_banks()) if ch.get(k) is None]
    elif all(ch.get(k) is None for k in ('stft1', 'stft2', 'ltft1', 'ltft2')):
        out.append('Fuel trims (STFT or LTFT)')
    elif steady_only():
        out += [CHANNEL_LABELS[k] for k in lambda_trims.required_channels(trim_banks()) if ch.get(k) is None]
    return out


def channels_ok():
    return bool(STATE.logs) and not missing_channels()


def ready():
    return bool(STATE.ve_tables) and STATE.bin_data is not None and channels_ok()


def _column_values(idx):
    """Concatenated raw values of log column idx across all logs."""
    parts = [lg.data[idx] for lg in STATE.logs if idx in lg.data]
    return np.concatenate(parts) if parts else None


def _to_afr(values, force=None):
    """Convert to AFR; force=None decides by the values themselves."""
    lam = looks_like_lambda(values) if force is None else force
    return values * STATE.params['stoich'] if lam else values


def gather_samples(p, delay_s=None):
    """Per-sample arrays for the tuner from all logs: AFR units, seconds, kPa.
    Conditioning happens log by log so nothing crosses a file boundary."""
    delay_s = p['afr_delay'] / 1000.0 if delay_s is None else delay_s
    ch = STATE.channels
    head = STATE.logs[0]
    use_afr = p['corr_mode'] in ('afr', 'afr+trim')
    banks = {'b1': ('1',), 'b2': ('2',)}.get(STATE.afr_src, ('1', '2'))

    def pick(keys):
        """Selected bank(s); fall back to the other one if it was not logged."""
        if any(ch.get(k + b) is not None for k in keys for b in banks):
            return banks
        return ('1', '2')
    banks = pick(('afr',)) if use_afr else trim_banks()

    target_lambda = None
    if ch.get('afrtarget') is not None:
        target_lambda = looks_like_lambda(_column_values(ch['afrtarget']))
    ti = ch.get('time')
    parts = collections.defaultdict(list)
    for lid, lg in enumerate(STATE.logs):
        nan = np.full(lg.rows, np.nan)

        def col(key):
            ci = ch.get(key)
            return lg.col(ci) if ci is not None else None
        t = col('time')
        if t is not None:
            t = time_to_seconds(t, lg.header[ti], lg.units[ti] if ti < len(lg.units) else '')
        afr = trim = target = None
        trims = []
        for b in banks:
            known = [np.nan_to_num(c) for c in (col('stft' + b), col('ltft' + b)) if c is not None]
            trims.append(sum(known) if known else None)
        if use_afr:
            afrs = []
            for b in banks:
                a = col('afr' + b)
                if a is not None:
                    # unit first, plausibility after: lambda 0.9 is not an AFR of 0.9
                    a = _to_afr(a, STATE.units == 'lambda')
                    if delay_s > 0 and t is not None:
                        a = shift_earlier(a, t, delay_s)
                afrs.append(a)
            afr, trim = combine_banks(afrs, trims, p['afr_min'], p['afr_max'])
            target = _to_afr(col('afrtarget'), bool(target_lambda))
            if p['corr_mode'] == 'afr+trim' and p.get('hybrid'):
                sbanks = stock_banks()
                sig = {k: col(k) for k in ['rpm', 'clt', 'stft1', 'stft2', 'ltft1', 'ltft2'] + STEADY_KEYS}
                sig.update(mapkpa=col('map') * STATE.map_scale, avt=col('vetable'), inj1=col('inj'),
                           target=target)
                clock = nan if t is None else t
                totals, closed_code = lambda_trims.condition(sig, clock, p['clt_min'], p['inj_min'],
                                                             p['stoich'], sbanks)
                seen = {'1': ('1',), '2': ('2',)}.get(p['wb_sees'], sbanks)
                open_code, open_trim = wb_hybrid.open_loop(sig, clock, delay_s, p['clt_min'],
                                                           p['inj_min'], sbanks, seen)
                kind, code = wb_hybrid.classify(closed_code, open_code)
                check = afr
                lean = wb_hybrid.leanest([a for a in afrs if a is not None], check,
                                         p['afr_min'], p['afr_max'])
                afr = np.where(kind == wb_hybrid.OPEN, lean, check)
                trim = np.where(kind == wb_hybrid.OPEN, open_trim, np.mean(np.vstack(totals), axis=0))
                for key, val in (('kind', kind), ('trim_code', code), ('wb_check', check),
                                 ('trim1', totals[0]), ('trim2', totals[-1])):
                    parts[key].append(val)
        else:
            if p['steady']:
                sig = {k: col(k) for k in ['rpm', 'clt', 'stft1', 'stft2', 'ltft1', 'ltft2'] + STEADY_KEYS}
                sig.update(mapkpa=col('map') * STATE.map_scale, avt=col('vetable'), inj1=col('inj'))
                if col('afrtarget') is not None:
                    target = sig['target'] = _to_afr(col('afrtarget'), bool(target_lambda))
                trims, code = lambda_trims.condition(sig, nan if t is None else t, p['clt_min'],
                                                     p['inj_min'], p['stoich'], banks)
                parts['trim_code'].append(code)
            trims = [x for x in trims if x is not None]
            trim = np.mean(np.vstack(trims), axis=0)
            parts['trim1'].append(trims[0])
            parts['trim2'].append(trims[-1])
        for key, val in (('rpm', col('rpm')), ('mapkpa', col('map') * STATE.map_scale),
                         ('avt', col('vetable')), ('afr', afr), ('target', target),
                         ('trim', trim), ('inj', col('inj')), ('clt', col('clt')), ('time', t),
                         ('log_id', np.full(lg.rows, lid))):
            parts[key].append(nan if val is None else val)
    out = {k: np.concatenate(v) for k, v in parts.items()}
    for k in ('trim', 'inj', 'clt', 'time'):
        if not np.isfinite(out[k]).any():
            out[k] = None
    return out


def wideband_sees():
    """Which bank(s) the wideband measures: '1', '2', 'both' or None (one sensor,
    position not said - it may sit behind the collectors)."""
    if STATE.afr_src in ('b1', 'b2'):
        return STATE.afr_src[1]
    if STATE.channels.get('afr1') is not None and STATE.channels.get('afr2') is not None:
        return 'both'
    return None


def tuner_params():
    """The tuner's snake_case parameters from the session settings."""
    s = STATE.params
    p = {
        'rpm_min': min(s['rpmMin'], s['rpmMax']), 'rpm_max': max(s['rpmMin'], s['rpmMax']),
        'afr_min': min(s['lamMin'], s['lamMax']) * s['stoich'],
        'afr_max': max(s['lamMin'], s['lamMax']) * s['stoich'],
        'use_clt': s['useClt'], 'clt_min': s['cltMin'],
        'use_dfco': s['useDfco'], 'inj_min': s['injMin'],
        'use_transient': s['useTrans'], 'trans_rpm': s['transRpm'], 'trans_map': s['transMap'],
        'afr_delay': s['afrDelay'],
        'strength': s['strength'], 'max_change': s['maxChange'],
        'min_samples': s['minSamples'], 'smoothing': s['smoothing'],
        'blend_tables': s['blend'], 'stoich': s['stoich'],
        'corr_mode': STATE.corr_mode, 'steady': s['steady'], 'hybrid': s['hybrid'],
        'wb_sees': wideband_sees(),
        'max_lean': s['maxLean'], 'lean_kpa': s['leanMap'], 'bank_split': s['bankSplit'],
    }
    # resolve custom filter rules to per-sample value arrays
    p['rules'] = []
    for r in STATE.rules:
        vals = _column_values(r['col']) if r['col'] >= 0 else None
        if vals is not None:
            p['rules'].append({'name': r['name'], 'vals': vals, 'op': r['op'],
                               'value': r['value']})
    return p


def run_analysis():
    """Analyze with the current settings. Returns True when results are valid."""
    STATE.analysis_valid = False
    if not ready():
        miss = missing_channels() if STATE.logs else []
        STATE.last_error = (f"Channel mapping is incomplete — missing: {', '.join(miss)}." if miss
                            else 'Load a definition, a binary and at least one log first.')
        STATE.log(f"!! {STATE.last_error}")
        return False
    p = tuner_params()
    samples = gather_samples(p)
    STATE.tuner.analyze(samples, p)
    STATE.tuner.apply(p)
    STATE.analysis_valid = True
    STATE.live = True
    STATE.last_error = ''
    st = STATE.tuner.stats
    reasons = ", ".join(f"{k}: {v:,}" for k, v in st['reasons'].items() if v) or "none"
    STATE.log(f"Analyzed {st['used']:,}/{st['total']:,} samples ({p['corr_mode']} mode). "
              f"Excluded: {reasons}")
    STATE.notes = _analysis_notes(p, samples)
    return True


TRIM_WARNING = 2.0                         # %, mean trim that is worth a remark


def _analysis_notes(p, samples):
    """Sanity checks worth telling the user about: [(level, html)]."""
    notes = []
    tun, st = STATE.tuner, STATE.tuner.stats
    use_afr = p['corr_mode'] != 'trim'
    wide = None
    if use_afr:
        ci = STATE.channels.get('afr1')
        ci = STATE.channels.get('afr2') if ci is None else ci
        wide = looks_like_lambda(_column_values(ci))
    if wide is not None and wide != (STATE.units == 'lambda'):
        notes.append(('bad', f"The wideband channel looks like <b>{'lambda' if wide else 'AFR'}</b>, but "
                             f"“wideband reads” is set to {'lambda' if STATE.units == 'lambda' else 'AFR'}. "
                             "Change it in Correction source."))
    if not st['used']:
        worst = max(st['reasons'], key=st['reasons'].get, default='')
        notes.append(('bad', "No sample passed the filters, so nothing was tuned. Most were excluded by "
                             f"<b>{esc(worst)}</b>."))
    elif int((sum(np.asarray(w).sum(axis=1) for w in tun.W) > 0).sum()) <= 1:
        notes.append(('bad', "All samples landed in one MAP row — check the <b>Manifold pressure</b> channel "
                             "and its unit."))
    lost = st['reasons'].get('MAP implausible', 0)
    if lost > 0.05 * st['total']:
        notes.append(('bad', f"{lost:,} samples have a manifold pressure outside {MAP_KPA[0]:g}–{MAP_KPA[1]:g} kPa. Check "
                             "the <b>Manifold pressure</b> channel and its unit under Channel mapping."))
    lost = st['reasons'].get('VE table out of range', 0)
    if lost > 0.01 * st['total']:
        notes.append(('warn', f"{lost:,} samples were left out because their <b>Active VE table</b> is not between 1 and "
                              f"{tun.nt}. Check that channel if this is unexpected."))
    trim = samples.get('trim')
    if p['corr_mode'] == 'afr' and trim is not None and st['used']:
        # mean per cell first: a trim that only swings around zero is harmless
        mean, weight = tun.param_means(trim[tun.stored['mask']])
        size = float((np.abs(mean) * weight).sum() / weight.sum())
        if size >= TRIM_WARNING:
            notes.append(('warn', f"The fuel trims were active in these logs ({size:.1f}% on average), but <b>Wideband AFR</b> "
                                  "ignores them. The part of the error they already correct is missing from the result. "
                                  '<button class="linkbtn" data-on:click="@post(\'/api/corrmode/afr+trim\')">'
                                  "Use AFR × fuel trims</button>"))
    if p['corr_mode'] != 'afr' and (trim is None or np.nanmax(np.abs(trim)) < 0.01):
        notes.append(('bad' if p['corr_mode'] == 'trim' else 'info',
                      "All fuel trims in these logs are zero"
                      + (" — there is nothing to learn from in trims-only mode." if p['corr_mode'] == 'trim'
                         else ", so the result equals plain AFR ÷ target.")))
    if p['use_transient'] and samples.get('time') is None:
        notes.append(('warn', "The transient filter needs a <b>Timestamp</b> channel and is not active."))
    if use_afr and p['afr_delay'] > 0 and samples.get('time') is None:
        notes.append(('warn', "Wideband delay compensation needs a <b>Timestamp</b> channel and is not active."))
    if use_afr and p['afr_delay'] <= 0 and samples.get('time') is not None:
        notes.append(('info', "Wideband delay compensation is off: readings are matched to the operating point "
                              "at the moment they were logged, not the one that caused them. "
                              '<button class="linkbtn" data-on:click="@post(\'/api/delay/estimate\')">'
                              "Estimate the delay from these logs</button>"))
    if p['corr_mode'] == 'trim':
        notes += _trim_notes(p, samples, tun, st)
    elif st.get('hybrid'):
        notes += _hybrid_notes(p, samples, tun, st)
    for r in STATE.rules:
        if r['col'] < 0:
            notes.append(('warn', f"Filter rule <b>{esc(r['name'])} {esc(r['op'])} {r['value']:g}</b> is inactive: "
                                  "the logs have no such column."))
    return notes


def _trim_notes(p, samples, tun, st):
    """What a calibration from the fuel trims cannot see, and what looks wrong."""
    ch, banks, notes = STATE.channels, trim_banks(), []
    if p['steady'] and samples.get('time') is None:
        notes.append(('bad', "The <b>Timestamp</b> channel has no usable numbers (seconds or milliseconds), so steady "
                             "closed-loop samples cannot be found."))
    rich = st['reasons'].get('full load / enrichment', 0)
    if p['steady'] and samples.get('target') is not None and rich > 0.5 * st['total']:
        usual = float(np.nanmedian(samples['target']))
        notes.append(('bad', f"Most samples count as enrichment: the logged AFR target is usually {usual:.1f}, but the "
                             f"<b>stoich AFR</b> is {p['stoich']:g}. Set it to the value of your fuel in Correction source."))
    if STATE.afr_src == 'avg' and len(banks) == 1:
        other = '2' if banks == ('1',) else '1'
        why = ('is not in the logs' if ch.get('stft' + other) is None else 'never moves in these logs')
        notes.append(('warn', f"Only <b>bank {banks[0]}</b> is used, because the STFT of bank {other} {why}. That is right for "
                              "an engine with one upstream lambda sensor. Otherwise check the sensor and the logger."))
    if not st['used']:
        return notes
    lean = min(p['max_lean'], p['max_change'])
    notes.append(('info', "Fuel trims only measure closed loop: <b>full throttle is not calibrated</b>. At most "
                          f"{lean:g}% fuel is removed from a cell per pass and none from {p['lean_kpa']:g} kPa on (both can "
                          "be changed in Correction source). After flashing, reset the fuel adaptations and record a new log."))
    held = sum(ts['held'] for ts in tun.table_stats)
    if held:
        notes.append(('warn', f"{held:,} cells at {p['lean_kpa']:g} kPa and above ask for less fuel and were <b>not</b> leaned."))
    n = sum(ts['split'] for ts in tun.table_stats)
    if n:
        notes.append(('warn', f"{n:,} cells were left unchanged because the banks differ by more than {p['bank_split']:g}% there."))
    b1, b2 = st.get('bank_means', (0.0, 0.0))
    if abs(b1 - b2) > 5.0:
        notes.append(('bad', f"<b>The banks disagree:</b> bank 1 {b1:+.1f}%, bank 2 {b2:+.1f}%. Look for a vacuum "
                             "or exhaust leak, an injector or a sensor fault before tuning."))
    if not p['steady']:
        return notes
    if max(abs(b1), abs(b2)) > 15.0:
        each = ', '.join(f'bank {b} {v:+.1f}%' for b, v in zip(banks, (b1, b2)))
        notes.append(('bad', f"<b>Very large fuel trims</b> ({each}). Check for a "
                             "mechanical fault and the sensor settings before flashing."))
    if st['reasons'].get('misfire'):
        notes.append(('bad', f"Misfires are in these logs ({st['reasons']['misfire']:,} samples). Fix them first."))
    if any(ch.get('lambda' + b) is None for b in banks):
        notes.append(('warn', "No <b>Lambda Control</b> flags in the log: closed loop is judged from the STFT "
                              "movement only, which lets some open-loop samples through. Add them to the logger."))
    if ch.get('inj') is None:
        notes.append(('warn', "No <b>Injection time</b>: fuel cuts are only recognised from the flags and trims."))
    if any(ch.get('ltftadd' + b) is None for b in banks):
        notes.append(('warn', "The <b>additive adaptation</b> is not logged: idle cells are less reliable."))
    n = sum(ts['noisy'] for ts in tun.table_stats)
    if n:
        notes.append(('warn', f"{n:,} cells were left unchanged because their samples disagree too much."))
    if st.get('dt', 0) > 0.5:
        notes.append(('warn', f"The log rate is low (one row every {st['dt']:.1f} s). Log fewer channels."))
    return notes


def _hybrid_notes(p, samples, tun, st):
    """What the wideband + stock sensor calibration found out, and what looks wrong."""
    ch, banks, notes = STATE.channels, stock_banks(), []
    if samples.get('time') is None:
        notes.append(('bad', "The <b>Timestamp</b> channel has no usable numbers, so closed and open loop "
                             "cannot be told apart."))
    if not st['used']:
        return notes
    if st.get('lean_high'):
        notes.append(('bad', f"<b>DANGER:</b> {st['lean_high']:,} open-loop samples at {p['lean_kpa']:g} kPa and above "
                             f"are leaner than lambda {wb_hybrid.LEAN_LAMBDA:g}. Stop full-load runs and check the "
                             "fuel supply and the sensor."))
    seen = st.get('wb_offset')
    rejected = st['reasons'].get(wb_hybrid.REJECTED, 0)
    if seen is None:
        notes.append(('warn', f"Less than {wb_hybrid.WB_CHECK_S:g} s of steady closed loop: the wideband could not be "
                              "checked, so open-loop readings can only <b>add</b> fuel."))
    elif abs(seen - 1) > wb_hybrid.WB_REJECT:
        notes.append(('bad', f"<b>The wideband does not agree with the stock sensors:</b> it reads lambda {seen:.2f} "
                             f"where they hold 1.00. {rejected:,} open-loop samples were not used. Check the sensor, "
                             "its conversion in the logger and exhaust leaks."))
    elif abs(seen - 1) > wb_hybrid.WB_WARN:
        notes.append(('warn', f"In closed loop the wideband reads lambda {seen:.3f}. " + (
            "It reads rich, so open-loop readings were corrected towards more fuel."
            if seen < 1 else "It reads lean; its readings were left as they are.")
            + " Nothing is leaned at high load until it agrees within 3%."))
    else:
        notes.append(('info', f"Wideband check: it reads lambda {seen:.3f} while the stock sensors hold 1.00."))
    lean = min(p['max_lean'], p['max_change'])
    notes.append(('info', f"Used {st.get('closed_s', 0):,.0f} s of closed loop (stock sensors) and "
                          f"{st.get('open_s', 0):,.0f} s of open loop (wideband). At most {lean:g}% fuel is removed "
                          f"from a cell per pass; from {p['lean_kpa']:g} kPa on at most "
                          f"{min(lean, wb_hybrid.HIGH_LEAN):g}%, and only on wideband evidence. After flashing, reset "
                          "the fuel adaptations and record a new log."))
    if not st.get('open_n'):
        notes.append(('info', "No usable open-loop samples: <b>full load was not tuned</b>."))
    b1, b2 = st.get('bank_means', (0.0, 0.0))
    if abs(b1 - b2) > 5.0:
        notes.append(('bad', f"<b>The banks disagree:</b> bank 1 {b1:+.1f}%, bank 2 {b2:+.1f}%. Look for a vacuum "
                             "or exhaust leak, an injector or a sensor fault before tuning."))
    if max(abs(b1), abs(b2)) > 15.0:
        notes.append(('bad', f"<b>Very large fuel trims</b> (bank 1 {b1:+.1f}%, bank 2 {b2:+.1f}%). Check for a "
                             "mechanical fault and the sensor settings before flashing."))
    if st.get('boost', 1.0) > 1.001 and st.get('open_n'):
        notes.append(('info', f"The banks differ, so open-loop samples got {100 * (st['boost'] - 1):.1f}% more fuel "
                              "for the leaner bank."))
    if st['reasons'].get('misfire') or st['reasons'].get('open loop: misfire'):
        notes.append(('bad', "Misfires are in these logs. Fix them first."))
    if any(ch.get('lambda' + b) is None for b in banks) or ch.get('fullload') is None:
        notes.append(('warn', "Add the <b>Lambda Control</b> and <b>Full Load</b> flags to the logger: without them "
                              "closed and open loop are judged from the STFT movement only."))
    if ch.get('inj') is None:
        notes.append(('warn', "No <b>Injection time</b>: fuel cuts are only recognised from the flags and trims."))
    for key, text in (('split', f"the banks differ by more than {p['bank_split']:g}% there"),
                      ('conflict', "closed and open loop ask for very different corrections"),
                      ('noisy', "their samples disagree too much")):
        n = sum(ts[key] for ts in tun.table_stats)
        if n:
            notes.append(('warn', f"{n:,} cells were left unchanged because {text}."))
    held = sum(ts['held'] for ts in tun.table_stats)
    if held:
        notes.append(('warn', f"{held:,} cells at {p['lean_kpa']:g} kPa and above ask for much less fuel and were "
                              "held back."))
    if st.get('dt', 0) > 0.5:
        notes.append(('warn', f"The log rate is low (one row every {st['dt']:.1f} s). Log fewer channels."))
    return notes


DELAY_STEPS = np.arange(0, 1001, 25)       # ms


def estimate_delay():
    """Find the wideband delay that makes samples of the same cell agree best.
    Returns (delay_ms or None, message)."""
    if not ready() or STATE.corr_mode == 'trim':
        return None, 'The delay can only be estimated with wideband data and all channels mapped.'
    # judged on every sample with AFR / target x trims, whatever its loop state
    p = dict(tuner_params(), hybrid=False)
    tun = STATE.tuner
    curve = []
    for d in DELAY_STEPS:
        s = gather_samples(p, delay_s=d / 1000.0)
        if s['time'] is None:
            return None, 'The delay cannot be estimated: the logs have no usable Timestamp channel.'
        mask, _ = tun.filter_samples(s, p)
        if mask.sum() < 500:
            return None, 'Too few usable samples to estimate the delay (at least 500 needed).'
        cells = (np.digitize(s['rpm'][mask], tun.rpm_ax) * 10000
                 + np.digitize(s['mapkpa'][mask], tun.map_ax) * 100
                 + np.rint(s['avt'][mask]).astype(int))
        # judged by the same factor the analysis is going to use
        curve.append(in_cell_scatter(tun.correction(s, mask, p['corr_mode'])[0], cells))
    best = int(np.argmin(curve))
    gain = 1 - curve[best] / curve[0] if curve[0] > 0 else 0
    if best == len(curve) - 1 or gain < 0.03:
        return None, ('No clear delay found in these logs — shifting the wideband does not make the '
                      'samples agree better. The setting was left as it is.')
    ms = int(DELAY_STEPS[best])
    return ms, (f"Wideband delay estimated at {ms} ms: spread within a cell drops from "
                f"{curve[0] * 100:.1f}% to {curve[best] * 100:.1f}%.")


# ---- moving the calibration to another firmware version ----------------------
def update_target():
    """The other firmware version if the loaded binary can be moved there."""
    version = firmware.version_of(STATE.bin_data or b'')
    return next((v for v in firmware.VERSIONS if v != version), None) if version else None


def make_update():
    target = update_target()
    if not target:
        return
    try:
        STATE.update = firmware.transfer(STATE.bin_data, target)
        STATE.log(f"{STATE.update.copied:,} maps moved from {STATE.update.source} to {target}. "
                  "Nothing is saved yet.")
    except firmware.FirmwareError as e:
        STATE.update = None
        STATE.log(f"!! {_name_of(STATE.bin_path)} cannot be moved to {target}: {e}.")


def _name_of(path):
    return os.path.basename(path or '')


def _update_name():
    """File name with the version replaced, or the new version appended."""
    stem = os.path.splitext(_name_of(STATE.bin_path))[0]
    up = STATE.update
    name, n = re.subn(r'MS43X00[12]|MS4X00[12]', up.target, stem, flags=re.IGNORECASE)
    return (name if n else f'{stem}_{up.target}') + '.bin'


# ---- protection against applying a log twice --------------------------------
def reused_logs():
    """Names of loaded logs whose correction is already part of the loaded
    binary, following saved tunes back from its VE tables."""
    if STATE.bin_data is None or not STATE.logs:
        return []
    names = {lg.digest: os.path.basename(lg.path) for lg in STATE.logs}
    todo, seen, hits = [STATE.tuner.ve_hash(STATE.bin_data)], set(), []
    while todo:
        ve = todo.pop()
        if ve in seen:
            continue
        seen.add(ve)
        for e in STATE.ledger:
            if e['ve_out'] == ve:
                todo.append(e['ve_in'])
                if e['log'] in names and names[e['log']] not in hits:
                    hits.append(names[e['log']])
    return hits


def older_logs():
    """Logs last modified before the binary was: possibly from an earlier tune."""
    if not STATE.bin_mtime:
        return []
    return [os.path.basename(lg.path) for lg in STATE.logs
            if lg.mtime and lg.mtime < STATE.bin_mtime - 60]


def reuse_blocked():
    return bool(reused_logs()) and not STATE.reuse_ack


def version_blocked():
    return version_unknown() and not STATE.version_ack


def remember_tune(blob):
    """The tuned binary left the app: note which logs shaped it."""
    tun = STATE.tuner
    ve_in, ve_out = tun.ve_hash(STATE.bin_data), tun.ve_hash(blob)
    if ve_in == ve_out:
        return
    for lg in STATE.logs:
        entry = {'log': lg.digest, 've_in': ve_in, 've_out': ve_out,
                 'bin': os.path.basename(STATE.bin_path or '')}
        if entry not in STATE.ledger:
            STATE.ledger.append(entry)
    del STATE.ledger[:-300]
    STATE.save_store()


def changed_cells():
    if not STATE.analysis_valid:
        return 0
    return sum(int((n != o).sum()) for n, o in zip(STATE.tuner.new_raw, STATE.tuner.orig_raw))


def can_save():
    return changed_cells() > 0 and not reuse_blocked() and not version_blocked()


# -----------------------------------------------------------------------------
# fragments (server-rendered HTML)
# -----------------------------------------------------------------------------
def _post(path):
    return f'data-on:click="@post(\'{path}\')"'


def _base(path):
    return esc(os.path.basename(path)) if path else ''


def meta_frag():
    """Search engine and link preview tags of the page head."""
    out = [f'<meta name="description" content="{esc(APP_SUMMARY)}">']
    if not PUBLIC_URL:
        return out[0] + '<meta name="robots" content="noindex">'
    url = esc(PUBLIC_URL)
    out.append(f'<link rel="canonical" href="{url}/">')
    for key, val in (('type', 'website'), ('site_name', APP_NAME), ('url', f'{url}/'),
                     ('title', 'MS43X VE auto-tuner: VE tables from your datalogs'),
                     ('description', esc(APP_SUMMARY)),
                     ('image', f'{url}/static/preview.png?v={APP_VERSION}'),
                     ('image:width', '1200'), ('image:height', '630'),
                     ('image:alt', 'A VE table coloured by the correction of each cell')):
        out.append(f'<meta property="og:{key}" content="{val}">')
    out.append('<meta name="twitter:card" content="summary_large_image">')
    return '\n'.join(out)


@functools.lru_cache(maxsize=1)
def changelog_frag():
    """CHANGELOG.md as HTML. Knows only the Markdown used there: headings, lists,
    paragraphs, bold, code and links."""
    try:
        with open(resource_path('CHANGELOG.md'), encoding='utf-8') as f:
            lines = f.read().splitlines()
    except OSError:
        return '<p>The changelog is missing.</p>'

    def inline(txt):
        txt = esc(txt)
        txt = re.sub(r'`([^`]+)`', r'<code>\1</code>', txt)
        txt = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', txt)
        return re.sub(r'\[([^\]]+)\]\((https://[^)\s]+)\)',
                      r'<a href="\2" target="_blank" rel="noopener">\1</a>', txt)
    out, in_list = [], False
    for ln in lines:
        item = ln.startswith('- ')
        if in_list != item and (item or ln.strip()):
            out.append('<ul>' if item else '</ul>')
            in_list = item
        if item:
            out.append(f'<li>{inline(ln[2:])}</li>')
        elif ln.startswith('### '):
            out.append(f'<h4>{inline(ln[4:])}</h4>')
        elif ln.startswith('## '):
            out.append(f'<h3>{inline(ln[3:])}</h3>')
        elif ln.strip() and not ln.startswith('# '):
            out.append(f'<p>{inline(ln)}</p>')
    return ''.join(out) + ('</ul>' if in_list else '')


def msglog_frag():
    lines = []
    for m in STATE.messages[-60:]:
        cls = ' class="err"' if m.startswith('!!') else ''
        lines.append(f'<div{cls}>{esc(m.lstrip("! "))}</div>')
    return ''.join(lines) or '<div>Ready.</div>'


def lastmsg_frag():
    m = STATE.messages[-1] if STATE.messages else 'Ready.'
    return f'<span class="{"err" if m.startswith("!!") else ""}">{esc(m.lstrip("! "))}</span>'


def steps_frag():
    """Progress strip in the header; every step links to its section."""
    n = len(STATE.logs)
    miss = missing_channels() if STATE.logs else []
    steps = [
        ('sec-files', 'Definition', bool(STATE.ve_tables), ''),
        ('sec-files', 'Binary', STATE.bin_data is not None,
         'warn' if STATE.pending_bin else ''),
        ('sec-logs', f'{n} log{"s" if n != 1 else ""}' if n else 'Logs', bool(n), ''),
        ('sec-channels', 'Channels', bool(n) and not miss, 'warn' if miss else ''),
        ('results', 'Analysis', STATE.analysis_valid, ''),
    ]
    out = []
    for i, (target, label, done, extra) in enumerate(steps, 1):
        cls = 'done' if done else extra
        mark = '✓' if done else ('!' if extra else str(i))
        out.append(f'<a class="step {cls}" href="#{target}"><i>{mark}</i>{esc(label)}</a>')
    return ''.join(out)


def change_limits():
    """The largest change per cell, as text."""
    up = STATE.params['maxChange']
    down = min(up, STATE.params['maxLean']) if STATE.corr_mode == 'trim' or hybrid_on() else up
    return f'±{up:g}%' if up == down else f'+{up:g} / −{down:g}%'


def badges():
    """One-line status shown in the header of every settings section."""
    n = len(STATE.logs)
    miss = missing_channels() if n else []
    s = STATE.params
    active = (1 + int(s['useClt']) + int(s['useDfco']) + int(s['useTrans'])
              + int(STATE.corr_mode != 'trim' or s['steady']) + sum(1 for r in STATE.rules if r['col'] >= 0))
    shown = shown_channels()
    mapped = sum(1 for k in shown if STATE.channels.get(k) is not None)
    files = (_base(STATE.bin_path) if STATE.bin_data is not None else
             '<span class="warn">XDF needed</span>' if STATE.pending_bin else 'no binary')
    return {
        'files': files,
        'logs': f'{n} · {sum(lg.rows for lg in STATE.logs):,} rows' if n else 'empty',
        'channels': (f'<span class="warn">{len(miss)} missing</span>' if miss
                     else f'{mapped} of {len(shown)} mapped' if n else '—'),
        'source': {'afr': 'AFR', 'afr+trim': 'AFR × trims', 'trim': 'trims only'}[STATE.corr_mode],
        'filters': f'{active} active',
        'tuning': f"{s['strength']:g}% · max {change_limits()}",
    }


def _picker(kind, label, cls='btn'):
    """Upload button (web) or native Browse button (desktop)."""
    if WEB_MODE:
        return f'<button class="{cls}" data-on:click="uploadPick(\'{kind}\')">{label}</button>'
    return f'<button class="{cls}" {_post("/api/pick/" + ("logs" if kind == "log" else kind))}>{label}</button>'


def _definition_key():
    return STATE.builtin or 'own'


def _definition_select():
    """Bundled definitions first, then the user's own files."""
    key = _definition_key()

    def opt(val, label, title=''):
        return (f'<option value="{val}"{" selected" if key == val else ""}'
                f'{f" title={chr(34)}{esc(title)}{chr(34)}" if title else ""}>{esc(label)}</option>')
    opts = [opt(v, f'{v} (built in)') for v in firmware.VERSIONS]
    own = [] if STATE.builtin else [opt('own', _base_raw(STATE.xdf_path), STATE.xdf_path)]
    own += [opt(f'r{i}', _base_raw(p), p) for i, p in enumerate(STATE.recent.get('xdf', []))
            if p != STATE.xdf_path]
    if own:
        opts.append(f'<optgroup label="Your files">{"".join(own)}</optgroup>')
    return ('<select aria-label="Definition" data-bind="defSel" '
            f'data-on:change="@post(\'/api/definition\')">{"".join(opts)}</select>')


def _base_raw(path):
    return os.path.basename(path) or path


def filerows_frag():
    """What is loaded, with a button to pick or replace it."""
    pend = STATE.pending_bin
    path = STATE.bin_path if STATE.bin_data is not None else pend and (pend['name'] or pend['path'])
    version = firmware.version_of(STATE.bin_data or b'')
    if pend:
        info = '<span class="warn small">does not fit the built-in definitions — add its XDF</span>'
    else:
        info = (f'<span class="dim small">{version + " · " if version else ""}'
                f'{len(STATE.bin_data or b"") // 1024} KB</span>'
                + ('<span class="warn small">unknown version</span>' if version_unknown() else ''))
    body = f'<b title="{esc(path)}">{_base(path)}</b>{info}' if path else '<span class="dim">no .bin loaded</span>'
    rows = [f'<div class="filerow ok"><span class="filekind">Definition</span>'
            f'<span class="fileinfo">{_definition_select()}</span>{_picker("xdf", "Own XDF…", "btn mini")}</div>',
            f'<div class="filerow{" ok" if path else ""}"><span class="filekind">Binary</span>'
            f'<span class="fileinfo">{body}</span>'
            f'{_picker("bin", "Replace" if path else "Choose…", "btn mini")}</div>']
    if version and STATE.builtin and version != STATE.builtin:
        rows.append(f'<div class="warn small">The binary is {version}, but the {STATE.builtin} definition is selected.</div>')
    target = update_target()
    if target:
        newer = target == firmware.VERSIONS[0]
        rows.append(f'<div class="filerow"><span class="filekind">Firmware</span><span class="fileinfo">{version}</span>'
                    f'<button class="btn mini{" accent" if newer else ""}" data-indicator:updating '
                    f'data-attr:disabled="$updating" {_post("/api/update")}>'
                    f'{"Update" if newer else "Move back"} to {target}…</button></div>')
    return ''.join(rows)


def stock_frag():
    """Official binaries: load one as the starting point or save it."""
    rows = []
    for i, (version, car, _, name) in enumerate(firmware.STOCK):
        save = (f'<a class="btn mini" href="/api/download/stock/{i}" download>Download</a>' if WEB_MODE else
                f'<button class="btn mini" {_post(f"/api/save/stock/{i}")}>Save…</button>')
        rows.append(f'<div class="logrow"><span class="logname" title="{name}">{version} · {car}</span>'
                    f'<button class="btn mini" {_post(f"/api/stock/{i}")}>Use</button>{save}</div>')
    return ''.join(rows)


def loglist_frag():
    if not STATE.logs:
        return '<div class="dim small">No logs loaded. All logs of a session must have identical columns.</div>'
    rows = []
    for i, lg in enumerate(STATE.logs):
        rows.append(
            f'<div class="logrow"><span class="logname" title="{esc(lg.path)}">'
            f'{_base(lg.path)}</span><span class="dim small">{lg.rows:,} rows</span>'
            f'<button class="x" title="Remove this log" aria-label="Remove this log" '
            f'{_post(f"/api/logs/remove/{i}")}>✕</button></div>')
    if len(STATE.logs) > 1:
        rows.append(f'<button class="linkbtn" {_post("/api/logs/clear")}>Remove all logs</button>')
    return ''.join(rows)


def chanmap_frag():
    if not STATE.logs:
        return '<div class="dim small">Channels are detected when the first log is added.</div>'
    header = STATE.logs[0].header
    need = {'rpm', 'map', 'vetable'} | (set(lambda_trims.required_channels(trim_banks())) if steady_only() else
                                        set() if STATE.corr_mode == 'trim' else {'afrtarget'})
    if hybrid_on():
        need |= set(lambda_trims.required_channels(stock_banks()))
    cells = []
    for k in shown_channels():
        cur = STATE.channels.get(k)
        opts = ['<option value="-1">— not available —</option>']
        for i, h in enumerate(header):
            sel = ' selected' if cur == i else ''
            opts.append(f'<option value="{i}"{sel}>{esc(h.strip() or f"column {i + 1}")}</option>')
        bad = ' missing' if k in need and cur is None else ''
        label = CHANNEL_LABELS.get(k, k).rstrip(' *')
        req = '<span class="req" title="required"> *</span>' if k in need else ''
        cells.append(
            f'<label class="chan{bad}"><span>{esc(label)}{req}</span>'
            f'<select data-bind="channels.{k}" data-on:change="@post(\'/api/channel\')">'
            + ''.join(opts) + '</select></label>')
    return f'<div class="changrid">{"".join(cells)}</div>'


def _seg(items, active, url):
    return '<span class="segrow">' + ''.join(
        f'<button class="seg{" active" if key == active else ""}" {_post(url + key)}>{lbl}</button>'
        for key, lbl in items) + '</span>'


def corrmode_frag():
    modes = [('afr', 'Wideband AFR', 'AFR ÷ target. For open loop with fuel trims disabled.'),
             ('afr+trim', 'AFR × fuel trims', 'Wideband with the stock sensors: they measure in closed loop, '
                                              'the wideband in open loop, and each checks the other.'),
             ('trim', 'Fuel trims only', '1 + (STFT + LTFT). For the stock lambda sensors, no wideband needed; '
                                         'closed loop only, full load is not tuned.')]
    return '<div class="choices">' + ''.join(
        f'<button class="choice{" active" if STATE.corr_mode == m else ""}" {_post("/api/corrmode/" + m)}>'
        f'<b>{title}</b><span>{text}</span></button>' for m, title, text in modes) + '</div>'


def _stoich_row():
    return ('<div class="frow"><span>stoich AFR <span class="help" data-help="stoich"></span></span>'
            '<input type="number" step="0.1" min="5" max="20" data-bind="params.stoich" '
            'data-on:change="@post(\'/api/params\')"></div>')


def _bank_row():
    return ('<div class="frow"><span>bank <span class="help" data-help="bank"></span></span>'
            + _seg([('avg', 'both'), ('b1', '1'), ('b2', '2')], STATE.afr_src, '/api/afrsrc/') + '</div>')


def _limit_row(label, tip, key, step, unit):
    return (f'<div class="frow"><span>{label} <span class="help" data-help="{tip}"></span></span>'
            f'<span class="pair"><input type="number" step="{step}" min="0" aria-label="{label}" '
            f'data-bind="params.{key}" data-on:change="@post(\'/api/params\')">'
            f'<span class="dim small">{unit}</span></span></div>')


def optsrow_frag():
    rows = []
    if STATE.corr_mode != 'trim':
        rows.append('<div class="frow"><span>wideband reads <span class="help" data-help="units"></span></span>'
                    + _seg([('afr', 'AFR'), ('lambda', 'Lambda')], STATE.units, '/api/units/') + '</div>')
        rows.append(_stoich_row())
        rows.append('<div class="frow"><span>wideband delay <span class="help" data-help="delay"></span></span>'
                    '<span class="pair"><input type="number" step="25" min="0" max="1500" '
                    'data-bind="params.afrDelay" data-on:change="@post(\'/api/params\')">'
                    '<span class="dim small">ms</span>'
                    '<button class="btn mini" data-attr:disabled="!$ready || $estimating" data-indicator:estimating '
                    f'{_post("/api/delay/estimate")}>Estimate</button></span></div>')
        if STATE.delay_info:
            rows.append(f'<div class="dim small">{esc(STATE.delay_info)}</div>')
        rows.append(_bank_row())
        if STATE.corr_mode == 'afr+trim':
            rows.append(f'<label><input type="checkbox"{" checked" if STATE.params["hybrid"] else ""} '
                        'data-bind="params.hybrid" data-on:change="@post(\'/api/params\')"> each sensor where it '
                        'is accurate <span class="help" data-help="hybrid"></span></label>')
            if STATE.params['hybrid']:
                rows += [_limit_row('max leaning', 'maxlean', 'maxLean', 1, '% per cell'),
                         _limit_row('no leaning from', 'leanmap', 'leanMap', 5, 'kPa'),
                         _limit_row('bank difference', 'banksplit', 'bankSplit', 1, '% at most')]
    else:
        rows.append(f'<label><input type="checkbox"{" checked" if STATE.params["steady"] else ""} '
                    'data-bind="params.steady" data-on:change="@post(\'/api/params\')"> steady closed loop only '
                    '<span class="help" data-help="steady"></span></label>')
        if STATE.params['steady'] and STATE.channels.get('afrtarget') is not None:
            rows.append(_stoich_row())          # tells enrichment from closed loop
        rows += [_bank_row(),
                 _limit_row('max leaning', 'maxlean', 'maxLean', 1, '% per cell'),
                 _limit_row('no leaning from', 'leanmap', 'leanMap', 5, 'kPa'),
                 _limit_row('bank difference', 'banksplit', 'bankSplit', 1, '% at most')]
    return ''.join(rows)


def mapunit_frag():
    if not STATE.logs:
        return ''
    return ('<div class="frow"><span>pressure logged in <span class="help" data-help="mapunit"></span></span>'
            + _seg([(k, label) for k, (label, _) in MAP_UNITS.items()],
                   next((k for k, (_, f) in MAP_UNITS.items() if f == STATE.map_scale), ''),
                   '/api/mapunit/') + '</div>')


RULE_OPS = [('<', '&lt;'), ('<=', '≤'), ('>', '&gt;'), ('>=', '≥'), ('==', '='), ('!=', '≠')]

# columns offered at the top of the rule dropdown (normalized-name fragments)
COMMON_RULE_COLUMNS = ['accelerator pedal', 'accel pedal', 'tps', 'fuel inj',
                       'engine speed', 'map', 'coolant', 'afr']


def _rule_column_options(header, rule):
    """<option> list for a rule's column select: common columns first, rest alphabetical."""
    cur = rule['col']
    common, rest = [], []
    for i, h in enumerate(header):
        n, disp = _norm(h), h.strip() or f"column {i + 1}"
        (common if any(frag in n for frag in COMMON_RULE_COLUMNS) else rest).append((i, disp))
    rest.sort(key=lambda t: t[1].lower())

    def opt(i, disp):
        return f'<option value="{i}"{" selected" if cur == i else ""}>{esc(disp)}</option>'
    out = []
    if not 0 <= cur < len(header):
        out.append(f'<option value="{cur}" selected>{esc(rule["name"] or "column")} (not in log)</option>')
    out += [opt(i, d) for i, d in common]
    if rest:
        out.append('<optgroup label="all columns">')
        out += [opt(i, d) for i, d in rest]
        out.append('</optgroup>')
    return ''.join(out)


def rules_frag():
    """Existing rules + presets + add button (columns once a log is loaded)."""
    header = STATE.logs[0].header if STATE.logs else []
    rows = []
    for i, r in enumerate(STATE.rules):
        off = not 0 <= r['col'] < len(header)
        ops = ''.join(f'<option value="{o}"{" selected" if r["op"] == o else ""}>{lbl}</option>'
                      for o, lbl in RULE_OPS)
        upd = f'data-on:change="@post(\'/api/rule/update/{i}\')"'
        rows.append(
            f'<div class="rulerow{" off" if off and header else ""}">'
            f'<select aria-label="column" data-bind="rules.{i}.col" {upd}>{_rule_column_options(header, r)}</select>'
            f'<select aria-label="comparison" class="op" data-bind="rules.{i}.op" {upd}>{ops}</select>'
            f'<input aria-label="value" type="number" step="any" data-bind="rules.{i}.val" {upd}>'
            f'<button class="x" title="Remove rule" aria-label="Remove rule" '
            f'{_post(f"/api/rule/remove/{i}")}>✕</button></div>')
    if not header:
        return ''.join(rows) + '<div class="dim small">Rules can be edited once a log is loaded.</div>'
    nh = [_norm(h) for h in header]
    chips = []
    for frag_, val, lbl in (('accelerator pedal', 1.0, 'pedal &gt; 1'), ('tps', 0.5, 'TPS &gt; 0.5')):
        idx = next((i for i, n in enumerate(nh) if frag_ in n), None)
        if idx is not None and not any(r['col'] == idx for r in STATE.rules):
            chips.append(f'<button class="chip" {_post(f"/api/rule/preset/{idx}/%3E/{val}")}>+ {lbl}</button>')
    return (''.join(rows) + f'<div class="ruleadd"><button class="chip" {_post("/api/rule/add")}>+ rule</button>'
            f'{"".join(chips)}</div>')


def recents_frag():
    out = []
    for kind, label in (('bin', 'Binary'), ('log', 'Log')):
        chips, seen = [], set()
        for i, p in enumerate(STATE.recent.get(kind, [])):
            name = os.path.basename(p) or p
            # The chip only shows the basename, so hide repeats of the same
            # name even when they came in through another path (e.g. the
            # uploads copy vs. the file picked from disk).
            if name.casefold() in seen:
                continue
            seen.add(name.casefold())
            chips.append(f'<button class="chip" title="{esc(p)}" {_post(f"/api/recent/{kind}/{i}")}>'
                         f'{esc(name)}</button>')
            if len(chips) == 5:
                break
        if chips:
            out.append(f'<div class="recentrow"><span class="dim small">{label}</span>{"".join(chips)}</div>')
    return ''.join(out) or '<span class="dim small">Files you use appear here.</span>'


def _fmt_val(v):
    a = abs(v)
    return f"{v:.0f}" if a >= 1000 else f"{v:.1f}" if a >= 100 else f"{v:.2f}" if a >= 10 else f"{v:.3f}"


def _grid_html(cell):
    """MAP x RPM table; cell(row, col) returns one <td>."""
    tun = STATE.tuner
    cols = ''.join(f'<th scope="col">{int(v)}</th>' for v in tun.rpm_ax)
    rows = ''.join(
        f'<tr><th scope="row">{tun.map_ax[r]:.0f}</th>'
        + ''.join(cell(r, c) for c in range(len(tun.rpm_ax))) + '</tr>'
        for r in range(len(tun.map_ax)))
    return (f'<div class="gridwrap"><table class="ve"><thead><tr><th class="corner">kPa \\ rpm</th>{cols}</tr></thead>'
            f'<tbody>{rows}</tbody></table></div>')


def _td(txt, bg, tip, cls=''):
    style = f' style="background:{css(bg)}"' if bg != HEAT_NONE else ''
    return f'<td{f" class={chr(34)}{cls}{chr(34)}" if cls else ""}{style} title="{esc(tip)}">{txt}</td>'


def tuned_cells(t):
    """Cells of table t that apply() was allowed to change."""
    if STATE.tuner.hit is None:
        return STATE.tuner.W[t] >= STATE.params['minSamples']
    return STATE.tuner.hit[t]


def table_frag(t, facs):
    """The 16x16 grid for table index t in the current view mode."""
    tun, mode = STATE.tuner, STATE.view_mode
    td, ts = tun.tables[t], tun.table_stats[t]
    W, orig, new, fac = tun.W[t], tun.orig[t], tun.new[t], facs[t]
    mins, vmax = STATE.params['minSamples'], STATE.params['maxChange'] / 100.0
    allowed = tuned_cells(t)
    why = ('too little data, or the banks or samples disagree'
           if tun.stats.get('corr_mode') == 'trim' or tun.stats.get('hybrid')
           else f'below the minimum of {mins:g} samples')
    wmax = max(float(tun.W.max()), 1.0)

    def cell(r, c):
        w, o, n = W[r, c], orig[r, c], new[r, c]
        hit, tuned = w > 0, bool(allowed[r, c])
        delta = (n / o - 1.0) if o > 0 else 0.0
        if mode == 'tuned':
            txt = f"{n:.3f}"
        elif mode == 'orig':
            txt = f"{o:.3f}"
        elif mode == 'delta':
            # show tiny changes honestly instead of rounding them to "+0.0"
            pct = delta * 100
            txt = (f"{pct:+.2f}" if 0.0 < abs(pct) < 0.05 else f"{pct:+.1f}") if tuned else '·'
        elif mode == 'factor':
            txt = f"{fac[r, c]:.3f}" if hit else '·'
        else:
            txt = f"{w:.0f}" if hit else '·'
        if mode == 'samples':
            bg = lerp(HEAT_NONE, HEAT_COUNT, 0.3 + 0.7 * min(1.0, (w / wmax) ** 0.5)) if hit else HEAT_NONE
        else:
            bg = heat_bg(delta if tuned else 0.0, vmax)
        tip = (f"{tun.map_ax[r]:.0f} kPa @ {int(tun.rpm_ax[c])} rpm\n"
               f"original {o:.3f} → new {n:.3f} ({delta * 100:+.1f}%)\n"
               f"factor {fac[r, c]:.3f} · {w:.1f} samples"
               + ('' if tuned else f"\n{why} — unchanged" if hit else '\nno data'))
        return _td(txt, bg, tip, '' if tuned else 'low' if hit else 'nodata')
    head = (f"{ts['samples']:.0f} samples · {ts['tuned']} of {td.rows * td.cols} cells tuned"
            f" · change {ts['dmin'] * 100:+.1f} … {ts['dmax'] * 100:+.1f}%")
    return _card_head(t, head) + _grid_html(cell)


def _card_head(t, text):
    td = STATE.tuner.tables[t]
    short = td.description.split(' - ')[-1].strip() if td.description else td.title
    return f'<div class="tabhead"><b>VE {t + 1}</b> <span>{esc(short)}</span><span class="dim">{text}</span></div>'


def _param_arrays():
    """Per-cell (mean, weight, label) for the selected parameter view, or None."""
    tun, key = STATE.tuner, STATE.param_view
    if not STATE.analysis_valid or tun.stored is None:
        return None
    if key in ('afr', 'target'):
        vals = tun.stored[key]
        label = 'Measured AFR' if key == 'afr' else 'AFR target'
    elif key == 'lambda':
        base = tun.stored['afr']
        vals = base / STATE.params['stoich'] if base is not None else None
        label = f"Lambda (stoich {STATE.params['stoich']:.2f})"
    elif isinstance(key, tuple):
        raw = _column_values(key[1])
        vals = raw[tun.stored['mask']] if raw is not None else None
        label = STATE.logs[0].header[key[1]].strip() or f"column {key[1] + 1}"
    else:
        return None
    if vals is None:
        return None
    # a few blank cells in the log must not wipe out whole map cells
    ok = np.isfinite(vals)
    mean, weight = tun.param_means(np.where(ok, vals, 0.0))
    if not ok.all():
        share, _ = tun.param_means(ok.astype(float))
        mean = np.where(share > 0, mean / np.maximum(share, 1e-9), 0.0)
        weight = weight * share
    return mean, weight, label


def param_grid_frag(t, pa):
    """Weighted per-cell mean of the selected log parameter."""
    tun = STATE.tuner
    mean, weight, label = pa
    m, w = mean[t], weight[t]
    allhit = mean[weight > 0]              # one colour scale for all tables
    vmin, vmax = (float(allhit.min()), float(allhit.max())) if allhit.size else (0.0, 0.0)

    def cell(r, c):
        where = f"{tun.map_ax[r]:.0f} kPa @ {int(tun.rpm_ax[c])} rpm"
        if w[r, c] <= 0:
            return _td('·', HEAT_NONE, where + '\nno data', 'nodata')
        frac = (m[r, c] - vmin) / ((vmax - vmin) or 1.0)
        return _td(_fmt_val(m[r, c]), lerp(HEAT_NONE, HEAT_COUNT, 0.3 + 0.7 * min(1.0, frac)),
                   f"{where}\nmean {_fmt_val(m[r, c])} · {w[r, c]:.1f} samples")
    return _card_head(t, f"cell mean of {esc(label)} · {_fmt_val(vmin)} … {_fmt_val(vmax)} over all tables") \
        + _grid_html(cell)


def _param_key():
    cur = STATE.param_view
    return f'col:{cur[1]}' if isinstance(cur, tuple) else (cur or '')


def param_select_frag():
    """Dropdown of viewable per-cell parameters (derived + every log column)."""
    key = _param_key()

    def opt(val, label):
        return f'<option value="{val}"{" selected" if key == val else ""}>{esc(label)}</option>'
    opts = [opt('', 'Log channel…')]
    if STATE.corr_mode != 'trim':
        opts += [opt('afr', 'Measured AFR'), opt('target', 'AFR target'), opt('lambda', 'Lambda')]
    if STATE.logs:
        opts.append('<optgroup label="log columns">')
        opts += [opt(f'col:{i}', h.strip() or f"column {i + 1}") for i, h in enumerate(STATE.logs[0].header)]
        opts.append('</optgroup>')
    return (f'<select class="{"active" if key else ""}" data-bind="paramSel" data-on:change="@post(\'/api/paramview\')" '
            'title="Show the average of a logged channel per map cell">' + ''.join(opts) + '</select>')


def _minimap(t):
    """16x16 thumbnail of the change per cell (grey = data, but not tuned)."""
    tun = STATE.tuner
    W, new, old = tun.W[t], tun.new_raw[t], tun.orig_raw[t]
    vmax, allowed = STATE.params['maxChange'] / 100.0, tuned_cells(t)
    rects = []
    for r, c in zip(*np.nonzero(W > 0)):
        d = new[r, c] / old[r, c] - 1.0 if old[r, c] else 0.0
        col = css(heat_bg(d, vmax)) if allowed[r, c] and d else '#48505d' if allowed[r, c] else '#2f3641'
        rects.append(f'<rect x="{c}" y="{r}" width="1" height="1" fill="{col}"/>')
    rows, cols = W.shape
    return (f'<svg viewBox="0 0 {cols} {rows}" preserveAspectRatio="none" shape-rendering="crispEdges" '
            f'aria-hidden="true">{"".join(rects)}</svg>')


def banners_frag():
    out = []
    if version_unknown():
        out.append(('bad', f'<b>{_base(STATE.bin_path)}</b> does not name a known MS43X version. It was read with the '
                           f'{STATE.builtin} definition; if that is the wrong one, a saved file is damaged. Add the XDF of '
                           'your firmware, or compare the original VE values with TunerPro first. '
                           + ('Saving was unlocked by you.' if STATE.version_ack else
                              f'<button class="linkbtn" {_post("/api/ack-version")}>Unlock saving anyway</button>')))
    used = reused_logs()
    if used:
        names = ', '.join(esc(n) for n in used)
        out.append(('bad', f'<b>{names}</b> was already used to tune this binary. Applying the same log again '
                           'corrects the same error twice. Load the original binary, or record a new log. '
                           + ('Saving was unlocked by you.' if STATE.reuse_ack else
                              f'<button class="linkbtn" {_post("/api/ack-reuse")}>Unlock saving anyway</button>')))
    else:
        old = older_logs()
        if old:
            more = f' and {len(old) - 1} more' if len(old) > 1 else ''
            out.append(('warn', f'<b>{esc(old[0])}</b>{more} is older than the binary file. If it was recorded with an '
                                'earlier tune, its corrections may already be in there. Only use logs recorded '
                                'with exactly this binary.'))
    out += STATE.notes
    order = {'bad': 0, 'warn': 1, 'info': 2}
    icon = {'bad': '!', 'warn': '!', 'info': 'i'}
    return ''.join(f'<div class="banner {lvl}"><i>{icon[lvl]}</i><div>{txt}</div></div>'
                   for lvl, txt in sorted(out, key=lambda n: order[n[0]]))


def overview_frag():
    tun = STATE.tuner
    st = tun.stats
    total = max(st['total'], 1)
    ncells = sum(td.rows * td.cols for td in tun.tables)
    tuned = sum(ts['tuned'] for ts in tun.table_stats)
    changes = [np.abs(n / np.maximum(o, 1) - 1.0)[tuned_cells(t) & (o > 0)]
               for t, (n, o) in enumerate(zip(tun.new_raw, tun.orig_raw))]
    changes = np.concatenate(changes) if changes else np.zeros(0)
    mean = float(changes.mean()) * 100 if changes.size else 0.0
    capped = sum(ts['limited'] for ts in tun.table_stats)
    if tun.reverted:
        verdict = 'original tables restored'
    elif not changes.size:
        verdict = 'nothing tuned yet'
    elif mean < 3 and capped > 0.1 * changes.size:
        verdict = 'held back by the limits'
    elif mean < 3:
        verdict = 'close to target'
    else:
        verdict = 'keep iterating until below 3%'
    tiles = [
        (f"{100.0 * st['used'] / total:.0f}%", 'samples used', f"{st['used']:,} of {st['total']:,}"),
        (f"{tuned:,}", 'cells tuned', f"{100.0 * tuned / max(ncells, 1):.0f}% of {ncells:,}"),
        (f"{mean:.1f}%", 'average change', verdict),
        (f"{capped}", 'cells at the limit', f"capped at {change_limits()}"),
    ]
    tiles = ''.join(f'<div class="tile"><b>{v}</b><span>{k}</span><small>{sub}</small></div>' for v, k, sub in tiles)

    maps = []
    for t, td in enumerate(tun.tables):
        ts = tun.table_stats[t]
        info = (f"{ts['tuned']} cells · {ts['dmin'] * 100:+.0f} … {ts['dmax'] * 100:+.0f}%" if ts['tuned']
                else 'too few samples' if ts['samples'] else 'no log coverage')
        maps.append(f'<button class="mini{"" if ts["samples"] else " empty"}" {_post(f"/api/view/{t + 1}")} '
                    f'title="{esc(td.description or td.title)}"><span><b>VE {t + 1}</b>'
                    f'<small>{info}</small></span>{_minimap(t)}</button>')

    bars = []
    for k, v in sorted(st['reasons'].items(), key=lambda kv: -kv[1]):
        if v:
            pct = 100.0 * v / total
            bars.append(f'<div class="bar"><span title="{esc(k)}">{esc(k)}</span><div><i style="width:{max(pct, 0.5):.1f}%"></i></div>'
                        f'<small>{v:,} · {pct:.1f}%</small></div>')
    return f"""
<div class="tiles">{tiles}</div>
<h3>Tables <span class="dim">— rpm to the right, pressure downwards; click to open</span></h3>
<div class="minis">{''.join(maps)}</div>
<h3>Excluded samples</h3>
<div class="panel bars">{''.join(bars) or '<span class="dim">none</span>'}</div>
<details class="panel"><summary>How the numbers are made</summary>
<p>Each sample goes to the table given by the <i>active VE table</i> channel; 4.3 means 70% VE 4 and 30% VE 5,
matching the ECU's own interpolation. Within a table it is spread over the four surrounding cells.</p>
<p>The factor of a cell is the weighted mean of its samples. New VE = original × (1 + strength × (factor − 1)),
limited to the maximum change and the range of the table. With fuel trims only, and with the wideband plus
stock sensors, removing fuel has its own, tighter limits.</p>
<p>Wideband plus stock sensors: in closed loop the factor is 1 + trims; in open loop it is measured lambda ÷
target lambda, counting only trims that add fuel. A wideband that reads rich in closed loop is corrected.</p>
<p>Corrections that never settle usually come from somewhere else: injector data, intake air temperature
(compare it with the log channel view) or exhaust leaks ahead of the wideband.</p></details>"""


def empty_frag():
    """Start page: what is needed, what is there, what to do next."""
    miss = missing_channels() if STATE.logs else []
    n = len(STATE.logs)
    cards = []
    for num, kind, title, text, done in (
            (1, 'xdf', 'Definition', '',
             f'{STATE.builtin} (built in). ' + (
                 'Follows the version of your binary.' if STATE.bin_data is None else 'Matches your binary.'
                 if firmware.version_of(STATE.bin_data) == STATE.builtin else 'Selected by you.')
             if STATE.builtin else _base(STATE.xdf_path)),
            (2, 'bin', 'Binary', 'The ROM that was on the ECU while logging.',
             _base(STATE.bin_path) if STATE.bin_data is not None else ''),
            (3, 'log', 'Datalogs', 'CSV or TunerPro XDL with RPM, MAP, active VE table, AFR and AFR target.',
             f'{n} log{"s" if n != 1 else ""} · {sum(lg.rows for lg in STATE.logs):,} rows' if n else '')):
        cards.append(f'<div class="start{" done" if done else ""}"><i>{"✓" if done else num}</i><b>{title}</b>'
                     f'<span>{done or text}</span>'
                     f'{_picker(kind, {"log": "Add more…", "xdf": "Own XDF…"}.get(kind, "Replace…") if done else "Choose file…", "btn" + ("" if done else " accent"))}</div>')
    if STATE.last_error:
        cta = f'<div class="banner bad"><i>!</i><div>{esc(STATE.last_error)}</div></div>'
    elif miss:
        cta = ('<div class="banner warn"><i>!</i><div>These channels were not found in the log: '
               f'<b>{esc(", ".join(miss))}</b>. Assign them under <a href="#sec-channels">Channel mapping</a>.</div></div>')
    elif ready():
        cta = (f'<div class="cta"><button class="btn accent big" {_post("/api/analyze")}>Analyze logs</button>'
               '<span class="dim">Everything is in place. Nothing is changed until you save.</span></div>')
    else:
        cta = '<p class="dim">Drop files anywhere on this page, all at once if you like.</p>'
    privacy = ('<p class="dim small">Files stay in the memory of your session and are never written to the server’s disk. '
               'They are discarded after 24 hours without use.</p>' if WEB_MODE else '')
    return (f'<div class="empty"><h1>Correct your VE tables from datalogs</h1>'
            f'<p class="dim">For the MS43X custom firmware of the BMW Siemens MS43. Compares the measured mixture '
            f'with the target for every cell of the eight MAP-based VE tables and writes a corrected binary.</p><div class="starts">{"".join(cards)}</div>{cta}{privacy}</div>')


def update_frag():
    """Result of moving the calibration to another firmware version."""
    up = STATE.update
    newer = up.target == firmware.VERSIONS[0]
    notes = []
    if up.limited:
        names = ', '.join(esc(t) for t, _ in up.limited)
        notes.append(('bad' if up.boost else 'info',
                      f'These boost controller maps hold more than 100% duty cycle and were limited to 100%: {names}. '
                      'That usually is a leftover from a beta version with another scale. '
                      + ('<b>Boost control is active in your file</b> — check them before you drive.' if up.boost
                         else 'Boost control is off in your file.')))
    if up.boost and newer:
        notes.append(('warn', 'Boost control is active. MS43X002 calculates it differently (P, I and D terms, integrator '
                              'and limiter were reworked), so the same maps can give another boost pressure. '
                              'Set it up again from low boost.'))
    if up.flex:
        notes.append(('warn', 'A flex fuel sensor is configured. ' + (
            'MS43X002 has separate E85 maps for acceleration enrichment, wall film and warm-up. They start with the '
            'stock values, your old maps went to the ron98 half.' if newer else
            'MS43X001 has only one set of maps for acceleration enrichment, wall film and warm-up. It received '
            'your ron98 maps, the E85 ones are lost.')))
    if up.patches:
        where = ', '.join(f'0x{a:X}' for a, _ in up.patches[:6]) + (' …' if len(up.patches) > 6 else '')
        notes.append(('warn', f'The program code of your file is patched at {len(up.patches)} places ({where}). '
                              'Patches belong to one firmware version and were not taken over.'))
    if up.dropped:
        full_load = any(t in firmware.FULL_LOAD for t, _ in up.dropped)
        notes.append(('warn', f'{len(up.dropped)} maps you had changed do not exist in {up.target} and are left out '
                              '(list below).' + (' Full load detection now uses '
                              f'{"pedal travel instead of air mass" if newer else "air mass instead of pedal travel"}; '
                              'the new thresholds have stock values.' if full_load else '')))
    icon = {'bad': '!', 'warn': '!', 'info': 'i'}
    notes = ''.join(f'<div class="banner {lvl}"><i>{icon[lvl]}</i><div>{txt}</div></div>' for lvl, txt in notes)

    def names(title, rows, text, is_open=False):
        if not rows:
            return ''
        body = ''.join(f'<li><code>{esc(t)}</code>{f" <span>{esc(d)}</span>" if d else ""}</li>' for t, d in rows)
        return (f'<details class="panel"{" open" if is_open else ""}><summary>{title} <span class="dim">{len(rows)}</span>'
                f'</summary><p>{text}</p><ul class="maplist">{body}</ul></details>')
    lists = (names('Left out', up.dropped, f'Changed in your file, but unknown to {up.target}.', True)
             + names('Your changes', up.changed, f'Maps that differ from the stock {up.engine} calibration. All of them were taken over.')
             + names('Converted', up.converted, 'Boost controller duty cycles, stored in another unit. The values stay the same.')
             + names('Other stock values', up.restocked, f'You never changed these, but {up.target} ships other values. Yours '
                     'were kept, because injector data, MAF scaling and fuel maps only work together.')
             + names(f'New in {up.target}', up.new, 'These start with the stock values.'))
    tiles = ''.join(f'<div class="tile"><b>{v:,}</b><span>{k}</span><small>{sub}</small></div>' for v, k, sub in (
        (up.copied, 'maps taken over', f'onto the stock {up.engine} file'),
        (len(up.changed), 'of them changed by you', 'compared with stock'),
        (len(up.new), 'maps new', 'stock values'),
        (len(up.dropped), 'changes left out', 'no counterpart')))
    save = (f'<a class="btn good big" href="/api/download/update" download>Download {up.target} .bin</a>' if WEB_MODE
            else f'<button class="btn good big" {_post("/api/save/update")}>Save {up.target} .bin…</button>')
    pending = ('<p class="dim small">The VE corrections of the current analysis are not included. Continue with the new '
               'file and analyze again — the logs stay valid, because the VE tables are the same.</p>'
               if changed_cells() else '')
    return (f'<div class="updatepage"><h1>{up.source} → {up.target}</h1>'
            f'<p class="dim">Your calibration on the program code of {up.target}. Boot sector, VIN and coding are the '
            f'ones of your file. Nothing has been saved yet.</p>{notes}<div class="tiles">{tiles}</div>'
            f'<div class="cta">{save}<button class="btn" {_post("/api/update/use")}>Continue with this file</button>'
            f'<button class="btn" {_post("/api/update/close")}>Cancel</button></div>{pending}'
            '<p class="dim small">The program code changes too, so write the <b>complete</b> file (program and calibration). '
            'Use the MS4x Flasher: it corrects the checksums while writing. Keep a backup of the old file.</p>'
            f'{lists}</div>')


def main_frag():
    """Results: table navigation, view controls and the selected content."""
    if STATE.update:
        return update_frag()
    if not STATE.analysis_valid:
        return empty_frag()
    tun = STATE.tuner
    t = STATE.show_table

    def tab(val, label, ident, extra=''):
        cur = ' aria-current="true"' if t == val else ''
        return f'<button class="tabnav{" active" if t == val else ""}" id="{ident}"{cur} {_post(f"/api/view/{val}")}>{label}{extra}</button>'
    tabs = [tab(OVERVIEW, 'Overview', 'tab-ov'), tab(ALL_TABLES, 'All tables', 'tab-all')]
    for i, ts in enumerate(tun.table_stats):
        share = 100.0 * ts['tuned'] / max(tun.tables[i].rows * tun.tables[i].cols, 1)
        tabs.append(tab(i + 1, f'VE {i + 1}', f'tab{i + 1}',
                        f'<span class="cov" title="{ts["tuned"]} cells tuned"><i style="width:{share:.0f}%"></i></span>'))
    nav = f'<nav class="tabbar" id="tabbar" aria-label="Tables">{"".join(tabs)}</nav>'
    if t == OVERVIEW:
        return f'{nav}<div class="tabcontent">{banners_frag()}{overview_frag()}</div>'

    pv = STATE.param_view
    vbtns = ''.join(
        f'<button class="seg{" active" if STATE.view_mode == m and pv is None else ""}" '
        f'{_post(f"/api/viewmode/{i}")}>{lbl}</button>'
        for i, (m, lbl) in enumerate(zip(VIEW_MODES, VIEW_LABELS)))
    lim = STATE.params['maxChange']
    if pv is not None:
        legend = ''
    elif STATE.view_mode == 'samples':
        legend = (f'<div class="legendbar"><span>0</span><div class="grad grad-count"></div>'
                  f'<span>{max(float(tun.W.max()), 1.0):.0f}</span></div>')
    else:
        legend = (f'<div class="legendbar" title="blue: was rich, VE lowered · red: was lean, VE raised">'
                  f'<span>rich −{lim:g}%</span><div class="grad"></div><span>+{lim:g}% lean</span></div>')
    toolbar = (f'<div class="toolbar"><span class="segrow">{vbtns}</span>{param_select_frag()}{legend}</div>')

    which = list(range(len(tun.tables))) if t == ALL_TABLES else [min(t, len(tun.tables)) - 1]
    blank = []
    if t == ALL_TABLES and (pv is not None or STATE.view_mode not in ('tuned', 'orig')):
        # tables without a single sample would only be screens full of dots
        blank = [i for i in which if not tun.table_stats[i]['samples']]
        which = [i for i in which if i not in blank]
    if pv is not None:
        pa = _param_arrays()
        body = ([param_grid_frag(i, pa) for i in which] if pa is not None else
                ['<div class="dim">There is no data for this channel with the current settings.</div>'])
    else:
        facs = tun.factors(STATE.params['smoothing'])
        body = [table_frag(i, facs) for i in which]
    severe = banners_frag() if reused_logs() or version_unknown() or not tun.stats['used'] else ''
    return (f'{nav}{toolbar}<div class="tabcontent">{severe}'
            + ''.join(f'<section class="vecard">{b}</section>' for b in body)
            + (f'<p class="dim">No log coverage: {", ".join(f"VE {i + 1}" for i in blank)}</p>' if blank else '')
            + '</div>')


def output_frag():
    """Save buttons: browser downloads in web mode, native Save As on the desktop."""
    if WEB_MODE:
        return ('<a class="btn" href="/api/download/report" download data-class:off="!$hasAnalysis">Report</a>'
                '<a class="btn good" href="/api/download/bin" download data-class:off="!$canSave">Download tuned .bin</a>')
    return (f'<button class="btn" data-attr:disabled="!$hasAnalysis" {_post("/api/save/report")}>Report…</button>'
            f'<button class="btn good" data-attr:disabled="!$canSave" {_post("/api/save/bin")}>Save tuned .bin…</button>')


def path_rows(kind):
    """Desktop only: type a path instead of browsing."""
    if WEB_MODE:
        return ''
    if kind == 'files':
        return ('<details class="sub"><summary>Enter a path</summary>'
                '<div class="row"><input type="text" data-bind="xdfPath" aria-label="XDF path" placeholder=".xdf path (empty: file next to the program)" spellcheck="false">'
                f'<button class="btn mini" {_post("/api/xdf")}>Load</button></div>'
                '<div class="row"><input type="text" data-bind="binPath" aria-label="Binary path" placeholder=".bin path (empty: file next to the program)" spellcheck="false">'
                f'<button class="btn mini" {_post("/api/bin")}>Load</button></div></details>')
    return ('<details class="sub"><summary>Enter paths</summary>'
            '<div class="row"><textarea data-bind="logPath" rows="2" aria-label="Log paths" placeholder="CSV or XDL paths, one per line" spellcheck="false"></textarea>'
            f'<button class="btn mini" {_post("/api/logs/add")}>Add</button></div></details>')


# -----------------------------------------------------------------------------
# server-sent updates
# -----------------------------------------------------------------------------
def _header_hash():
    """Short fingerprint of the current log's column layout."""
    if not STATE.logs:
        return ''
    return hashlib.md5('\x00'.join(h.strip() for h in STATE.logs[0].header)
                       .encode('utf-8', 'replace')).hexdigest()[:8]


def base_signals():
    return {'ready': ready(), 'hasAnalysis': STATE.analysis_valid, 'canSave': can_save()}


def channel_signals():
    """Selects bind to signals, and an existing signal beats the rendered
    <option selected>. They must be sent along with every re-render, or a new
    log would inherit the column numbers of the previous one."""
    return {'channelsLog': _header_hash(),
            'channels': {k: str(-1 if STATE.channels.get(k) is None else STATE.channels[k])
                         for k in CHANNEL_KEYS}}


def rule_signals():
    return {'rules': {str(i): {'col': str(r['col']), 'op': r['op'], 'val': r['value']}
                      for i, r in enumerate(STATE.rules)}}


def page_signals():
    """Initial signals: a reloaded page has to match the server's state."""
    return {'xdfPath': '', 'binPath': '', 'logPath': '', 'params': STATE.params,
            'paramSel': _param_key(), 'defSel': _definition_key(),
            'busy': False, 'estimating': False, 'updating': False,
            **base_signals(), **channel_signals(), **rule_signals()}


FRAGMENTS = {
    'files': [('#filerows', filerows_frag), ('#recents', recents_frag)],
    'logs': [('#loglist', loglist_frag), ('#chanmap', chanmap_frag), ('#mapunit', mapunit_frag)],
    'source': [('#corrmode', corrmode_frag), ('#optsrow', optsrow_frag)],
    'rules': [('#rulesfrag', rules_frag)],
    'main': [('#main', main_frag)],
}


def _patch(html_, selector):
    return SSE.patch_elements(html_, selector=selector, mode='inner')


def updates(*groups, **signals):
    """Response that re-renders the given fragment groups plus the status areas.
    Signals go first so that freshly rendered inputs bind to current values."""
    sig = {**base_signals(), **signals}
    if 'files' in groups:
        sig['defSel'] = _definition_key()
    if 'logs' in groups:
        sig.update(channel_signals())
    if 'rules' in groups:
        sig.update(rule_signals())
    if 'main' in groups:
        sig['paramSel'] = _param_key()
    events = [SSE.patch_signals(sig)]
    for g in groups:
        events += [_patch(render(), sel) for sel, render in FRAGMENTS[g]]
    events += [_patch(steps_frag(), '#steps'), _patch(msglog_frag(), '#msglog'),
               _patch(lastmsg_frag(), '#lastmsg')]
    events += [_patch(txt, f'#b-{key}') for key, txt in badges().items()]
    if STATE.toasts:
        events.append(_patch(''.join(f'<div class="toast">{esc(m)}</div>' for m in STATE.toasts), '#toasts'))
        STATE.toasts = []
    return DatastarResponse(events)


def everything(**signals):
    return updates(*FRAGMENTS, **{**signals, 'params': STATE.params})


# -----------------------------------------------------------------------------
# FastAPI app
# -----------------------------------------------------------------------------
app = FastAPI(title=APP_NAME, docs_url=None, redoc_url=None, openapi_url=None)

# -----------------------------------------------------------------------------
# browser sessions (web mode only): one AppState per browser, held in RAM.
# A `ve_sid` cookie identifies the session; nothing is persisted anywhere —
# 24 h idle / server restart discards all state, and uploaded ROMs/logs never
# touch the server's disk.
# -----------------------------------------------------------------------------
_SESSIONS = collections.OrderedDict()      # sid -> [AppState, last_used]
_SESSIONS_LOCK = threading.Lock()
MAX_SESSIONS = int(os.environ.get('VE_MAX_SESSIONS', '16'))     # sessions holding files
MAX_EMPTY_SESSIONS = 200                                        # visitors without files
SESSION_TTL = 24 * 3600

# requests that never need a session (health probes must not create any: they
# carry no cookie and would push real users out of the LRU)
_STATELESS = ('/static/', '/healthz', '/favicon.ico', '/robots.txt', '/sitemap.xml')
# these wait for a dialog or an upload and take the state lock themselves
_SELF_LOCKING = ('/api/pick/', '/api/save/', '/api/upload')


def _purge_expired():
    now = time.time()
    for k in [k for k, (_, ts) in _SESSIONS.items() if now - ts > SESSION_TTL]:
        del _SESSIONS[k]


def _evict_sessions(keep):
    """Drop expired sessions, then the oldest ones beyond the limits. Visitors
    without files never push out somebody who has loaded some."""
    _purge_expired()
    empty = [k for k, (st, _) in _SESSIONS.items() if k != keep and not st.has_data()]
    for k in empty[:max(0, len(empty) - MAX_EMPTY_SESSIONS)]:
        del _SESSIONS[k]
    full = [k for k, (st, _) in _SESSIONS.items() if st.has_data()]
    room = MAX_SESSIONS - (keep in full)
    full = [k for k in full if k != keep]
    total = sum(st.mem_bytes() for st, _ in _SESSIONS.values())
    while full and (len(full) > room or total > MAX_TOTAL_BYTES):
        k = full.pop(0)
        total -= _SESSIONS.pop(k)[0].mem_bytes()


def _session_state(request):
    """(state, new cookie value or None) for this request."""
    if not WEB_MODE:
        return _DEFAULT_STATE, None
    sid = request.cookies.get('ve_sid') or ''
    with _SESSIONS_LOCK:
        if sid in _SESSIONS:
            _SESSIONS[sid][1] = time.time()
            _SESSIONS.move_to_end(sid)
            return _SESSIONS[sid][0], None
        # only opening the page or posting starts a session
        if request.url.path != '/' and request.method != 'POST':
            return AppState(), None
        sid = secrets.token_urlsafe(18)
        _SESSIONS[sid] = [AppState(), time.time()]
        _evict_sessions(sid)
        return _SESSIONS[sid][0], sid


@app.middleware("http")
async def _session_middleware(request, call_next):
    path = request.url.path
    if path.startswith(_STATELESS):
        return await call_next(request)
    state, new_sid = _session_state(request)
    tok = _STATE_CTX.set(state)
    try:
        if request.method == 'POST' and not path.startswith(_SELF_LOCKING):
            async with state.alock:
                resp = await call_next(request)
        else:
            resp = await call_next(request)
    finally:
        _STATE_CTX.reset(tok)
    resp.headers['Cache-Control'] = 'no-store'
    if new_sid:
        resp.set_cookie('ve_sid', new_sid, max_age=7 * 86400, httponly=True, samesite='lax',
                        secure=request.headers.get('x-forwarded-proto') == 'https')
    return resp


app.mount("/static", StaticFiles(directory=resource_path("web/static")), name="static")


@app.get("/healthz")
def healthz():
    """Container probe; its regular calls also make sure that data of idle
    sessions is dropped on time when nobody else visits."""
    with _SESSIONS_LOCK:
        _purge_expired()
    return {"status": "ok", "version": APP_VERSION}


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def index():
    try:
        with open(resource_path("web/index.html"), "r", encoding="utf-8") as f:
            page = f.read()
    except OSError:
        return HTMLResponse("<h1>web/index.html missing</h1>", status_code=500)
    frags = {'signals': esc(json.dumps(page_signals())), 'version': APP_VERSION,
             'meta': meta_frag(), 'changelog': changelog_frag(),
             'steps': steps_frag(), 'output': output_frag(),
             'pathfiles': path_rows('files'), 'pathlogs': path_rows('logs'),
             'addlogs': _picker('log', 'Add logs…', 'btn wide'), 'stock': stock_frag(),
             'msglog': msglog_frag(), 'lastmsg': lastmsg_frag()}
    frags.update({f'b-{k}': v for k, v in badges().items()})
    for group in FRAGMENTS.values():
        frags.update({sel[1:]: render() for sel, render in group})
    # one pass over the template: fragment contents are never scanned again
    return HTMLResponse(re.sub(r'<!--SERVER:([\w-]+)-->',
                               lambda m: frags.get(m.group(1), ''), page))


@app.get("/favicon.ico")
def favicon():
    p = resource_path("web/static/favicon.ico")
    return FileResponse(p) if os.path.exists(p) else Response(status_code=204)


@app.api_route("/robots.txt", methods=["GET", "HEAD"])
def robots():
    text = (f'User-agent: *\nAllow: /\nDisallow: /api/\n\nSitemap: {PUBLIC_URL}/sitemap.xml\n' if PUBLIC_URL
            else 'User-agent: *\nDisallow: /\n')
    return Response(text, media_type='text/plain')


@app.api_route("/sitemap.xml", methods=["GET", "HEAD"])
def sitemap():
    if not PUBLIC_URL:
        return Response(status_code=404)
    return Response('<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    f'<url><loc>{esc(PUBLIC_URL)}/</loc></url></urlset>\n', media_type='application/xml')


# -----------------------------------------------------------------------------
# client input
# -----------------------------------------------------------------------------
def _sync(signals):
    """Take over the settings the browser sent. Returns (signals, corrections):
    corrections are values that had to be limited, to be shown to the user."""
    sig = signals or {}
    _sync_channels(sig)
    raw, fixed = sig.get('params') or {}, {}
    for key, default in PARAM_DEFAULTS.items():
        if key not in raw:
            continue
        v = raw[key]
        if isinstance(default, bool):
            STATE.params[key] = v.lower() in ('true', '1', 'on') if isinstance(v, str) else bool(v)
            continue
        try:
            num = float(v)
            if not math.isfinite(num):
                raise ValueError
        except (TypeError, ValueError):        # emptied field: keep the last value
            fixed[key] = STATE.params[key]
            continue
        lo, hi = PARAM_LIMITS[key]
        old = STATE.params[key]
        STATE.params[key] = min(max(num, lo), hi)
        if key == 'afrDelay' and num != old:
            STATE.delay_auto, STATE.delay_info = False, ''
        if STATE.params[key] != num:
            fixed[key] = STATE.params[key]
    return sig, ({'params': fixed} if fixed else {})


def _sync_channels(sig):
    """Merge channel selects from client signals into STATE.

    Guards (a stale tab or a half-bound page must never wipe or corrupt the
    server-side channel detection):
      * the client must send the matching `channelsLog` fingerprint — anything
        else (old page, different log) is ignored entirely;
      * empty / non-numeric values are ignored instead of resetting to None;
      * column indices outside the current header are ignored."""
    if not STATE.logs or sig.get('channelsLog') != _header_hash():
        return
    ch = sig.get('channels') or {}
    header_len = len(STATE.logs[0].header)
    for k in CHANNEL_KEYS:
        v = ch.get(k)
        if v is None or v == '':
            continue
        try:
            iv = int(v)
        except (TypeError, ValueError):
            continue
        if iv != -1 and (iv < 0 or iv >= header_len):
            continue
        STATE.channels[k] = iv if iv >= 0 else None


async def _settings_changed(*groups, **signals):
    """A setting changed: results on screen follow immediately."""
    if STATE.live:
        await asyncio.to_thread(run_analysis)
    return updates('main', *groups, **signals)


# -----------------------------------------------------------------------------
# files
# -----------------------------------------------------------------------------
@app.get("/api/recents")
def get_recents():
    return DatastarResponse([_patch(recents_frag(), '#recents')])


@app.post("/api/definition")
async def api_definition(signals: dict = Depends(read_signals)):
    """The definition dropdown: a bundled version or one of the user's files."""
    sig, fixed = _sync(signals)
    key = str(sig.get('defSel') or '')
    if key in firmware.VERSIONS:
        await asyncio.to_thread(use_builtin, key)
    elif key[:1] == 'r' and key[1:].isdigit():
        return await _load_recent('xdf', int(key[1:]), fixed)
    return everything(**fixed)


@app.post("/api/stock/{i}")
async def api_stock(i: int, signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    if 0 <= i < len(firmware.STOCK):
        name = firmware.STOCK[i][3]
        await asyncio.to_thread(load_bin, name=name, data=firmware.stock_binary(name),
                                recent=WEB_MODE)
    return everything(**fixed)


@app.post("/api/update")
async def api_update(signals: dict = Depends(read_signals)):
    """Prepare the loaded calibration for the other firmware version."""
    _, fixed = _sync(signals)
    await asyncio.to_thread(make_update)
    return updates('main', **fixed)


@app.post("/api/update/close")
async def api_update_close(signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    STATE.update = None
    return updates('main', **fixed)


@app.post("/api/update/use")
async def api_update_use(signals: dict = Depends(read_signals)):
    """Go on with the moved calibration as the loaded binary. It keeps the age of
    the original, so logs recorded with that one do not count as outdated."""
    _, fixed = _sync(signals)
    if STATE.update:
        await asyncio.to_thread(load_bin, name=_update_name(), data=STATE.update.data,
                                mtime=STATE.bin_mtime, recent=WEB_MODE)
    return everything(**fixed)


@app.post("/api/recent/{kind}/{i}")
async def recent_load(kind: str, i: int, signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    return await _load_recent(kind, i, fixed)


async def _load_recent(kind, i, fixed):
    lst = STATE.recent.get(kind, [])
    if not 0 <= i < len(lst):
        return updates('files')
    name = lst[i]
    if WEB_MODE:
        ent = STATE.session_file(kind, name)
        if ent is None:
            STATE.log(f"!! {name} is no longer in this session's memory — upload it again.")
            return updates('files')
        data, mtime = ent
        if kind == 'log':
            await asyncio.to_thread(add_log_files, [(name, data, mtime)])
        else:
            await asyncio.to_thread(load_xdf if kind == 'xdf' else load_bin,
                                    name=name, data=data, mtime=mtime)
        return everything(**fixed)
    if not os.path.isfile(name):
        lst.remove(name)
        STATE.save_store()
        STATE.log(f"!! Recent file no longer exists: {name}")
        return updates('files')
    await asyncio.to_thread(_load_paths, kind, [name])
    return everything(**fixed)


def _load_paths(kind, paths):
    if kind == 'xdf':
        load_xdf(paths[0])
    elif kind == 'bin':
        load_bin(paths[0])
    else:
        add_log_paths(paths)


async def _load_path_or_nearby(signals, key, extension, selected_path, loader):
    sig, _ = _sync(signals)
    if WEB_MODE:                      # never open server-side paths for a visitor
        return updates()
    path = (sig.get(key) or '').strip().strip('"').strip()
    if path:
        await asyncio.to_thread(loader, path)
        return everything()
    if selected_path:
        return updates()

    entry_point = sys.executable if getattr(sys, 'frozen', False) else __file__
    folder = os.path.dirname(os.path.abspath(entry_point))
    try:
        with os.scandir(folder) as entries:
            matches = [entry.path for entry in entries
                       if entry.name.lower().endswith(extension) and entry.is_file()]
    except OSError as exc:
        STATE.log(f"!! Could not scan the program folder: {exc}")
        return updates()

    if len(matches) == 1:
        if await asyncio.to_thread(loader, matches[0]):
            return everything(**{key: matches[0]})
    elif not matches:
        STATE.log(f"!! No {extension} file next to the program. Browse or enter its path.")
    else:
        STATE.log(f"!! Multiple {extension} files next to the program. Browse or enter a path.")
    return everything()


@app.post("/api/xdf")
async def api_xdf(signals: dict = Depends(read_signals)):
    return await _load_path_or_nearby(signals, 'xdfPath', '.xdf',
                                      None if STATE.builtin else STATE.xdf_path, load_xdf)


@app.post("/api/bin")
async def api_bin(signals: dict = Depends(read_signals)):
    return await _load_path_or_nearby(signals, 'binPath', '.bin', STATE.bin_path, load_bin)


@app.post("/api/logs/add")
async def api_logs_add(signals: dict = Depends(read_signals)):
    sig, _ = _sync(signals)
    if WEB_MODE:
        return updates()
    raw = sig.get('logPath') or ''
    await asyncio.to_thread(add_log_paths, raw.replace(';', '\n').split('\n'))
    return everything(logPath='')


@app.post("/api/pick/{kind}")
async def api_pick(kind: str, signals: dict = Depends(read_signals)):
    """Open the native Windows file dialog; load whatever the user picks."""
    if WEB_MODE:
        STATE.log("Native dialogs are unavailable in the web version — "
                  "use the upload buttons or drag & drop.")
        return updates()
    if kind not in ('xdf', 'bin', 'logs'):
        return updates()
    paths = await asyncio.to_thread(request_files, kind)
    if not paths:
        return updates()
    async with STATE.alock:
        _sync_channels(signals or {})
        await asyncio.to_thread(_load_paths, 'log' if kind == 'logs' else kind, paths)
        return everything()


@app.post("/api/refresh")
async def api_refresh(signals: dict = Depends(read_signals)):
    """Re-render everything the server knows (used after uploads). Nothing is
    taken from the page: its channel selects still show the previous state."""
    return everything()


class _UploadTooBig(Exception):
    pass


def _upload_mtime(mtimes, index, name):
    try:
        ms = mtimes[index] if isinstance(mtimes, list) else mtimes.get(name)
        return float(ms) / 1000.0 if ms and math.isfinite(float(ms)) else None
    except (IndexError, AttributeError, TypeError, ValueError):
        return None


@app.post("/api/upload")
async def api_upload(request: Request):
    """Drag & drop / upload target. Web mode keeps everything in RAM; the
    desktop version also saves a copy into the uploads folder."""
    too_big = JSONResponse({'error': f"larger than the {MAX_UPLOAD // MB} MB upload limit"},
                           status_code=413)
    try:
        if int(request.headers.get('content-length') or 0) > MAX_UPLOAD + MB:
            return too_big
    except ValueError:
        return Response(status_code=400)
    received = 0

    async def limited():
        """Not every client announces the size: stop reading at the limit."""
        nonlocal received
        msg = await request.receive()
        received += len(msg.get('body') or b'')
        if received > MAX_UPLOAD + MB:
            raise _UploadTooBig
        return msg
    try:
        form = await Request(request.scope, limited).form()
    except _UploadTooBig:
        return too_big
    # last modified, ms since epoch: a list in the order of the files, or {name: time}
    try:
        mtimes = json.loads(str(form.get('mtimes') or '{}'))
    except ValueError:
        mtimes = {}
    files = {'xdf': [], 'bin': [], 'log': []}
    total, index = 0, -1
    for _key, field in form.multi_items():
        if not hasattr(field, 'read'):
            continue
        index += 1
        name = re.split(r'[\\/]', field.filename or '')[-1]
        data = await field.read()
        total += len(data)
        if total > MAX_UPLOAD:
            return too_big
        if not name or not data:
            STATE.log(f"!! {name or 'Unnamed file'} is empty — ignored.")
            continue
        kind = {'.xdf': 'xdf', '.bin': 'bin', '.csv': 'log', '.xdl': 'log'}.get(
            os.path.splitext(name)[1].lower())
        if kind is None:
            STATE.log(f"!! {name} ignored — expected .xdf, .bin, .csv or .xdl.")
            continue
        files[kind].append((name, data, _upload_mtime(mtimes, index, name)))
    async with STATE.alock:
        await asyncio.to_thread(_load_uploads, files)
    if WEB_MODE:
        with _SESSIONS_LOCK:          # this session may have grown a lot
            _evict_sessions(request.cookies.get('ve_sid'))
    return JSONResponse({'files': sum(map(len, files.values()))})


def _load_uploads(files):
    if WEB_MODE:
        for name, data, mtime in files['xdf']:
            load_xdf(name=name, data=data, mtime=mtime)
        for name, data, mtime in files['bin']:
            load_bin(name=name, data=data, mtime=mtime)
        if files['log']:
            add_log_files(files['log'])
        return
    for kind in ('xdf', 'bin', 'log'):
        paths = []
        for name, data, mtime in files[kind]:
            # one folder per content: files of the same name must not replace each other
            path = os.path.join(STATE.uploads_dir(), hashlib.sha256(data).hexdigest()[:16],
                                re.sub(r'[^\w .()-]', '_', name))
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                write_bytes_robust(path, data)
                if mtime:                      # keep the age for the old-log check
                    os.utime(path, (mtime, mtime))
            except (OSError, OverflowError) as e:
                STATE.log(f"!! Could not store {name}: {e}")
                continue
            paths.append(path)
        if kind == 'log':
            add_log_paths(paths)
        else:
            for p in paths:
                _load_paths(kind, [p])
    _prune_uploads()


def _prune_uploads():
    """Drop stored copies that no recent-files entry points to any more. Only folders
    made by _load_uploads() that still hold nothing but that one copy."""
    folder = STATE.uploads_dir()
    keep = {STATE._recent_key(os.path.dirname(p)) for lst in STATE.recent.values() for p in lst}
    try:
        with os.scandir(folder) as entries:
            old = [e.path for e in entries if e.is_dir() and re.fullmatch(r'[0-9a-f]{16}', e.name)
                   and STATE._recent_key(e.path) not in keep]
        for path in old:
            if len(os.listdir(path)) == 1:
                shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


@app.post("/api/logs/remove/{i}")
async def api_logs_remove(i: int, signals: dict = Depends(read_signals)):
    _sync(signals)
    if 0 <= i < len(STATE.logs):
        lg = STATE.logs.pop(i)
        STATE.log(f"Log removed: {os.path.basename(lg.path)}")
        _logs_removed()
    return everything()


@app.post("/api/logs/clear")
async def api_logs_clear(signals: dict = Depends(read_signals)):
    _sync(signals)
    STATE.logs.clear()
    STATE.log("All logs removed.")
    _logs_removed()
    return everything()


def _logs_removed():
    if not STATE.logs:
        STATE.channels = {}
        STATE.param_view = None
    _inputs_changed()


# -----------------------------------------------------------------------------
# settings
# -----------------------------------------------------------------------------
@app.post("/api/channel")
async def api_channel(signals: dict = Depends(read_signals)):
    before = dict(STATE.channels)
    _, fixed = _sync(signals)
    if any(before.get(k) != STATE.channels.get(k) for k in ('afr1', 'afr2')):
        _detect_units()
    if before.get('map') != STATE.channels.get('map') and STATE.logs:
        _detect_map_scale()
    return await _settings_changed('logs', 'source', **fixed)


@app.post("/api/corrmode/{m}")
async def api_corrmode(m: str, signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    if m in CORR_MODES:
        STATE.corr_mode = m
        if m == 'trim' and STATE.param_view in ('afr', 'target', 'lambda'):
            STATE.param_view = None
    return await _settings_changed('source', 'logs', **fixed)


@app.post("/api/afrsrc/{s}")
async def api_afrsrc(s: str, signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    if s in ('avg', 'b1', 'b2'):
        STATE.afr_src = s
    return await _settings_changed('source', **fixed)


@app.post("/api/mapunit/{u}")
async def api_mapunit(u: str, signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    if u in MAP_UNITS:
        STATE.map_scale = MAP_UNITS[u][1]
    return await _settings_changed('logs', **fixed)


@app.post("/api/units/{u}")
async def api_units(u: str, signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    if u in ('afr', 'lambda'):
        STATE.units = u
    return await _settings_changed('source', **fixed)


@app.post("/api/params")
async def api_params(signals: dict = Depends(read_signals)):
    switches = (STATE.params['steady'], STATE.params['hybrid'])
    _, fixed = _sync(signals)
    # these switches decide which channels and options there are
    groups = ('source', 'logs') if (STATE.params['steady'], STATE.params['hybrid']) != switches else ()
    return await _settings_changed(*groups, **fixed)


@app.post("/api/delay/estimate")
async def api_delay_estimate(signals: dict = Depends(read_signals)):
    _sync(signals)
    ms, STATE.delay_info = await asyncio.to_thread(estimate_delay)
    STATE.log(STATE.delay_info)
    if ms is None:
        return updates('source')
    STATE.params['afrDelay'] = ms
    STATE.delay_auto = True
    return await _settings_changed('source', params={'afrDelay': ms})


MAX_RULES = 12


@app.post("/api/rule/add")
async def api_rule_add(signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    if STATE.logs and len(STATE.rules) < MAX_RULES:
        header = STATE.logs[0].header
        # a harmless starting point: engine speed > 0
        col = STATE.channels.get('rpm')
        _new_rule(col if col is not None and col < len(header) else 0, '>', 0.0)
        STATE.save_store()
    return await _settings_changed('rules', **fixed)


@app.post("/api/rule/preset/{col}/{op}/{value}")
async def api_rule_preset(col: int, op: str, value: float,
                          signals: dict = Depends(read_signals)):
    """Quick-add a rule from a preset chip (e.g. accelerator pedal > 1)."""
    _, fixed = _sync(signals)
    if (STATE.logs and 0 <= col < len(STATE.logs[0].header) and math.isfinite(value)
            and op in dict(RULE_OPS) and len(STATE.rules) < MAX_RULES):
        _new_rule(col, op, value)
        STATE.save_store()
    return await _settings_changed('rules', **fixed)


@app.post("/api/rule/update/{i}")
async def api_rule_update(i: int, signals: dict = Depends(read_signals)):
    sig, fixed = _sync(signals)
    entry = (sig.get('rules') or {})
    entry = entry.get(str(i)) if isinstance(entry, dict) else None
    if 0 <= i < len(STATE.rules) and isinstance(entry, dict):
        rule = STATE.rules[i]
        try:
            col = int(entry.get('col', rule['col']))
            if STATE.logs and 0 <= col < len(STATE.logs[0].header):
                rule['col'], rule['name'] = col, STATE.logs[0].header[col].strip()
        except (TypeError, ValueError):
            pass
        if entry.get('op') in dict(RULE_OPS):
            rule['op'] = entry['op']
        try:
            val = float(entry.get('val', rule['value']))
            rule['value'] = val if math.isfinite(val) else rule['value']
        except (TypeError, ValueError):
            pass
        STATE.save_store()
    return await _settings_changed('rules', **fixed)


@app.post("/api/rule/remove/{i}")
async def api_rule_remove(i: int, signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    if 0 <= i < len(STATE.rules):
        STATE.rules.pop(i)
        STATE.save_store()
    return await _settings_changed('rules', **fixed)


# -----------------------------------------------------------------------------
# analysis and views
# -----------------------------------------------------------------------------
@app.post("/api/analyze")
async def api_analyze(signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    STATE.update = None
    await asyncio.to_thread(run_analysis)
    return updates('main', **fixed)


@app.post("/api/view/{t}")
async def api_view(t: int, signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    STATE.show_table = min(max(t, OVERVIEW), len(STATE.tuner.tables))
    return updates('main', **fixed)


@app.post("/api/viewmode/{i}")
async def api_viewmode(i: int, signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    if 0 <= i < len(VIEW_MODES):
        STATE.view_mode = VIEW_MODES[i]
        STATE.param_view = None
    return updates('main', **fixed)


@app.post("/api/paramview")
async def api_paramview(signals: dict = Depends(read_signals)):
    sig, fixed = _sync(signals)
    key = str(sig.get('paramSel') or '').strip()
    STATE.param_view = None
    if key in ('afr', 'target', 'lambda'):
        STATE.param_view = key
    elif key.startswith('col:') and key[4:].isdigit() and STATE.logs:
        if int(key[4:]) < len(STATE.logs[0].header):
            STATE.param_view = ('col', int(key[4:]))
    return updates('main', **fixed)


@app.post("/api/revert")
async def api_revert(signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    if STATE.analysis_valid:
        STATE.tuner.revert()
        STATE.log("All tables are back to their original values. Analyze again to re-apply the corrections.")
    return updates('main', **fixed)


@app.post("/api/ack-reuse")
async def api_ack_reuse(signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    STATE.reuse_ack = True
    STATE.log("Saving unlocked although a log was already used for this binary.")
    return updates('main', **fixed)


@app.post("/api/ack-version")
async def api_ack_version(signals: dict = Depends(read_signals)):
    _, fixed = _sync(signals)
    STATE.version_ack = True
    STATE.log("Saving unlocked although the firmware version of this binary is unknown.")
    return updates('main', **fixed)


# -----------------------------------------------------------------------------
# output
# -----------------------------------------------------------------------------
def _bin_name():
    return os.path.splitext(os.path.basename(STATE.bin_path or "tuned.bin"))[0] + "_VEtuned.bin"


def _report_name():
    return os.path.splitext(os.path.basename(STATE.bin_path or "report"))[0] + "_VEtune_report.csv"


def _report_csv():
    """Full CSV change report (all cells of all VE tables) as text."""
    tun = STATE.tuner
    facs = tun.factors(STATE.params['smoothing'])
    buf = io.StringIO(newline='')
    wr = csv.writer(buf)
    wr.writerow(["table", "map_kpa", "rpm", "original", "new", "delta_pct",
                 "raw_original", "raw_new", "eff_samples", "corr_factor", "tuned"])
    for t, td in enumerate(tun.tables):
        for rr in range(td.rows):
            for cc in range(td.cols):
                old = tun.orig[t][rr, cc]
                new = tun.new[t][rr, cc]
                wr.writerow([
                    td.title, f"{tun.map_ax[rr]:.1f}", int(tun.rpm_ax[cc]),
                    f"{old:.4f}", f"{new:.4f}",
                    f"{(new / old - 1) * 100:+.2f}" if old else "0",
                    tun.orig_raw[t][rr, cc], tun.new_raw[t][rr, cc],
                    f"{tun.W[t][rr, cc]:.2f}", f"{facs[t][rr, cc]:.4f}",
                    int(tuned_cells(t)[rr, cc])])
    return buf.getvalue()


async def _save_native(blob, name):
    """Native Save As dialog (desktop). Returns the chosen path or None."""
    tmp = os.path.join(os.path.dirname(STATE.store), name)
    try:
        await asyncio.to_thread(write_bytes_robust, tmp, blob)
        return await asyncio.to_thread(_save_via_subprocess, tmp, name)
    except OSError as e:
        STATE.log(f"!! Could not save {name}: {e}")
        return None
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


@app.post("/api/save/bin")
async def save_bin(signals: dict = Depends(read_signals)):
    """Native Save As dialog for the tuned binary (desktop app only)."""
    if WEB_MODE or not can_save():
        return updates()
    blob = STATE.tuner.write_binary(STATE.bin_data)
    target = await _save_native(blob, _bin_name())
    if target:
        remember_tune(blob)
        STATE.log(f"Tuned binary saved: {target}")
    return updates()


@app.post("/api/save/update")
async def save_update(signals: dict = Depends(read_signals)):
    """Native Save As dialog for the moved calibration (desktop app only)."""
    if WEB_MODE or not STATE.update:
        return updates()
    target = await _save_native(STATE.update.data, _update_name())
    if target:
        STATE.log(f"{STATE.update.target} binary saved: {target}")
    return updates()


@app.post("/api/save/stock/{i}")
async def save_stock(i: int, signals: dict = Depends(read_signals)):
    if WEB_MODE or not 0 <= i < len(firmware.STOCK):
        return updates()
    name = firmware.STOCK[i][3]
    target = await _save_native(firmware.stock_binary(name), name)
    if target:
        STATE.log(f"Stock binary saved: {target}")
    return updates()


@app.post("/api/save/report")
async def save_report(signals: dict = Depends(read_signals)):
    """Native Save As dialog for the CSV change report (desktop app only)."""
    if WEB_MODE or not STATE.analysis_valid:
        return updates()
    target = await _save_native(_report_csv().encode("utf-8-sig"), _report_name())
    if target:
        STATE.log(f"Report saved: {target}")
    return updates()


def _download(content, name, media_type):
    return Response(content=content, media_type=media_type,
                    headers={'Content-Disposition': f"attachment; filename*=UTF-8''{quote(name)}"})


@app.get("/api/download/bin")
def download_bin():
    """Browser download of the tuned binary (web mode)."""
    if not STATE.analysis_valid:
        return Response(status_code=404)
    if reuse_blocked():
        return Response("a loaded log was already used to tune this binary", status_code=409)
    if version_blocked():
        return Response("the firmware version of this binary is unknown", status_code=409)
    blob = STATE.tuner.write_binary(STATE.bin_data)
    remember_tune(blob)
    STATE.log(f"Tuned binary downloaded: {_bin_name()}")
    return _download(blob, _bin_name(), 'application/octet-stream')


@app.get("/api/download/update")
def download_update():
    if not STATE.update:
        return Response(status_code=404)
    STATE.log(f"{STATE.update.target} binary downloaded: {_update_name()}")
    return _download(STATE.update.data, _update_name(), 'application/octet-stream')


@app.get("/api/download/stock/{i}")
def download_stock(i: int):
    if not 0 <= i < len(firmware.STOCK):
        return Response(status_code=404)
    name = firmware.STOCK[i][3]
    return _download(firmware.stock_binary(name), name, 'application/octet-stream')


@app.get("/api/download/report")
def download_report():
    """Browser download of the CSV change report (web mode)."""
    if not STATE.analysis_valid:
        return Response(status_code=404)
    STATE.log(f"Report downloaded: {_report_name()}")
    return _download(_report_csv().encode('utf-8-sig'), _report_name(), 'text/csv; charset=utf-8')


# -----------------------------------------------------------------------------
# entry point
# -----------------------------------------------------------------------------
def _free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _serve(port, host=None):
    import uvicorn
    uvicorn.run(app, host=host or os.environ.get('VE_HOST') or '127.0.0.1', port=port,
                log_level="warning", log_config=None)


def _run_pick_child(argv):
    """Child process modes (spawned by the server):
    --pick <kind> --out <file> [--dir <dir>]     : open open-file dialog, write JSON
    --save <src> --out <file> --name <n> [--dir <d>] : open save-as dialog, copy file"""
    if "--save" in argv:
        src = argv[argv.index("--save") + 1]
        out = argv[argv.index("--out") + 1]
        name = argv[argv.index("--name") + 1] if "--name" in argv else "output.bin"
        d = argv[argv.index("--dir") + 1] if "--dir" in argv else ""
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        root.update_idletasks()
        try:
            target = filedialog.asksaveasfilename(
                parent=root, title=f"Save {name}", initialdir=d or None,
                initialfile=name, defaultextension=os.path.splitext(name)[1],
                filetypes=[("CSV report", "*.csv") if name.lower().endswith(".csv")
                           else ("Binary", "*.bin"), ("All files", "*.*")])
            result = [target] if target else []
            if target:
                try:
                    shutil.copyfile(src, target)
                except OSError as e:       # the server shows it, this process has no output
                    result = {"error": f"{target}: {e.strerror or e}"}
        finally:
            root.destroy()
    else:
        kind = argv[argv.index("--pick") + 1] if "--pick" in argv else "logs"
        out = argv[argv.index("--out") + 1] if "--out" in argv else ""
        if "--dir" in argv:
            d = argv[argv.index("--dir") + 1]
            if os.path.isdir(d):
                STATE.dirs[kind if kind != "logs" else "log"] = d
        paths = pick_files(kind)
        result = paths
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f)


def _save_via_subprocess(src_path, default_name):
    """Open the native Save As dialog (child process); copies src to the chosen path.
    Returns the chosen path or None on cancel or failure."""
    res = _dialog_process(["--save", src_path, "--name", default_name,
                           "--dir", STATE.dirs.get("bin", "")])
    return res[0] if res else None


def main():
    # windowed (frozen) builds have no console: sys.stdout/stderr are None
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    argv = sys.argv[1:]

    # child mode: native file dialog process (spawned by request_files / save endpoints)
    if "--pick" in argv or "--save" in argv:
        _run_pick_child(argv)
        return

    port = int(argv[argv.index("--port") + 1]) if "--port" in argv else _free_port()
    url = f"http://127.0.0.1:{port}"

    threading.Thread(target=_serve, args=(port,), daemon=True).start()

    # wait until the server accepts connections before opening any UI
    import urllib.request
    for _ in range(100):
        try:
            urllib.request.urlopen(url + "/healthz", timeout=0.5)
            break
        except Exception:
            time.sleep(0.1)

    mode = "window"
    if "--browser" in argv or os.environ.get("VE_BROWSER"):
        mode = "browser"
    if "--no-ui" in argv or os.environ.get("VE_NO_UI"):
        mode = "server"

    if mode == "window":
        try:
            import webview
            webview.create_window(APP_NAME, url, width=1440, height=920,
                                  min_size=(1100, 700))
            webview.start()          # blocks until the app window is closed
            print("window closed - shutting down")
            os._exit(0)              # the server dies with the window
        except ImportError:
            print("pywebview not installed - falling back to the default browser")
            mode = "browser"
    if mode == "browser":
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
        print("Ctrl+C to stop the server")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
        os._exit(0)
    # server-only mode: block forever
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
