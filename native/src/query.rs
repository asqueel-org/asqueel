//! Named entry point for the existing SELECT compiler.
use crate::{CompiledQuery, Error, Kwargs, Table};
use indexmap::IndexMap;
use serde_json::Value;
use std::collections::HashSet;

pub(crate) const INVALID_POLICY_FLAG: &str = "exclude_draft and ignore_partition must be boolean";

pub(crate) const INVALID_DELETION_POLICY: &str =
    "exclude_logical_deleted must be True, False or mark";

#[derive(Clone)]
pub enum QueryArg {
    Bindings(Kwargs<Value>),
    Json(Value),
}

impl From<&str> for QueryArg {
    fn from(value: &str) -> Self {
        Self::Json(value.into())
    }
}
impl From<String> for QueryArg {
    fn from(value: String) -> Self {
        Self::Json(value.into())
    }
}
impl From<Kwargs<Value>> for QueryArg {
    fn from(value: Kwargs<Value>) -> Self {
        Self::Bindings(value)
    }
}
impl From<Value> for QueryArg {
    fn from(value: Value) -> Self {
        Self::Json(value)
    }
}

macro_rules! integer_query_arg {
    ($($ty:ty),+) => { $(
        impl From<$ty> for QueryArg {
            fn from(value: $ty) -> Self { Self::Json(Value::from(value)) }
        }
    )+ };
}
integer_query_arg!(bool, i32, i64, u32, u64, usize);

#[derive(Default)]
pub(crate) struct SelectOptions {
    pub numbered: bool,
    pub distinct: bool,
    pub count: bool,
    pub bag_fields: bool,
    pub add_pkey: bool,
    pub for_update: Option<String>,
    pub offset: Option<u64>,
    pub limit: Option<u64>,
    pub policies: crate::policies::PolicyOptions,
    pub group_by: Option<String>,
    pub having: Option<String>,
    /// True in a scope of a composition: Python sets `projection_paths`.
    pub composition: bool,
}

impl Table {
    fn structured_where(
        &self,
        filters: serde_json::Map<String, Value>,
        params: &mut IndexMap<String, Value>,
    ) -> Result<String, Error> {
        if filters.is_empty() {
            return Err(Error::Query(
                "An empty filter mapping would select every row".into(),
            ));
        }
        let mut clauses = Vec::new();
        for (i, (name, mut value)) in filters.into_iter().enumerate() {
            let invalid = || Error::Query(format!("Expected a physical filter column: {name}"));
            let mut model = &self.model;
            let mut path = name.split('.').peekable();
            let key = loop {
                let segment = path.next().ok_or_else(invalid)?;
                if path.peek().is_none() {
                    break if name.starts_with('@') {
                        segment
                    } else {
                        segment.strip_prefix('$').unwrap_or(segment)
                    };
                }
                let edge = self.relations.lookup(
                    &model.fullname,
                    segment
                        .strip_prefix('@')
                        .filter(|s| crate::symbol(s))
                        .ok_or_else(invalid)?,
                )?;
                if edge.many {
                    return Err(invalid());
                }
                model = self.relation_target(&edge.target.table)?;
            };
            if !crate::symbol(key) || !model.columns.contains_key(key) {
                return Err(invalid());
            }
            let field = if name.starts_with(['$', '@']) {
                name.clone()
            } else {
                format!("${name}")
            };
            if value.is_null() {
                clauses.push(format!("{field} IS NULL"));
                continue;
            }
            if let Some(mode) = model.encryption.get(key) {
                return Err(Error::UnsupportedFeature(format!("Cannot compare encrypted column {name} in mode {mode} without a configured encryptor")));
            }
            if value.as_str().is_some_and(|s| s.starts_with(['$', '@'])) {
                value = Value::Array(vec![value])
            }
            let op = if value.is_array() { "IN" } else { "=" };
            let binding = format!("__filter_{i}");
            clauses.push(format!("{field} {op} :{binding}"));
            if params.insert(binding.clone(), value).is_some() {
                return Err(Error::Query(format!("duplicate parameter {binding}")));
            }
        }
        Ok(clauses.join(" AND "))
    }

    /// Compile the projection, model-aware WHERE, ordering and limit.
    /// sqlparams accepts named scalar bindings, including a nested kw! invocation.
    pub fn query(&self, options: Kwargs<QueryArg>) -> Result<CompiledQuery, Error> {
        self.sql_query(options).compiled()
    }

