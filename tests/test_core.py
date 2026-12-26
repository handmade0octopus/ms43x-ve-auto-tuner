import numpy as np
import pytest

from core.logs import LogFile, find_column, guess_channels
from core.samples import combine_banks, looks_like_lambda, shift_earlier, slew, time_to_seconds
from core.xdf import find_ve_family, parse_xdf_data

from conftest import TABLES, VE_AT, make_xdf


def test_time_base_from_name_unit_and_values():
    ms = np.arange(10) * 50.0
    assert time_to_seconds(ms, 'Timestamp (ms)')[1] == pytest.approx(0.05)
    assert time_to_seconds(ms / 1000, 'Time', 'Seconds')[1] == pytest.approx(0.05)
    assert time_to_seconds(ms, 'Time')[1] == pytest.approx(0.05)
    assert time_to_seconds(ms / 1000, 'Time')[1] == pytest.approx(0.05)


def test_slew_ignores_pauses_and_clock_resets():
    t = np.array([0, .1, .2, 60, 60.1, 0, .1])
    v = np.array([1000, 1100, 1100, 5000, 5000, 900, 900.])
    assert slew(v, t) == pytest.approx([0, 1000, 0, 0, 0, 0, 0])


def test_shift_earlier_does_not_cross_gaps():
    t = np.array([0, .1, .2, .3, 10, 10.1, 10.2])
    v = np.arange(7.0)
    out = shift_earlier(v, t, 0.1)
    assert out[:3] == pytest.approx([1, 2, 3], abs=1e-3)
    assert np.isnan(out[3])
    assert out[4:6] == pytest.approx([5, 6], abs=1e-3)
    assert np.isnan(out[6])


def test_lambda_detection():
    assert looks_like_lambda(np.array([0.8, 1.0, 1.2])) is True
    assert looks_like_lambda(np.array([12.0, 14.7])) is False
    assert looks_like_lambda(np.array([np.nan, 0])) is None


def test_implausible_bank_is_not_averaged_in():
    railed, healthy = np.array([7.31, 14.0, 7.31]), np.array([14.7, 15.0, 7.4])
    afr, trim = combine_banks([railed, healthy], [np.full(3, 10.0), np.full(3, 2.0)], 10, 19)
    assert afr[:2] == pytest.approx([14.7, 14.5])
    assert afr[2] < 10                    # both bad: still recognisable as implausible
    assert trim[:2] == pytest.approx([2, 6])     # trim belongs to the bank that is used


def test_missing_time_channel_is_not_guessed_from_injection_time():
    ch = guess_channels(['Engine Speed', 'Injection Time Average', 'Injection Time Bank 1'])
    assert ch['inj'] == 1 and 'time' not in ch


def test_find_column_by_name():
    header = ['Time', 'AFR', 'Accelerator Pedal Position', 'Engine Speed Full', 'Engine Speed']
    assert find_column(header, 'accelerator pedal (%)') == 2
    assert find_column(header, 'engine speed') == 4
    assert find_column(header, 'afr target (%)') is None


@pytest.mark.parametrize('text, value', [
    ('a (x),b\n1.5,2\n,3\n', [1.5, np.nan]),
    ('a;b\n1,5;2\n2,5;3\n', [1.5, 2.5]),
    ('recorded today\nTime,b\nSeconds,%\n1.5,2\n', [1.5]),
    ('a,b\n1.5,2\nn/a,n/a\n2.5,1\n', [1.5, 2.5]),
])
def test_csv_dialects(text, value):
    lg = LogFile(None, name='x.csv', data=text.encode())
    assert lg.error is None
    np.testing.assert_allclose(lg.col(0), value)


def test_xdf_base_offset_subtract_is_a_flag():
    xdf = make_xdf()
    for attrs, base in ((b'offset="0x100" subtract="0"', 0x100), (b'offset="0x100" subtract="1"', -0x100)):
        got, tables = parse_xdf_data(xdf.replace(b'offset="0" subtract="0"', attrs))
        assert got == base
        fam = find_ve_family(tables)
        assert len(fam) == TABLES and fam[0].addr == VE_AT + base
