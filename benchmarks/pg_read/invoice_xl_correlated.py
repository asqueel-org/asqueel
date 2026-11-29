"""Two-level correlated reads against Invoice XL and set-wise independent oracles."""

from datetime import date
import re

from invoice_xl_cases import CUSTOMER, INVOICE, LINE

FAMILIES = ("corr_exists", "corr_not", "corr_top", "corr_combined", "corr_amount")
CASES = tuple(f"{family}_{scope}" for family in FAMILIES for scope in ("nt", "all"))
SINCE = date(2025, 1, 1)
MIN_QTY = 48
REGION = "NT"
BILL_ORDER = "$date DESC NULLS LAST,$id DESC"
LINE_ORDER = "$quantity DESC NULLS LAST,$id DESC"


def add_formulas(recipe):
    """Merge extra virtual columns with the real package declarations in memory."""
    package = recipe.source.get_node("db.packages.invc")
    customer = package.table("customer", pkey="id")
    invoice = package.table("invoice", pkey="id")
    immediate = dict(table="invc.invoice_row", where="$invoice_id=#THIS.id")
    heavy = dict(immediate, where="$invoice_id=#THIS.id AND $quantity>=:min_qty")
    invoice.formulaColumn("xl_has_heavy", exists=heavy, dtype="B")
    invoice.formulaColumn("xl_no_heavy", sql_formula="NOT #heavy", exists_heavy=heavy, dtype="B")
    invoices = dict(table="invc.invoice", where="$customer_id=#THIS.id")
    for name, predicate in (("hit", "$xl_has_heavy"), ("gap", "$xl_no_heavy")):
        eligible = dict(invoices, where=f"$customer_id=#THIS.id AND $date>=:since AND {predicate}")
        customer.formulaColumn(f"xl_any_{name}", exists=eligible, dtype="B")
        customer.formulaColumn(
            f"xl_none_{name}", sql_formula="NOT #invoice", exists_invoice=eligible, dtype="B"
        )
    top_invoice = dict(invoices, order_by=BILL_ORDER, limit=1)
    customer.formulaColumn("xl_invoice_id", select=dict(top_invoice, columns="$id"), dtype="A")
    for name, column, dtype in (("line_id", "$id", "A"), ("quantity", "$quantity", "I")):
        invoice.formulaColumn(
            f"xl_best_{name}",
            select=dict(heavy, columns=column, order_by=LINE_ORDER, limit=1),
            dtype=dtype,
        )
        customer.formulaColumn(
            f"xl_picked_{name}", select=dict(top_invoice, columns=f"$xl_best_{name}"), dtype=dtype
        )
    invoice.formulaColumn(
        "xl_line_sum", select=dict(immediate, columns="sum($tot_price)"), dtype="N"
    )
    invoice.formulaColumn("xl_line_n", select=dict(immediate, columns="count(*)"), dtype="L")
    customer.formulaColumn(
        "xl_invoice_means",
        select=dict(invoices, columns="sum($xl_line_sum / NULLIF($xl_line_n,0))"),
        dtype="N",
    )
    return recipe


def build(db, case, baseline):
    family, scope = case.rsplit("_", 1)
    params = {}
    where = []
    if scope == "nt":
        where.append("$state=:region")
        params["region"] = REGION
    if family in ("corr_exists", "corr_not", "corr_combined"):
        params.update(min_qty=MIN_QTY, since=SINCE)
    if family == "corr_exists":
        fields = "$xl_any_hit AS has_qualifying"
    elif family == "corr_not":
        fields = "$xl_any_gap AS has_invoice_without,$xl_none_hit AS none_qualifying,$xl_none_gap AS all_invoices_qualify"
    elif family == "corr_amount":
        fields = "$xl_invoice_means AS sum_invoice_means"
    else:
        params["min_qty"] = MIN_QTY
        fields = "$xl_invoice_id AS invoice_id,$xl_picked_line_id AS line_id,$xl_picked_quantity AS quantity"
        if family == "corr_combined":
            where.extend(["$xl_any_hit", "$xl_none_gap"])
    return db.table("invc.customer").query(
        "$id," + fields,
        where=" AND ".join(where) or None,
        sqlparams=params,
        excludeDraft=False,
        order_by="$id",
    )


# Each oracle computes the intermediate tables over whole sets. The top-1 SELECT
# checks IDs separately from quantity, so equal amounts/quantities cannot hide a wrong row.
FLAGS = f"""per_invoice AS (
    SELECT i.customer_id,i.id,count(r.id)>0 AS hit FROM {INVOICE} i
    LEFT JOIN {LINE} r ON r.invoice_id=i.id AND r.quantity>=%(min_qty)s
    WHERE i.date>=%(since)s GROUP BY i.customer_id,i.id),
    flags AS (SELECT customer_id,bool_or(hit) AS any_hit,bool_or(NOT hit) AS any_gap
              FROM per_invoice GROUP BY customer_id)"""
