"""Smoke-test the EBNF with Lark (optional development tool, tested with 1.3.1).

Run python scripts/check_expression_grammar.py from a checkout. Only the small
SQL vocabulary needed by these examples is stubbed here. The Python compiler
tests exercise name resolution, dialect handling and semantic validation.
"""

from pathlib import Path
import re

from lark import Lark, UnexpectedInput

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "guide"

TOKENS = r"""
WORD: /\w+/
FIELD_NAME: /\w+\b(?!\s*\()/
QUERY_NAME: /amount/
DIGITS: /[0-9]+/
NUMBER: /[0-9]+(\.[0-9]+)?/
STRING: /'(?:[^']|'')*'/
QUOTED_NAME: /"(?:[^"]|"")*"/
ENV_KEY: /[^,)]+/
LABEL: /'\w+'|"\w+"/
SQL_TOKEN: /(?!(?:AS|ASC|DESC|NULLS|FIRST|LAST)\b)[A-Za-z_]\w*|[0-9]+|[+*=<>!\/-]+/ | STRING
%import common.WS
%ignore WS
"""


def main():
    source = (GUIDE / "expressions.ebnf").read_text()
    rules = re.sub(r"/\*.*?\*/", "", source, flags=re.S).replace("::=", ":")
    page = (GUIDE / "expressions.md").read_text()
    good, bad = page.split("## Check the boundary")
    opening = re.findall(r"^\| [^`\n]*`(@invoices[^`]+)`", good, re.M)
    projections = re.findall(r"^@invoices.*$", good, re.M)
    cases = {
        "columns": opening
        + projections
        + [
            "$id, @customer_id.name AS client",
            "@invoices.@($total > :minimum, order_by=$id DESC).code",
            "@invoices.@max($id).@lines.@min($qty).id",
            "#BAG($details) AS details",
            "#TSRANK_a([0.1,0.2,0.4,1],8)",
            "#TSHEADLINE_a($text)",
            "#VECRANK",
            "@invoices.aggregate(sum($total) AS t, sum($qty) AS q)",
            "@invoices.aggregate(to_json($id AS num, $total))",
            "@invoices.aggregate(count() AS n, order_by='$id')",
        ],
        "where": [
            "@invoices.exists($total > :minimum)",
            "#IN_RANGE($total,:low,:high)",
            "#PERIOD($date,:period)",
            "#TSQUERY_a($title_tsv,:q,:lang)",
            "#VECQUERY($embedding,:target)",
            "$id = #THIS.@owner.id",
        ],
        "order_by": ["@invoices.sum($total) DESC NULLS LAST, $id"],
        "having": ["SUM($total)>:min"],
        "group_by": ["$category, @owner.id"],
        "formula": [
            "#TEMPLATE('${n}', $name AS n)",
            "COALESCE(#amount,0)",
            "#ENV(region,fallback)",
            "@invoices.avg(@lines.sum($amount))",
        ],
    }
    parser = Lark(rules + TOKENS, parser="earley", start=list(cases))
    for start, items in cases.items():
        for text in items:
            parser.parse(text, start=start)
    rejected = re.findall(r"^\| `(@invoices[^`]+)`", bad, re.M)
    if len(rejected) != 5:
        raise ValueError("Review the negative examples in the reference")
    rejected.extend(["@invoices.aggregate(sum($total AS t, $qty AS q))",
                     "@invoices.order_by('$id').aggregate(count() AS n)",
                     "@invoices.aggr(count())", "@invoices.order_by('$id').aggr(count())"])
    for text in rejected:
        # Empty ranges are syntactically valid. Check their bounds in the compiler.
        if "[3:3]" in text:
            parser.parse(text, start="columns")
            continue
        try:
            parser.parse(text, start="columns")
        except UnexpectedInput:
            continue
        raise ValueError(f"Unexpectedly accepted {text!r}")
    print(
        f"{sum(map(len, cases.values()))} valid examples and {len(rejected)} boundary cases checked"
    )


if __name__ == "__main__":
    main()
