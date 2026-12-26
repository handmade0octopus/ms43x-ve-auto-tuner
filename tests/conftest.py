"""Synthetic ROM, definition and logs. Never add real ones to this repository."""
import json
import os
import sys

os.environ['VE_WEB'] = '1'
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import server  # noqa: E402

RPM = np.array([500, 1000, 1500, 2000, 3000, 4000, 5000, 6000])
MAP = np.array([20, 30, 40, 50, 60, 70, 85, 100])
N = len(RPM)
TABLES = 8
SCALE = 1 / 1024
SIZE = 4096
RPM_AT, MAP_AT, VE_AT = 0x100, 0x120, 0x200


def make_xdf():
    def table(uid, title, addr, rows, cols, scale, axes='', limits=''):
        return (f'<XDFTABLE uniqueid="{uid}"><title>{title}</title>{axes}'
                f'<XDFAXIS id="z"><EMBEDDEDDATA mmedaddress="0x{addr:X}" mmedelementsizebits="16" '
                f'mmedrowcount="{rows}" mmedcolcount="{cols}"/>{limits}'
                f'<MATH equation="{scale} * X"/></XDFAXIS></XDFTABLE>')
    axes = ''.join(f'<XDFAXIS id="{a}"><embedinfo linkobjid="{u}"/><indexcount>{N}</indexcount></XDFAXIS>'
                   for a, u in (('x', 'RPM'), ('y', 'MAP')))
    body = table('RPM', 'rpm axis', RPM_AT, 1, N, 1) + table('MAP', 'map axis', MAP_AT, 1, N, 1)
    for t in range(TABLES):
        body += table(f'V{t}', f'ip_map_ve_{t + 1}__map__n', VE_AT + t * 2 * N * N, N, N, SCALE, axes,
                      '<min>0</min><max>2</max>')
    return (f'<XDFFORMAT><XDFHEADER><BASEOFFSET offset="0" subtract="0"/></XDFHEADER>{body}</XDFFORMAT>').encode()


def make_bin(ve=0.8):
    data = bytearray(np.random.default_rng(1).integers(0, 256, SIZE, dtype=np.uint8).tobytes())
    data[RPM_AT:RPM_AT + 2 * N] = RPM.astype('<u2').tobytes()
    data[MAP_AT:MAP_AT + 2 * N] = MAP.astype('<u2').tobytes()
    raw = np.full(TABLES * N * N, round(ve / SCALE), dtype='<u2').tobytes()
    data[VE_AT:VE_AT + len(raw)] = raw
    return bytes(data)


def make_log(n=400, header=None, **over):
    """CSV log; every channel is constant unless overridden."""
    cols = {'Timestamp (ms)': np.arange(n) * 50, 'engine speed (RPM)': 2000, 'map (kPa)': 50,
            'active ve table (u)': 4.0, 'afr 1 (AFR)': 14.7, 'afr 2 (AFR)': 14.7, 'afr target (AFR)': 14.7,
            'stft 1 (%)': 0, 'stft 2 (%)': 0, 'ltft 1 (%)': 0, 'ltft 2 (%)': 0,
            'fuel inj (ms)': 3, 'coolant temp (C)': 90, 'accelerator pedal (%)': 20}
    names = {k.split(' (')[0].replace(' ', '_').lower(): k for k in cols}
    for k, v in over.items():
        cols[names[k]] = v
    if header:
        cols = {header.get(k, k): v for k, v in cols.items() if header.get(k, k)}
    data = np.column_stack([np.broadcast_to(np.asarray(v, dtype=float), n) for v in cols.values()])
    return (','.join(cols) + '\n' + '\n'.join(','.join(f'{x:.9g}' for x in row) for row in data)).encode()


class Browser:
    """One browser session talking to the app."""
    def __init__(self):
        self.http = TestClient(server.app, headers={'Datastar-Request': 'true'})
        self.http.get('/')

    @property
    def state(self):
        return server._SESSIONS[self.http.cookies['ve_sid']][0]

    def upload(self, *files, mtimes=None):
        r = self.http.post('/api/upload', files=[('files', f) for f in files],
                           data={'mtimes': json.dumps(mtimes or {})})
        assert r.status_code == 200, r.text
        return r

    def post(self, path, **signals):
        r = self.http.post(path, json=signals)
        assert r.status_code == 200, r.text
        return r.text

    def load(self, *logs, blob=None):
        self.upload(('def.xdf', make_xdf()), ('rom.bin', blob or make_bin()),
                    *((f'log{i}.csv', d) for i, d in enumerate(logs)))
        return self

    def analyze(self, **params):
        return self.post('/api/analyze', params=params)

    def factor(self, table=4, rpm=2000, kpa=50):
        t = self.state.tuner
        return t.factors()[table - 1][list(MAP).index(kpa), list(RPM).index(rpm)]


@pytest.fixture
def browser():
    server._SESSIONS.clear()
    return Browser()