WINNERS = f"""latest AS (SELECT DISTINCT ON (customer_id) customer_id,id FROM {INVOICE}
    ORDER BY customer_id,date DESC NULLS LAST,id DESC),
    best AS (SELECT DISTINCT ON (invoice_id) invoice_id,id,quantity FROM {LINE}
       WHERE quantity>=%(min_qty)s ORDER BY invoice_id,quantity DESC NULLS LAST,id DESC)"""


def oracle(case):
    family, scope = case.rsplit("_", 1)
    ctes = []
    joins = []
    conditions = ["c.__del_ts IS NULL"]
    params = dict(min_qty=MIN_QTY, since=SINCE, region=REGION)
    if scope == "nt":
        conditions.append("c.state=%(region)s")
    if family in ("corr_exists", "corr_not", "corr_combined"):
        ctes.append(FLAGS)
        joins.append("LEFT JOIN flags f ON f.customer_id=c.id")
    if family == "corr_exists":
        projection = "COALESCE(f.any_hit,false) AS has_qualifying"
    elif family == "corr_not":
        projection = (
            "COALESCE(f.any_gap,false) AS has_invoice_without, NOT COALESCE(f.any_hit,false) AS none_qualifying,"
            " NOT COALESCE(f.any_gap,false) AS all_invoices_qualify"
        )
    elif family == "corr_amount":
        ctes.append(f"""means AS (SELECT i.customer_id,i.id,sum(r.tot_price)/NULLIF(count(r.id),0) AS mean
           FROM {INVOICE} i LEFT JOIN {LINE} r ON r.invoice_id=i.id GROUP BY i.customer_id,i.id),
           amounts AS (SELECT customer_id,sum(mean) AS value FROM means GROUP BY customer_id)""")
        joins.append("LEFT JOIN amounts a ON a.customer_id=c.id")
        projection = "a.value AS sum_invoice_means"
    else:
        ctes.append(WINNERS)
        joins.extend(
            ["LEFT JOIN latest i ON i.customer_id=c.id", "LEFT JOIN best r ON r.invoice_id=i.id"]
        )
        projection = "i.id AS invoice_id,r.id AS line_id,r.quantity AS quantity"
        if family == "corr_combined":
            conditions.extend(["COALESCE(f.any_hit,false)", "NOT COALESCE(f.any_gap,false)"])
    return (
        f"WITH {', '.join(ctes)} SELECT c.id,{projection} FROM {CUSTOMER} c {' '.join(joins)} "
        f"WHERE {' AND '.join(conditions)} ORDER BY c.id",
        params,
    )


def diagnostic(server):
    query = f"""WITH ranked_i AS (
        SELECT i.*,row_number() OVER(PARTITION BY customer_id ORDER BY date DESC NULLS LAST,id DESC) AS choice,
          rank() OVER(PARTITION BY customer_id ORDER BY date DESC NULLS LAST) AS date_rank FROM {INVOICE} i),
      latest AS (SELECT customer_id,max(id) FILTER(WHERE choice=1) AS id,count(*) AS on_last_date
                 FROM ranked_i WHERE date_rank=1 GROUP BY customer_id),
      ranked_r AS (SELECT invoice_id,rank() OVER(PARTITION BY invoice_id ORDER BY quantity DESC NULLS LAST) AS qty_rank
                   FROM {LINE} WHERE quantity>=%(min_qty)s),
      ties AS (SELECT invoice_id,count(*) AS on_largest_qty FROM ranked_r WHERE qty_rank=1 GROUP BY invoice_id),
      {FLAGS}
      SELECT count(*) AS customers,count(*) FILTER(WHERE l.id IS NULL) AS no_invoice_ever,
        count(*) FILTER(WHERE f.customer_id IS NULL) AS no_invoice_in_period,
        count(*) FILTER(WHERE l.id IS NOT NULL AND t.invoice_id IS NULL) AS chosen_invoice_without_qualifying_line,
        count(*) FILTER(WHERE l.on_last_date>1) AS tie_on_latest_date,
        count(*) FILTER(WHERE t.on_largest_qty>1) AS tie_on_winning_quantity,
        count(*) FILTER(WHERE COALESCE(f.any_hit,false)) AS any_hit_true,
        count(*) FILTER(WHERE COALESCE(f.any_gap,false)) AS any_gap_true,
        count(*) FILTER(WHERE f.any_hit AND NOT f.any_gap) AS nonempty_all_qualify
      FROM {CUSTOMER} c LEFT JOIN latest l ON l.customer_id=c.id LEFT JOIN ties t ON t.invoice_id=l.id
      LEFT JOIN flags f ON f.customer_id=c.id WHERE c.__del_ts IS NULL"""
    result = {}
    for cohort, condition in (("all", ""), ("nt", " AND c.state=%(region)s")):
        with server.execute(
            query + condition, dict(min_qty=MIN_QTY, since=SINCE, region=REGION)
        ) as cursor:
            result[cohort] = dict(zip((c.name for c in cursor.description), cursor.fetchone()))
    result["invoices_without_any_physical_line"] = server.execute(
        f"SELECT count(*) FROM {INVOICE} i WHERE NOT EXISTS(SELECT FROM {LINE} r WHERE r.invoice_id=i.id)"
    ).fetchone()[0]
    return result


