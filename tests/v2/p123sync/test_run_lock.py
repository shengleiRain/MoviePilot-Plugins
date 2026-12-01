"""Every way out of a run start gives the cross-instance lock back.

The lock is what stops two plugin instances from syncing at once. A start that
hands it to a worker keeps it; every other exit must release it, or the next
instance believes an old one is still running.
"""
from test_browse import plugin_module  # noqa: F401 - pytest fixture


def _plugin_with_journal(plugin_module, tmp_path, **pair_kwargs):
    plugin = plugin_module.P123Sync()
    plugin._journal = plugin_module.SyncJournal(tmp_path / 'state.sqlite3')
    pair = plugin_module.TaskPairConfig(id='p1', name='Test', source_path=str(tmp_path),
                                        target_path='/', **pair_kwargs)
    plugin._pairs = [pair]
    return plugin, pair


def test_start_releases_the_lock_when_the_config_changed_meanwhile(plugin_module, tmp_path):
    plugin, _ = _plugin_with_journal(plugin_module, tmp_path)
    stale = plugin_module.TaskPairConfig(id='p1', name='Test', source_path=str(tmp_path), target_path='/changed')

    ok, message = plugin._start_run([stale], 'manual')

    assert not ok and '配置已更新' in message
    assert not plugin._run_in_progress and not plugin._journal.is_owned()
    # Free again: the next start can take it.
    assert plugin._claim_journal()
    plugin._journal.release()
    plugin._journal.close()


def test_start_releases_the_lock_when_the_worker_cannot_start(plugin_module, monkeypatch, tmp_path):
    plugin, pair = _plugin_with_journal(plugin_module, tmp_path)

    class BrokenThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            raise RuntimeError('cannot start a thread')

    monkeypatch.setattr(plugin_module.threading, 'Thread', BrokenThread)
    ok, message = plugin._start_run([pair], 'manual')

    assert not ok and '无法启动同步' in message
    assert not plugin._run_in_progress and not plugin._journal.is_owned()
    assert plugin._state.snapshot()['phase'] == 'error'
    plugin._journal.close()


def test_start_releases_the_lock_when_the_initial_state_cannot_be_saved(plugin_module, tmp_path):
    plugin, pair = _plugin_with_journal(plugin_module, tmp_path)

    def broken(*args, **kwargs):
        raise OSError('disk full')

    plugin._journal.checkpoint = broken
    ok, message = plugin._start_run([pair], 'manual')

    assert not ok and '无法保存同步初始状态' in message
    assert not plugin._run_in_progress and not plugin._journal.is_owned()
    plugin._journal.close()


def test_start_hands_the_lock_to_the_worker_and_leaves_it_there(plugin_module, monkeypatch, tmp_path):
    plugin, pair = _plugin_with_journal(plugin_module, tmp_path)

    class IdleThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(plugin_module.threading, 'Thread', IdleThread)
    assert plugin._start_run([pair], 'manual')[0]
    try:
        # The worker releases it when it finishes; a second start is refused.
        assert plugin._journal.is_owned() and plugin._run_in_progress
        assert not plugin._start_run([pair], 'manual')[0]
    finally:
        plugin._run_in_progress = False
        plugin._journal.release()
        plugin._journal.close()


