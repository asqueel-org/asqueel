"""Static inspection of Asqueel query expressions. No model or connection required."""
import ast
import io
import os
import shutil
import subprocess
from pathlib import Path

from genro_bag import Bag

__all__ = ['inspect_clause', 'inspect_query']

_ROLES = ('columns', 'where', 'group_by', 'having', 'order_by', 'formula')
_POSITIONAL = {
    'table': ('name',),
    'query': ('columns', 'where', 'sqlparams'),
    'vectorQuery': ('field', 'vector'),
    'hybridQuery': ('querystring',),
    'tsQuery': ('querystring', 'language', 'columns', 'condition', 'rank', 'snippet'),
    'cte': ('name',),
    **{op: ('other',) for op in ('union', 'unionAll', 'intersect', 'except_')},
}
_LIMIT = 65536


def _error(text, code, message, start, end, **attrs) -> Bag:
    result = Bag()
    result.set_item('error', Bag(), kind='Diagnostic', text=text, code=code,
                    message=message, start=start, end=end, **attrs)
    return result


def _binary():
    path = os.environ.get('ASQUEEL_INSPECT')
    if not path:
        bundled = Path(__file__).with_name('asqueel-inspect')
        path = bundled if bundled.is_file() else shutil.which('asqueel-inspect')
    if not path or not Path(path).is_file() or not os.access(path, os.X_OK):
        raise RuntimeError('Set ASQUEEL_INSPECT to the asqueel-inspect executable')
    return path


def inspect_clause(text: str, role: str = 'columns') -> Bag:
    """Return one role or error node. Ranges are half-open UTF-8 byte offsets."""
    if role not in _ROLES:
        raise ValueError(f'Expected one of {_ROLES}')
    size = len(text.encode())
    if size > _LIMIT:
        return _error(text, 'size_limit', 'Clause exceeds 64 KiB', 0, size, role=role)
    if not hasattr(Bag, 'from_tytxl'):
        raise RuntimeError('Grammar inspection requires genro-bag with Bag.from_tytxl')
    response = subprocess.run([_binary(), role], input=text.encode(), capture_output=True,
                              timeout=5, check=True)
    stream = io.StringIO(response.stdout.decode())
    _, result = Bag.from_tytxl(stream)
    if not isinstance(result, Bag) or stream.read() or list(result.keys()) not in ([role], ['error']):
        raise RuntimeError('Unexpected asqueel-inspect response')
    return result


class _Unsupported(Exception):
    def __init__(self, node, message):
        self.node = node
        super().__init__(message)


def _literal(node):
    if isinstance(node, ast.Constant) and type(node.value) in (str, bool, int, float, type(None)):
        return node.value
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        if isinstance(node.operand, ast.Constant) and type(node.operand.value) in (int, float):
            return -node.operand.value if isinstance(node.op, ast.USub) else node.operand.value
    if isinstance(node, (ast.Tuple, ast.List)):
        return [_literal(item) for item in node.elts]
    if isinstance(node, ast.Dict) and all(isinstance(k, ast.Constant) and
                                         isinstance(k.value, str) for k in node.keys):
        return {key.value: _literal(value) for key, value in zip(node.keys, node.values)}
    raise _Unsupported(node, 'Expected a literal or a symbolic name')


