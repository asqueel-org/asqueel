"""Queries and independent PostgreSQL oracles for the historical Invoice XL database."""

from datetime import date
from types import SimpleNamespace

from asqueel.contracts import CompiledQuery

INVOICE = "invc.invc_invoice"
LINE = "invc.invc_invoice_row"
CUSTOMER = "invc.invc_customer"
STATE = "invc.invc_state"
CUSTOMER_TYPE = "invc.invc_customer_type"
PRODUCT = "invc.invc_product"
START = date(2022, 1, 1)
RECENT = date(2025, 12, 1)
CASES = (
    "page_day",
    "invoice_all",
    "customers_all",
    "customers_visible",
    "q01_state",
    "q01_full",
    "multi_recent",
    "multi_all",
    "stream_recent",
    "stream_all",
    "ledger_recent",
    "ledger_all",
    "portfolio_recent",
    "portfolio_all",
    "nested_recent",
    "nested_all",
)


def values(case):
    return dict(
        start=RECENT if case.endswith("recent") else START,
        day=date(2025, 12, 31),
        state="NT",
        threshold=5,
        floor=10000,
        quantity=45,
        minimum_events=3,
        high=250000,
        excluded=900000,
    )


def multi():
    return "@invoice_id.@customer_id.@state.code", "@product_id.vat_type_code"


def native(db, case, v):
    customer, invoice, line = [
        db.table("invc." + t) for t in ("customer", "invoice", "invoice_row")
    ]
    if case in ("page_day", "invoice_all"):
        return invoice.query(
            "$id,$date,$total",
            where="$date>=:start",
            start=v["day"] if case == "page_day" else v["start"],
            order_by="$date,$id",
            limit=20 if case == "page_day" else None,
        )
    if case.startswith("customers"):
        return customer.query(
            "$id,$n_invoices,$invoiced_total",
            excludeDraft=False,
            excludeLogicalDeleted=case == "customers_visible",
            order_by="$id",
        )
    if case.startswith("q01"):
        where = "$n_invoices>=:threshold"
        params = dict(threshold=v["threshold"])
        if case == "q01_state":
            where += " AND $state=:state"
            params["state"] = v["state"]
        return customer.query(
            "$id,$account_name,@state.name AS state_name,$n_invoices,"
            "COALESCE($invoiced_total,0::numeric) AS invoiced_total",
            where=where,
            sqlparams=params,
            excludeDraft=False,
            order_by="COALESCE($invoiced_total,0::numeric) DESC,$id",
            limit=20,
        )
    state, tax = multi()
    return line.query(
        f"{state} AS state,{tax} AS tax,COUNT(*) AS n,"
        "SUM($tot_price) AS amount,SUM($quantity) AS units",
        where="@invoice_id.date>=:start",
        start=v["start"],
        group_by=f"{state},{tax}",
        having="COUNT(*)>=3",
        order_by=f"SUM($tot_price) DESC NULLS LAST,{state} NULLS LAST,{tax} NULLS LAST",
    )


