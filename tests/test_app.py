import json
import html
import re

import numpy as np
import pytest

import server
from conftest import Browser, N, TABLES, VE_AT, make_bin, make_log, make_xdf

LAMBDA = {'afr 1 (AFR)': 'lambda 1', 'afr 2 (AFR)': 'lambda 2'}


# ---- correction factors --------------------------------------------------
def test_trims_multiply_the_wideband_error(browser):
    log = make_log(afr_1=14.5, afr_2=14.5, afr_target=12.9, ltft_1=4, ltft_2=4)
    browser.load(log).post('/api/corrmode/afr+trim')
    browser.analyze()
    assert browser.factor() == pytest.approx(14.5 / 12.9 * 1.04, abs=1e-6)
    browser.post('/api/corrmode/afr')
    assert browser.factor() == pytest.approx(14.5 / 12.9, abs=1e-6)
    browser.post('/api/corrmode/trim')
    assert browser.factor() == pytest.approx(1.04, abs=1e-6)


def test_neutral_xdl_trim_keeps_the_afr_error(browser):
    neutral = 128 * 0.3906249984 - 50
    log = make_log(afr_1=14.5, afr_2=14.5, afr_target=12.9, stft_1=neutral, stft_2=neutral)
    browser.load(log).post('/api/corrmode/afr+trim')
    browser.analyze()
    assert browser.factor() == pytest.approx(14.5 / 12.9, abs=1e-6)


def test_selected_bank_uses_its_own_trim(browser):
    log = make_log(afr_1=14.7, afr_2=16.17, ltft_1=5, ltft_2=-5)
    browser.load(log).post('/api/corrmode/afr+trim')
    browser.post('/api/afrsrc/b2')
    browser.analyze()
    assert browser.factor() == pytest.approx(1.1 * 0.95, abs=1e-6)


@pytest.mark.parametrize('target_in_lambda', [False, True])
def test_lambda_logs(browser, target_in_lambda):
    header = dict(LAMBDA, **({'afr target (AFR)': 'lambda target'} if target_in_lambda else {}))
    log = make_log(afr_1=1.1, afr_2=1.1, afr_target=1.0 if target_in_lambda else 14.7, header=header)
    browser.load(log).analyze()
    assert browser.state.units == 'lambda'
    assert browser.state.tuner.stats['used'] == 400
    assert browser.factor() == pytest.approx(1.1, abs=1e-6)


def test_ethanol_stoich_is_accepted(browser):
    log = make_log(afr_1=0.9, afr_2=0.9, afr_target=0.85, header=dict(LAMBDA, **{'afr target (AFR)': 'lambda target'}))
    browser.load(log).analyze(stoich=9.8, afrMin=6)
    assert browser.state.params['stoich'] == 9.8
    assert browser.state.tuner.stats['used'] == 400


# ---- filters -------------------------------------------------------------
@pytest.mark.parametrize('name, factor', [('Timestamp (ms)', 1), ('Time (s)', 0.001), ('Time', 1), ('Time', 0.001)])
def test_transient_filter_is_independent_of_the_time_unit(browser, name, factor):
    ramp = np.linspace(1000, 6000, 50)
    log = make_log(50, timestamp=np.arange(50) * 50 * factor, engine_speed=ramp, header={'Timestamp (ms)': name})
    browser.load(log).analyze(useTrans=True, transRpm=1)
    assert browser.state.tuner.stats['reasons']['transient (rpm/map slew)'] == 49


def test_fuel_cut_filter(browser):
    inj = np.where(np.arange(400) < 100, 0.2, 3.0)
    browser.load(make_log(fuel_inj=inj)).analyze()
    assert browser.state.tuner.stats['reasons']['fuel cut'] == 100
    browser.analyze(useDfco=False)
    assert browser.state.tuner.stats['used'] == 400


