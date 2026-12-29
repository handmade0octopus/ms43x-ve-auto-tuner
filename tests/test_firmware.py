"""Bundled definitions and the transfer between firmware versions (official files)."""
import hashlib
import os

import numpy as np
import pytest

from conftest import make_bin, make_log, make_xdf
from core import firmware as fw

A, B = 'MS43X001', 'MS43X002'
E46 = next(s[3] for s in fw.STOCK if s[0] == A and s[1] == 'E46 M54B30 EU4')


def item(version, title):
    return next(i for i in fw.items(version) if i.title == title)


def words(data, it):
    raw = np.frombuffer(data, 'u1')[fw.CAL:][it.span]
    return raw.view('<u2') if it.bits == 16 else raw


def edited(version=A, **values):
    """Stock binary with whole maps set to a value or list."""
    name = E46 if version == A else 'Siemens_MS43_MS43X002_M54B30.bin'
    data = np.frombuffer(fw.stock_binary(name), 'u1').copy()
    for title, val in values.items():
        words(data, item(version, title))[:] = val
    return data.tobytes()


def test_bundled_files_are_the_official_ones():
    folder = os.path.dirname(fw._path('x'))
    sums = [ln.split() for ln in open(os.path.join(folder, 'SHA256SUMS')) if ln.strip()]
    assert {n for _, n in sums} >= {s[3] for s in fw.STOCK}
    for digest, name in sums:
        assert hashlib.sha256(fw.read_file(name)).hexdigest() == digest


def test_regions_kept_from_the_user_are_equal_in_all_versions():
    ref = fw.stock_binary(E46)
    for *_, name in fw.STOCK:
        assert all(fw.stock_binary(name)[a:b] == ref[a:b] for a, b in fw.KEEP)


@pytest.mark.parametrize('stock', [s for s in fw.STOCK], ids=lambda s: s[3][13:-4])
def test_every_map_arrives_and_nothing_else_changes(stock):
    data, target = fw.stock_binary(stock[3]), B if stock[0] == A else A
    res = fw.transfer(data, target)
    base = fw.stock_binary(fw._base_file(target, stock[2]))
    steps, loose = fw._plan(stock[0], target)
    touched = loose.copy()
    assert fw.version_of(res.data) == target and res.data[:fw.CAL] == base[:fw.CAL]
    assert not (res.dropped or res.limited or res.changed or res.patches)
    for it, src, how in steps:
        got = words(res.data, it)
        if src is None:
            assert np.array_equal(got, words(base, it)), it.title
            continue
        touched[it.span] = True
        want = words(data, src)
        if how == 'copy':
            assert np.array_equal(got, want), it.title
        else:                              # same duty cycle, up to rounding and the signed limit
            a, b = (0.016, 100 / 32768) if target == B else (100 / 32768, 0.016)
            if 'pilot' in it.title:
                want = want.reshape(src.rows, src.cols).T.ravel()
            assert np.allclose(want * a, got * b, atol=0.009), it.title
    cal, ref = (np.frombuffer(d, 'u1')[fw.CAL:] for d in (res.data, base))
    assert not ((cal != ref) & ~touched).any()


def test_there_and_back_again():
    data = edited(c_conf_bc=2, c_inj_flow=630, c_ff_v_max_diag=99, ip_map_ve_3__map__n=700,
                  ip_bc_pwm_pilot__map_req__n=np.arange(96) * 60)
    back = fw.transfer(fw.transfer(data, B).data, A).data
    diff = np.flatnonzero(np.frombuffer(back, 'u1') != np.frombuffer(data, 'u1'))
    assert not len(diff)


