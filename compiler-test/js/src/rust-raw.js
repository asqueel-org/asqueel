/** Native Node entry. The browser build never imports this module. */
import {createRequire} from 'node:module';
import {prepareParameters, preparePostgresParameters} from './sql-parameters.js';
import {withFields} from './query-composition.js';

const require = createRequire(import.meta.url);

function checkedValue(key, value) {
    if (typeof value === 'number' && (!Number.isFinite(value) ||
            (Number.isInteger(value) && !Number.isSafeInteger(value)))) {
        throw new RangeError(`Invalid or unsafe number in ${key}`);
    }
    if (value === undefined || typeof value === 'function' || typeof value === 'symbol' ||
        (value && typeof value === 'object' && !Array.isArray(value) &&
            ![Object.prototype, null].includes(Object.getPrototypeOf(value)))) {
        throw new TypeError(`Expected JSON data in ${key}`);
    }
    return value;
}

export function rustRaw(source, dialect) {
    let entry = process.env.ASQUEEL_RAW_ADDON;
    if (!entry) {
        try {
            entry = require.resolve('@asqueel/asqueel-compiler');
        } catch (cause) {
            throw new Error('Rust reads require the optional @asqueel/asqueel-compiler package', {cause});
        }
    }
    const create = require(entry);
    if (typeof create !== 'function') throw new TypeError('Invalid native Asqueel compiler');
    const compile = create(source);
    let nativeCalls = 0;
    return {
        get nativeCalls() { return nativeCalls; },
        compose(query, options, count, environment) {
            const steps = [], ctes = new Map();
            function visit(q) {
                if (ctes.has(q)) return ctes.get(q);
                const src = q.source;
                const opts = q === query ? options : q.options;
                if ('environment' in opts)
                    throw new Error('Declare the composed environment on the session');
                if (!src) steps.push({kind: 'table', table: q.table, options: opts});
                else if (src.operation) steps.push({kind: 'set', op: src.operation,
                    left: visit(src.left), right: visit(src.right)});
                else if (Object.hasOwn(src, 'cte')) {
                    steps.push({kind: 'cte', name: src.name, materialized: src.materialized,
                        parent: visit(src.cte)});
                    ctes.set(q, steps.length - 1);
                } else steps.push({kind: 'derived', parent: visit(src), options: opts});
                return steps.length - 1;
            }
            visit(query);
            return this.compile({operation: count ? 'count' : 'select', steps, environment});
        },
        compile(request) {
            const raw = JSON.parse(compile(JSON.stringify({...request, dialect}, checkedValue)));
            if (raw.error != null) throw new Error(raw.error);
            if (raw.compiler !== 'asqueel-rust-raw/1' || raw.dialect !== dialect)
                throw new Error('Unexpected Rust compiler response');
            nativeCalls++;
            const prepare = dialect === 'postgres' ? preparePostgresParameters : prepareParameters;
            const compiled = prepare(raw.sql, raw.params, request.environment);
            const columns = raw.columns.map(({name, dtype, source, ui}) => ({
                name, dtype, source, name_long: ui.name_long ?? null, name_short: ui.name_short ?? null
            }));
            return withFields(compiled, columns);
        }
    };
}
