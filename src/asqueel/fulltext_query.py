"""PostgreSQL full-text macros scoped to a single SELECT."""
import re

_CHANNEL = r'(?:_(\w+))?\b'
_QUERY = re.compile(r'#TSQUERY' + _CHANNEL + r'\s*\(\s*([$@][\w.@]+)\s*,\s*(:\w+|[$@][\w.@]+)\s*(?:,\s*(:\w+|[$@][\w.@]+)\s*)?\)')
_RANK = re.compile(r'#TSRANK' + _CHANNEL + r'(?:\(\s*(?:\[([\d.,\s]+)\]\s*)?,?\s*(\d*)\s*\))?')
_HEADLINE = re.compile(r'#TSHEADLINE' + _CHANNEL + r"\(\s*([$@][\w.@]+)\s*(?:,\s*('(?:[^']|'')*')\s*)?\)")
_OPTIONS = "'StartSel=<mark>, StopSel=</mark>, MaxWords=20, MinWords=5, MaxFragments=99, FragmentDelimiter=<hr/>'"


class TextSearch:
    def __init__(self):
        self.channels = {}

    def predicate(self, context, where):
        def replace(m):
            code, vector, term, language = m.groups()
            column = context.table.column(vector.lstrip('$'))
            if column is None or column.dtype != 'TSV':
                return m[0]
            if code in self.channels:
                raise ValueError('Use distinct #TSQUERY channels for multiple searches')
            for key in (term, language):
                if key and key.startswith(':'):
                    context.bindings.embed_values.pop(key[1:], None)
            config = f'CAST({language}::text AS regconfig)' if language else "'simple'::regconfig"
            query = f'websearch_to_tsquery({config}, {term})'
            self.channels[code] = vector, query, config
            return f'({vector} @@ {query})'
        return _QUERY.sub(replace, where)

    def expand(self, clause):
        if not clause or '#TS' not in clause:
            return clause

        def rank(m):
            code, weights, norm = m.groups()
            if code not in self.channels:
                return m[0]
            vector, query, _ = self.channels[code]
            prefix = ''
            if weights:
                if len(weights.split(',')) != 4:
                    raise ValueError('Expected four full-text weights')
                prefix = f'ARRAY[{weights}]::real[], '
            return f'ts_rank({prefix}{vector}, {query}, {norm or "8"})'

        def headline(m):
            code, text, options = m.groups()
            if code not in self.channels:
                return m[0]
            _, query, config = self.channels[code]
            return f'ts_headline({config}, {text}, {query}, {options or _OPTIONS})'

        return _HEADLINE.sub(headline, _RANK.sub(rank, clause))
