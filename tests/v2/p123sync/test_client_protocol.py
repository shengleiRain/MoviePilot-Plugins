"""The 123 client wrapper against a fake low-level library.

The plugin module stubs ``p123client``; these tests drive the real wrapper
(``P123SyncClient`` / ``P123AutoClient``) in front of that stub, covering the
paths the engine depends on but the browse tests did not reach: the lazy
client and its token-limit re-login, whole-file upload, the directory walk,
file operations, list integrity and upload retries.
"""
import hashlib
import sys
from types import SimpleNamespace

import pytest

from test_browse import plugin_module  # noqa: F401 - pytest fixture


def _client_module(plugin_module):
    return sys.modules[plugin_module.__name__ + '.p123_client']


def _low_level(respond, calls=None):
    """A stand-in for p123client.P123Client that records every call."""
    class Low:
        def __getattr__(self, name):
            def call(*args, **kwargs):
                if calls is not None:
                    calls.append((name, args, kwargs))
                return respond(name, args, kwargs)
            return call
    return Low()


def _strict_check(resp):
    # What the real check_response does: pass 0/200, raise on anything else.
    if resp.get('code', 0) not in (0, 200):
        raise OSError(f"[Errno 5] {resp}")


# ------------------------------------------------------------- auto client


def test_auto_client_is_built_lazily_and_relogins_once_at_the_token_limit(plugin_module, monkeypatch):
    module = _client_module(plugin_module)
    built = []

    class Low:
        def __init__(self, passport, password):
            built.append((passport, password))

        def user_info(self):
            if len(built) == 1:
                return {'code': 401, 'message': 'tokens number has exceeded the limit', 'data': {}}
            return {'code': 200, 'data': {'ok': 1}}

    auto = module.P123AutoClient('user', 'secret')
    monkeypatch.setattr(auto, '_build', lambda: Low('user', 'secret'))
    assert auto._client is None  # nothing is logged in before the first call
    assert auto.call('user_info') == {'code': 200, 'data': {'ok': 1}}
    assert built == [('user', 'secret'), ('user', 'secret')]
    # The rebuilt client is reused afterwards.
    assert auto.call('user_info') == {'code': 200, 'data': {'ok': 1}} and len(built) == 2


def test_auto_client_wraps_failures_and_logs_sanitized_detail_at_debug(plugin_module):
    module = _client_module(plugin_module)
    debug = []
    auto = module.P123AutoClient('user', 'secret', debug=debug.append)
    boom = RuntimeError("boom https://example.test/api?token=private for {'AccessKeySecret': 'abc'} "
                        "as Bearer q.w.e")
    auto._client = SimpleNamespace(user_info=lambda: (_ for _ in ()).throw(boom))

    with pytest.raises(module.P123ClientError) as caught:
        auto.call('user_info')

    # The error stays terse for users and the regular log; the DEBUG log
    # carries the cause with credentials cut out.
    assert str(caught.value) == 'user_info 调用失败（RuntimeError）'
    assert debug == ["user_info 调用失败: RuntimeError: boom https://example.test/api?<removed> "
                     "for {'AccessKeySecret': <removed>} as Bearer <removed>"]


def test_checked_logs_the_cause_at_debug_without_credentials(plugin_module, monkeypatch):
    module = _client_module(plugin_module)
    monkeypatch.setattr(module, 'check_response', _strict_check)
    debug = []
    client = plugin_module.P123SyncClient('account', 'secret', debug=debug.append)
    client.client = SimpleNamespace(call=lambda *a, **k: {
        'code': 429, 'message': 'busy', 'data': {'token': 'private token'}})

    with pytest.raises(module.P123ClientError) as caught:
        client._checked('fs_list', {})

    assert str(caught.value) == 'fs_list 响应异常（OSError，云盘错误码 429）'
    assert caught.value.service_code == 429 and caught.value.operation == 'fs_list'
    assert debug == ["fs_list 响应异常: OSError: [Errno 5] {'code': 429, 'message': 'busy', "
                     "'data': {'token': <removed>}}"]


def test_error_detail_is_bounded_and_collapses_whitespace(plugin_module):
    module = _client_module(plugin_module)
    text = module.error_detail(ValueError("  a\n b   " + "x" * 1000), limit=20)
    assert len(text) == 20 and text.startswith('ValueError: a b x')


def test_nothing_is_logged_at_debug_when_a_call_succeeds(plugin_module):
    module = _client_module(plugin_module)
    debug = []
    auto = module.P123AutoClient('user', 'secret', debug=debug.append)
    auto._client = SimpleNamespace(user_info=lambda: {'code': 200, 'data': {}})
    assert auto.call('user_info') == {'code': 200, 'data': {}} and debug == []


# ---------------------------------------------------------------- listing


