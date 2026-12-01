"""Fail when the committed P123Sync frontend bundle is not what the source builds.

MoviePilot loads the federated bundle committed under ``plugins.v2/p123sync/dist``,
so a source change without a rebuilt bundle ships the previous UI. CI builds the
source again and compares.

Bundles built on different platforms are byte-identical except, sometimes, for
the short names the minifier hands out to local variables: the same program with
``t``, ``o`` and ``n`` permuted. So a JavaScript file passes when it is
byte-identical or when, with local identifiers masked, it has exactly the same
tokens; that case is reported as a note. Stylesheets must be byte-identical.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Not part of the plugin: the local dev shell entry and the host's own Vuetify.
NOT_SHIPPED = ('index-', '__federation_shared_vuetify/')
# Lines of difference printed for one file whose content does not match.
DIFF_LINES = 12
# Words that are never renamed; kept so that reports stay readable.
KEYWORDS = frozenset(
    'async await break case catch class const continue debugger default delete do else export '
    'extends finally for function if import in instanceof let new of return static super switch '
    'this throw try typeof var void while with yield'.split()
)
# The minifier names locals from one- and two-character strings; anything
# longer is a global, an export name or a property and belongs to the program.
LOCAL_NAME_MAX = 2
# A slash divides after a value (name, number, string, regex, ")", "]" or "}");
# after anything else it starts a regex literal. "this" and "super" are values.
_VALUE_END = frozenset((')', ']', '}', '++', '--')) | KEYWORDS - {'this', 'super'}
_NAME = re.compile(r'[A-Za-z_$][A-Za-z0-9_$]*')
_NUMBER = re.compile(r'0[xXbBoO][0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?')


def _divides(out: list) -> bool:
    """Whether a slash at this point is a division rather than a regex literal."""
    if not out:
        return False
    kind, value = out[-1]
    if kind == 'name':
        return value not in KEYWORDS or value in ('this', 'super')
    return kind in ('number', 'string', 'regex') or value in _VALUE_END


def committed_dir() -> Path:
    """The version directory the plugin's get_render_mode() points to."""
    meta = json.loads((ROOT / 'package.v2.json').read_text(encoding='utf-8'))['P123Sync']
    return ROOT / 'plugins.v2' / 'p123sync' / 'dist' / ('v' + meta['version'].replace('.', '_'))


def bundle_files(directory: Path) -> dict:
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in sorted(directory.rglob('*'))
        if path.is_file() and not path.relative_to(directory).as_posix().startswith(NOT_SHIPPED)
    }


# ------------------------------------------------------------ JavaScript shape


def _scan(text: str, start: int, out: list, interpolation: bool = False) -> int:
    """Tokenize from ``start`` into ``out``; stop before the ``}`` closing an interpolation."""
    i, size = start, len(text)
    depth = 0  # braces opened inside an interpolation that are still open
    while i < size:
        char = text[i]
        if char.isspace():
            i += 1
        elif char in '"\'':
            end = i + 1
            while end < size and text[end] != char:
                end += 2 if text[end] == '\\' else 1
            out.append(('string', text[i:end + 1]))
            i = end + 1
        elif char == '`':
            out.append(('punct', '`'))
            i = _template(text, i + 1, out)
        elif char == '}' and interpolation and not depth:
            return i
        elif char in '{}':
            depth += 1 if char == '{' else -1
            out.append(('punct', char))
            i += 1
        elif char == '/' and not _divides(out) and text[i:i + 2] not in ('=', '=='):
            # A regex literal: skip it whole so that quotes or braces inside
            # it are not mistaken for code.
            end = i + 1
            while end < size and text[end] != '/':
                end += 2 if text[end] == '\\' else 1
            end += 1
            while end < size and text[end].isalpha():
                end += 1
            out.append(('regex', text[i:end]))
            i = end
        else:
            match = _NAME.match(text, i) or _NUMBER.match(text, i)
            if match:
                out.append(('name' if match.re is _NAME else 'number', match.group()))
                i = match.end()
            else:
                out.append(('punct', char))
                i += 1
    return i


