"""Transactional entity numbering. Row counters are independent of this module."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import re

from .contracts import UnsupportedFeatureError


def declare_counters(database, tables):
    from .model_source import options
    if (database.get_attr('implementation') or '').partition(':')[0] not in ('postgres', 'postgres3'):
        return {}  # Keep the model readable. Other adapters reject writes.
    active = {'.'.join(key): [opt.attributes for opt in options(entry['node']).values()
                             if opt.name == 'numbering' and opt.enabled]
              for key, entry in tables.items()}
    if not any(active.values()):
        return {}
    packages = database.value.get_node('packages')
    pkg = packages.value.get_node('_asql_')
    if pkg is None:
        pkg = packages.package('_asql_', sqlschema='_asql_', sqlprefix=False)
    if pkg.get_attr('sqlschema') != '_asql_' or pkg.get_attr('sqlprefix') is not False:
        raise ValueError('numbering requires the unprefixed _asql_ schema')
    if any(('_asql_', name) in tables for name in ('counter', 'counter_block')):
        raise ValueError('numbering reserves _asql_.counter and _asql_.counter_block')
    header = pkg.table('counter', pkey='codekey')
    for name in ('codekey', 'pkg', 'tbl', 'fld', 'code'):
        header.column(name, dtype='T', notnull=True)
    block = pkg.table('counter_block', pkey='id')
    block.column('id', dtype='serial')
    block.column('counter_codekey', dtype='T', notnull=True).relation(
        '_asql_.counter.codekey', foreign_key=True, onDelete_sql='cascade', relation_name='blocks')
    block.column('period', dtype='T', notnull=True)
    block.column('occupied', dtype='B', notnull=True)
    for name in ('block_start', 'block_end', 'order_first', 'order_last'):
        block.column(name, dtype='L', notnull=True if name.startswith('block_') else None)
    block.index(columns='counter_codekey,period,block_start', unique=True)
    return active


def validate_columns(owner, declarations):
    # sysFields can supply an order timestamp, so wait for local expansion.
    for attrs in declarations:
        field = attrs['field']
        column = owner.node(field)
        if (column is None or column.node_tag != 'column'
                or column.get_attr('dtype') not in (None, 'T', 'A', 'C')
                or column.get_attr('encrypted') or column.get_attr('sql_generatedExpression')
                or column.get_attr('sql_pg_generatedExpression')):
            raise ValueError(f'{owner.key}.{field}: numbering requires a physical unencrypted text column')
        rule = parameters(attrs)
        if rule.get('method') and rule['method'] != 'counter_' + field:
            raise ValueError(f'Expected numbering method counter_{field}')
        if not rule.get('method'):
            validate(rule)
        for key in ('date_field', 'order_field', 'code_field'):
            if not rule.get(key):
                continue
            node = owner.node(rule[key])
            if node is None or node.node_tag != 'column':
                raise ValueError(f'{owner.key}: unknown {key}')
            if key != 'code_field' and node.get_attr('dtype') not in ('D', 'DH', 'DHZ'):
                raise ValueError(f'{owner.key}: {key} requires a date or timestamp')


def parameters(attrs):
    rule = dict(attrs.get('parameters') or {})
    for name, value in attrs.items():
        if name in ('field', 'enabled', 'parameters') or value is None:
            continue
        if name in rule and rule[name] != value:
            raise ValueError(f'Conflicting numbering parameter: {name}')
        rule[name] = value
    return rule


def validate(rule):
    allowed = {'code', 'code_field', 'format', 'date_field', 'order_field', 'starting_value',
               'period', 'recycle', 'date_tolerant', 'assignIfDraft', 'releaseOnDraft', 'showOnLoad'}
    unknown = set(rule) - allowed
    if unknown:
        raise ValueError(f'Unsupported numbering parameters: {sorted(unknown)}')
    for name in ('date_field', 'order_field', 'code_field'):
        if name in rule and (not isinstance(rule[name], str) or not rule[name].strip()):
            raise ValueError(f'Invalid numbering {name}')
    if rule.get('code_field') and 'code' in rule:
        raise ValueError('Use code or code_field')
    for flag in ('recycle', 'date_tolerant', 'assignIfDraft', 'releaseOnDraft', 'showOnLoad'):
        if type(rule.get(flag, False)) is not bool:
            raise ValueError(f'{flag} must be boolean')
    start = rule.get('starting_value', 0)
    fmt = rule.get('format') or ''
    match = re.search(r'\$(N+)$', fmt) if isinstance(fmt, str) else None
    if not match or match.end() != len(fmt) or type(start) is not int or not 0 <= start < 2**63 or len(str(start)) > len(match[1]):
        raise ValueError('Expected a final $N sequence and a valid starting_value')
    prefix = fmt[:match.start()]
    tokens = re.findall(r'\$(YYYY|YY|MM|DD|K)', prefix)
    if '$' in re.sub(r'\$(YYYY|YY|MM|DD|K)', '', prefix):
        raise ValueError('Unknown numbering token')
    parts = ['YY' if t == 'YYYY' else t for t in tokens if t != 'K']
    period = ''.join(t for t in ('YY', 'MM', 'DD') if t in parts)
    if len(set(parts)) != len(parts) or period not in ('', 'YY', 'YYMM', 'YYMMDD'):
        raise ValueError('Invalid numbering period')
    if rule.get('period') and rule['period'].replace('YYYY', 'YY') != period:
        raise ValueError('period conflicts with format')
    if period and not rule.get('date_field'):
        raise ValueError('A periodic format requires date_field')
    if rule.get('recycle') and not order_field(rule):
        raise ValueError('recycle requires an order_field or an ordered date_field')
    return prefix, len(match[1]), period


def order_field(rule):
    return rule.get('order_field') or (None if rule.get('date_tolerant') else rule.get('date_field'))


def rules(table):
    return {opt.attributes['field']: parameters(opt.attributes) for opt in table.model.options.values()
            if opt.tag == 'numbering' and opt.attributes.get('enabled', True)}


def _order(value):
    if isinstance(value, datetime):
        if value.tzinfo:
            value = value.astimezone(timezone.utc)
        return ((value.toordinal() * 86400 + value.hour * 3600 + value.minute * 60
                 + value.second) * 1000000 + value.microsecond)
    if isinstance(value, date):
        return value.toordinal()
    raise ValueError('Numbering requires a date or timestamp for ordering')


@dataclass(frozen=True)
class Series:
    key: str
    code: str
    period: str
    prefix: str
    width: int
    order: int | None
    rule: dict
    partition: str | None
    tenant: object

    def format(self, number):
        if type(number) is not int or number < 1 or len(str(number)) > self.width or number >= 2**63:
            raise ValueError('Number outside numbering capacity')
        return self.prefix + str(number).zfill(self.width)

    def parse(self, value):
        if isinstance(value, str) and value.startswith(self.prefix):
            digits = value[len(self.prefix):]
            if len(digits) == self.width and digits.isascii() and digits.isdigit():
                number = int(digits)
                if self.format(number) == value:
                    return number
        raise ValueError('Number does not match the format, code or period of this series')


def resolved_rule(table, field, record):
    if table.db.adapter.dialect != 'postgres':
        raise UnsupportedFeatureError('numbering requires PostgreSQL')
    rule = rules(table).get(field)
    if rule is None:
        raise ValueError(f'Undeclared numbering field: {field}')
    method = rule.pop('method', None)
    if method:
        if method != 'counter_' + field:
            raise ValueError(f'Expected numbering method counter_{field}')
        dynamic = getattr(table, method)(record=dict(record))
        if not isinstance(dynamic, Mapping):
            raise ValueError('A numbering method must return a rule')
        rule.update(dynamic)
    return rule


def series(table, field, record, rule=None, *, needs_order=True):
    if rule is None:
        rule = resolved_rule(table, field, record)
    template, width, period = validate(rule)
    code = record.get(rule['code_field']) if rule.get('code_field') else rule.get('code', '')
    if not isinstance(code, str) or (rule.get('code_field') and not code.strip()):
        raise ValueError('Missing numbering code')
    code = code.rstrip()
    replacements = {'K': code}
    if rule.get('date_field'):
        value = record.get(rule['date_field'])
        if not isinstance(value, date):
            raise ValueError(f"Missing date_field {rule['date_field']}")
        replacements.update(YYYY=f'{value.year:04}', YY=f'{value.year % 100:02}',
                            MM=f'{value.month:02}', DD=f'{value.day:02}')
        period = ''.join(replacements[k] for k in ('YYYY', 'MM', 'DD') if k[:2] in period)
    prefix = re.sub(r'\$(YYYY|YY|MM|DD|K)', lambda m: replacements[m[1]], template)
    order = order_field(rule)
    partition = next((name[10:] for name in table.model.attributes if name.startswith('partition_')
                      and name[10:] in table.model.columns), None)
    tenant = record.get(partition) if partition else None
    if partition and tenant is None:
        path = table.model.attributes['partition_' + partition]
        tenant = table.db.environment_snapshot().get('current_' + path)
        if tenant is None:
            raise ValueError(f'Missing numbering partition {partition}')
    if isinstance(tenant, str):
        tenant = tenant.rstrip()
    key = json.dumps([table.model.sqlschema, table.fullname, field, code, tenant], default=str)
    bound = _order(record.get(order)) if order and needs_order else None
    return Series(key, code, period, prefix, width, bound, rule, partition, tenant)


@dataclass(frozen=True)
class Block:
    start: int
    end: int
    occupied: bool
    first: int | None
    last: int | None


class NumberBlocks:
    """Inclusive ranges of consecutive numbers with their boundary order keys."""

    def __init__(self, spec, rows=()):
        self.spec = spec
        self.floor = spec.rule.get('starting_value', 0)
        self.runs = [Block(*row) for row in rows if row[2]]
        self.original = {row[0]: Block(*row) for row in rows}

    @property
    def last(self):
        return self.runs[-1].end if self.runs else self.floor

    def blocks(self):
        pos, lower = self.floor + 1, None
        for run in self.runs:
            if pos < run.start:
                yield Block(pos, run.start - 1, False, lower, run.first)
            yield run
            pos, lower = run.end + 1, run.last

    def next(self):
        if self.spec.rule.get('recycle'):
            for block in self.blocks():
                if not block.occupied and self.fits(block.first, block.last):
                    return block.start
        return self.last + 1

    def fits(self, lower, upper):
        order = self.spec.order
        return order is None or ((lower is None or lower <= order) and (upper is None or order <= upper))

    def claim(self, number):
        if number <= self.floor:
            raise ValueError('Number below starting_value')
        i = next((i for i, b in enumerate(self.runs) if b.end >= number), len(self.runs))
        prev = self.runs[i - 1] if i else None
        following = self.runs[i] if i < len(self.runs) else None
        if following and following.start <= number:
            raise ValueError('Number already occupied')
        if not self.fits(prev and prev.last, following and following.first):
            raise ValueError('Incompatible numbering order')
        key = self.spec.order
        left = prev is not None and prev.end + 1 == number
        right = following is not None and following.start - 1 == number
        self.runs[i - left:i + right] = [Block(
            prev.start if left else number, following.end if right else number, True,
            prev.first if left else key, following.last if right else key)]

    def preserve_issued(self):
        """Union rebuilt runs with historical allocations, including deleted rows.

        Prefer the live order key at a shared boundary. Never enumerate a
        numeric range: a historical allocation can span millions of codes.
        """
        issued = [block for block in self.original.values() if block.occupied]
        merged = []
        for block in sorted(self.runs + issued, key=lambda b: b.start):
            if not merged or block.start > merged[-1].end:
                merged.append(block)
            elif block.end > merged[-1].end:
                first = merged[-1]
                merged[-1] = Block(first.start, block.end, True, first.first, block.last)
        live_ends = {run.end: run.last for run in self.runs}
        self.runs = [Block(run.start, run.end, True, run.first, live_ends.get(run.end, run.last))
                     for run in merged]

    def release(self, number, neighbour):
        for i, run in enumerate(self.runs):
            if run.start <= number <= run.end:
                remaining = []
                if run.start < number:
                    last = run.first if run.start == number - 1 else neighbour(number - 1)
                    remaining.append(Block(run.start, number - 1, True, run.first, last))
                if number < run.end:
                    first = run.last if run.end == number + 1 else neighbour(number + 1)
                    remaining.append(Block(number + 1, run.end, True, first, run.last))
                self.runs[i:i + 1] = remaining
                return
        raise ValueError('Numbering state is inconsistent, realign the series')


def _read(db, sql, args):
    cursor = db.execute(sql, args)
    try:
        return cursor.fetchall()
    finally:
        cursor.close()


def _lock(table, field, spec):
    pkg, name = table.fullname.split('.')
    db = table.db
    db.execute('''INSERT INTO _asql_.counter (codekey, pkg, tbl, fld, code)
                  VALUES (:key, :pkg, :tbl, :fld, :code) ON CONFLICT (codekey) DO NOTHING''',
               dict(key=spec.key, pkg=pkg, tbl=name, fld=field, code=spec.code)).close()
    _read(db, 'SELECT codekey FROM _asql_.counter WHERE codekey=:key FOR UPDATE', dict(key=spec.key))


_WHERE = 'counter_codekey=:key AND period=:period'


def _load(table, field, spec, *, rebuild=False, removed=None):
    rows = _read(table.db, 'SELECT block_start, block_end, occupied, order_first, order_last '
                 f'FROM _asql_.counter_block WHERE {_WHERE} ORDER BY block_start',
                 dict(key=spec.key, period=spec.period))
    state = NumberBlocks(spec, rows)
    if rows and not rebuild:
        return state
    # Bootstrap a pre-existing period without silently accepting foreign codes.
    state.runs.clear()
    numbers = []
    where = [f'${field} IS NOT NULL']
    params = {}
    if spec.partition:
        where.append(f'${spec.partition}=:series_tenant')
        params['series_tenant'] = spec.tenant
    if rules(table)[field].get('method'):
        columns = None  # application rules may inspect arbitrary columns
    else:
        columns = {field} | {spec.rule.get(k) for k in ('date_field', 'order_field', 'code_field')}
        columns.add(spec.partition)
        columns = ','.join('$' + k for k in sorted(columns - {None}))
        if spec.rule.get('code_field'):
            where.append(f"${spec.rule['code_field']}=:series_code")
            params['series_code'] = spec.code
        if spec.period:
            # Limit first use to the current period, including malformed imported codes.
            pattern = {4: 'YYYY', 6: 'YYYYMM', 8: 'YYYYMMDD'}[len(spec.period)]
            where.append(f"to_char(${spec.rule['date_field']}, '{pattern}')=:series_period")
            params['series_period'] = spec.period
    for row in table._behavior_rows(columns=columns, where=' AND '.join(where), sqlparams=params):
        other = series(table, field, row)
        if (other.key, other.period) == (spec.key, spec.period):
            numbers.append((other.parse(row[field].rstrip()), other))
    if removed is not None:
        # The delete hook runs after the SQL DELETE. Include the removed
        # row when this is the first operation on an imported period.
        numbers.append((spec.parse(removed), spec))
    for number, other in sorted(numbers, key=lambda x: x[0]):
        state.spec = other
        state.claim(number)
    state.spec = spec
    return state


def _release(table, field, state, value):
    spec = state.spec

    def neighbour(number):
        if not order_field(spec.rule):
            return None
        rows = table._behavior_rows(where=f'${field}=:adjacent', sqlparams={'adjacent': spec.format(number)})
        for row in rows:
            other = series(table, field, row)
            if (other.key, other.period) == (spec.key, spec.period):
                return other.order
        # A non-recycling series can contain numbers whose rows have been removed.
        return None

    state.release(spec.parse(value), neighbour)


def _save(table, state):
    spec = state.spec
    args = dict(key=spec.key, period=spec.period)
    new = {b.start: b for b in state.blocks()}
    for start, old in state.original.items():
        if new.get(start) != old:
            if start in new:
                run = new[start]
                table.db.execute(f'''UPDATE _asql_.counter_block SET block_end=:end, occupied=:occupied,
                    order_first=:first, order_last=:last WHERE {_WHERE} AND block_start=:start''',
                    dict(args, start=start, end=run.end, occupied=run.occupied,
                         first=run.first, last=run.last)).close()
            else:
                table.db.execute(f'DELETE FROM _asql_.counter_block WHERE {_WHERE} AND block_start=:start',
                                 dict(args, start=start)).close()
    for start, run in new.items():
        if start not in state.original:
            table.db.execute('''INSERT INTO _asql_.counter_block
                (counter_codekey, period, block_start, block_end, occupied, order_first, order_last)
                VALUES (:key, :period, :start, :end, :occupied, :first, :last)''',
                dict(args, start=start, end=run.end, occupied=run.occupied,
                     first=run.first, last=run.last)).close()


def assign(table, record, old=None):
    fields = sorted(rules(table))
    if not fields:
        return
    current = dict(old or {})
    current.update(record)
    for field in fields:
        before = (old or {}).get(field)
        value = current.get(field)
        previous = series(table, field, old) if before else None
        draft = table.draftField and current.get(table.draftField)
        rule = resolved_rule(table, field, current)
        if draft and not rule.get('assignIfDraft'):
            if before and value not in (None, '', before):
                raise ValueError('Cannot replace the number while returning to draft')
            if before and not old.get(table.draftField) and previous.rule.get('recycle') and rule.get('releaseOnDraft', True):
                release(table, field, previous, before)
                record[field] = current[field] = None
                continue
            if before and value in (None, ''):
                raise ValueError('Cannot release a retained number on draft')
            if not before and value in (None, ''):
                if field in record:
                    record[field] = None
                continue
        spec = series(table, field, current, rule)
        same = previous and (previous.key, previous.period) == (spec.key, spec.period)
        if previous and value == before and not same:
            raise ValueError('Series changed: explicitly clear or replace the number')
        number = spec.parse(value) if value not in (None, '') else None
        if before and value == before and previous.order == spec.order:
            continue
        locks = {s.key: s for s in (previous, spec) if s}
        for key in sorted(locks):
            _lock(table, field, locks[key])
        if previous and not same:
            prior = _load(table, field, previous)
            if previous.rule.get('recycle'):
                _release(table, field, prior, before)
            _save(table, prior)
        state = _load(table, field, spec)
        if same and (previous.rule.get('recycle') or value == before):
            _release(table, field, state, before)
        if number is None:
            number = state.next()
        formatted = spec.format(number)
        state.claim(number)
        _save(table, state)
        record[field] = current[field] = formatted


def release(table, field, spec, value):
    _lock(table, field, spec)
    state = _load(table, field, spec)
    _release(table, field, state, value)
    _save(table, state)


def deleted(table, record):
    for field in sorted(rules(table)):
        if record.get(field):
            spec = series(table, field, record)
            _lock(table, field, spec)
            state = _load(table, field, spec, removed=record[field])
            if spec.rule.get('recycle'):
                _release(table, field, state, record[field])
            _save(table, state)


class NumberingMixin:
    def formatCounterSequence(self, field, record=None, number=None):
        """Format without allocating."""
        return series(self, field, record or {}, needs_order=False).format(number)

    def guessCounter(self, record=None, field=None):
        """Preview only. Another transaction may take this number."""
        spec = series(self, field, record or {})
        state = _load(self, field, spec)
        number = state.next()
        state.claim(number)
        return dict(sequence=spec.format(number), number=number, recycled=number < state.last)

    def lastCounterSequence(self, field, record=None):
        spec = series(self, field, record or {}, needs_order=False)
        state = _load(self, field, spec)
        return dict(number=state.last, date=_date(self, spec, state.runs[-1].last) if state.runs else None)

    def freeCounterSequences(self, field, record=None, limit=500):
        spec = series(self, field, record or {}, needs_order=False)
        if type(limit) is not int or limit < 1:
            raise ValueError('Expected positive limit')
        result = []
        if spec.rule.get('recycle'):
            for block in _load(self, field, spec).blocks():
                if not block.occupied:
                    for n in range(block.start, block.end + 1):
                        result.append(dict(number=n, sequence=spec.format(n),
                                           date_from=_date(self, spec, block.first),
                                           date_to=_date(self, spec, block.last)))
                        if len(result) == limit:
                            return result
        return result

    def realignCounterColumn(self, field, record=None, floor=None):
        """Rebuild the specified series and period after a controlled import."""
        spec = series(self, field, record or {}, needs_order=False)
        with self.db._write_operation():
            _lock(self, field, spec)
            state = _load(self, field, spec, rebuild=True)
            if floor is not None and floor != 0:
                spec.format(floor)
            if not spec.rule.get('recycle'):
                state.preserve_issued()
            if floor and floor > state.last:
                # Preserve the last known order bound when the tail was deleted.
                bound = state.runs[-1].last if state.runs else None
                state.runs.append(Block(state.last + 1, floor, True, bound, bound))
            _save(self, state)
            return state.last


def _date(table, spec, value):
    if value is None:
        return None
    dtype = table.model.columns[order_field(spec.rule)].dtype
    if dtype == 'D':
        return date.fromordinal(value)
    days, micros = divmod(value, 86400000000)
    result = datetime.fromordinal(days) + timedelta(microseconds=micros)
    return result.replace(tzinfo=timezone.utc) if dtype == 'DHZ' else result
