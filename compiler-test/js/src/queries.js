import {materialize, CachedSelection, cleanupCachedTables} from './cached-fetch.js';
import {sqlInsert, adaptImportRecord} from './import-runtime.js';
import {CompilerMethods, validateCompilerMethods} from './compiler-methods.js';
import {projectApplication} from './application.js';
import {own, record} from './sql-expressions.js';
import {compileSelect, READ_OPTIONS, SelectCompiler} from './select-compiler.js';
import {compileWrite} from './write-compiler.js';
import {writeRecord} from './write-runtime.js';
import {driverParameters} from './sql-parameters.js';
import {RecordNotFoundError, RecordMultipleRowsError, TransactionStateError, UnsupportedFeatureError} from './query-errors.js';

function checkedEnvironment(environment) {
    record(environment);
    // Match Python's reserved legacy keys, even when their value is empty or false.
    for (const key of Object.keys(environment)) {
        if (['sql_comment', 'sql_details'].includes(key) || /^env_[\p{L}\p{N}_]+_condition_[\p{L}\p{N}_]+$/u.test(key))
            throw new UnsupportedFeatureError(`environment key '${key}' is not available in this release`);
    }
    return environment;
}

const queues = new WeakMap();
function adapterState(adapter) {
    if (!queues.has(adapter)) queues.set(adapter, {tail: Promise.resolve(), transaction: null});
    return queues.get(adapter);
}
function enqueue(state, action) {
    const result = state.tail.then(action);
    state.tail = result.catch(() => {});
    return result;
}
/** Data-only source for worker-side compilation; no user code crosses the worker. */
export function querySource(builder) {
    return builder.toSource();
}
export function modelFromQuerySource(source, Builder) {
    const model = new Builder();
    const visit = (parent, nodes) => {
        for (const node of nodes) {
            if (!own(model.schema, node.tag)) throw new Error('Unknown model element');
            const child = parent[node.tag](node.attributes);
            visit(child, node.children);
        }
    };
    visit(model.root, source);
    return model;
}


