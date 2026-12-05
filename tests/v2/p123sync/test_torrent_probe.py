"""Torrent probe calls must never hold the API thread on a slow downloader."""
import importlib
import time
import types

from test_browse import plugin_module


def _plugin_with_chain(plugin_module, monkeypatch, chain):
    plugin = plugin_module.P123Sync()
    plugin.TORRENT_PROBE_TIMEOUT_S = 0.2
    monkeypatch.setattr(plugin, '_get_download_monitor', lambda: (chain, 'all'), raising=False)
    return plugin


def _request(plugin_module, hashes=('abc',)):
    return plugin_module.AcquisitionStatusRequest(
        files=[],
        torrents=[plugin_module.AcquisitionTorrent(id=f't{i}', hash=h)
                  for i, h in enumerate(hashes)])


def test_probe_returns_busy_placeholder_instead_of_holding_the_api(plugin_module, monkeypatch):
    calls = []

    class Chain:
        def list_torrents(self, **kwargs):
            calls.append(kwargs)
            time.sleep(1.0)  # far beyond the probe budget
            return []

    plugin = _plugin_with_chain(plugin_module, monkeypatch, Chain())
    started = time.time()
    result = plugin.api_acquisition_status(_request(plugin_module))
    elapsed = time.time() - started
    assert elapsed < 0.5, 'API must answer within the probe budget'
    assert result['torrents'][0]['state'] == 'unknown'
    assert '下载器繁忙' in result['torrents'][0]['detail']
    # The worker keeps running in the background and owns the probe lock.
    assert plugin._torrent_probe_lock.locked()
    deadline = time.time() + 3
    while plugin._torrent_probe_lock.locked() and time.time() < deadline:
        time.sleep(0.05)
    assert not plugin._torrent_probe_lock.locked(), 'worker must release the lock when done'
    assert calls, 'the probe did run, just off-thread'


def test_probe_is_single_flight_while_a_worker_is_stuck(plugin_module, monkeypatch):
    calls = []

    class Chain:
        def list_torrents(self, **kwargs):
            calls.append(kwargs)
            time.sleep(0.8)
            return [{'hash': 'ABC', 'downloader': 'qb', 'save_path': '/tmp'}]

    plugin = _plugin_with_chain(plugin_module, monkeypatch, Chain())
    first = plugin.api_acquisition_status(_request(plugin_module))
    assert '下载器繁忙' in first['torrents'][0]['detail']
    # While the first worker is still stuck, the next request gets the waiting
    # placeholder and never schedules a second downloader query.
    second = plugin.api_acquisition_status(_request(plugin_module))
    assert '核对仍在进行' in second['torrents'][0]['detail']
    assert len(calls) == 1
    deadline = time.time() + 3
    while plugin._torrent_probe_lock.locked() and time.time() < deadline:
        time.sleep(0.05)
    assert not plugin._torrent_probe_lock.locked()


def test_probe_reports_downloader_unavailable_when_chain_fails(plugin_module, monkeypatch):
    class Chain:
        def list_torrents(self, **kwargs):
            raise RuntimeError('下载器不可用')

    plugin = _plugin_with_chain(plugin_module, monkeypatch, Chain())
    result = plugin.api_acquisition_status(_request(plugin_module))
    assert result['torrents'][0]['state'] == 'unknown'
    assert '下载器文件清单不可用' in result['torrents'][0]['detail']
    deadline = time.time() + 3
    while plugin._torrent_probe_lock.locked() and time.time() < deadline:
        time.sleep(0.05)
    assert not plugin._torrent_probe_lock.locked()


def test_probe_returns_real_status_within_budget(plugin_module, monkeypatch):
    class Chain:
        def list_torrents(self, **kwargs):
            return [{'hash': 'ABC', 'downloader': 'qb', 'save_path': '/tmp/x'}]

    plugin = _plugin_with_chain(plugin_module, monkeypatch, Chain())
    monkeypatch.setattr(
        importlib.import_module(plugin_module.__name__ + '.acquisition_status'),
        'status_for_torrents',
        lambda *args, **kwargs: [{'id': 't0', 'state': 'synced', 'progress': None,
                                  'filesTotal': 1, 'filesSynced': 1, 'detail': None}])
    result = plugin.api_acquisition_status(_request(plugin_module))
    assert result['torrents'][0]['state'] == 'synced'
    deadline = time.time() + 3
    while plugin._torrent_probe_lock.locked() and time.time() < deadline:
        time.sleep(0.05)
    assert not plugin._torrent_probe_lock.locked()
