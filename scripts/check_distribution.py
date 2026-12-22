"""Validate Asqueel artifacts before upload."""
import sys
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path

version = tomllib.loads((Path(__file__).resolve().parents[1] / 'pyproject.toml').read_text())['project']['version']
for filename in sys.argv[1:]:
    path = Path(filename)
    if path.suffix == '.whl':
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            raw = archive.read(next(n for n in names if n.endswith('.dist-info/METADATA')))
    else:
        with tarfile.open(path) as archive:
            names = archive.getnames()
            raw = archive.extractfile(next(n for n in names if n.endswith('/PKG-INFO'))).read()
    metadata = BytesParser().parsebytes(raw)
    assert metadata['Name'] == 'asqueel'
    assert metadata['Version'] == version, 'Distribution version differs from pyproject.toml'
    assert not any('genro_sql/' in n for n in names)
    for required in ('__init__.py', 'py.typed'):
        assert any(('/' + n).endswith('/asqueel/' + required) for n in names), required
    if path.suffix == '.whl':
        assert 'asqueel/grammar.md' in names
        for grammar in ('expressions', 'model', 'options', 'query'):
            assert f'asqueel/guide/{grammar}.ebnf' in names
        if not path.name.endswith('-any.whl'):
            assert any(n.endswith(('libasqueel_raw.so', 'libasqueel_raw.dylib')) for n in names)
            assert 'asqueel/asqueel-inspect' in names
    else:
        for component in ('bindings', 'inspect', 'bindings/optimizer'):
            assert any(n.endswith(f'/native/{component}/Cargo.lock') for n in names)
        assert not any('/target/' in n for n in names)
    assert not any(' @ ' in r for r in metadata.get_all('Requires-Dist', []))
    print(f'{path.name}: package identity and contents OK')