export class ModelQueries {
    constructor(builder, adapter = null, scope = null, runtime = {}) {
        const application = projectApplication(builder, builder.constructor, {withModel: true});
        this.model = application.model;
        this.model.toMigration();
        this.dialect = this.model.implementation.split(':')[0];
        if (!['sqlite', 'postgres'].includes(this.dialect)) {
            throw new UnsupportedFeatureError(`Unsupported query dialect: ${this.dialect}`);
        }
        if (adapter?.dialect && adapter.dialect !== this.dialect) {
            throw new Error(`The ${adapter.dialect} adapter cannot execute a ${this.dialect} model`);
        }
        this.tables = application.tables;
        this.adapter = adapter;
        this.scope = scope;
        this.runtime = runtime;
        if (runtime.readCompiler !== undefined) {
            if (typeof runtime.readCompiler !== 'function' || runtime.methods != null)
                throw new TypeError('Expected a compiler factory without application methods');
            this.readCompiler = runtime.readCompiler(this.model.builder.toTytx(), this.dialect);
            if (typeof this.readCompiler?.compile !== 'function') throw new TypeError('Invalid read compiler');
        }
        this.compilerEnvironments = new WeakMap();
        this.defaultEnvironment = {};
        if (!scope) {
            record(runtime);
            for (const key of Object.keys(runtime)) if (!['environment', 'hooks', 'clock', 'uuid', 'methods', 'readCompiler'].includes(key))
                throw new Error(`Unknown runtime option: ${key}`);
            validateCompilerMethods(this.tables, runtime.methods ?? {});
            for (const key of ['clock', 'uuid']) if (runtime[key] != null && typeof runtime[key] !== 'function')
                throw new TypeError(`${key} must be a function`);
            for (const [table, hooks] of Object.entries(record(runtime.hooks ?? {}))) {
                if (!this.tables.has(table)) throw new Error(`Unknown hook table: ${table}`);
                for (const [name, fn] of Object.entries(record(hooks))) {
                    if (!(name.startsWith('trigger_') || ['protect_update', 'protect_delete', 'protect_validate', 'protect_draft', 'newPkeyValue', 'adaptRecord'].includes(name))
                        || typeof fn !== 'function') throw new TypeError(`Invalid hook: ${table}.${name}`);
                }
            }
        }
    }
    get currentTrigger() { return this.scope?.trigger ?? null; }
    get currentUser() { return this.environment().user ?? null; }
    environment() {
        return structuredClone(checkedEnvironment(this.scope?.environment ?? (typeof this.runtime.environment === 'function'
            ? this.runtime.environment() : this.runtime.environment ?? {})));
    }
    resolveTable(name, write) {
        let table = this.tables.get(name);
        if (!table) {
            const matches = [...this.tables.values()].filter(t => t.a.name === name);
            if (matches.length === 1) table = matches[0];
        }
        if (!table) throw new Error(`Unknown or ambiguous table: ${name}`);
        if (write && [...table.options.values()].some(o => o.spec.enabled !== false)) {
            throw new Error(`${name}: application hooks and options are not implemented for SQL-level writes`);
        }
        for (const c of table.columns.values()) {
            if (['X', 'Z', 'P'].includes(c.a.dtype)) throw new Error('Application codecs are not supported by queries');
            if (write && (c.children.some(n => n.tag !== 'relation') ||
                ['default', 'default_from', 'readOnly', 'unmodifiable',
                    'onInserting','onUpdating','onDeleting','onInserted','onUpdated','onDeleted','trigger_table']
                    .some(k => c.a[k] != null && c.a[k] !== false))) throw new Error(`${name}: write behavior not implemented at the SQL level`);
        }
        if (write && [...table.columns.values()].some(c => c.children.some(n =>
            ['onDelete', 'onUpdate'].some(k => n.a[k] != null) || Object.keys(n.a).some(k => k.startsWith('x_app_'))))) throw new Error('Relation hooks not implemented at the SQL level');
        return table;
    }
    // The environment of one compilation and the compiler methods that read it.
    compilerScope(requested) {
        const environment = checkedEnvironment(requested ?? this.scope?.environment ??
            (typeof this.runtime.environment === 'function' ? this.runtime.environment() : this.runtime.environment) ?? this.defaultEnvironment);
        if (!this.compilerEnvironments.has(environment)) this.compilerEnvironments.set(environment, new Map());
        const copy = structuredClone(environment);
        const methods = new CompilerMethods(this.tables, this.runtime.methods ?? {},
            structuredClone(copy), this.compilerEnvironments.get(environment));
        return {environment: copy, methods};
    }
    compile(request) {
        record(request);
        const {environment, methods} = this.compilerScope(request.environment);
        request = {...request, environment};
        const read = ['select', 'count'].includes(request.operation);
        if (!read && !['insert', 'update', 'delete'].includes(request.operation)) throw new Error('Unsupported query operation');
        const allowed = read ? ['operation', 'table', ...READ_OPTIONS, 'environment']
            : ['operation', 'table', 'values', 'pkey', 'old_record', 'ignore_partition', 'environment'];
        for (const name of Object.keys(request)) if (!allowed.includes(name)) throw new Error(`Unsupported query option: ${name}`);
        if (!read && this.dialect === 'postgres') throw new UnsupportedFeatureError('PostgreSQL queries are read-only');
        const table = this.resolveTable(request.table, !read);
        if (!read) return compileWrite(table, request.operation, request.values, {...request, methods});
        if (this.readCompiler) return this.readCompiler.compile(request);
        return compileSelect(this.tables, table, request, methods, this.dialect);
    }
    /** Compile a query on a query or a set operation. */
    composeSelect(query, options, count = false) {
        if (this.readCompiler) {
            return this.readCompiler.compose(query, options, count, this.environment());
        }
        if (this.dialect === 'postgres') throw new UnsupportedFeatureError('Composed reads are not supported by the PostgreSQL reader');
        const {environment, methods} = this.compilerScope();
        return new SelectCompiler(this.tables, environment, methods).composeSelect(query, options, {count});
    }
    async execute(request) {
        const compiled = this.compile(request);
        return this._executeCompiled(compiled, !['select', 'count'].includes(request.operation));
    }
    async _executeCompiled(compiled, write = false) {
        if (!this.adapter) throw new Error('No adapter bound');
        const state = adapterState(this.adapter);
        const params = this.dialect === 'postgres' ? compiled.params : driverParameters(compiled);
        if (this.scope) {
            return this._inScope(() => this.adapter.query(compiled.sql, params));
        }
        if (state.transaction) throw new TransactionStateError('Use the tx context for operations during a transaction');
        return enqueue(state, async () => {
            if (!write) return this.adapter.query(compiled.sql, params);
            await this.adapter.execute('BEGIN IMMEDIATE');
            try {
                const rows = await this.adapter.query(compiled.sql, params);
                await this.adapter.execute('COMMIT');
                return rows;
            } catch (error) { await this.adapter.execute('ROLLBACK'); throw error; }
        });
    }
    _inScope(action) {
        const root = this.scope.root ?? this.scope;
        if (!this.scope.active || !root.active) return Promise.reject(new TransactionStateError('The transaction has ended'));
        return enqueue(this.scope, async () => {
            if (root.error) throw root.error;
            try { return await action(); }
            catch (error) { root.error = error; throw error; }
        });
    }
    async _writeRecord(name, operation, values, options = {}) {
        if (this.dialect === 'postgres') throw new UnsupportedFeatureError('PostgreSQL queries are read-only');
        record(options);
        for (const key of Object.keys(options)) if (!['pkey', 'old_record', 'ignore_partition', 'environment'].includes(key))
            throw new Error(`Unsupported write option: ${key}`);
        if (!this.scope) return this.transaction(tx => tx._writeRecord(name, operation, values, options));
        return this._inScope(async () => {
            const child = {active: true, tail: Promise.resolve(), root: this.scope.root ?? this.scope,
                environment: structuredClone(options.environment ?? this.environment()), trigger: this.scope.trigger};
            const db = new ModelQueries(this.model, this.adapter, child, this.runtime);
            try {
                const result = await writeRecord(db, db.resolveTable(name, false), operation, values, options);
                child.active = false;
                await child.tail;
                if (child.root.error) throw child.root.error;
                return result;
            } finally { child.active = false; await child.tail; }
        });
    }
    async _sqlInsert(name, source, options = {}) {
        if (this.dialect === 'postgres') throw new UnsupportedFeatureError('PostgreSQL queries are read-only');
        if (!this.scope) return this.transaction(tx => tx._sqlInsert(name, source, options));
        return this._inScope(async () => {
            const child = {active: true, tail: Promise.resolve(), root: this.scope.root ?? this.scope,
                environment: this.environment(), trigger: this.scope.trigger};
            const db = new ModelQueries(this.model, this.adapter, child, this.runtime);
            try {
                const result = await sqlInsert(db, db.resolveTable(name, false), source, options);
                await child.tail;
                if (child.root.error) throw child.root.error;
                return result;
            } finally {child.active = false; await child.tail;}
        });
    }
    async transaction(callback) {
        if (typeof callback !== 'function') throw new TypeError('transaction requires a function');
        if (!this.adapter) throw new Error('No adapter bound');
        const state = adapterState(this.adapter);
        if (this.scope || state.transaction) throw new TransactionStateError('Nested transactions are not supported');
        return enqueue(state, async () => {
            const scope = {active: true, tail: Promise.resolve(), environment: this.environment()};
            const tx = new ModelQueries(this.model, this.adapter, scope, this.runtime);
            await this.adapter.execute(this.dialect === 'postgres' ? 'BEGIN READ ONLY' : 'BEGIN IMMEDIATE');
            state.transaction = scope;
            try {
                const result = await callback(tx);
                scope.active = false;
                await scope.tail;
                if (scope.error) throw scope.error;
                await this.adapter.execute('COMMIT');
                return result;
            } catch (error) {
                scope.active = false;
                await scope.tail;
                await this.adapter.execute('ROLLBACK');
                throw error;
            } finally { scope.active = false; state.transaction = null; }
        });
    }
    cleanupCachedTables(owner, cacheAdapter) {return cleanupCachedTables(cacheAdapter,owner);}
    table(name) {
        this.resolveTable(name, false);
        const query = (options = {}) => new SqliteQuery(this, name, options);
        return {
            cached: (key, cacheAdapter) => new CachedSelection(cacheAdapter,name,key),
            sql_insert: (source, options) => this._sqlInsert(name, source, options),
            adaptRecord: values => adaptImportRecord(this, this.resolveTable(name, false), values),
            insert: (values, options) => this._writeRecord(name, 'insert', values, options),
            update: (values, options) => this._writeRecord(name, 'update', values, options),
            delete: (values, options) => this._writeRecord(name, 'delete', values, options),
            query,
        };
    }
}

