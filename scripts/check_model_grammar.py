"""Parse the normalized guide examples with Lark (development only, tested on 1.3.1)."""
from pathlib import Path
import re

from lark import Lark, UnexpectedInput

GUIDE = Path(__file__).resolve().parents[1] / 'docs' / 'guide'
# Only the tokens used in these examples. Argument values are opaque to EBNF.
TOKENS = r"""
VALUE: ESCAPED_STRING | INT
SUFFIX: /[a-zA-Z_]\w*/
%import common.ESCAPED_STRING
%import common.INT
%import common.WS
%ignore WS
"""


def parser(name: str) -> Lark:
    source = (GUIDE / f'{name}.ebnf').read_text()
    rules = re.sub(r'/\*.*?\*/', '', source).replace('::=', ':').replace('\n    |', ' |')
    # Lark requires lowercase rule identifiers. Preserve exact builder terminals.
    names = re.findall(r'^(\w+)\s*:', rules, re.M)
    aliases = {key: f'r{i}' for i, key in enumerate(names)}
    rules = re.sub(r'"[^"]*"|\w+', lambda m: aliases.get(m[0], m[0]), rules)
    return Lark(rules + TOKENS, start=aliases[name], parser='earley')


def main():
    page = (GUIDE / 'model-grammar.md').read_text()
    model, options = re.findall(r'^```text\n(.*?)^```', page, re.M | re.S)
    good = {
        'model': [model, 'db(name="d") { packages() { package(name="p") { tables() { '
                  'table(name="t") { columns() { column(name="id",validate_notnull=1) {} } } } } } }'],
        'options': options.splitlines(),
    }
    bad = {
        'model': ['db() {}', 'db(name="d") { packages() {} packages() {} }',
                  'db(name="d") { column(name="id") {} }',
                  'db(name="d",unknown=1) {}', 'db(name="d") { options() { driver() } }'],
        'options': ['db.options() { numbering(field="n") }', 'table.options() { driver() }',
                    'package.options() { unknown() }', 'table.options() { numbering() }',
                    'table.options() { attachments(unknown=1) }'],
    }
    for name in good:
        grammar = parser(name)
        for text in good[name]:
            grammar.parse(text)
        for text in bad[name]:
            try:
                grammar.parse(text)
            except UnexpectedInput:
                continue
            raise ValueError(f'Unexpectedly accepted {text!r}')
        print(f'{name}: {len(good[name])} valid and {len(bad[name])} invalid examples checked')


if __name__ == '__main__':
    main()