class _Query:
    def __init__(self, text):
        self.data = text.encode()
        self.lines = [0]
        for line in self.data.split(b'\n'):
            self.lines.append(self.lines[-1] + len(line) + 1)

    def span(self, node):
        return (self.lines[node.lineno - 1] + node.col_offset,
                self.lines[node.end_lineno - 1] + node.end_col_offset)

    def attrs(self, node):
        start, end = self.span(node)
        return dict(start=start, end=end, text=self.data[start:end].decode())

    def visit(self, node):
        if isinstance(node, ast.Name):
            return Bag(), dict(kind='Reference', **self.attrs(node))
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitOr, ast.BitAnd, ast.Add, ast.Sub)):
            children = Bag()
            for key, operand in [('left', node.left), ('right', node.right)]:
                value, attrs = self.visit(operand)
                children.set_item(key, value, **attrs)
            operator = {ast.BitOr: '|', ast.BitAnd: '&', ast.Add: '+', ast.Sub: '-'}[type(node.op)]
            return children, dict(kind='Composition', operator=operator, **self.attrs(node))
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            raise _Unsupported(node, 'Expected an Asqueel query')
        method = node.func.attr
        names = _POSITIONAL.get(method)
        if names is None or len(node.args) > len(names):
            raise _Unsupported(node, 'Unsupported method or positional arguments')
        args = list(zip(names, node.args)) + [(k.arg, k.value) for k in node.keywords]
        seen = set()
        for key, arg in args:
            if key is None or key in seen:
                raise _Unsupported(arg, 'Repeated argument or keyword expansion')
            seen.add(key)
        parent = node.func.value
        children = Bag()
        if method == 'table':
            if not isinstance(parent, ast.Name) or seen != {'name'}:
                raise _Unsupported(node, 'Expected db.table(name)')
            name = _literal(args[0][1])
            if not isinstance(name, str):
                raise _Unsupported(node, 'Expected a table name')
            return children, dict(kind='Table', name=name, rule='table_ref', **self.attrs(node))
        value, attrs = self.visit(parent)
        children.set_item('table' if attrs['kind'] == 'Table' else 'source', value, **attrs)
        if names == ('other',) and seen != {'other'}:
            raise _Unsupported(node, 'Expected one query operand')
        if method == 'cte' and not {'name'} <= seen <= {'name', 'materialized'}:
            raise _Unsupported(node, 'Expected a CTE name and optional materialized flag')
        for i, (key, arg) in enumerate(args):
            info = self.attrs(arg)
            role = 'where' if key == 'condition' else key
            if key == 'other' and names == ('other',):
                child, info = self.visit(arg)
            elif role in _ROLES[:-1] and isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                child = inspect_clause(arg.value, role)
                info.update(kind='Argument', role=role)
                # Only expose an exact base when the source bytes are unchanged.
                quote = info['text'][:1]
                for delimiter in (quote, quote * 3):
                    if quote in ("'", '"') and info['text'] == delimiter + arg.value + delimiter:
                        info['content_start'] = info['start'] + len(delimiter)
                        break
            else:
                child = _literal(arg)
                info.update(kind='Reference' if isinstance(arg, ast.Name) else 'Argument')
            children.set_item(f'arg{i}', child, _attributes={**info, 'argument': key})
        return children, dict(kind='Query', method=method, rule='query', **self.attrs(node))


def inspect_query(source: str) -> Bag:
    """Inspect one Python expression structurally, without evaluating it or resolving names."""
    visitor = _Query(source)
    if len(visitor.data) > _LIMIT:
        return _error(source, 'size_limit', 'Query exceeds 64 KiB', 0, len(visitor.data))
    try:
        root = ast.parse(source, mode='eval').body
        if sum(isinstance(n, ast.Call) for n in ast.walk(root)) > 64:
            raise _Unsupported(root, 'Too many calls')
        children, attrs = visitor.visit(root)
        result = Bag()
        result.set_item('query', children, **attrs)
        return result
    except SyntaxError as exc:
        line = max(0, min((exc.lineno or 1) - 1, len(visitor.lines) - 2))
        prefix = source.split('\n')[line][:max(0, (exc.offset or 1) - 1)]
        start = visitor.lines[line] + len(prefix.encode())
        return _error(source, 'python_syntax', exc.msg, start, start)
    except _Unsupported as exc:
        return _error(source, 'unsupported', str(exc), *visitor.span(exc.node))
    except RecursionError:
        return _error(source, 'depth_limit', 'Query nesting too deep', 0, len(visitor.data))