def leaves(db, case, v):
    i, r = db.table("invc.invoice"), db.table("invc.invoice_row")
    if case.startswith("stream"):
        return [
            i.query(
                "$customer_id AS buyer,NULL::integer AS bucket",
                where="$date>=:i_start",
                i_start=v["start"],
            ),
            r.query(
                "@invoice_id.customer_id AS buyer,($quantity::integer / 10) AS bucket",
                where="@invoice_id.date>=:r_start",
                r_start=v["start"],
            ),
        ]
    if case.startswith("portfolio"):
        return [
            i.query(
                "$customer_id AS buyer,@rows.aggregate(count() AS n,sum($tot_price) AS amount)",
                where="$date>=:i_start AND $total>=:floor",
                i_start=v["start"],
                floor=v["floor"],
            ),
            r.query(
                "@invoice_id.customer_id AS buyer,count(*) AS n,sum($tot_price) AS amount",
                where="@invoice_id.date>=:r_start AND $quantity>=:quantity",
                r_start=v["start"],
                quantity=v["quantity"],
                group_by="@invoice_id.customer_id",
            ),
        ]
    if case.startswith("ledger"):
        return [
            i.query(
                "$customer_id AS buyer,$total AS amount",
                where="$date>=:i_start AND $total>=:floor",
                i_start=v["start"],
                floor=v["floor"],
            ),
            r.query(
                "@invoice_id.customer_id AS buyer,$tot_price AS amount",
                where="@invoice_id.date>=:r_start AND $quantity>=:quantity",
                r_start=v["start"],
                quantity=v["quantity"],
            ),
        ]
    return [
        i.query(
            "$customer_id AS buyer",
            where="$date>=:a_date AND $total>=:floor",
            a_date=v["start"],
            floor=v["floor"],
        ),
        r.query(
            "@invoice_id.customer_id AS buyer",
            where="@invoice_id.date>=:b_date AND $quantity>=:qty",
            b_date=v["start"],
            qty=v["quantity"],
        ),
        i.query("$customer_id AS buyer", where="$date=:single_day", single_day=v["day"]),
        r.query(
            "@invoice_id.customer_id AS buyer",
            where="@invoice_id.date>=:d_date AND @invoice_id.total>=:high",
            d_date=v["start"],
            high=v["high"],
        ),
        i.query(
            "$customer_id AS buyer",
            where="$date>=:e_date AND $total>:ex",
            e_date=v["start"],
            ex=v["excluded"],
        ),
    ]


def composed(branches, case, v):
    if case.startswith("stream"):
        return (branches[0] | branches[1]).query(
            "@buyer.@state.code AS state,@buyer.@customer_type_code.code AS kind,$bucket",
            order_by="@buyer.@state.code NULLS LAST,@buyer.@customer_type_code.code NULLS LAST,$bucket NULLS LAST",
        )
    if case.startswith(("ledger", "portfolio")):
        count = "sum($n)" if case.startswith("portfolio") else "count(*)"
        union = branches[0] | branches[1]
        by_customer = union.query(
            f"$buyer,{count} AS events,sum($amount) AS net",
            group_by="$buyer",
            having=f"{count}>=:minimum_events",
            minimum_events=v["minimum_events"],
        )
        state, kind = "@buyer.@state.code", "@buyer.@customer_type_code.code"
        return by_customer.query(
            f"{state} AS state,{kind} AS kind,COUNT(*) AS customers,"
            "SUM($events) AS events,SUM($net) AS net",
            group_by=f"{state},{kind}",
            order_by=f"SUM($net) DESC NULLS LAST,{state} NULLS LAST,{kind} NULLS LAST",
        )
    a, b, c, d, e = branches
    eligible = (((a | b) + c) & d) - e
    return eligible.query("$buyer,@buyer.@state.code AS state", order_by="$buyer NULLS LAST")


