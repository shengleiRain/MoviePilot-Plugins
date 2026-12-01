"""Small engine and API edges: scan tolerance and the public run snapshot."""
from pathlib import Path

import pytest

from test_browse import plugin_module  # noqa: F401 - pytest fixture
from test_sync_engine import engine_mod


def test_scan_skips_a_file_that_vanished_but_not_one_that_cannot_be_read(tmp_path, monkeypatch):
    root = tmp_path / 'source'
    root.mkdir()
    (root / 'kept.mkv').write_bytes(b'abc')
    (root / 'vanishing.mkv').write_bytes(b'abc')
    (root / 'locked.mkv').write_bytes(b'abc')
    real_stat = Path.stat

    def stat(self, *args, **kwargs):
        # os.walk just listed these; only the stat that follows goes wrong.
        if self.name == 'vanishing.mkv':
            raise FileNotFoundError(2, 'gone', str(self))
        if self.name == 'locked.mkv':
            raise PermissionError(13, 'denied', str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', stat)
    with pytest.raises(OSError, match='无法读取源文件.*locked'):
        engine_mod.scan_source(str(root))  # an unreadable file still fails the pair

    monkeypatch.setattr(Path, 'stat', lambda self, *a, **k: (
        (_ for _ in ()).throw(FileNotFoundError(2, 'gone', str(self))) if self.name == 'vanishing.mkv'
        else real_stat(self, *a, **k)))
    assert [item.rel_path for item in engine_mod.scan_source(str(root))] == ['kept.mkv', 'locked.mkv']


def test_run_summary_and_api_status_leave_out_internal_retry_fields(plugin_module):
    state = engine_mod.RunState()
    state.begin([])
    state.finish('finished')
    state._retry_prior_error = 'kept for the next retry'
    state._interrupted_recoverable = True

    assert set(engine_mod.INTERNAL_KEYS) <= set(state.snapshot())
    assert not set(engine_mod.INTERNAL_KEYS) & set(state.summary())

    plugin = plugin_module.P123Sync()
    plugin._state = state
    status = plugin.api_status(include_files=False)
    assert not set(engine_mod.INTERNAL_KEYS) & set(status)
    assert plugin._state.snapshot()['_interrupted_recoverable'] is True  # still tracked inside
