"""Native SELECT compiler. Driver preparation remains with the adapter."""
from collections.abc import Mapping
from copy import deepcopy
from decimal import Decimal
from datetime import date, datetime as timestamp, time
import ctypes
import json
import os
import re
import sys
import threading
import weakref
from dataclasses import replace
from pathlib import Path

from ._dependencies import Clause, FieldUse, ManyUse, Reference, SelectDependencies
from .compiler import QueryCompiler
from .contracts import ResultColumn, UnsupportedFeatureError
from .sql_compiled_query import SqlCompiledQuery


def _library():
    name = 'libasqueel_raw.dylib' if sys.platform == 'darwin' else 'libasqueel_raw.so'
    path = os.environ.get('ASQUEEL_RAW_LIBRARY') or Path(__file__).with_name(name)
    try:
        lib = ctypes.CDLL(str(path))
    except OSError as exc:
        raise RuntimeError('Cannot load Rust read compiler. Install a native wheel, set ASQUEEL_RAW_LIBRARY or choose read_compiler="python"') from exc
    for func, args, result in (
        (lib.asql_v1_open, [ctypes.c_char_p], ctypes.c_void_p),
        (lib.asql_v1_compile, [ctypes.c_void_p, ctypes.c_char_p], ctypes.c_void_p),
        (lib.asql_v1_free, [ctypes.c_void_p], None),
        (lib.asql_v1_close, [ctypes.c_void_p], None),
    ):
        func.argtypes = args
        func.restype = result
    return lib


def _json_default(value):
    # ISO dates are also understood by the grammar for date predicates.
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    if isinstance(value, bytes):
        return value.decode('utf-8')
    if isinstance(value, (date, time)) and not isinstance(value, timestamp):
        return value.isoformat()
    raise TypeError(f'Unsupported Rust read parameter: {type(value).__name__}')


def _dependencies(data):
    def reference(ref):
        return Reference(ref['path'], tuple(FieldUse(**f) for f in ref['fields']),
                         tuple(ManyUse(**{**m, 'inputs': tuple(m['inputs'])}) for m in ref['many']),
                         tuple(map(_dependencies, ref['children'])), tuple(ref['parameters']), ref['opaque'])

    return SelectDependencies(**{
        **data, 'inputs': tuple(map(_dependencies, data['inputs'])), 'outer_paths': tuple(data['outer_paths']),
        'clauses': tuple(Clause(c['name'], tuple(map(reference, c['references'])),
                                tuple(c['parameters'])) for c in data['clauses']),
    })


def _source_for_adapter(source, dialect, edits=None, conditions=None):
    """Match the effective connection dialect, without changing the model."""
    encoded = source.to_tytx()
    model = json.loads(encoded.removesuffix('::X'))
    pending = dict(edits or {})
    for row in model['rows']:
        path = row[0]
        if pending and len(path) == 6 and path[-1] in ('columns', 'virtual_columns'):
            entry = pending.pop((path[2], path[4], row[1]), None)
            if entry is not None:
                original, column = entry
                current = column.attributes
                for name in original.keys() - current.keys():
                    row[4].pop(name, None)
                for name, value in current.items():
                    if name not in original or value != original[name]:
                        row[4][name] = value
        if not row[0] and row[2] == 'db':
            row[4]['implementation'] = dialect
            row[4].pop('_asql_live_conditions', None)
            if conditions:
                row[4]['_asql_live_conditions'] = json.dumps([
                    (owner, label, predicate) for (owner, label), predicate in conditions.items()
                ], ensure_ascii=False)
        elif row[2] == 'formulaColumn' and len(row) > 4 and 'var_kwargs' in (row[4] or {}):
            attrs = row[4]
            for key, value in (attrs.pop('var_kwargs') or {}).items():
                attrs.setdefault('var_' + key, value)
    if pending:
        raise ValueError('Cannot refresh generated column ' + '.'.join(next(iter(pending))))
    return (json.dumps(model, ensure_ascii=False, default=_json_default, allow_nan=False) + '::X').encode('utf-8')