def manual(db, branches, case, v):
    # Only hand-written SQL above the leaves. All five operands are compiled
    # by the actual old compiler; names intentionally avoid cross-branch collisions.
    compiled = [q.compiled for q in branches]
    params = {}
    for leaf in compiled:
        assert params.keys().isdisjoint(leaf.params)
        params.update(leaf.params)
    if case.startswith(("ledger", "portfolio")):
        count = "sum(x.n)" if case.startswith("portfolio") else "count(*)"
        a, b = (c.sql for c in compiled)
        sql = f"""SELECT s.code AS state,k.code AS kind,count(*) AS customers,sum(g.events) AS events,sum(g.net) AS net
            FROM (SELECT x.buyer,{count} AS events,sum(x.amount) AS net FROM (({a}) UNION ALL ({b})) x
                  GROUP BY x.buyer HAVING {count} >= %(minimum_events)s) g
            LEFT JOIN {CUSTOMER} p ON p.id=g.buyer LEFT JOIN {STATE} s ON s.code=p.state
            LEFT JOIN {CUSTOMER_TYPE} k ON k.code=p.customer_type_code GROUP BY s.code,k.code
            ORDER BY sum(g.net) DESC NULLS LAST,s.code NULLS LAST,k.code NULLS LAST"""
        params["minimum_events"] = v["minimum_events"]
    elif case.startswith("stream"):
        a, b = (c.sql for c in compiled)
        sql = f"""SELECT s.code AS state,k.code AS kind,x.bucket FROM (({a}) UNION ALL ({b})) x
            LEFT JOIN {CUSTOMER} p ON p.id=x.buyer LEFT JOIN {STATE} s ON s.code=p.state
            LEFT JOIN {CUSTOMER_TYPE} k ON k.code=p.customer_type_code
            ORDER BY s.code NULLS LAST,k.code NULLS LAST,x.bucket NULLS LAST"""
    else:
        a, b, c, d, e = (f"({c.sql})" for c in compiled)
        sql = f"""SELECT x.buyer,s.code AS state FROM (((({a} UNION ALL {b}) UNION {c}) INTERSECT {d}) EXCEPT {e}) x
            LEFT JOIN {CUSTOMER} p ON p.id=x.buyer LEFT JOIN {STATE} s ON s.code=p.state ORDER BY x.buyer NULLS LAST"""
    statement = CompiledQuery(sql, params)

    def fetch():
        # Follow the exact native fetch path, including its per-row Bag loop.
        return branches[0].handleBagColumns(branches[0]._fetchall(statement), statement)

    return SimpleNamespace(compiled=statement, fetch=fetch)


def build(db, case, baseline):
    v = values(case)
    if case.startswith(("stream", "ledger", "portfolio", "nested")):
        branches = leaves(db, case, v)
        return manual(db, branches, case, v) if baseline else composed(branches, case, v)
    return native(db, case, v)


