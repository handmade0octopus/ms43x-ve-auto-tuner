"""Desktop mode: native dialogs, stored files. State lives in a temporary folder."""
import json
import os
import sys
import types

import pytest

import server
from conftest import make_bin, make_log, make_xdf


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    monkeypatch.setattr(server, 'WEB_MODE', False)
    monkeypatch.setenv('VE_DATA_DIR', str(tmp_path / 'data'))
    tok = server._STATE_CTX.set(server.AppState())
    yield server.STATE
    server._STATE_CTX.reset(tok)


def drop(**files):
    server._load_uploads({'xdf': [], 'bin': [], 'log': [], **files})


def test_dropped_files_of_the_same_name_are_all_kept(desktop):
    drop(log=[('log.csv', make_log(), None), ('log.csv', make_log(300), None)])
    assert [lg.rows for lg in desktop.logs] == [400, 300]
    drop(xdf=[('def.xdf', make_xdf(), None)], bin=[('tune.bin', make_bin(.7), 1e9)])
    drop(bin=[('tune.bin', make_bin(.8), 2e9)])
    stored = desktop.recent['bin']
    assert [os.path.basename(p) for p in stored] == ['tune.bin'] * 2
    assert [open(p, 'rb').read() for p in stored] == [make_bin(.8), make_bin(.7)]
    assert os.path.getmtime(stored[1]) == 1e9
    assert desktop.dirs['bin'] == ''             # dialogs do not start in the folder of the copies


def test_copies_without_a_recent_entry_are_removed(desktop):
    drop(log=[('log.csv', make_log(100), None)])
    first = desktop.recent['log'][0]
    second_dir = os.path.join(desktop.uploads_dir(), '0' * 16)
    os.makedirs(second_dir)
    for name in ('a.csv', 'something of the user.csv'):
        open(os.path.join(second_dir, name), 'w').close()
    for n in range(101, 112):
        drop(log=[('log.csv', make_log(n), None)])
    assert not os.path.exists(first) and all(map(os.path.exists, desktop.recent['log']))
    assert len(os.listdir(second_dir)) == 2


def run_child(monkeypatch, target):
    """Let the dialog 'process' run in here, with a file dialog that answers target."""
    dialog = types.SimpleNamespace(asksaveasfilename=lambda **_: target)
    window = types.SimpleNamespace(**{k: lambda *_, **__: None for k in (
        'withdraw', 'attributes', 'update_idletasks', 'destroy')})
    monkeypatch.setitem(sys.modules, 'tkinter', types.SimpleNamespace(Tk=lambda: window, filedialog=dialog))
    monkeypatch.setitem(sys.modules, 'tkinter.filedialog', dialog)

    def run(cmd, **_):
        server._run_pick_child(cmd[cmd.index('--save'):])
        return types.SimpleNamespace(returncode=0)
    monkeypatch.setattr('subprocess.run', run)


def test_save_dialog(desktop, monkeypatch, tmp_path):
    src, good = tmp_path / 'src.bin', tmp_path / 'out.bin'
    src.write_bytes(b'data')
    run_child(monkeypatch, str(good))
    assert server._save_via_subprocess(str(src), 'out.bin') == str(good) and good.read_bytes() == b'data'
    run_child(monkeypatch, '')
    assert server._save_via_subprocess(str(src), 'out.bin') is None and not desktop.messages      # cancelled
    run_child(monkeypatch, str(tmp_path / 'missing' / 'out.bin'))
    assert server._save_via_subprocess(str(src), 'out.bin') is None
    assert desktop.messages[-1].startswith('!! Saving failed') and 'missing' in desktop.messages[-1]


def test_crashed_dialog_is_reported(desktop, monkeypatch):
    monkeypatch.setattr('subprocess.run', lambda *_, **__: types.SimpleNamespace(returncode=1))
    assert server.request_files('bin') == [] and 'code 1' in desktop.messages[-1]


def test_damaged_store_is_reported_and_kept(desktop):
    desktop.ledger.append({'log': 'l', 've_in': 'a', 've_out': 'b', 'bin': 'x'})
    desktop.save_store()
    assert server.AppState().ledger == desktop.ledger
    text = open(desktop.store, encoding='utf-8').read()
    json.loads(text)
    with open(desktop.store, 'w', encoding='utf-8') as f:
        f.write(text[:-9])
    fresh = server.AppState()
    assert fresh.ledger == [] and 'could not be read' in fresh.messages[-1]
    assert open(desktop.store + '.damaged', encoding='utf-8').read() == text[:-9]