    /// Return the named SELECT plan before the adapter prepares literal values.
    pub fn plan_query(&self, options: Kwargs<QueryArg>) -> Result<crate::SelectPlan, Error> {
        self.compile_query(options, false)
    }

    pub fn plan_count(&self, options: Kwargs<QueryArg>) -> Result<crate::SelectPlan, Error> {
        self.compile_scope(options, &[], false, None, false, true)
    }

    pub(crate) fn compile_query(
        &self,
        options: Kwargs<QueryArg>,
        numbered: bool,
    ) -> Result<crate::SelectPlan, Error> {
        self.compile_scope(options, &[], numbered, None, false, false)
    }

    /// Compile one scope: a model query, or a query on the rows of `derived`.
    pub(crate) fn compile_scope(
        &self,
        options: Kwargs<QueryArg>,
        dynamic: &[(String, Value)],
        numbered: bool,
        derived: Option<&crate::composition::Derived>,
        composition: bool,
        count: bool,
    ) -> Result<crate::SelectPlan, Error> {
        if derived.is_some()
            && options.iter().any(|(key, _)| {
                matches!(
                    *key,
                    "addPkeyColumn"
                        | "exclude_draft"
                        | "excludeDraft"
                        | "exclude_logical_deleted"
                        | "excludeLogicalDeleted"
                        | "ignore_partition"
                        | "ignorePartition"
                )
            })
        {
            return Err(Error::UnsupportedFeature(
                "Set row policies and pkey options on the base-table query".into(),
            ));
        }
        let mut columns = None;
        let mut group_by = None;
        let mut having = None;
        let mut policies = crate::policies::PolicyOptions::default();
        let mut predicate = None;
        let mut order = None;
        let mut args = SelectOptions {
            numbered,
            count,
            composition,
            ..Default::default()
        };
        let mut params = IndexMap::new();
        let mut seen = HashSet::new();
        let mut keywords = Vec::new();
        // The native API has static keyword names. The JSON bridge owns
        // dynamic names for this scope, including through later rebinds.
        let bindings = dynamic
            .iter()
            .map(|(key, value)| (key.as_str(), QueryArg::Json(value.clone())));
        for (key, value) in options.into_iter().chain(bindings) {
            let key = match key {
                "excludeDraft" => "exclude_draft",
                "excludeLogicalDeleted" => "exclude_logical_deleted",
                "ignorePartition" => "ignore_partition",
                other => other,
            };
            if !seen.insert(key) {
                return Err(Error::Query(format!("duplicate option {key}")));
            }
            match (key, value) {
                ("exclude_draft", QueryArg::Json(Value::Bool(v))) => policies.include_draft = !v,
                ("ignore_partition", QueryArg::Json(Value::Bool(v))) => {
                    policies.ignore_partition = v
                }
                ("exclude_logical_deleted", QueryArg::Json(Value::Bool(v))) => {
                    policies.include_deleted = !v
                }
                ("exclude_logical_deleted", QueryArg::Json(Value::String(v))) if v == "mark" => {
                    policies.mark_deleted = true
                }
                ("exclude_draft" | "ignore_partition", _) => {
                    return Err(Error::InvalidModel(INVALID_POLICY_FLAG.into()))
                }
                ("exclude_logical_deleted", _) => {
                    return Err(Error::InvalidModel(INVALID_DELETION_POLICY.into()))
                }
                ("rowidx", _) => {
                    return Err(Error::UnsupportedFeature(
                        "query option 'rowidx' is not available in this release".into(),
                    ))
                }
                ("columns", QueryArg::Json(Value::String(text))) => columns = Some(text),
                ("columns", QueryArg::Json(Value::Array(items))) => {
                    let values = items
                        .iter()
                        .map(|item| item.as_str().filter(|s| !s.trim().is_empty()))
                        .collect::<Option<Vec<_>>>()
                        .filter(|items| !items.is_empty())
                        .ok_or_else(|| {
                            Error::Query(
                                "columns requires a nonempty sequence of projection strings".into(),
                            )
                        })?;
                    columns = Some(values.join(","));
                }
                ("where", QueryArg::Json(Value::String(text))) => predicate = Some(text),
                ("where", QueryArg::Json(Value::Null))
                | ("sqlparams", QueryArg::Json(Value::Null)) => (),
                ("where", QueryArg::Json(Value::Object(filters))) => {
                    if derived.is_some() {
                        return Err(Error::Query(
                            "Structured filters require a base table, not a projected query".into(),
                        ));
                    }
                    predicate = Some(self.structured_where(filters, &mut params)?);
                }
                ("order_by", QueryArg::Json(Value::String(text))) => order = Some(text),
                ("group_by", QueryArg::Json(Value::String(text))) => group_by = Some(text),
                ("group_by", QueryArg::Json(Value::Null)) => (),
                ("having", QueryArg::Json(Value::String(text))) => having = Some(text),
                ("having", QueryArg::Json(Value::Null)) => (),
                ("limit" | "offset" | "distinct" | "order_by", QueryArg::Json(Value::Null)) => (),
                ("limit" | "offset", QueryArg::Json(Value::Bool(false))) => (),
                ("limit" | "offset", QueryArg::Json(value)) => {
                    let n = value.as_u64().ok_or_else(|| {
                        Error::Query(format!("{key} must be a nonnegative integer"))
                    })?;
                    if key == "limit" {
                        args.limit = Some(n)
                    } else {
                        args.offset = Some(n)
                    }
                }
                ("distinct", QueryArg::Json(Value::Bool(v))) => args.distinct = v,
                ("bagFields", QueryArg::Json(Value::Bool(v))) => args.bag_fields = v,
                ("addPkeyColumn", QueryArg::Json(Value::Bool(v))) => args.add_pkey = v,
                ("for_update", QueryArg::Json(Value::Bool(v))) => {
                    args.for_update = v.then(String::new)
                }
                ("for_update", QueryArg::Json(Value::String(v)))
                    if matches!(v.as_str(), "NOWAIT" | "SKIP LOCKED") =>
                {
                    args.for_update = Some(v)
                }
                ("for_update", _) => {
                    return Err(Error::Query(
                        "for_update must be True, NOWAIT or SKIP LOCKED".into(),
                    ))
                }
                ("distinct", _) => {
                    return Err(Error::Query("distinct must be True, False or None".into()))
                }
                ("bagFields" | "addPkeyColumn", _) => {
                    return Err(Error::Query(format!("{key} must be a boolean")))
                }
                ("sqlparams", QueryArg::Bindings(bindings)) => {
                    for (name, value) in bindings {
                        if params.insert(name.to_owned(), value).is_some() {
                            return Err(Error::Query(format!("duplicate parameter {name}")));
                        }
                    }
                }
                ("sqlparams", QueryArg::Json(Value::Object(map))) => {
                    for (name, value) in map {
                        if params.insert(name.clone(), value).is_some() {
                            return Err(Error::Query(format!("duplicate parameter {name}")));
                        }
                    }
                }
                (name, QueryArg::Json(value))
                    if crate::symbol(name)
                        && !name.starts_with("jc_")
                        && !matches!(
                            name,
                            "where"
                                | "sqlparams"
                                | "order_by"
                                | "group_by"
                                | "having"
                                | "columns"
                                | "aggregateRows"
                                | "_aggregateRows"
                                | "relationDict"
                                | "joinConditions"
                                | "sqlContextName"
                                | "ignoreTableOrderBy"
                                | "subtable"
                                | "_storename"
                                | "storename"
                                | "locale"
                                | "mode"
                                | "checkPermissions"
                                | "aliasPrefix"
                                | "lazy"
                                | "eager"
                                | "virtual_columns"
                                | "ignoreMissing"
                                | "ignoreDuplicate"
                        ) =>
                {
                    if params.insert(name.into(), value).is_some() {
                        return Err(Error::Query(format!("duplicate parameter {name}")));
                    }
                    keywords.push(name);
                }
                _ => {
                    return Err(Error::Query(format!(
                        "unknown option or invalid value for {key}"
                    )))
                }
            }
        }
        let columns = columns.unwrap_or_else(|| "*".into());
        args.policies = policies;
        args.group_by = group_by;
        args.having = having;
        let plan = self.compile_select(
            &columns,
            predicate.as_deref(),
            params,
            order.as_deref(),
            args,
            derived,
        )?;
        for key in keywords {
            if !plan.input_parameters.iter().any(|name| name == key)
                && !crate::sql_parameters::parameter_matches(&plan.sql, self.dialect, None)
                    .any(|m| &plan.sql[m.start + 1..m.end] == key)
            {
                return Err(Error::Query(format!(
                    "unknown option or unused binding {key}"
                )));
            }
        }
        Ok(plan)
    }
}