def _template(text: str, start: int, out: list) -> int:
    """Tokenize a template literal body; ``text[start - 1]`` is the opening backtick.

    Its literal text is kept as string tokens, so a changed word inside a
    template is a difference like any other.
    """
    i, run_start = start, start
    while True:
        char = text[i]
        if char == '\\':
            i += 2
        elif char == '`':
            out.append(('string', text[run_start:i]))
            out.append(('punct', '`'))
            return i + 1
        elif char == '$' and text[i:i + 2] == '${':
            out.append(('string', text[run_start:i]))
            out.append(('punct', '${'))
            i = _scan(text, i + 2, out, interpolation=True)
            out.append(('punct', '}'))
            run_start = i + 1
        else:
            i += 1


def tokens(text: str) -> list:
    """(kind, text) tokens of minified JavaScript: enough to compare two builds."""
    out: list = []
    _scan(text, 0, out)
    return out


def canonical(text: str) -> list:
    """The token stream with the minifier's local names masked.

    Property names (after ``.``), object keys (before ``:``) and any longer
    word are part of the program and stay; they are never what a minifier
    renames. A short word in any other position becomes ``local``. A bare
    local right before a ternary's ``:`` is kept as well; that can only make
    two builds look different, never hide a difference.
    """
    stream = tokens(text)
    result = []
    for index, (kind, value) in enumerate(stream):
        if kind != 'name':
            result.append(f'{kind}:{value}')
            continue
        previous = stream[index - 1][1] if index else ''
        following = stream[index + 1][1] if index + 1 < len(stream) else ''
        if (value in KEYWORDS or len(value) > LOCAL_NAME_MAX
                or previous in ('.', '?.') or following == ':'):
            result.append(f'name:{value}')
        else:
            result.append('local')
    return result


def text_diff(shipped: bytes, fresh: bytes, javascript: bool) -> list:
    """What changed between two minified text files, cut into statements."""
    separators = r'(?<=[;{}])' if javascript else r'(?<=[;])'

    def statements(data):
        return [part for part in re.split(separators, data.decode('utf-8', 'replace')) if part]

    lines = difflib.unified_diff(statements(shipped), statements(fresh), lineterm='', n=0)
    return [line for line in lines if not line.startswith(('---', '+++', '@@'))][:DIFF_LINES]


def differences(built: Path, committed: Path) -> tuple:
    """``(problems, notes)`` between a fresh build and the committed bundle."""
    fresh, shipped = bundle_files(built), bundle_files(committed)
    problems = [f'only in the fresh build: {name}' for name in sorted(fresh.keys() - shipped.keys())]
    problems += [f'only in the committed bundle: {name}' for name in sorted(shipped.keys() - fresh.keys())]
    notes = []
    for name in sorted(fresh.keys() & shipped.keys()):
        if fresh[name] == shipped[name]:
            continue
        same_program = name.endswith('.js') and canonical(fresh[name].decode('utf-8')) == canonical(shipped[name].decode('utf-8'))
        if same_program:
            notes.append(f'{name}: same program, only local identifiers are named differently')
        else:
            problems.append(f'content differs: {name} '
                            f'(committed {len(shipped[name])} bytes, fresh build {len(fresh[name])} bytes)')
            # A "-" line is what was committed, "+" what the current source builds.
            problems += [f'    {line[:220]}' for line in text_diff(shipped[name], fresh[name], name.endswith('.js'))]
    return problems, notes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('build', type=Path, help='output directory of "vite build" (its assets folder)')
    args = parser.parse_args()
    committed = committed_dir()
    if not committed.is_dir():
        print(f'committed bundle directory missing: {committed}', file=sys.stderr)
        return 1
    problems, notes = differences(args.build, committed)
    for note in notes:
        print(f'note: {note}')
    if problems:
        print(f'{committed.relative_to(ROOT).as_posix()} is not what the current source builds:', file=sys.stderr)
        for problem in problems:
            print(f'  {problem}', file=sys.stderr)
        print('Rebuild in frontend.v2/p123sync (npm run build) and copy dist/assets into that directory; '
              'a changed bundle needs a new plugin version and version directory.', file=sys.stderr)
        return 1
    print(f'committed bundle matches the build: {len(bundle_files(committed))} files')
    return 0


if __name__ == '__main__':
    sys.exit(main())