def test_items_that_moved_changed_unit_or_meaning():
    pilot = np.arange(96) * 60
    data = edited(c_conf_bc=2, c_conf_n_max=1, c_bc_pwm_max=6250, ip_bc_pwm_pilot__map_req__n=pilot,
                  c_lc_af_target_ron98=125, ip_ti_pvs__pvs__n=77, c_maf_fl_accin=50)
    res = fw.transfer(data, B)
    get = lambda title: words(res.data, item(B, title))
    assert get('c_conf_bc')[0] == 2 and get('c_conf_n_max')[0] == 1 and res.boost == 2
    # 100% must not become 0x8000: the signed limiter of 002 would then always return 100%
    assert get('c_bc_pwm_max')[0] == 0x7FFF
    assert np.array_equal(get('ip_bc_pwm_pilot__map_req__n').reshape(12, 8),
                          np.rint(pilot.reshape(8, 12).T * 32768 / 6250))
    assert get('c_lc_af_tar_ron98')[0] == 125                # both programs read the same raw value
    assert (get('ip_ti_pvs_ron98__pvs__n') == 77).all() and (get('ip_ti_pvs_e85__pvs__n') != 77).all()
    # air mass threshold: never written into the pedal threshold at the same address
    assert get('c_pvs_fl_accin')[0] == words(edited(B), item(B, 'c_pvs_fl_accin'))[0]
    assert [t for t, _ in res.dropped] == ['c_maf_fl_accin']


def test_impossible_duty_cycles_are_limited_and_reported():
    res = fw.transfer(edited(c_bc_pwm_max=17813), B)
    assert [t for t, _ in res.limited] == ['c_bc_pwm_max']
    assert words(res.data, item(B, 'c_bc_pwm_max'))[0] == 0x7FFF


def test_identity_of_the_ecu_is_kept_and_patches_are_reported():
    data = bytearray(edited())
    data[0x3F86:0x3F8A], data[0x4FFE6:0x4FFEA], data[0x5FCE8:0x5FCEA] = b'VIN1', b'VIN2', b'\xCC\x00'
    res = fw.transfer(bytes(data), B)
    assert res.data[0x3F86:0x3F8A] == b'VIN1' and res.data[0x4FFE6:0x4FFEA] == b'VIN2'
    assert res.patches == [(0x5FCE8, 0x5FCEA)]
    assert res.data[0x5FCE8:0x5FCEA] == fw.stock_binary(fw._base_file(B, 'B30'))[0x5FCE8:0x5FCEA]


def test_files_that_cannot_be_moved():
    beta = bytearray(edited())
    beta[0x20000:0x23000] = bytes(0x3000)
    for data in (bytes(beta), edited()[fw.CAL:], bytes(fw.SIZE)):
        with pytest.raises(fw.FirmwareError):
            fw.transfer(data, B)
    with pytest.raises(fw.FirmwareError):
        fw.transfer(edited(), A)


# ---- in the app ----------------------------------------------------------
def test_definition_is_preselected_and_follows_the_binary(browser):
    assert browser.state.builtin == B and not browser.state.has_data()
    page = browser.http.get('/').text
    assert 'MS43X002 (built in)' in page and 'MS43X001 (built in)' in page
    browser.upload(('tune.bin', edited()))
    assert browser.state.builtin == A and browser.state.bin_data is not None
    assert '"defSel":"MS43X001"' in browser.post('/api/refresh').replace(' ', '')
    browser.upload(('cal.bin', edited(B)[fw.CAL:]))          # 64K file
    st = browser.state
    assert st.builtin == B and st.xdf_base == 0 and len(st.bin_data) == fw.CAL_SIZE
    assert len(st.tuner.tables) == 8


def test_definition_chosen_by_hand_stays(browser):
    browser.upload(('tune.bin', edited()))
    assert 'definition is selected' in browser.post('/api/definition', defSel=B)
    assert browser.state.builtin == B and browser.state.bin_data is not None


def test_own_definition_and_back(browser):
    browser.upload(('own.xdf', make_xdf()), ('rom.bin', make_bin()))
    st = browser.state
    assert st.builtin is None and st.has_data() and st.bin_data is not None
    browser.post('/api/definition', defSel=A)
    assert st.builtin == A and st.pending_bin                 # waits: does not fit
    text = browser.post('/api/definition', defSel='r0')
    assert st.builtin is None and st.bin_data is not None and '"defSel":"own"' in text.replace(' ', '')


