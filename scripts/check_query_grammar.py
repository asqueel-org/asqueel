"""Parse read expressions in the guide with Lark (development only, tested on 1.3.1).

This small lexer models the example session, table handles and Python literals.
Validation of the SQL inside the strings belongs to the expression checker and
the real compiler tests. Runtime binding and model constraints stay in Python.
"""
import ast
from itertools import product
from pathlib import Path
import re

from lark import Lark, UnexpectedInput

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "guide"

TOKENS = r"""
DB_REF: "db"
TABLE_REF: "sales" | "docs"
QUERY_REF: /(?:a|b|c|eligible|small|large|totals|shared|combined|top)\b/
TABLE_NAME: ESCAPED_STRING
CTE_NAME: /"[a-zA-Z_][a-zA-Z_0-9]*"/
COLUMNS: ESCAPED_STRING | /\["[^\]]+"\]/
ORDER_BY: ESCAPED_STRING
WHERE: ESCAPED_STRING
GROUP_BY: ESCAPED_STRING
GROUPING_SETS: "[" ESCAPED_STRING ("," ESCAPED_STRING)* "]"
HAVING: ESCAPED_STRING
FILTER_MAP: "filters"
PARAM_MAP: "params"
FILTER_KEY: ESCAPED_STRING
PARAM_KEY: ESCAPED_STRING
BIND_NAME: "floor" | "cut" | "minimum" | "code"
VALUE: ESCAPED_STRING | INT | "None" | VECTOR
UINT: INT
POSITIVE: /[1-9][0-9]*/
MARK: "\"mark\""
LOCK_MODE: "\"NOWAIT\"" | "\"SKIP LOCKED\""
HYBRID_MODE: "\"fusion\"" | "\"rerank\""
SEARCH_FIELD: ESCAPED_STRING
VECTOR: /\[[0-9, .]+\]/
%import common.ESCAPED_STRING
%import common.INT
%import common.WS
%ignore WS
"""


def check_precedence(rules):
    """Compare every pair of operators with the Python parse tree."""
    parser = Lark(rules + TOKENS, start="query", parser="earley", keep_all_tokens=True)

    def grouping(node):
        if node.data == "primary":
            return ast.Name(id=str(node.children[0]), ctx=ast.Load())
        left = grouping(node.children[0])
        for op, right in zip(node.children[1::2], node.children[2::2], strict=True):
            left = ast.BinOp(left=left, op=operators[str(op)](), right=grouping(right))
        return left

    operators = {"+": ast.Add, "-": ast.Sub, "&": ast.BitAnd, "|": ast.BitOr}
    for first, second in product(operators, repeat=2):
        text = f"a {first} b {second} c"
        actual = grouping(parser.parse(text))
        expected = ast.parse(text, mode="eval").body
        if ast.dump(actual) != ast.dump(expected):
            raise ValueError(f"Incorrect operator precedence for {text}")
    print(f"{len(operators) ** 2} operator combinations agree with Python")


def main():
    source = (GUIDE / "query.ebnf").read_text()
    rules = re.sub(r"/\*.*?\*/", "", source).replace("::=", ":")
    check_precedence(rules)
    parser = Lark(rules + TOKENS, start=["query", "table_ref"], parser="earley", ambiguity="explicit")
    page = (GUIDE / "query-grammar.md").read_text()
    cases = [
        'db.table("app.sale").query()',
        'sales.query("$id", "$amount >= :floor", {"floor": 12}, limit=1,)',
        'sales.query(columns=["$id","$amount"], where=filters, sqlparams=params)',
        'sales.query(where="$code=:code", code="x", excludeDraft=False, bagFields=True)',
        'sales.query(exclude_logical_deleted="mark", for_update="SKIP LOCKED")',
        'sales.query().cte(name="page", materialized=False).query(distinct=True)',
        'a.union(b).intersect(c).except_(a).unionAll(other=b)',
        'a - b + c & a | b',
        'docs.tsQuery("term", "english", "$id", None, True, False, field="body")',
        'docs.vectorQuery("body", [1, 0, 0], limit=2).query("$id")',
        'docs.vectorQuery(vector=[1, 0], columns="$id", field="body")',
        'docs.hybridQuery("term", field="body", mode="fusion", candidates=20)',
        'docs.hybridQuery("term", vector=[1, 0], field="body", mode="rerank")',
    ]
    for block in re.findall(r"^```python\n(.*?)^```", page, re.M | re.S):
        for statement in ast.parse(block).body:
            if isinstance(statement, ast.Assign):
                cases.append(ast.get_source_segment(block, statement.value))
    for text in cases:
        tree = parser.parse(text, start="table_ref" if text == 'db.table("app.sale")' else "query")
        if any(tree.find_data("_ambig")):
            raise ValueError(f"Ambiguous query: {text}")
    rejected = [
        'sales.query(where={})', 'eligible.query(where={"id": 1})', 'eligible.cte("bad-name")',
        'a.union("SELECT 1")', 'a +', 'a | b.fetch()', 'a.query(ignore_partition=True)',
        'a.cte("x", True)', 'a.query("$id", limit=-1)', 'docs.vectorQuery("body")',
        'docs.hybridQuery("term", mode="fusion")', 'docs.query(mode="fusion")',
    ]
    for text in rejected:
        try:
            parser.parse(text, start="query")
        except UnexpectedInput:
            continue
        raise ValueError(f"Unexpectedly accepted {text!r}")
    print(f"{len(cases)} valid and {len(rejected)} invalid query examples checked")


if __name__ == "__main__":
    main()
