"""Model and options EBNF must follow the same declarations as the Python builder."""
import json
from pathlib import Path
import re

import pytest

from asqueel import SqlBuilder, SqlDatabaseConfig
from asqueel.grammar_doc import write_grammar
from asqueel.grammar_ebnf import generate_ebnf

GUIDE = Path(__file__).resolve().parents[2] / 'docs' / 'guide'


@pytest.fixture
def document(tmp_path):
    path = tmp_path / 'model.json'
    SqlBuilder.to_grammar(path)
    return json.loads(path.read_text())


def rules(text):
    lines = text.replace('\n    |', ' |').splitlines()
    pairs = [line.split(' ::= ', 1) for line in lines if line and not line.startswith('/*')]
    result = dict(pairs)
    assert len(result) == len(pairs)
    refs = set(re.findall(r'\b\w+\b', re.sub(r'"[^"]*"', '', ' '.join(result.values()))))
    assert not refs - result.keys() - {'VALUE', 'SUFFIX'}
    return result


def test_regeneration_is_deterministic(tmp_path):
    target = tmp_path / 'grammar.md'
    for _ in range(2):
        write_grammar(target)
        assert target.read_bytes() == (GUIDE.parent / 'grammar.md').read_bytes()
        for filename in ('model.ebnf', 'options.ebnf'):
            assert (tmp_path / 'guide' / filename).read_bytes() == (GUIDE / filename).read_bytes()


def test_exported_names_signatures_and_scopes(document):
    builder = SqlBuilder()
    files = generate_ebnf(document, builder)
    model, options = rules(files['model.ebnf']), rules(files['options.ebnf'])
    assert model['model'] == 'db'
    assert 'driver' not in model and 'connection_options' not in model
    assert 'connection_options' in options and 'driver' in options
    assert 'df?' in model['column']
    for name, node in document['elements'].items():
        meta = node['_meta'] or {}
        if meta.get('data_element'):
            assert name not in model and name not in options
            continue
        if name == 'options':
            continue
        rule = options if 'options' in (node['parent_tags'] or '').split(', ') else model
        assert rule[name].startswith(f'"{name}" "("')
        for param in node['attributes']['parameters']:
            if param['kind'] == 'var_keyword':
                continue
            key = name + '_arg' if param['has_default'] else name
            assert f'"{param["name"]}"' in rule[key]
        for family in meta.get('attribute_families', ()):
            assert f'"{family}" SUFFIX' in rule[name + '_arg']
        if rule is options:
            for owner in ('db', 'package', 'table', 'connection'):
                scope = owner + '_options'
                names = re.findall(r'\w+', options[scope])
                assert (name in names) == (name == 'reset' or owner in builder.option_levels(name))
                if owner != 'connection':
                    assert options[scope] == model[scope]


def test_changed_json_drives_both_files(document):
    form = document['elements']['attachments']
    form['attributes']['parameters'][0]['name'] = 'future_types'
    for text in generate_ebnf(document, SqlBuilder()).values():
        assert '"future_types"' in rules(text)['attachments_arg']
    document['elements']['table']['sub_tags'] += ', unknown[:5]'
    with pytest.raises(ValueError, match='unsupported child'):
        generate_ebnf(document, SqlBuilder())


def test_guide_example_and_compatible_containers():
    code = re.search(r'^```python\n(.*?)^```', (GUIDE / 'model-grammar.md').read_text(), re.M | re.S)[1]
    namespace = {}
    exec(code, namespace)
    assert namespace['builder'].validate_source() == []
    invoice = namespace['invoice']
    assert invoice.value.get_node('options.attachments') is not None
    explicit = SqlBuilder().source.db('sales').packages().package('shop').tables().table('invoice')
    explicit.columns().column('customer_id', dtype='L').relation('shop.customer.id')
    assert invoice.value.get_node('columns.customer_id').fullpath == explicit.value.get_node('columns.customer_id').fullpath
    model = rules((GUIDE / 'model.ebnf').read_text())
    assert '(table* | tables)' in model['package']
    for child, group in SqlBuilder._table_routes.items():
        assert child in model['table'] and group in model['table']


def test_invalid_owners_and_configuration_driver():
    db = SqlDatabaseConfig().source.db('demo', implementation='postgres')
    db.connection('main', database='demo', implementation='postgres').options().driver(connect_timeout=5)
    table = db.packages().package('app').table('item')
    with pytest.raises(ValueError, match='not available at this level'):
        db.options().numbering('code')
    with pytest.raises(ValueError, match='not available at this level'):
        table.options().driver()
    with pytest.raises(ValueError, match='not available at this level'):
        table.options().embeddingProfile('text', model='example', dimensions=768)