def test_rejected_binary_leaves_the_loaded_one_alone(browser):
    browser.upload(('tune.bin', edited()))
    st = browser.state
    before = (st.builtin, st.xdf_base, st.bin_path, st.tuner)
    browser.upload(('junk.bin', b'\xff' * fw.CAL_SIZE), ('junk2.bin', b'\xff' * fw.SIZE))
    assert (st.builtin, st.xdf_base, st.bin_path, st.tuner) == before and not st.pending_bin


def test_update_in_the_app(browser):
    data = edited(c_inj_flow=630)
    browser.upload(('MS43X001_630cc_v35.bin', data), mtimes={'MS43X001_630cc_v35.bin': 1.7e12})
    ve = browser.state.tuner.ve_hash(data)
    assert 'MS43X001 → MS43X002' in browser.post('/api/update')
    r = browser.http.get('/api/download/update')
    assert 'MS43X002_630cc_v35.bin' in r.headers['content-disposition']
    assert r.content == fw.transfer(data, B).data
    browser.post('/api/update/use')
    st = browser.state
    assert st.builtin == B and st.bin_data == r.content and st.update is None
    assert st.tuner.ve_hash(st.bin_data) == ve and st.bin_mtime == 1.7e9
    assert browser.http.get('/api/download/update').status_code == 404
    browser.post('/api/update')
    browser.post('/api/update/close')
    assert st.update is None and st.bin_data == r.content


def test_reused_log_is_recognised_after_the_update(browser):
    """The VE tables stay byte-identical, so the tune history still applies."""
    log = make_log(afr_1=16.17, afr_2=16.17)
    browser.upload(('tune.bin', edited()), ('l.csv', log))
    browser.analyze()
    tuned = browser.http.get('/api/download/bin').content
    browser.upload(('tuned.bin', tuned))
    browser.post('/api/update')
    browser.post('/api/update/use')
    assert 'already used to tune this binary' in browser.analyze()


def test_update_refuses_beta_versions(browser):
    beta = bytearray(edited())
    beta[0x20000:0x23000] = bytes(0x3000)
    browser.upload(('beta.bin', bytes(beta)))
    assert 'beta version' in browser.post('/api/update') and browser.state.update is None


def test_stock_binaries(browser):
    for i, s in enumerate(fw.STOCK):
        assert browser.http.get(f'/api/download/stock/{i}').content == fw.stock_binary(s[3])
        browser.post(f'/api/stock/{i}')
        assert browser.state.builtin == s[0] and browser.state.bin_path == s[3]
    assert browser.http.get('/api/download/stock/99').status_code == 404


@pytest.mark.parametrize('version', [b'43X003', b'430069'])
def test_unknown_version_needs_a_confirmation_to_save(browser, version):
    data = bytearray(fw.stock_binary('Siemens_MS43_MS43X002_M54B30.bin'))
    at = fw.CAL + fw.VERSION_AT
    known = bytes(data)
    data[at:at + 6] = version
    browser.upload(('odd.bin', bytes(data)), ('l.csv', make_log(afr_1=16, afr_2=16)))
    text = browser.analyze()
    assert 'Unlock saving anyway' in text and '"canSave":false' in text.replace(' ', '')
    assert browser.http.get('/api/download/bin').status_code == 409
    assert '"canSave":true' in browser.post('/api/ack-version').replace(' ', '')
    assert browser.http.get('/api/download/bin').status_code == 200
    browser.upload(('odd2.bin', bytes(data)))                # another file, another decision
    browser.analyze()
    assert browser.http.get('/api/download/bin').status_code == 409
    browser.upload(('known.bin', known))
    assert 'Unlock saving anyway' not in browser.analyze()
    assert browser.http.get('/api/download/bin').status_code == 200