def test_listing_rejects_invalid_totals_nameless_rows_and_rows_beyond_the_total(plugin_module, monkeypatch):
    module = _client_module(plugin_module)
    client = plugin_module.P123SyncClient('account', 'secret', page_interval=0)
    responses = iter([
        {'data': {'InfoList': [], 'Total': -1}},                        # negative total
        {'data': {'InfoList': [], 'Total': 'many'}},                    # not a number
        {'data': {'InfoList': [{'FileName': 'a'}], 'Total': 1}},        # entry without an id
        {'data': {'InfoList': ['nope'], 'Total': 1}},                   # entry that is not an object
        {'data': {'InfoList': [{'FileId': 1}, {'FileId': 2}], 'Total': 1}},  # more than announced
    ])
    monkeypatch.setattr(client, '_checked', lambda *_, **__: next(responses))
    for fragment in ('总数无效', '总数无效', '缺少标识', '项目缺少标识', '数量异常'):
        with pytest.raises(module.P123ClientError, match=fragment):
            client.list_dir(0)


def test_walk_lists_every_file_with_its_path_relative_to_the_root(plugin_module, monkeypatch):
    module = _client_module(plugin_module)
    client = plugin_module.P123SyncClient('account', 'secret', page_interval=0)

    def item(file_id, name, is_dir=False):
        return module.RemoteItem({'FileId': file_id, 'FileName': name, 'Type': 1 if is_dir else 0})

    tree = {
        0: [item(1, 'Movies', True), item(2, 'root.mkv')],
        1: [item(3, 'Season 1', True), item(4, 'a.mkv')],
        3: [item(5, 'b.mkv')],
    }
    monkeypatch.setattr(client, 'list_dir', lambda parent, cancel_check=None: tree.get(parent, []))

    found = sorted((path, entry.file_id) for path, entry in client.walk(0))

    assert found == [('Movies/Season 1/b.mkv', 5), ('Movies/a.mkv', 4), ('root.mkv', 2)]
    with pytest.raises(KeyboardInterrupt):
        list(client.walk(0, cancel_check=lambda: True))


# -------------------------------------------------------------- operations


def test_file_operations_call_the_library_with_the_documented_arguments(plugin_module, monkeypatch):
    module = _client_module(plugin_module)
    monkeypatch.setattr(module, 'check_response', _strict_check)
    client = plugin_module.P123SyncClient('account', 'secret')
    calls = []

    def respond(name, args, kwargs):
        if name == 'fs_mkdir':
            return {'code': 200, 'data': {'Info': {'FileId': 77}}}
        if name == 'fs_info' and args[0] == 10:
            return {'code': 5066, 'message': 'file not exists'}
        return {'code': 200, 'data': {}}

    client.client._client = _low_level(respond, calls)

    assert client.mkdir(5, 'New') == 77
    assert client.trash(9) is True
    client.rename(9, 'renamed.mkv')
    assert client.file_exists(9) is True
    assert client.file_exists(10) is False
    assert calls == [
        ('fs_mkdir', ('New',), {'parent_id': 5}),
        ('fs_trash', (9,), {'event': 'intoRecycle'}),
        # Never ask the service to replace a same-name file implicitly.
        ('fs_rename', ({'FileId': 9, 'fileName': 'renamed.mkv', 'duplicate': 0},), {}),
        ('fs_info', (9,), {}),
        ('fs_info', (10,), {}),
    ]


def test_mkdir_without_a_file_id_is_an_error(plugin_module, monkeypatch):
    module = _client_module(plugin_module)
    monkeypatch.setattr(module, 'check_response', _strict_check)
    client = plugin_module.P123SyncClient('account', 'secret')
    client.client._client = _low_level(lambda name, args, kwargs: {'code': 200, 'data': {}})
    with pytest.raises(module.P123ClientError, match='未返回 FileId'):
        client.mkdir(0, 'New')


# ----------------------------------------------------------------- upload


def test_small_file_is_sent_whole_after_an_instant_upload_miss(plugin_module, monkeypatch, tmp_path):
    sample = tmp_path / 'small.bin'
    sample.write_bytes(b'abcde')
    client = plugin_module.P123SyncClient('account', 'secret')
    calls = []

    def checked(name, payload):
        calls.append((name, payload))
        if name == 'upload_request':
            return {'data': {'Reuse': False, 'SliceSize': 1024}}
        if name == 'upload_auth':
            return {'data': {'presignedUrls': {'1': 'https://example.test/put?sig=private'}}}
        if name == 'upload_complete':
            return {'data': {'file_info': {'FileId': 321}}}
        raise AssertionError(name)

    monkeypatch.setattr(client, '_checked', checked)
    puts = []
    monkeypatch.setattr(client, '_put', lambda url, data: puts.append((url, data)))
    progress = []

    assert client.upload(sample, 7, 'small.bin', file_md5='digest', on_progress=progress.append) == (321, False)

    request = dict(calls[0][1])
    assert request == {'etag': 'digest', 'fileName': 'small.bin', 'size': 5,
                       'parentFileId': 7, 'type': 0, 'duplicate': 0}
    assert [name for name, _ in calls] == ['upload_request', 'upload_auth', 'upload_complete']
    assert puts == [('https://example.test/put?sig=private', b'abcde')] and progress == [100.0]
    assert calls[-1][1] == {'Reuse': False, 'SliceSize': 1024, 'isMultipart': False}