def oracle(case):
    v = values(case)
    if case in ("page_day", "invoice_all"):
        limit = " LIMIT 20" if case == "page_day" else ""
        return (
            f"SELECT id,date,total FROM {INVOICE} WHERE __del_ts IS NULL AND date>=%(start)s ORDER BY date,id"
            + limit,
            dict(start=v["day"] if limit else v["start"]),
        )
    if case.startswith("customers"):
        where = "WHERE p.__del_ts IS NULL" if case == "customers_visible" else ""
        return (
            f"""SELECT p.id,count(i.id) AS n_invoices,sum(i.total) AS invoiced_total FROM {CUSTOMER} p
            LEFT JOIN {INVOICE} i ON i.customer_id=p.id {where} GROUP BY p.id ORDER BY p.id""",
            {},
        )
    if case.startswith("q01"):
        state = "AND p.state=%(state)s" if case == "q01_state" else ""
        return (
            f"""SELECT p.id,p.account_name,s.name AS state_name,count(i.id) AS n_invoices,
            coalesce(sum(i.total),0::numeric) AS invoiced_total FROM {CUSTOMER} p LEFT JOIN {INVOICE} i ON i.customer_id=p.id
            LEFT JOIN {STATE} s ON s.code=p.state WHERE p.__del_ts IS NULL {state} GROUP BY p.id,s.name
            HAVING count(i.id)>=%(threshold)s ORDER BY invoiced_total DESC,p.id LIMIT 20""",
            v,
        )
    if case.startswith("multi"):
        return (
            f"""SELECT s.code AS state,p.vat_type_code AS tax,count(*) AS n,sum(r.tot_price) AS amount,
            sum(r.quantity) AS units FROM {LINE} r JOIN {INVOICE} i ON i.id=r.invoice_id
            LEFT JOIN {CUSTOMER} c ON c.id=i.customer_id LEFT JOIN {STATE} s ON s.code=c.state LEFT JOIN {PRODUCT} p ON p.id=r.product_id
            WHERE r.__del_ts IS NULL AND i.date>=%(start)s GROUP BY s.code,p.vat_type_code
            HAVING count(*)>=3 ORDER BY amount DESC NULLS LAST,state NULLS LAST,tax NULLS LAST""",
            v,
        )
    if case.startswith("stream"):
        # Navigate inside each operand, then combine. Headers have no quantity.
        joins = f"LEFT JOIN {CUSTOMER} c ON c.id=i.customer_id LEFT JOIN {STATE} s ON s.code=c.state LEFT JOIN {CUSTOMER_TYPE} k ON k.code=c.customer_type_code"
        return (
            f"""SELECT s.code AS state,k.code AS kind,NULL::integer AS bucket FROM {INVOICE} i {joins}
               WHERE i.__del_ts IS NULL AND i.date>=%(start)s UNION ALL
               SELECT s.code,k.code,(r.quantity::integer / 10) FROM {LINE} r JOIN {INVOICE} i ON i.id=r.invoice_id {joins}
               WHERE r.__del_ts IS NULL AND i.date>=%(start)s
               ORDER BY state NULLS LAST,kind NULLS LAST,bucket NULLS LAST""",
            v,
        )
    if case.startswith(("ledger", "portfolio")):
        first = (
            f"SELECT i.customer_id AS buyer,count(r.id) AS events,sum(r.tot_price) AS net FROM {INVOICE} i "
            f"LEFT JOIN {LINE} r ON r.invoice_id=i.id WHERE i.__del_ts IS NULL AND i.date>=%(start)s "
            "AND i.total>=%(floor)s GROUP BY i.customer_id"
            if case.startswith("portfolio")
            else f"SELECT customer_id AS buyer,count(*) AS events,sum(total) AS net FROM {INVOICE} WHERE __del_ts IS NULL "
            "AND date>=%(start)s AND total>=%(floor)s GROUP BY customer_id"
        )
        # Aggregate each input, then merge per customer; the API groups the union of detail rows.
        return (
            f"""WITH partial AS (
            {first} UNION ALL
            SELECT i.customer_id,count(*),sum(r.tot_price) FROM {LINE} r JOIN {INVOICE} i ON i.id=r.invoice_id
             WHERE r.__del_ts IS NULL AND i.date>=%(start)s AND r.quantity>=%(quantity)s GROUP BY i.customer_id),
            g AS (SELECT buyer,sum(events) AS events,sum(net) AS net FROM partial GROUP BY buyer HAVING sum(events)>=%(minimum_events)s)
            SELECT s.code AS state,k.code AS kind,count(*) AS customers,sum(g.events) AS events,sum(g.net) AS net FROM g
            LEFT JOIN {CUSTOMER} c ON c.id=g.buyer LEFT JOIN {STATE} s ON s.code=c.state LEFT JOIN {CUSTOMER_TYPE} k ON k.code=c.customer_type_code
            GROUP BY s.code,k.code ORDER BY net DESC NULLS LAST,state NULLS LAST,kind NULLS LAST""",
            v,
        )
    # Independent membership proof: one flag per criterion, combined per full key, NULL included.
    return (
        f"""WITH flags AS (
        SELECT customer_id AS buyer,1 AS tag FROM {INVOICE} WHERE __del_ts IS NULL AND date>=%(start)s AND total>=%(floor)s UNION ALL
        SELECT i.customer_id,2 FROM {LINE} r JOIN {INVOICE} i ON i.id=r.invoice_id WHERE r.__del_ts IS NULL AND i.date>=%(start)s AND r.quantity>=%(quantity)s UNION ALL
        SELECT customer_id,3 FROM {INVOICE} WHERE __del_ts IS NULL AND date=%(day)s UNION ALL
        SELECT i.customer_id,4 FROM {LINE} r JOIN {INVOICE} i ON i.id=r.invoice_id WHERE r.__del_ts IS NULL AND i.date>=%(start)s AND i.total>=%(high)s UNION ALL
        SELECT customer_id,5 FROM {INVOICE} WHERE __del_ts IS NULL AND date>=%(start)s AND total>%(excluded)s),
        eligible AS (SELECT buyer FROM flags GROUP BY buyer HAVING bool_or(tag<=3) AND bool_or(tag=4) AND NOT bool_or(tag=5))
        SELECT e.buyer,s.code AS state FROM eligible e LEFT JOIN {CUSTOMER} c ON c.id=e.buyer LEFT JOIN {STATE} s ON s.code=c.state
        ORDER BY e.buyer NULLS LAST""",
        v,
    )
