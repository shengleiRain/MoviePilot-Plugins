"""Fail when the committed P123Sync frontend bundle is not what the source builds.

MoviePilot loads the federated bundle committed under ``plugins.v2/p123sync/dist``,
so a source change without a rebuilt bundle ships the previous UI. The build is
byte-for-byte reproducible from the lockfile, so CI can simply build and compare.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Not part of the plugin: the local dev shell entry and the host's own Vuetify.
NOT_SHIPPED = ('index-', '__federation_shared_vuetify/')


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


def differences(built: Path, committed: Path) -> list:
    fresh, shipped = bundle_files(built), bundle_files(committed)
    problems = [f'only in the fresh build: {name}' for name in sorted(fresh.keys() - shipped.keys())]
    problems += [f'only in the committed bundle: {name}' for name in sorted(shipped.keys() - fresh.keys())]
    problems += [f'content differs: {name}' for name in sorted(fresh.keys() & shipped.keys())
                 if fresh[name] != shipped[name]]
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('build', type=Path, help='output directory of "vite build" (its assets folder)')
    args = parser.parse_args()
    committed = committed_dir()
    if not committed.is_dir():
        print(f'committed bundle directory missing: {committed}', file=sys.stderr)
        return 1
    problems = differences(args.build, committed)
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
