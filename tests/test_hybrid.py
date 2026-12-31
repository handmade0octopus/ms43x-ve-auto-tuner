"""Wideband + stock lambda sensors (synthetic data)."""
import numpy as np
import pytest

from conftest import MAP, RPM, Browser
from core import hybrid

COLUMNS = ('Timestamp (ms)', 'engine speed (RPM)', 'map (kPa)', 'active ve table (u)', 'afr 1 (AFR)',
           'afr target (AFR)', 'stft 1 (%)', 'stft 2 (%)', 'ltft 1 (%)', 'ltft 2 (%)', 'fuel inj (ms)',
           'coolant temp (C)', 'Lambda Control 1', 'Lambda Control 2', 'Full Load')


def closed(n=200, wb=1.0, stft1=0.0, stft2=0.0, ltft1=0.0, ltft2=0.0, rpm=2000, kpa=50):
    """Steady closed loop; wb: lambda the wideband shows."""
    swing = np.where(np.arange(n) % 2 == 0, 2.0, -2.0)
    return (n, rpm, kpa, 14.7 * wb, 14.7, stft1 + swing, stft2 + swing, ltft1, ltft2, 3, 90, 1, 1, 0)


def full_load(n=100, afr=12.9, target=12.9, ltft1=0.0, ltft2=0.0, rpm=3000, kpa=100):
    return (n, rpm, kpa, afr, target, 0.0, 0.0, ltft1, ltft2, 9, 90, 0, 0, 1)


def log(*parts, columns=COLUMNS):
    rows, i = [','.join(columns)], 0
    for n, *values in parts:
        cols = [np.broadcast_to(np.asarray(v, dtype=float), n) for v in values]
        cols.insert(2, np.full(n, 4.0))                       # VE table
        for k in range(n):
            rows.append(f'{i * 100},' + ','.join(f'{c[k]:.6g}' for c in cols))
            i += 1
    return '\n'.join(rows).encode()


def run(*parts, bank=None):
    browser = Browser()
    browser.load(log(*parts)).post('/api/corrmode/afr+trim')
    if bank:
        browser.post('/api/afrsrc/' + bank)
    page = browser.analyze()
    return browser, page


def change(browser, rpm, kpa):
    """What apply() did to the cell of table 4."""
    t = browser.state.tuner
    at = list(MAP).index(kpa), list(RPM).index(rpm)
    return t.new_raw[3][at] / t.orig_raw[3][at]


# ---- which sensor measures what ------------------------------------------------
def test_closed_loop_takes_the_stock_sensors():
    # the wideband reads 3 % rich: AFR / target x trims would say "nothing to do"
    b, _ = run(closed(wb=0.97, stft1=3, stft2=3))
    assert b.factor() == pytest.approx(1.03, abs=1e-6)


def test_switched_off_it_is_the_plain_formula():
    browser = Browser()
    browser.load(log(closed(wb=0.97, stft1=3, stft2=3))).post('/api/corrmode/afr+trim', params={'hybrid': False})
    browser.analyze()
    assert browser.factor() == pytest.approx(0.97 * 1.03, abs=1e-3)


def test_open_loop_takes_the_wideband():
    b, _ = run(closed(), full_load(afr=12.9 * 1.05))
    assert b.factor(kpa=100, rpm=3000) == pytest.approx(1.05, abs=1e-4)
    assert b.factor() == pytest.approx(1.0, abs=1e-6)


@pytest.mark.parametrize('offset, factor', [(0.96, 1 / 0.96), (1.04, 1.0)])
def test_wideband_offset_is_only_corrected_towards_more_fuel(offset, factor):
    b, _ = run(closed(wb=offset), full_load())
    assert b.factor(kpa=100, rpm=3000) == pytest.approx(factor, abs=1e-4)


def test_wideband_far_from_the_stock_sensors_is_not_used():
    b, page = run(closed(wb=0.88), full_load(afr=14.0))
    assert b.state.tuner.W[3][list(MAP).index(100)].sum() == 0
    assert 'does not agree with the stock sensors' in page


def test_negative_trim_takes_no_fuel_away_in_open_loop():
    b, _ = run(closed(), full_load(afr=12.9 * 1.02, ltft1=-6, ltft2=-6))
    assert b.factor(kpa=100, rpm=3000) == pytest.approx(1.02, abs=1e-4)


def test_other_bank_gets_its_fuel_when_the_wideband_sits_in_one():
    b, _ = run(closed(stft2=4), full_load(), bank='b1')
    assert b.factor(kpa=100, rpm=3000) == pytest.approx(1.04, abs=1e-3)


# ---- limits --------------------------------------------------------------------
def test_high_load_lean_step_is_small():
    b, _ = run(closed(), full_load(afr=12.0))
    assert change(b, 3000, 100) == pytest.approx(0.97, abs=1e-3)


def test_unchecked_wideband_only_adds():
    b, _ = run(full_load(afr=12.0))
    assert change(b, 3000, 100) == 1
    b, _ = run(full_load(afr=13.5))
    assert change(b, 3000, 100) > 1.04


def test_high_load_is_not_leaned_from_closed_loop():
    b, _ = run(closed(), closed(rpm=3000, kpa=100, stft1=-6, stft2=-6))
    assert change(b, 3000, 100) == 1


def test_lean_at_high_load_is_reported():
    _, page = run(closed(), full_load(afr=14.5))
    assert 'DANGER' in page


def test_volts_are_not_a_mixture():
    columns = [c.replace('afr 1 (AFR)', 'Downstream Lambda Sensor Input Bank 1 (V)') for c in COLUMNS]
    part = list(closed())
    part[3] = 0.75
    browser = Browser()
    browser.load(log(tuple(part), columns=columns)).post('/api/corrmode/afr+trim')
    browser.analyze()
    assert not browser.state.analysis_valid


# ---- open-loop sample selection -------------------------------------------------
def open_codes(**over):
    n = 100
    t = np.arange(n) * 0.1
    sig = dict(mapkpa=95, stft1=0, stft2=0, ltft1=0, ltft2=0, inj1=9, clt=90, lambda1=0, lambda2=0)
    sig.update(over)
    sig = {k: np.array(np.broadcast_to(v, n), dtype=float) for k, v in sig.items()}
    code, _ = hybrid.open_loop(sig, t, 0.0, 75, 0.5, ('1', '2'))
    return np.array([hybrid.REASONS[c] if c >= 0 else 'closed' for c in code])


def test_open_loop_waits_and_then_counts():
    why = open_codes()
    assert (why[:10] != '').all() and (why[11:] == '').all()


def test_tip_in_and_fuel_cut_are_left_out():
    step = np.where(np.arange(100) < 50, 40, 95)
    why = open_codes(mapkpa=step)
    assert (why[50:54] == 'open loop: load changing').all() and (why[57:] == '').all()
    cut = np.where((np.arange(100) >= 40) & (np.arange(100) < 45), 0, 9)
    why = open_codes(inj1=cut)
    assert (why[40:59] == 'open loop: fuel cut or just after').all() and (why[62:] == '').all()


def test_lambda_control_flag_keeps_a_sample_closed():
    assert (open_codes(lambda1=1) == 'closed').all()