class RustRawCompiler(QueryCompiler):
    """One native model per compiler. Unsupported input fails without switching engines."""

    def __init__(self, model, adapter, *, _db, optimize=False):
        super().__init__(model, adapter, _db=_db)
        if optimize and adapter.dialect != 'postgres':
            raise ValueError("read_compiler='rust' requires PostgreSQL")
        self._lib = _library()
        self._compile = self._lib.asql_v1_compile
        if optimize:
            try:
                self._compile = self._lib.asql_v1_compile_optimized
            except AttributeError as exc:
                raise RuntimeError('Native compiler lacks PostgreSQL optimizer support') from exc
            self._compile.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
            self._compile.restype = ctypes.c_void_p
        self.optimize = optimize
        self._revision = -1
        self._release = None
        self._refresh_model()
        self._lock = threading.Lock()
        self.native_calls = 0
        self._callbacks = {}
        for name, table in model.tables.items():
            keys = dir(table.dbtable)
            if any(k.startswith(('formulaColumn_', 'sql_formula_', 'subquery_', 'env_')) for k in keys):
                self._callbacks[name] = any(k.startswith('formulaColumn_') for k in keys)
        if adapter.dialect == 'postgres':
            self.max_name_length = 63

    def _plan(self, operation, table, columns='*', where=None, sqlparams=None,
              order_by=None, limit=None, offset=None, **options):
        return self._request(operation, table=table, columns=columns, where=where, sqlparams=sqlparams,
                             order_by=order_by, limit=limit, offset=offset, **options)

    def _supply(self, inputs, missing):
        """Resolve only declarations requested by the native model, on this session."""
        name, slot = missing['table'], missing['method']
        attrs = inputs['methods'].setdefault(name, {'@per_call': True})
        if slot == '@columns':
            if not attrs.pop('@pending_columns', False):
                return False
            columns = self.model.table(name).dynamic_columns
            declarations = []
            for key, col in columns.items():
                declarations.append(dict(col.attributes, name=col.name))
                if key != col.name:
                    # Rust resolves exact names. Keep the public lookup spelling
                    # without emitting a second column in static projections.
                    declarations.append(dict(col.attributes, name=key, static=False))
            inputs['columns'][name] = declarations
            return True
        method = slot.partition('#')[0]
        if slot in attrs or not method.startswith(('sql_formula_', 'subquery_', 'env_')):
            return False
        handler = getattr(self._db.table(name), method, None)
        if not callable(handler):
            return False
        if method.startswith('sql_formula_'):
            column = self.model.table(name).virtual_columns[method.removeprefix('sql_formula_')]
            value = deepcopy(column.attributes)
            if value.get('sql_formula') is not True:
                return False
            value['sql_formula'] = handler(value)
            bindings = value.pop('var_kwargs', None)
            if bindings is not None and not isinstance(bindings, Mapping):
                raise TypeError(f'{method}: var_kwargs must be a mapping')
            for key, item in (bindings or {}).items():
                if not isinstance(key, str):
                    raise TypeError(f'{method}: invalid formula parameter name')
                value.setdefault('var_' + key, item)
            for key in value:
                if key.startswith('var_') and not re.fullmatch(r'var_[A-Za-z_]\w*', key, re.ASCII):
                    raise ValueError(f'{method}: invalid formula parameter name')
        else:
            value = handler()
            if method.startswith('subquery_'):
                if not isinstance(value, Mapping):
                    raise ValueError(f'{method} must return a subquery mapping')
                value = dict(value)
        attrs[slot] = value
        return True

    def _refresh_model(self):
        revision = self.model._read_revision
        if self._revision == revision:
            return
        source = _source_for_adapter(self._db.config.builder.source, self.adapter.dialect,
                                     self.model._read_edits, self.model._read_conditions)
        handle = self._lib.asql_v1_open(source)
        if not handle:
            raise RuntimeError('Cannot open native read model')
        previous = self._release
        self._release = weakref.finalize(self, self._lib.asql_v1_close, handle)
        self._handle, self._revision = handle, revision
        if previous is not None:
            previous()

    def _invoke(self, request):
        payload = json.dumps(request, default=_json_default, allow_nan=False, ensure_ascii=False).encode()
        with self._lock:
            self._refresh_model()
            ptr = self._compile(self._handle, payload)
            if not ptr:
                raise RuntimeError('Empty native compiler response')
            try:
                return json.loads(ctypes.string_at(ptr))
            finally:
                self._lib.asql_v1_free(ptr)

    def _request(self, operation, **options):
        environment = dict(self._environment_snapshot())
        if 'sqlparams' in options and options['sqlparams']:
            originals = options['sqlparams']
            options['sqlparams'] = {k: v.isoformat() if isinstance(v, timestamp) else v
                                    for k, v in originals.items()}
        else:
            originals = {}
        request = dict(operation=operation, dialect=self.adapter.dialect, environment=environment, **options)
        methods = {name: {'@per_call': True, **({'@pending_columns': True} if dynamic else {})}
                   for name, dynamic in self._callbacks.items()}
        inputs = {'columns': {}, 'methods': methods}
        with self._as_current():
            if methods:
                for step in request.get('steps', (request,)):
                    name = step.get('table')
                    if name in methods and methods[name].get('@pending_columns'):
                        self._supply(inputs, {'table': name, 'method': '@columns'})
                request['application_inputs'] = inputs
            result = self._invoke(request)
            # Ordinary queries use the cached native model. Retry only on an explicit
            # request for a trusted host value, never with a different compiler.
            while result.get('missing_input'):
                missing = result['missing_input']
                if not self._supply(inputs, missing):
                    break
                request['application_inputs'] = inputs
                result = self._invoke(request)
        if 'error' in result:
            if result.get('kind') == 'unsupported_feature':
                raise UnsupportedFeatureError(result['error'])
            raise ValueError(result['error'])
        if 'describe_language' in options:
            return result['description']
        # Preserve Python values for the driver instead of rebinding their JSON form.
        supplied = originals
        if result.get('scopes'):
            # Native composition numbers only SELECT scopes, in postorder.
            # Two branches can use the same parameter name with different dates or times.
            targets = result['scopes']['targets']
            selects = (step['options'] for step in options['steps'] if 'options' in step)
            supplied = {}
            for number, step in enumerate(selects, 1):
                for name, value in (step.get('sqlparams') or {}).items():
                    slot = f'read{number}_{name}'
                    if slot in targets.get(name, ()) and isinstance(value, (date, time)):
                        supplied[slot] = value
        for key in result['params']:
            if key in supplied and key not in result['local_parameters']:
                value = supplied[key]
                # Preserve native conversions such as pgvector's text input.
                # A Python sequence would otherwise become a PostgreSQL array.
                if isinstance(value, (tuple, list)) and isinstance(result['params'][key], str):
                    continue
                if not isinstance(value, bytes):
                    result['params'][key] = value
            elif key.startswith('env_') and key[4:] in environment:
                result['params'][key] = environment[key[4:]]
        if result.get('compiler') != 'asqueel-rust-raw/1' or result['dialect'] != self.adapter.dialect:
            raise RuntimeError('Unexpected Rust compiler response')
        self.native_calls += 1
        lock = result['for_update']
        clauses = result.get('clauses') or {}
        for key in clauses.get('calendar_dates', ()):
            if key in result['params']:
                result['params'][key] = date.fromisoformat(result['params'][key])
        plan = SqlCompiledQuery(maintable=result['lock_table'], dialect=result['dialect'], params=result['params'],
                     for_update=False if lock is None else lock or True, lock_column=result['lock_column'],
                     input_parameters=tuple(result['input_parameters']),
                     environment_keys=tuple(result['environment_keys']),
                     local_parameters=tuple(result['local_parameters']),
                     result_columns=tuple(_result_fields(result)),
                     evaluateBagColumns=[tuple(c) for c in result['evaluate_bag_columns']],
                     dependencies=_dependencies(result['dependencies']))
        plan.optimization = result.get('optimization')
        if self.optimize and not plan.optimization:
            raise RuntimeError('Missing optimization decision')
        plan._native_sql = result['sql']
        for field in ('columns', 'where', 'group_by', 'having', 'order_by'):
            setattr(plan, field, clauses.get(field) or '')
        plan.distinct = 'DISTINCT' if clauses.get('distinct') else ''
        plan.limit, plan.offset = clauses.get('limit'), clauses.get('offset')
        plan.joins = clauses.get('joins', [])
        plan.relationDict = clauses.get('paths', {})
        plan.aliasDict = {self.adapter.asTranslator(k): v for k, v in clauses.get('aliases', {}).items()}
        plan._scopes = result['scopes']
        return plan

    def plan_select(self, *args, **kwargs):
        return self._plan('select', *args, **kwargs)

    def plan_count(self, *args, **kwargs):
        return self._plan('count', *args, **kwargs)

    def compose_select(self, query, options, *, count=False, describe_language=None):
        steps = []
        ctes = {}

        def visit(q):
            if q in ctes:
                return ctes[q]
            source = q._source
            opts = dict(options if q is query else q._options, sqlparams=q._params)
            if hasattr(q, '_cache_source'):
                step = dict(kind='cached', table=q.table.fullname, **q._cache_source)
            elif source is None:
                step = dict(kind='table', table=q.table.fullname, options=opts)
            elif isinstance(source, tuple):
                op, left, right = source
                step = dict(kind='set', op=op, left=visit(left), right=visit(right))
            elif q._cte is not None:
                name, materialized = q._cte
                step = dict(kind='cte', parent=visit(source), name=name, materialized=materialized)
            else:
                step = dict(kind='derived', parent=visit(source), options=opts)
            steps.append(step)
            if q._cte is not None:
                ctes[q] = len(steps) - 1
            return len(steps) - 1

        visit(query)
        if describe_language is not None:
            return self._request('select', steps=steps, describe_language=describe_language)
        plan = self._request('count' if count else 'select', steps=steps)
        compiled = self.compile_plan(plan)
        scopes = plan._scopes
        targets, collections = {}, []
        for name, slots in scopes['targets'].items():
            if name in scopes['fixed']:
                continue
            if all(slot in compiled.collection_parameters for slot in slots):
                collections.append(name)
            elif any(slot in compiled.collection_parameters or isinstance(plan.params.get(slot), list)
                     or self.adapter.parameter_name(slot) not in compiled.params for slot in slots):
                continue
            targets[name] = tuple(slots)
        return replace(compiled, parameter_targets=targets, value_parameters=tuple(sorted(targets)),
                       collection_parameters=tuple(sorted(collections)),
                       input_parameters=plan.input_parameters, missing_parameters=tuple(scopes['missing']))


def _result_fields(result):
    from .projected_relations import ColumnOrigin
    origins = result.get('origins')
    for i, column in enumerate(result['columns']):
        origin = origins[i] if origins else None
        if origin:
            origin = ColumnOrigin(origin['source'], tuple(origin['scope']))
        if 'computed' in column:
            from .contracts import ComputedResultColumn
            yield ComputedResultColumn(**column, origin=origin)
        else:
            yield ResultColumn(**column, origin=origin)