def test_upload_hashes_the_file_when_no_digest_is_given(plugin_module, monkeypatch, tmp_path):
    sample = tmp_path / 'a.mkv'
    sample.write_bytes(b'content')
    client = plugin_module.P123SyncClient('account', 'secret')
    seen = []
    monkeypatch.setattr(client, '_checked', lambda name, payload: seen.append(payload) or
                        {'data': {'Reuse': True, 'Info': {'FileId': 5}}})
    assert client.upload(sample, 0, 'a.mkv') == (5, True)
    assert seen[0]['etag'] == hashlib.md5(b'content').hexdigest()


def test_upload_refuses_to_continue_without_a_slice_size(plugin_module, monkeypatch, tmp_path):
    module = _client_module(plugin_module)
    sample = tmp_path / 'a.mkv'
    sample.write_bytes(b'x')
    client = plugin_module.P123SyncClient('account', 'secret')
    monkeypatch.setattr(client, '_checked', lambda name, payload: {'data': {'Reuse': False}})
    with pytest.raises(module.P123ClientError, match='SliceSize'):
        client.upload(sample, 0, 'a.mkv', file_md5='digest')


def test_put_sends_the_slice_through_the_library_request_method(plugin_module):
    client = plugin_module.P123SyncClient('account', 'secret')
    seen = {}

    def call(name, url, **kwargs):
        seen.update(name=name, url=url, **kwargs)
        return object()  # a response without raise_for_status is accepted

    client.client = SimpleNamespace(call=call)
    client._put('https://example.test/upload', b'data')
    assert seen['name'] == 'request' and seen['url'] == 'https://example.test/upload'
    assert seen['method'] == 'PUT' and seen['headers'] == {'authorization': ''}
    assert seen['data'] == b'data' and seen['timeout'] == 300 and 'parse' in seen


def test_put_retry_fetches_a_fresh_link_after_each_failure(plugin_module, monkeypatch):
    client = plugin_module.P123SyncClient('account', 'secret')
    monkeypatch.setattr(client, '_wait', lambda seconds, cancel_check=None: None)
    links = iter(['https://example.test/expired?n=1', 'https://example.test/fresh?n=2'])
    prepared = []

    def checked(name, payload):
        prepared.append((name, payload))
        return {'data': {'presignedUrls': {'2': next(links)}}}

    monkeypatch.setattr(client, '_checked', checked)
    puts = []

    def put(url, data):
        puts.append(url)
        if 'fresh' not in url:
            raise OSError('link expired')

    monkeypatch.setattr(client, '_put', put)
    upload_data = {'partNumberStart': 4, 'partNumberEnd': 5}
    client._put_with_retry({'data': {'presignedUrls': {'2': 'https://example.test/first?n=0'}}},
                           upload_data, '2', b'x')

    assert puts == ['https://example.test/first?n=0', 'https://example.test/expired?n=1',
                    'https://example.test/fresh?n=2']
    # Each retry asks for a new presigned link with the same slice description.
    assert prepared == [('upload_prepare', upload_data)] * 2


def test_put_retry_gives_up_after_the_configured_attempts(plugin_module, monkeypatch):
    module = _client_module(plugin_module)
    client = plugin_module.P123SyncClient('account', 'secret')
    attempts = []
    monkeypatch.setattr(client, '_wait', lambda seconds, cancel_check=None: None)
    monkeypatch.setattr(client, '_put', lambda url, data: attempts.append(url) or
                        (_ for _ in ()).throw(OSError('down')))
    link = {'data': {'presignedUrls': {'1': 'https://example.test/u'}}}
    monkeypatch.setattr(client, '_checked', lambda name, payload: link)
    with pytest.raises(module.P123ClientError, match=f'已重试 {module.UPLOAD_RETRIES} 次'):
        client._put_with_retry(link, {}, '1', b'x')
    assert len(attempts) == module.UPLOAD_RETRIES == 6


def test_put_retry_fails_at_once_when_no_link_is_offered(plugin_module, monkeypatch):
    module = _client_module(plugin_module)
    client = plugin_module.P123SyncClient('account', 'secret')
    attempts = []
    monkeypatch.setattr(client, '_wait', lambda seconds, cancel_check=None: None)
    monkeypatch.setattr(client, '_put', lambda url, data: attempts.append(url))
    monkeypatch.setattr(client, '_checked', lambda name, payload: {'data': {'presignedUrls': {}}})
    with pytest.raises(module.P123ClientError, match='无可用地址'):
        client._put_with_retry({'data': {'presignedUrls': {}}}, {}, '1', b'x')
    assert attempts == []