def test_delay_estimate_finds_the_shift(browser):
    n, rng = 6000, np.random.default_rng(3)
    # the mixture error depends on the operating point; the sensor reports it 300 ms late
    kpa = np.repeat(rng.choice([30, 50, 70, 100], n // 20), 20).astype(float)
    true = 14.7 * (1 + (kpa - 60) / 400)
    late = np.concatenate([np.full(6, true[0]), true[:-6]]) + rng.normal(0, .05, n)
    browser.load(make_log(n, map=kpa, afr_1=late, afr_2=late)).analyze()
    text = browser.post('/api/delay/estimate')
    assert abs(browser.state.params['afrDelay'] - 300) <= 25 and '"afrDelay"' in text
    assert browser.factor(kpa=100) == pytest.approx(1.1, abs=.01)


def test_estimated_delay_is_dropped_for_another_logger(browser):
    browser.load(make_log())
    browser.state.params['afrDelay'], browser.state.delay_auto = 300, True
    browser.post('/api/logs/clear')
    browser.upload(('other.csv', make_log(header={'accelerator pedal (%)': 'TPS'})))
    assert '"afrDelay":0' in browser.post('/api/refresh').replace(' ', '')


def test_no_samples_left_is_reported_and_not_saveable(browser):
    browser.load(make_log()).analyze()
    text = browser.analyze(rpmMin=6500)
    assert 'No sample passed the filters' in text and '"canSave":false' in text.replace(' ', '')
    browser.post('/api/view/4')
    assert 'no data' in browser.post('/api/paramview', paramSel='afr') or browser.state.tuner.stored is None


# ---- output --------------------------------------------------------------
def test_only_ve_bytes_change(browser):
    rom = make_bin()
    browser.load(make_log(afr_1=16.17, afr_2=16.17), blob=rom).analyze()
    out = browser.http.get('/api/download/bin').content
    diff = np.flatnonzero(np.frombuffer(out, 'u1') != np.frombuffer(rom, 'u1'))
    assert len(out) == len(rom) and len(diff)
    assert diff.min() >= VE_AT and diff.max() < VE_AT + TABLES * 2 * N * N
    ve = np.frombuffer(out[VE_AT:VE_AT + TABLES * 2 * N * N], '<u2').reshape(TABLES, N, N)
    assert ve[3, 3, 3] == round(819 * 1.1) and (ve != 819).sum() == 1
    browser.post('/api/revert')
    assert browser.http.get('/api/download/bin').content == rom


def test_same_log_cannot_be_applied_twice_unnoticed(browser):
    log = make_log(afr_1=16.17, afr_2=16.17)
    browser.load(log).analyze()
    tuned = browser.http.get('/api/download/bin').content
    browser.analyze(strength=50)
    assert browser.http.get('/api/download/bin').status_code == 200    # same original: fine

    browser.upload(('tuned.bin', tuned))
    assert 'already used to tune this binary' in browser.analyze(strength=100)
    assert browser.http.get('/api/download/bin').status_code == 409
    # a new log on top of the tuned binary is fine, a third generation remembers both
    browser.post('/api/logs/clear')
    browser.upload(('new.csv', make_log(afr_1=15.1, afr_2=15.1)))
    assert 'already used' not in browser.analyze()
    third = browser.http.get('/api/download/bin').content
    browser.post('/api/logs/clear')
    browser.upload(('third.bin', third), ('renamed.csv', log))
    browser.analyze()
    assert browser.http.get('/api/download/bin').status_code == 409
    browser.post('/api/ack-reuse')
    assert browser.http.get('/api/download/bin').status_code == 200


def test_log_older_than_binary_is_mentioned(browser):
    browser.upload(('def.xdf', make_xdf()), ('rom.bin', make_bin()), ('l.csv', make_log(afr_1=15)),
                   mtimes={'rom.bin': 2e12, 'l.csv': 1.9e12})
    assert 'is older than the binary' in browser.analyze()


# ---- state ---------------------------------------------------------------
def test_rule_follows_its_column_by_name(browser):
    browser.load(make_log())
    assert browser.state.rules[0]['name'] == 'accelerator pedal (%)'
    browser.post('/api/logs/clear')
    other = make_log(header={'Timestamp (ms)': 'Time (s)', 'stft 1 (%)': '', 'stft 2 (%)': '',
                             'accelerator pedal (%)': 'Accelerator Pedal Position'})
    browser.upload(('other.csv', other))
    st = browser.state
    assert st.logs[0].header[st.rules[0]['col']] == 'Accelerator Pedal Position'
    browser.post('/api/logs/clear')
    browser.upload(('nopedal.csv', make_log(header={'accelerator pedal (%)': ''})))
    assert st.rules[0]['col'] == -1
    assert 'is inactive' in browser.analyze()


def test_new_log_layout_sends_matching_channel_signals(browser):
    browser.load(make_log())
    browser.post('/api/logs/clear')
    browser.upload(('x.csv', make_log(header={'Timestamp (ms)': ''})))
    text = browser.post('/api/refresh')
    sig = [json.loads(m) for m in re.findall(r'data: signals (\{.*\})', text)][0]
    assert sig['channelsLog'] == server_hash(browser)
    assert sig['channels']['rpm'] == '0'
    assert text.index('data: signals') < text.index('#chanmap')


def server_hash(browser):
    tok = server._STATE_CTX.set(browser.state)
    try:
        return server._header_hash()
    finally:
        server._STATE_CTX.reset(tok)


def test_stale_tab_cannot_change_channels(browser):
    browser.load(make_log())
    before = dict(browser.state.channels)
    browser.post('/api/analyze', channelsLog='deadbeef', channels={'rpm': '5'})
    assert browser.state.channels == before
    browser.post('/api/channel', channelsLog=server_hash(browser), channels={'afr2': '-1', 'rpm': '999'})
    assert browser.state.channels['afr2'] is None and browser.state.channels['rpm'] == before['rpm']


def test_manual_mapping_survives_a_second_log(browser):
    browser.load(make_log())
    browser.post('/api/channel', channelsLog=server_hash(browser), channels={'afr2': '-1'})
    browser.upload(('second.csv', make_log(300)))
    assert len(browser.state.logs) == 2 and browser.state.channels['afr2'] is None


def test_upload_order_and_duplicates(browser):
    browser.upload(('rom.bin', make_bin()))
    browser.upload(('def.xdf', make_xdf()))
    assert browser.state.bin_data is not None
    log = make_log()
    browser.upload(('a.csv', log), ('b.csv', log), ('a.csv', make_log(200)))
    assert [lg.rows for lg in browser.state.logs] == [400, 200]


def test_wrong_files_leave_the_state_usable(browser):
    browser.load(make_log())
    browser.upload(('bad.xdf', b'<XDFFORMAT/>'), ('short.bin', b'\0' * 64), ('noise.bin', b'\xff' * 4096))
    assert len(browser.state.ve_tables) == TABLES and browser.state.bin_path == 'rom.bin'
    browser.analyze()
    assert browser.state.analysis_valid


def test_reload_shows_the_server_state(browser):
    browser.load(make_log()).analyze(strength=70)
    page = browser.http.get('/').text
    sig = json.loads(html.unescape(re.search(r'data-signals="([^"]*)"', page).group(1)))
    assert sig['ready'] and sig['hasAnalysis'] and sig['params']['strength'] == 70
    assert '<!--SERVER:' not in page


def test_out_of_range_settings_are_limited_and_reported(browser):
    text = browser.load(make_log()).analyze(strength=900, minSamples='', smoothing='nan')
    p = browser.state.params
    assert (p['strength'], p['minSamples'], p['smoothing']) == (100, 5.0, 0.0)
    assert '"strength"' in text


def test_every_view_renders(browser):
    browser.load(make_log(afr_1=15.5)).analyze()
    for t in range(-1, TABLES + 1):
        browser.post(f'/api/view/{t}')
        for m in range(len(server.VIEW_MODES)):
            browser.post(f'/api/viewmode/{m}')
        for key in ('afr', 'target', 'lambda', 'col:1', 'col:999', 'nonsense'):
            browser.post('/api/paramview', paramSel=key)
    browser.post('/api/view/0')
    assert browser.post('/api/paramview', paramSel='afr').count('cell mean of Measured AFR') == 1
    assert browser.http.get('/api/download/report').text.count('\n') == TABLES * N * N + 1


def test_file_names_are_escaped(browser):
    browser.load()
    browser.upload(('<img src=x onerror=alert(1)>.csv', make_log()))
    browser.analyze()
    assert '<img' not in browser.http.get('/').text and '<img' not in browser.post('/api/refresh')


# ---- sessions ------------------------------------------------------------
def test_probes_do_not_evict_users(browser):
    browser.load(make_log())
    state = browser.state
    from fastapi.testclient import TestClient
    for _ in range(server.MAX_SESSIONS * 2):
        for path in ('/healthz', '/api/recents', '/static/style.css', '/'):
            assert TestClient(server.app).get(path).status_code == 200
    assert browser.state is state


def test_sessions_are_isolated_and_limited(browser):
    browser.load(make_log()).analyze()
    other = Browser()
    assert other.state.logs == [] and other.http.get('/api/download/bin').status_code == 404
    many = [Browser().load() for _ in range(server.MAX_SESSIONS + 3)]
    loaded = [s for s, _ in server._SESSIONS.values() if s.has_data()]
    assert len(loaded) <= server.MAX_SESSIONS and any(s is many[-1].state for s in loaded)


def test_visitors_do_not_evict_and_idle_data_expires(browser):
    users = [Browser().load() for _ in range(server.MAX_SESSIONS)]
    states = [u.state for u in users]
    for _ in range(server.MAX_EMPTY_SESSIONS + 20):
        Browser()
    assert [u.state for u in users] == states
    assert len(server._SESSIONS) <= server.MAX_SESSIONS + server.MAX_EMPTY_SESSIONS + 1
    for entry in server._SESSIONS.values():
        entry[1] -= server.SESSION_TTL + 1
    browser.http.get('/healthz')
    assert not server._SESSIONS


def test_web_mode_never_reads_server_paths(browser, tmp_path):
    f = tmp_path / 'secret.csv'
    f.write_bytes(make_log())
    browser.post('/api/logs/add', logPath=str(f))
    browser.post('/api/xdf', xdfPath=str(f))
    assert not browser.state.logs and 'secret' not in ''.join(browser.state.messages)


# ---- changelog, search engines and link previews --------------------------
def test_changelog_starts_with_this_version(browser):
    page = browser.http.get('/').text
    log = page.split('<div class="dlgbody">')[1].split('</dialog>')[0]
    assert re.search(r'<h3>v([\d.]+)', log).group(1) == server.APP_VERSION
    assert log.count('<ul>') == log.count('</ul>') and '**' not in log and '](' not in log and '`' not in log


def test_private_instances_stay_unlisted(browser):
    assert 'content="noindex"' in browser.http.get('/').text
    assert 'Disallow: /\n' in browser.http.get('/robots.txt').text
    assert browser.http.get('/sitemap.xml').status_code == 404


def test_public_instance_has_preview_and_sitemap(browser, monkeypatch):
    monkeypatch.setattr(server, 'PUBLIC_URL', 'https://example.org')
    page = browser.http.get('/').text
    assert 'noindex' not in page and '<link rel="canonical" href="https://example.org/">' in page
    image = re.search(r'og:image" content="https://example.org([^"]+)"', page).group(1)
    data = browser.http.get(image).content
    assert data[:4] == b'\x89PNG' and [int.from_bytes(data[i:i + 4], 'big') for i in (16, 20)] == [1200, 630]
    assert 'Sitemap: https://example.org/sitemap.xml' in browser.http.get('/robots.txt').text
    assert '<loc>https://example.org/</loc>' in browser.http.get('/sitemap.xml').text
