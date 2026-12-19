"""Execute published examples so the guide and its downloadable tutorial agree."""
from tests.unit_of_work import completed
from pathlib import Path
import re
import runpy
from uuid import uuid4

import pytest

from asqueel import CompiledQuery
from tests.native_support import postgres_dsn

GUIDE = Path(__file__).resolve().parents[2] / 'docs' / 'guide'


def python_blocks(name):
    return re.findall(r'^```python\n(.*?)^```', (GUIDE / name).read_text(), re.M | re.S)


@pytest.mark.parametrize('page', [
    'configuration-grammars.md', 'models.md', 'formulas.md', 'configuration.md',
])
def test_self_contained_offline_model_examples(page):
    # Each first block promises a complete declaration/render without database I/O.
    exec(compile(python_blocks(page)[0], str(GUIDE / page), 'exec'), {})


def test_model_examples_declare_fields_directly_on_tables():
    root = GUIDE.parents[1]
    paths = [root / 'README.md', *GUIDE.rglob('*.md'), *GUIDE.rglob('*.py'),
             *(root / 'examples').rglob('*.py'), *(root / 'examples').rglob('*.md')]
    container = r'\.(?:virtual_columns|columns|indexes|composites)\(\s*\)'
    declaration = r'\.(?:column|\w+Column|index)\('
    chain = re.compile(container + r'\s*' + declaration)
    assignment = re.compile(r'\b(\w+)\s*=\s*[^\n]*?' + container + r';? *$', re.M)
    indirect = []
    for path in paths:
        text = path.read_text()
        if chain.search(text) or any(re.search(r'\b' + m[1] + declaration, text[m.end():])
                                     for m in assignment.finditer(text)):
            indirect.append(str(path.relative_to(root)))
    assert not indirect, indirect


def test_all_guide_python_fragments_have_valid_syntax():
    for path in GUIDE.glob('*.md'):
        for index, block in enumerate(python_blocks(path.name)):
            compile(block, f'{path}:python-block-{index + 1}', 'exec')


@pytest.mark.parametrize('dialect', [
    pytest.param('postgres', marks=pytest.mark.postgresql), 'sqlite',
])
def test_downloadable_tutorial(dialect):
    tutorial = runpy.run_path(str(GUIDE / '_examples' / 'shop_tutorial.py'))
    rows = tutorial['run'](postgres_dsn() if dialect == 'postgres' else None)
    assert [row['id'] for row in rows] == [10, 11]


@pytest.mark.postgresql
def test_application_query_guide_against_tutorial_data():
    tutorial = runpy.run_path(str(GUIDE / '_examples' / 'shop_tutorial.py'))
    schema = 'genro_doc_queries_' + uuid4().hex
    db = tutorial['open_shop'](postgres_dsn(), schema).open()
    try:
        tutorial['create_tables'](db)
        try:
            tutorial['seed'](db)
            namespace = {'db': db}
            # The page states these blocks run against the tutorial's seed data.
            for index, block in enumerate(python_blocks('queries.md')):
                exec(compile(block, f'queries.md:block-{index + 1}', 'exec'), namespace)
            # Document the empty-list case too, not just the nonempty ANY example.
            with completed(db):
                assert db.table('sales.customer').query(
                    where='$id = ANY(:ids)', sqlparams={'ids': []},
                ).fetch() == []
        finally:
            db.rollback()
            with completed(db):
                db.execute(CompiledQuery(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    finally:
        db.shared.close()


@pytest.mark.postgresql
def test_quickstart_as_published(monkeypatch):
    monkeypatch.setenv('ASQUEEL_DSN', postgres_dsn())
    exec(compile(python_blocks('quickstart.md')[0], 'quickstart.md', 'exec'), {})


@pytest.mark.postgresql
def test_application_environment_examples():
    tutorial = runpy.run_path(str(GUIDE / '_examples' / 'shop_tutorial.py'))
    schema = 'genro_doc_env_' + uuid4().hex
    db = tutorial['open_shop'](postgres_dsn(), schema).open()
    try:
        tutorial['create_tables'](db)
        try:
            tutorial['seed'](db)
            # First four blocks cover the application API. Later blocks use a
            # different policy model.
            for index, block in enumerate(python_blocks('environment.md')[:4]):
                namespace = {'db': db, 'Shop': tutorial['Shop']}
                exec(compile(block, f'environment.md:block-{index + 1}', 'exec'), namespace)
        finally:
            db.rollback()
            with completed(db):
                db.execute(CompiledQuery(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    finally:
        db.shared.close()
