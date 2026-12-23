"""Native SELECT compiler. Driver preparation remains with the adapter."""
import ctypes
import datetime
import json
import os
import sys
import threading
import weakref
from dataclasses import replace
from pathlib import Path

from ._dependencies import Clause, FieldUse, ManyUse, Reference, SelectDependencies
from .compiler import QueryCompiler
from .contracts import ResultColumn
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
    if type(value) is datetime.date:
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


class _Plan(SqlCompiledQuery):
    def get_sqltext(self, adapter):
        return self._raw_sql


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
        source = _db.config.builder.source.to_tytx().encode('utf-8')
        self._handle = self._lib.asql_v1_open(source)
        self._release = weakref.finalize(self, self._lib.asql_v1_close, self._handle)
        self._lock = threading.Lock()
        self.native_calls = 0
        if adapter.dialect == 'postgres':
            self.max_name_length = 63

    def _plan(self, operation, table, columns='*', where=None, sqlparams=None,
              order_by=None, limit=None, offset=None, **options):
        return self._request(operation, table=table, columns=columns, where=where, sqlparams=sqlparams,
                             order_by=order_by, limit=limit, offset=offset, **options)

    def _request(self, operation, **options):
        environment = dict(self._environment_snapshot())
        if isinstance(environment.get('workdate'), datetime.date):
            environment['workdate'] = environment['workdate'].isoformat()
        request = dict(operation=operation, dialect=self.adapter.dialect, environment=environment, **options)
        payload = json.dumps(request, default=_json_default, allow_nan=False, ensure_ascii=False).encode()
        with self._lock:
            ptr = self._compile(self._handle, payload)
            try:
                result = json.loads(ctypes.string_at(ptr))
            finally:
                self._lib.asql_v1_free(ptr)
        if 'error' in result:
            raise ValueError(result['error'])
        if result.get('compiler') != 'asqueel-rust-raw/1' or result['dialect'] != self.adapter.dialect:
            raise RuntimeError('Unexpected Rust compiler response')
        self.native_calls += 1
        lock = result['for_update']
        plan = _Plan(maintable=result['lock_table'], dialect=result['dialect'], params=result['params'],
                     for_update=False if lock is None else lock or True, lock_column=result['lock_column'],
                     input_parameters=tuple(result['input_parameters']),
                     environment_keys=tuple(result['environment_keys']),
                     local_parameters=tuple(result['local_parameters']),
                     result_columns=tuple(ResultColumn(**c) for c in result['columns']),
                     evaluateBagColumns=[tuple(c) for c in result['evaluate_bag_columns']],
                     dependencies=_dependencies(result['dependencies']))
        plan.optimization = result.get('optimization')
        if self.optimize and not plan.optimization:
            raise RuntimeError('Missing optimization decision')
        plan._raw_sql = result['sql']
        plan._scopes = result['scopes']
        return plan

    def plan_select(self, *args, **kwargs):
        return self._plan('select', *args, **kwargs)

    def plan_count(self, *args, **kwargs):
        return self._plan('count', *args, **kwargs)

    def compose_select(self, query, options, *, count=False):
        steps = []
        ctes = {}

        def visit(q):
            if q in ctes:
                return ctes[q]
            source = q._source
            opts = dict(options if q is query else q._options, sqlparams=q._params)
            if source is None:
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
