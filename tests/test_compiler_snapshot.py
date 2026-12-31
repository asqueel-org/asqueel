"""Contract for the Rust source copied into Python distributions."""

import pytest

from scripts.sync_compiler import NATIVE, sync


def test_pinned_compiler():
    assert sync(NATIVE) > 0


@pytest.fixture
def pair(tmp_path):
    source, native = tmp_path / 'rust', tmp_path / 'native'
    lib = source / 'bindings/src/lib.rs'
    lib.parent.mkdir(parents=True)
    lib.write_text('v1')
    (source / 'Cargo.toml').write_text('manifest')
    assert sync(native, source, write=True) == 2
    return source, native


def test_import_updates_only_shared_files(pair):
    source, native = pair
    (native / 'README.md').write_text('local')
    (source / 'bindings/src/lib.rs').write_text('v2')
    with pytest.raises(ValueError, match='lib.rs'):
        sync(native, source)
    assert sync(native, source, write=True) == 2
    assert (native / 'bindings/src/lib.rs').read_text() == 'v2'
    assert (native / 'README.md').read_text() == 'local'


@pytest.mark.parametrize('action', ['extra', 'modified', 'missing'])
def test_snapshot_drift_blocks_overwrite(pair, action):
    source, native = pair
    path = native / 'bindings/src/lib.rs'
    if action == 'missing':
        path.unlink()
    elif action == 'extra':
        path.with_name('extra.rs').write_text('new')
    else:
        path.write_text('local')
    with pytest.raises(ValueError, match='.rs'):
        sync(native)
    with pytest.raises(ValueError, match='.rs'):
        sync(native, source, write=True)


def test_partial_checkout_cannot_remove_files(pair):
    source, native = pair
    (source / 'Cargo.toml').unlink()
    with pytest.raises(ValueError, match='Cargo.toml'):
        sync(native, source, write=True)
    assert sync(native) == 2


def test_snapshot_contains_literal_rust_includes():
    import re
    from scripts.sync_compiler import inventory

    pinned = inventory(NATIVE)
    references = re.compile(r'(?:#\[path\s*=\s*|include_(?:str|bytes)!\(\s*)"([^"]+)"')
    for name in pinned:
        if name.endswith('.rs'):
            path = NATIVE / name
            for source in references.findall(path.read_text()):
                relative = (path.parent / source).resolve().relative_to(NATIVE.resolve())
                assert relative.as_posix() in pinned, (name, source)
