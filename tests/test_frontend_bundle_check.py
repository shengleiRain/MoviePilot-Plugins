"""The bundle check must accept a rebuilt bundle and reject a stale one.

Bundles built on different platforms can differ only in the short names the
minifier gives to local variables, so the check compares JavaScript by its
tokens with local identifiers masked. These tests pin what that comparison
does and does not let through.
"""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / '.github' / 'scripts' / 'check_p123sync_frontend_bundle.py'
spec = importlib.util.spec_from_file_location('check_p123sync_frontend_bundle', SCRIPT)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def test_local_identifiers_may_be_named_differently():
    committed = 'const e={},t=new Set(["Module"]);let o={"./Page":()=>i("./a.js").then(e=>e.default)};'
    fresh = 'const e={},o=new Set(["Module"]);let n={"./Page":()=>i("./a.js").then(e=>e.default)};'
    assert check.canonical(committed) == check.canonical(fresh)


@pytest.mark.parametrize('changed', [
    ('./a.js', './b.js'),                 # another chunk referenced
    ('"Module"', '"Other"'),              # another string
    ('e.default', 'e.other'),             # another property
    ('new Set(', 'new Map('),             # another global (kept: not a local)
    ('e=>e.default', 'e=>e'),             # less code
])
def test_any_other_change_is_a_difference(changed):
    committed = 'const e=new Set(["Module"]);let o={"./Page":()=>i("./a.js").then(e=>e.default)};'
    fresh = committed.replace(*changed)
    assert fresh != committed
    assert check.canonical(committed) != check.canonical(fresh)


def test_object_keys_and_property_names_are_part_of_the_program():
    base = 'const t={trailing:e=>e.slice(0,-1),leading:e=>e};t.trailing;'
    assert check.canonical(base) == check.canonical(
        'const o={trailing:e=>e.slice(0,-1),leading:e=>e};o.trailing;')
    assert check.canonical(base) != check.canonical(
        'const t={trail:e=>e.slice(0,-1),leading:e=>e};t.trail;')


def test_template_literals_keep_their_text_and_follow_renamed_locals():
    committed = 'const n=`plugin/${e.id}/status?include_files=false`,r=n;'
    fresh = 'const o=`plugin/${t.id}/status?include_files=false`,s=o;'
    assert check.canonical(committed) == check.canonical(fresh)
    assert check.canonical(committed) != check.canonical(
        fresh.replace('include_files=false', 'include_files=true'))
    # Nested templates and objects inside an interpolation.
    assert check.canonical('let a=`x${`y${e?{k:1}:z}`}w`;') == check.canonical(
        'let b=`x${`y${t?{k:1}:z}`}w`;')
    assert check.canonical('let a=`x${`y${e?{k:1}:z}`}w`;') != check.canonical(
        'let b=`x${`y${t?{k:2}:z}`}w`;')


def test_regex_literals_are_not_mistaken_for_code():
    committed = 'const t=e=>e.replace(/["\']+$/, "");'
    fresh = 'const o=e=>e.replace(/["\']+$/, "");'
    assert check.canonical(committed) == check.canonical(fresh)
    assert check.canonical(committed) != check.canonical(fresh.replace('+', '*'))
    # A slash after a name, a number, ) or ] divides rather than starting a regex.
    assert check.tokens('a/b/c[0]/2') == [('name', 'a'), ('punct', '/'), ('name', 'b'), ('punct', '/'),
                                         ('name', 'c'), ('punct', '['), ('number', '0'), ('punct', ']'),
                                         ('punct', '/'), ('number', '2')]
    assert check.tokens('return /x/g.test(s)') [0:2] == [('name', 'return'), ('regex', '/x/g')]


def test_differences_reports_stale_files_but_only_notes_renamed_ones(tmp_path):
    built, committed = tmp_path / 'built', tmp_path / 'committed'
    built.mkdir()
    committed.mkdir()
    (built / 'remoteEntry.js').write_text('const e={},t=new Set(["Module"]);let o={"./Page":1};')
    (committed / 'remoteEntry.js').write_text('const e={},o=new Set(["Module"]);let n={"./Page":1};')
    (built / 'a.js').write_text('export const x=1;')
    (committed / 'a.js').write_text('export const x=1;')
    old, new = '.p{color:blue}', '.p{color:red}'
    (built / 'a.css').write_text(new)
    (committed / 'a.css').write_text(old)
    (built / 'index-abc.js').write_text('dev shell')  # never shipped
    (built / '__federation_shared_vuetify').mkdir()
    (built / '__federation_shared_vuetify' / 'x.js').write_text('host copy')

    problems, notes = check.differences(built, committed)

    assert problems == [f'content differs: a.css (committed {len(old)} bytes, fresh build {len(new)} bytes)',
                        f'    -{old}', f'    +{new}']
    assert notes == ['remoteEntry.js: same program, only local identifiers are named differently']

    (committed / 'a.css').write_text(new)
    (committed / 'b.css').write_text('.gone{display:none}')
    problems, _ = check.differences(built, committed)
    assert problems == ['only in the committed bundle: b.css']


def test_the_committed_bundle_passes_against_the_fresh_build():
    dist = Path(__file__).resolve().parents[1] / 'frontend.v2' / 'p123sync' / 'dist' / 'assets'
    if not dist.is_dir():
        pytest.skip('run npm run build in frontend.v2/p123sync first')
    problems, notes = check.differences(dist, check.committed_dir())
    assert problems == []
