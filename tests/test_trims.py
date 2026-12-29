"""Closed-loop calibration from the two stock lambda sensors (synthetic data)."""
import struct
from types import SimpleNamespace

import numpy as np
import pytest

from conftest import Browser
from core import trims
from core.logs import guess_channels
from core.tuner import Tuner
from core.xdl import parse_xdl


def wave(n, mean=0.0, amp=2.0):
    """A switching closed-loop controller."""
    return mean + np.where(np.arange(n) % 2 == 0, amp, -amp)


def signals(n=200, **over):
    s = dict(rpm=2000, mapkpa=50, avt=4, stft1=wave(n), stft2=wave(n), ltft1=0, ltft2=0,
             clt=90, inj1=3, inj2=3, lambda1=1, lambda2=1)
    s.update(over)
    return {k: None if v is None else np.array(np.broadcast_to(v, n), dtype=float)
            for k, v in s.items()}


def run(n=200, clt_min=60, **over):
    t = np.arange(n) * 0.1
    b1, b2, code = trims.condition(signals(n, **over), t, clt_min, 0.5, 14.7)
    return b1, b2, np.array(trims.REASONS)[code]


def test_steady_closed_loop_is_used_after_settling():
    _, _, why = run()
    assert (why[:20] != '').all() and (why[25:] == '').all()


@pytest.mark.parametrize('over, reason', [
    (dict(stft1=0), 'STFT frozen (open loop)'),
    (dict(stft2=0), 'STFT frozen (open loop)'),
    (dict(lambda2=0), 'lambda control off'),
    (dict(fullload=1), 'full load / enrichment'),
    (dict(target=12.9), 'full load / enrichment'),
    (dict(fuelcut=1), 'fuel cut'),
    (dict(inj1=0), 'fuel cut'),
    (dict(clt=70), 'engine not warm'),
    (dict(warmup=1), 'engine not warm'),
    (dict(misfire=1), 'misfire'),
    (dict(stft1=wave(200, 25, 0.5)), 'STFT at its limit'),
])
def test_unusable_states_are_rejected(over, reason):
    _, _, why = run(**over)
    assert not (why == '').any()
    assert reason in why


def test_recovery_after_an_interruption():
    off = np.ones(200)
    off[100:105] = 0
    _, _, why = run(lambda1=off)
    assert (why[100:105] == 'lambda control off').all()
    assert (why[105:124] == 'settling after an interruption').all()
    assert (why[130:] == '').all()


def test_moving_operating_point_is_rejected():
    _, _, why = run(rpm=np.linspace(1000, 6000, 200))
    assert not (why == '').any()


def test_additive_adaptation_counts_at_idle():
    b1, b2, _ = run(ltftadd1=0.15, ltftadd2=0, stft1=wave(200), stft2=wave(200))
    assert b1.mean() == pytest.approx(5.0) and b2.mean() == pytest.approx(0.0)


# ---- what apply() may do with the result -----------------------------------
def tune(n=100, kpa=50, bank1=0.0, bank2=0.0, dt=0.05):
    t = Tuner()
    t.nt, t.rpm_ax, t.map_ax = 1, np.array([1000., 3000.]), np.array([50., 90.])
    t.tables = [SimpleNamespace(vmin=None, vmax=None, scale=1.0)]
    t.orig_raw = [np.full((2, 2), 1000)]
    t.orig = [t.orig_raw[0].astype(float)]
    one = np.ones(n)
    t.analyze(dict(rpm=one * 1000, mapkpa=one * kpa, avt=one, time=np.arange(n) * dt,
                   trim=one * (bank1 + bank2) / 2, trim1=one * bank1, trim2=one * bank2,
                   trim_code=np.zeros(n, dtype=np.int8)),
              dict(rpm_min=0, rpm_max=8000, corr_mode='trim'))
    t.apply(dict(strength=100, max_change=15, min_samples=5))
    return t, int(t.new_raw[0][int(kpa >= 90), 0])