# This validator inspects the SQL generated by *each* checkout. It is specific
# to the benchmark grammar, not a SQL parser used by Asqueel.
_LEX = re.compile(r""""(?:[^"]|"")*"|'(?:[^']|'')*'|[()]|\bSELECT\b""", re.I)
_FROM = re.compile(r'\bFROM\s+"invc"\."invc_(customer|invoice|invoice_row)"\s+AS\s+"(\w+)"', re.I)


def sql_shape(sql, case):
    opened = [0]
    scopes = []
    for token in _LEX.finditer(sql):
        word = token[0].upper()
        if word == "(":
            opened.append(token.start())
        elif word == ")":
            left = opened.pop()
            for scope in reversed(scopes):
                if scope["left"] == left and "end" not in scope:
                    scope["end"] = token.start()
                    break
        elif word == "SELECT":
            scopes.append(dict(left=opened[-1], start=token.start()))
    assert len(opened) == 1
    scopes[0]["end"] = len(sql)
    for scope in scopes:
        scope["parent"] = next(
            (p for p in reversed(scopes) if p["start"] < scope["start"] < p["end"]), None
        )
    report = []
    for scope in scopes:
        start, end = scope["start"], scope["end"]
        own = list(sql[start:end])
        for sub in scopes:
            if sub["parent"] is scope:
                a, b = sub["start"] - start, sub["end"] - start
                own[a:b] = " " * (b - a)
        text = "".join(own)
        match = _FROM.search(text)
        assert match, (case, text)
        tab, alias = match.groups()
        scope["table"], scope["alias"] = tab, alias
        prefix = sql[:start]
        kind = (
            "not_exists"
            if re.search(r"\bNOT\s*(?:\(\s*)*EXISTS\s*(?:\(\s*)*$", prefix, re.I)
            else "exists"
            if re.search(r"\bEXISTS\s*(?:\(\s*)*$", prefix, re.I)
            else "lateral"
            if re.search(r"\bLATERAL\s*(?:\(\s*)*$", prefix, re.I)
            else "scalar"
        )
        node = dict(table=tab, alias=alias, kind=kind)
        parent = scope["parent"]
        if parent is None:
            assert tab == "customer"
        else:
            expect_parent, key = {
                "invoice": ("customer", "customer_id"),
                "invoice_row": ("invoice", "invoice_id"),
            }[tab]
            assert parent["table"] == expect_parent, (case, tab, parent["table"])
            equality = rf'"{alias}"\."{key}"\s*=\s*"{parent["alias"]}"\."id"'
            assert re.search(equality, text), (case, tab, text)
            node["parent_alias"] = parent["alias"]
            node["key"] = key
            if re.search(r"\bLIMIT\s+1\b", text, re.I):
                column = "date" if tab == "invoice" else "quantity"
                order = rf'ORDER BY\s+"{alias}"\."{column}"\s+DESC\s+NULLS LAST,\s*"{alias}"\."id"\s+DESC\s+LIMIT 1'
                assert re.search(order, text, re.I), (case, text)
                node["top_order"] = [column, "id"]
        report.append(node)
    family = case.rsplit("_", 1)[0]
    expected = {
        "corr_exists": (0, 2, 0),
        "corr_not": (4, 2, 0),
        "corr_top": (0, 0, 5),
        "corr_combined": (2, 2, 5),
    }
    if family in expected:
        actual = (
            sum(n["kind"] == "not_exists" for n in report),
            sum(n["kind"] == "exists" for n in report),
            sum("top_order" in n for n in report),
        )
        assert actual == expected[family], (case, actual, report)
    assert any(n["table"] == "invoice_row" for n in report)
    return report
