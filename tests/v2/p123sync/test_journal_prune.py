"""Old sync runs are pruned without losing evidence the APIs still serve."""
import hashlib
import sqlite3
import threading
from types import SimpleNamespace

from test_browse import plugin_module  # noqa: F401 - pytest fixture


def _record(run_id, path, **extra):
    # No source_mtime_ns: keeps the monitor acknowledgement out of these runs.
    return {'key': f'p:{path}', '_position': 0, 'pair_id': 'p', 'path': path, 'size': 1,
            'state': 'done', 'percent': 100.0, 'speed': 0.0, 'error': None, 'note': run_id, **extra}


def _count(journal, table):
    return journal._conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]


def test_prune_keeps_recent_runs_and_the_newest_record_of_every_file(plugin_module, tmp_path):
    journal = plugin_module.SyncJournal(tmp_path / 'state.sqlite3')
    # 25 runs of one file each plus one file every run shares; run 0 also saw
    # a file that was gone afterwards.
    journal.checkpoint({'run_id': 'r0'}, [
        _record('r0', 'only-0'), _record('r0', 'common'), _record('r0', 'early-only')])
    for run in range(1, 25):
        journal.checkpoint({'run_id': f'r{run}'}, [_record(f'r{run}', f'only-{run}'), _record(f'r{run}', 'common')])

    removed = journal.prune_runs(20)

    # Only the outdated copies of the shared file go: five from runs r0..r4.
    assert removed == 5
    assert _count(journal, 'runs') == 20 and _count(journal, 'files') == 46
    kept = {row[0] for row in journal._conn.execute('SELECT run_id FROM runs')}
    assert 'r5' in kept and 'r4' not in kept
    # The acquisition view still finds the newest record of every file.
    assert journal.acquisition_file('p', None, 'common')['record']['note'] == 'r24'
    assert journal.acquisition_file('p', None, 'only-3')['record']['note'] == 'r3'
    assert journal.acquisition_file('p', None, 'early-only')['record']['note'] == 'r0'
    # History pages of the remaining runs are intact; pruned ones are gone.
    assert journal.history_files_page('r5', 1, 20, False)['total'] == 2
    assert journal.history_files_page('r4', 1, 20, False) is None
    assert journal.prune_runs(20) == 0
    journal.close()


def test_prune_keeps_the_newest_record_of_each_scope(plugin_module, tmp_path):
    journal = plugin_module.SyncJournal(tmp_path / 'state.sqlite3')
    # The same file under the old account, then under a new one; 20 later runs
    # push both out of the history window.
    journal.checkpoint({'run_id': 'r1'}, [_record('r1', 'film', sync_scope='old-account')])
    journal.checkpoint({'run_id': 'r2'}, [_record('r2', 'film', sync_scope='new-account')])
    for run in range(3, 23):
        journal.checkpoint({'run_id': f'r{run}'}, [_record(f'r{run}', f'other-{run}')])

    assert journal.prune_runs(20) == 0
    assert journal.acquisition_file('p', 'old-account', 'film')['record']['note'] == 'r1'
    assert journal.acquisition_file('p', 'new-account', 'film')['record']['note'] == 'r2'
    journal.close()


def test_prune_on_an_empty_or_small_history_changes_nothing(plugin_module, tmp_path):
    journal = plugin_module.SyncJournal(tmp_path / 'state.sqlite3')
    assert journal.prune_runs(20) == 0
    for run in range(3):
        journal.checkpoint({'run_id': f'r{run}'}, [_record(f'r{run}', 'a')])
    assert journal.prune_runs(20) == 0 and _count(journal, 'runs') == 3
    journal.close()


def test_new_journals_release_the_space_of_pruned_rows(plugin_module, tmp_path):
    journal = plugin_module.SyncJournal(tmp_path / 'state.sqlite3')
    assert journal._conn.execute('PRAGMA auto_vacuum').fetchone()[0] == 2
    assert not journal.needs_full_vacuum
    for run in range(30):
        journal.checkpoint({'run_id': f'r{run}'}, [_record(f'r{run}', f'f{index}') for index in range(300)])

    assert journal.prune_runs(20) == 3000
    assert journal.compact() is False
    assert journal._conn.execute('PRAGMA freelist_count').fetchone()[0] == 0
    journal.close()


def test_journals_from_before_pruning_are_rebuilt_once(plugin_module, tmp_path):
    path = tmp_path / 'legacy.sqlite3'
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE runs (run_id TEXT PRIMARY KEY, meta TEXT NOT NULL)')
    conn.commit()
    conn.close()
    # Opening an existing journal must not rebuild it behind the caller's back.
    journal = plugin_module.SyncJournal(path)
    assert journal.needs_full_vacuum
    assert journal._conn.execute('PRAGMA auto_vacuum').fetchone()[0] == 0

    assert journal.compact() is True

    assert not journal.needs_full_vacuum
    assert journal._conn.execute('PRAGMA auto_vacuum').fetchone()[0] == 2
    assert journal.compact() is False
    journal.close()


def test_worker_prunes_old_runs_when_a_sync_ends(plugin_module, tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'a.mkv').write_bytes(b'abc')
    stored = {}

    class Cloud:
        def __init__(self):
            self.items = []

        def list_dir(self, parent_id, cancel_check=None):
            return list(self.items)

        def find_files_by_name(self, parent_id, name, cancel_check=None):
            return [item for item in self.items if item.name == name]

        def walk(self, parent_id, prefix='', cancel_check=None):
            for item in self.items:
                yield item.name, item

        def file_md5(self, path, cancel_check=None, on_progress=None):
            return hashlib.md5(path.read_bytes()).hexdigest()

        def upload(self, path, parent_id, name, on_progress=None, cancel_check=None, file_md5=None, on_stage=None):
            self.items.append(SimpleNamespace(name=name, file_id=41, size=3, md5=file_md5, is_dir=False))
            return 41, False

    plugin = plugin_module.P123Sync()
    plugin.get_data_path = lambda: tmp_path / 'plugin-data'
    plugin.save_data = lambda key, value: stored.__setitem__(key, value)
    plugin.get_data = lambda key: stored.get(key)
    plugin.del_data = lambda key: stored.pop(key, None)
    plugin.update_config = lambda config: True
    config = {'enabled': True, 'notify': False, 'passport': 'account', 'password': 'secret',
              'tasks': [{'id': 'p1', 'source_path': str(source), 'target_path': '/'}]}
    plugin.init_plugin(config)
    # 25 runs older than the history window, each with one file of its own.
    for run in range(25):
        plugin._journal.checkpoint({'run_id': f'old{run}'}, [_record(f'old{run}', f'f{run}')])
    # The stored latest run now differs from memory, so starting claims the
    # journal and re-reads the plugin configuration.
    plugin.get_config = lambda: config
    plugin._get_client = lambda: Cloud()

    assert plugin.api_run(plugin_module.RunRequest())['success']
    plugin._worker.join(timeout=10)

    assert not plugin._worker.is_alive()
    assert plugin.api_status()['counters']['done'] == 1
    # The newest 20 runs stay (the new one and old6..old24), and so does the
    # per-file evidence of the 6 runs that fell out of the window.
    assert _count(plugin._journal, 'runs') == plugin_module.HISTORY_LIMIT
    assert _count(plugin._journal, 'files') == plugin_module.HISTORY_LIMIT + 6
    assert not plugin._journal.is_owned()
    plugin._journal.close()