def test_adding_fuel_uses_both_banks():
    assert tune(bank1=8, bank2=10)[1] == 1090


def test_leaning_is_limited_per_pass():
    assert tune(bank1=-9, bank2=-9)[1] == 950


def test_high_load_is_never_leaned():
    assert tune(kpa=90, bank1=-9, bank2=-9)[1] == 1000
    assert tune(kpa=90, bank1=9, bank2=9)[1] == 1090


def test_removal_is_bounded_by_the_bank_needing_most_fuel():
    assert tune(bank1=-6, bank2=-1)[1] == 990
    assert tune(bank1=-5, bank2=1)[1] == 1000


def test_disagreeing_banks_leave_the_cell_alone():
    t, value = tune(bank1=10, bank2=-2)
    assert value == 1000 and t.table_stats[0]['split'] == 1 and not t.hit[0].any()


def test_a_cell_needs_a_second_of_data():
    assert tune(n=10, bank1=8, bank2=8)[1] == 1000
    assert tune(n=30, bank1=8, bank2=8)[1] == 1080


# ---- the MS4X ADX names, end to end ----------------------------------------
ADX_002 = ['Time', 'Engine Speed', 'Manifold Pressure', 'Active VE Table', 'STFT Bank 1',
           'STFT Bank 2', 'LTFT Multiplicative Bank 1', 'LTFT Multiplicative Bank 2',
           'LTFT Additive Bank 1', 'LTFT Additive Bank 2', 'Injection Time Bank 1',
           'Injection Time Bank 2', 'Coolant Temperature', 'Lambda Control 1', 'Lambda Control 2',
           'Full Load', 'LUT Full Load']


def adx_log(n=400):
    rows = [','.join(ADX_002)]
    for i in range(n):
        swing = 2 if i % 2 == 0 else -2
        rows.append(f'{i * 0.1:.1f},2000,50,4,{8 + swing},{8 + swing},0,2,0,0,3,3,90,ON,ON,OFF,1')
    return ('\n'.join(rows)).encode()


def test_ms4x_adx_names_are_all_found():
    ch = guess_channels(ADX_002)
    for key in ('stft1', 'stft2', 'ltft1', 'ltft2', 'ltftadd1', 'ltftadd2', 'inj', 'inj2',
                'lambda1', 'lambda2', 'fullload', 'clt', 'time'):
        assert key in ch, key
    assert ADX_002[ch['ltft2']] == 'LTFT Multiplicative Bank 2'
    assert ADX_002[ch['fullload']] == 'Full Load'


def test_adx_log_end_to_end():
    browser = Browser()
    browser.load(adx_log()).post('/api/corrmode/trim')
    browser.analyze()
    assert browser.factor() == pytest.approx(1.09, abs=1e-6)


def test_missing_second_bank_is_refused():
    log = adx_log().replace(b'STFT Bank 2', b'something else')
    browser = Browser()
    browser.load(log).post('/api/corrmode/trim')
    browser.analyze()
    assert not browser.state.analysis_valid


# ---- XDL -------------------------------------------------------------------
def test_xdl_status_flags():
    size = 44 + 51
    head = struct.pack('<II', 3, size).ljust(40, b'\0') + struct.pack('<I', 1)
    head += (struct.pack('<I', 0xDAA83ACD) + b'DATAREPLY\0').ljust(51, b'\0')
    payload = bytearray(73)
    payload[0], payload[2] = 0x06, 0x04
    header, columns = parse_xdl(head + struct.pack('<IIB3x', 0, 0, 0) + bytes(payload))
    flag = {name: columns[i][0] for i, name in enumerate(header)}
    assert flag['Full Load'] == 1 and flag['Lambda Control 1'] == 1
    assert flag['Lambda Control 2'] == 0 and flag['Trailing Throttle Fuel Cut'] == 0