def test_scheduled_sync_releases_the_lock_on_every_early_exit(plugin_module, tmp_path):
    plugin, pair = _plugin_with_journal(plugin_module, tmp_path, trigger_mode='manual')
    ran = []
    plugin._sync_worker = lambda pairs, state, event: ran.append(pairs)

    plugin._run_in_progress = True
    plugin._scheduled_sync()  # a run is already in progress
    assert ran == [] and not plugin._journal.is_owned()
    plugin._run_in_progress = False

    plugin._journal_error = 'disk full'
    plugin._scheduled_sync()  # the state store is unusable
    assert ran == [] and not plugin._journal.is_owned()
    plugin._journal_error = None

    other = plugin_module.SyncJournal(tmp_path / 'state.sqlite3')
    try:
        assert other.acquire()
        plugin._scheduled_sync()  # an older instance still owns the lock
        assert ran == [] and plugin._external_run_active
    finally:
        other.release()
        other.close()
    plugin._external_run_active = False

    plugin._state.begin([pair])  # a cloud temporary file awaits reconciliation
    plugin._state.add_files([{'key': 'p1:a', 'pair_id': 'p1', 'path': 'a', 'size': 1,
                              'state': 'pending', 'percent': 0, 'speed': 0, 'error': None}])
    plugin._state.patch_file('p1:a', transfer={'kind': 'upload', 'target': 'a', 'stage': 'a'})
    plugin._scheduled_sync()
    assert ran == [] and not plugin._journal.is_owned()

    plugin._state = plugin_module.RunState(journal=plugin._journal)
    plugin._scheduled_sync()  # the scheduler thread becomes the worker
    assert ran == [plugin._pairs] and plugin._journal.is_owned()
    plugin._run_in_progress = False
    plugin._journal.release()
    plugin._journal.close()


def test_discard_pending_config_holds_the_lock_only_for_the_call(plugin_module, tmp_path):
    plugin, _ = _plugin_with_journal(plugin_module, tmp_path)
    stored = {}
    plugin.save_data = lambda key, value: stored.__setitem__(key, value)
    plugin.get_data = lambda key: stored.get(key)
    plugin.del_data = lambda key: stored.pop(key, None)

    assert plugin.api_discard_pending_config()['success']  # nothing queued
    plugin._queue_config({'enabled': False})
    assert plugin.api_discard_pending_config()['success']

    assert plugin._queued_config is None and stored == {}
    assert not plugin._journal.is_owned()
    plugin._journal.close()


def test_discard_pending_config_leaves_a_running_workers_lock_alone(plugin_module, tmp_path):
    plugin, _ = _plugin_with_journal(plugin_module, tmp_path)
    stored = {}
    plugin.save_data = lambda key, value: stored.__setitem__(key, value)
    plugin.get_data = lambda key: stored.get(key)
    plugin.del_data = lambda key: stored.pop(key, None)
    plugin._run_in_progress = True
    assert plugin._journal.acquire()  # as the worker does before starting
    plugin._queue_config({'enabled': False})

    assert plugin.api_discard_pending_config()['success']

    assert plugin._queued_config is None and plugin._journal.is_owned()
    plugin._journal.release()
    plugin._journal.close()


def test_discard_pending_config_waits_while_an_older_instance_stops(plugin_module, tmp_path):
    plugin, _ = _plugin_with_journal(plugin_module, tmp_path)
    other = plugin_module.SyncJournal(tmp_path / 'state.sqlite3')
    try:
        assert other.acquire()
        result = plugin.api_discard_pending_config()
        assert not result['success'] and '旧实例' in result['message']
        assert not plugin._journal.is_owned()
    finally:
        other.release()
        other.close()
    plugin._journal.close()


def test_owned_journal_keeps_a_lock_the_caller_already_holds(plugin_module, tmp_path):
    plugin, _ = _plugin_with_journal(plugin_module, tmp_path)
    assert plugin._journal.acquire()
    try:
        with plugin._owned_journal() as owned:
            assert owned
            # The same instance sees its own lock as "already owned".
        assert plugin._journal.is_owned()
    finally:
        plugin._journal.release()
    with plugin._owned_journal() as owned:
        assert owned
    assert not plugin._journal.is_owned()
    plugin._journal.close()


def test_scheduled_sync_releases_the_lock_when_its_state_cannot_be_saved(plugin_module, tmp_path):
    plugin, pair = _plugin_with_journal(plugin_module, tmp_path, trigger_mode='manual')
    ran = []
    plugin._sync_worker = lambda pairs, state, event: ran.append(pairs)

    def broken(*args, **kwargs):
        raise OSError('disk full')

    plugin._journal.checkpoint = broken
    plugin._scheduled_sync()

    assert ran == [] and not plugin._run_in_progress and not plugin._journal.is_owned()
    assert plugin._journal_error == 'disk full'
    plugin._journal.close()