/**
 * The rows of one table query, of a query on a query or of a set operation.
 * JavaScript has no operator overloading: union, unionAll, intersect and except
 * are the Python operators +, |, & and -.
 */
class SqliteQuery {
    constructor(db, table, options = {}, source = null) {
        if (typeof options === 'string') options = {columns: options};
        this.db = db; this.table = table; this.options = structuredClone(options); this.source = source;
        this.compiledQuery = source ? null : db.compile(this.request());
    }
    request(extra = {}, count = false) {
        const operation = count && this.db.readCompiler ? 'count' : 'select';
        return structuredClone({...this.options, ...extra, operation, table: this.table});
    }
    /** The compiled query, built on first access for a composed query. */
    get compiled() {
        this.compiledQuery ??= this.compile();
        return this.compiledQuery;
    }
    /** Ordered result descriptors, available without executing the SELECT. */
    get columns() { return this.compiled.resultColumns.map(field => ({...field})); }
    compile(extra = {}, count = false) {
        if (!this.source) return this.db.compile(this.request(extra, count));
        return this.db.composeSelect(this, {...this.options, ...extra}, count);
    }
    rows(extra = {}, count = false) {
        // A live environment can change partition and policy clauses between calls.
        if (this.db.readCompiler && !this.db.scope && this.db.runtime.environment == null &&
            !count && !Object.keys(extra).length) return this.db._executeCompiled(this.compiled);
        if (!this.source) return this.db.execute(this.request(extra, count));
        return this.db._executeCompiled(this.compile(extra, count));
    }
    /** Select from the exposed rows of this query. */
    query(options = {}) { return new SqliteQuery(this.db, this.table, options, this); }
    cte(name, {materialized = null} = {}) {
        if (!this.db.readCompiler) throw new UnsupportedFeatureError('CTE requires a native compiler');
        return new SqliteQuery(this.db, this.table, {}, {cte: this, name, materialized});
    }
    combine(other, operation) {
        if (!(other instanceof SqliteQuery)) throw new TypeError('A set operation requires a query');
        if (this.db !== other.db) throw new Error('Set operations require queries on the same session');
        return new SqliteQuery(this.db, this.table, {}, {operation, left: this, right: other});
    }
    union(other) { return this.combine(other, 'UNION'); }
    unionAll(other) { return this.combine(other, 'UNION ALL'); }
    intersect(other) { return this.combine(other, 'INTERSECT'); }
    except(other) { return this.combine(other, 'EXCEPT'); }
    fetch(options = {}) {
        const {destinationName, cacheAdapter} = options;
        if (Object.keys(options).some(k=>!['destinationName','cacheAdapter'].includes(k))) throw new Error('Unknown fetch option');
        if (destinationName===undefined) return this.rows();
        return materialize(cacheAdapter, this.table, this.compiled, destinationName);
    }
    async fetchRecord(ignoreMissing = false) {
        const rows = await this.rows(this.options.order_by ? {limit: 1} : {});
        if (!rows.length) { if (ignoreMissing) return null; throw new RecordNotFoundError(); }
        if (rows.length > 1) throw new RecordMultipleRowsError();
        return rows[0];
    }
    async count() {
        const rows = await this.rows({}, true);
        return rows.length === 1 && own(rows[0], 'gnr_row_count') ? Number(rows[0].gnr_row_count) : rows.length;
    }
    async exists() { return (await this.rows({limit: 1})).length > 0; }
}
