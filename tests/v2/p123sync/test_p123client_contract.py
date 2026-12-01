"""The pinned p123client still offers what the plugin calls.

The wrapper reaches the library by method name (``client.call("fs_rename", ...)``),
so nothing in the Python side notices when an upgrade renames a method or
changes a parameter. This pins that surface against the installed version.

Skipped when the library is not installed; CI installs it from
plugins.v2/p123sync/requirements.txt, where the version is fixed.
"""
import inspect

import pytest

p123client = pytest.importorskip(
    "p123client", reason="p123client is not installed (CI installs requirements.txt)")


@pytest.mark.parametrize("name,args,kwargs", [
    ("user_info", (), {}),
    ("fs_info", (9,), {}),
    ("fs_mkdir", ("New",), {"parent_id": 5}),
    ("fs_trash", (9,), {"event": "intoRecycle"}),
    ("fs_rename", ({"FileId": 9, "fileName": "a.mkv", "duplicate": 0},), {}),
    ("upload_request", ({"etag": "d", "fileName": "a", "size": 1, "parentFileId": 0, "type": 0, "duplicate": 0},), {}),
    ("upload_prepare", ({"partNumberStart": 1},), {}),
    ("upload_auth", ({"partNumberStart": 1},), {}),
    ("upload_complete", ({"partNumberStart": 1, "isMultipart": False},), {}),
])
def test_library_methods_accept_the_plugin_s_calls(name, args, kwargs):
    inspect.signature(getattr(p123client.P123Client, name)).bind(None, *args, **kwargs)


def test_library_constructor_takes_passport_and_password():
    inspect.signature(p123client.P123Client.__init__).bind(None, "passport", "secret")


def test_request_carries_the_upload_put_and_the_directory_listing():
    signature = inspect.signature(p123client.P123Client.request)
    signature.bind(None, "https://example.test/put", method="PUT", headers={"authorization": ""},
                   parse=..., timeout=300, data=b"x")
    signature.bind(None, "file/list/new", params={"driveId": 0, "Page": 1})


def test_check_response_passes_success_and_raises_on_every_error_code():
    ok = {"code": 200, "data": {"x": 1}}
    assert p123client.check_response(ok) is ok
    assert p123client.check_response({"code": 0, "message": "success"}) == {"code": 0, "message": "success"}
    # 401 with this message is what the wrapper treats as "log in again". The
    # library raises its own OSError here on POSIX; on Windows errno.EAUTH
    # does not exist, so it fails with AttributeError instead. Either way the
    # wrapper's generic handler sees a failed check.
    with pytest.raises(Exception):
        p123client.check_response({"code": 401, "message": "tokens number has exceeded the limit"})
    for code in (1, 429, 5066, 5113):
        with pytest.raises(OSError):
            p123client.check_response({"code": code, "message": "x"})
