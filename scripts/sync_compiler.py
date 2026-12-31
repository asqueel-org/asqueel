"""Verify the standalone native snapshot, or import it from asqueel-rs."""

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / 'native'
MANIFEST = 'compiler.sha256.json'
PATTERNS = (
    'Cargo.toml', 'LICENSE', 'build.rs', 'grammar/*', 'src/**/*.rs', 'src/**/*.sql', 'src/casefold.txt',
    'tests/parol_cases.tsv', 'tests/support/recursive_matrix.rs', 'tests/support/generated_keys.rs',
    'bindings/Cargo.*', 'bindings/src/**/*.rs',
    'bindings/optimizer/Cargo.*', 'bindings/optimizer/src/**/*.rs',
    'bindings/optimizer/tests/*.rs', 'bindings/optimizer/tests/*.sql',
    'inspect/Cargo.*', 'inspect/build.rs',
)


def inventory(root):
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for pattern in PATTERNS for p in root.glob(pattern)
        if p.is_file() and not p.name.startswith('.')
    }


def compare(expected, actual):
    return sorted(k for k in expected.keys() | actual.keys() if expected.get(k) != actual.get(k))


def sync(native, source=None, write=False):
    manifest = native / MANIFEST
    actual = inventory(native)
    pinned = json.loads(manifest.read_text()) if manifest.exists() else {}
    if write:
        if not source or not (source / 'bindings/src/lib.rs').is_file():
            raise ValueError('Provide an asqueel-rs checkout with --source')
        origin = inventory(source)
        if stale := actual.keys() - origin.keys():
            raise ValueError(f'Review obsolete or missing source files first: {sorted(stale)}')
        if pinned and (dirty := compare(pinned, actual)):
            raise ValueError(f'Preserve local snapshot edits before importing: {dirty}')
        for name in compare(actual, origin):
            target = native / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((source / name).read_bytes())
        actual = inventory(native)
        if actual != origin:
            raise ValueError('Source changed during import')
        manifest.write_text(json.dumps(actual, sort_keys=True, indent=2) + '\n')
        pinned = actual
    if not pinned or (changed := compare(pinned, actual)):
        raise ValueError(f'Native snapshot mismatch: {changed if pinned else MANIFEST}')
    if source and (changed := compare(actual, inventory(source))):
        raise ValueError(f'Compiler differs from asqueel-rs: {changed}')
    return len(actual)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--write', action='store_true')
    args = parser.parse_args()
    print(f'{sync(NATIVE, args.source, args.write)} compiler files verified')
