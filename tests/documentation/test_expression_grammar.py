"""Contract between the expression reference, EBNF and Python compiler."""
from pathlib import Path
import re

import pytest

from asqueel import AsqueelDb, UnsupportedFeatureError
from asqueel._many_aggregates import SCALAR_AGGREGATES
from asqueel.compiler import _AGGREGATE_CALLS
from tests.many_aggregations.conftest import source

GUIDE = Path(__file__).resolve().parents[2] / "docs" / "guide"
PAGE = (GUIDE / "expressions.md").read_text()
GRAMMAR = (GUIDE / "expressions.ebnf").read_text()


def test_reference_covers_all_productions():
    sections = re.findall(r"^/\* (.+) \*/$", GRAMMAR, re.M)
    assert re.findall(r"^:start-after: /\* (.+) \*/$", PAGE, re.M) == sections
    assert re.findall(r"^:end-before: /\* (.+) \*/$", PAGE, re.M) == sections[1:]
    rules = re.sub(r"/\*.*?\*/", "", GRAMMAR, flags=re.S)
    names = re.findall(r"^(\w+)\s*::=", rules, re.M)
    assert len(names) == len(set(names))
    identifiers = re.findall(r"\b\w+\b", re.sub(r'"[^"]*"', "", rules))
    tokens = {word for word in identifiers if word.isupper()}
    assert tokens == {"WORD", "NUMBER", "DIGITS", "LABEL", "STRING", "QUOTED_NAME",
                      "ENV_KEY", "SQL_TOKEN", "FIELD_NAME", "QUERY_NAME"}
    assert all(f"`{name}`" in PAGE for name in tokens)
    roots = {"columns", "where", "order_by", "group_by", "having", "formula"}
    assert roots <= set(names)
    assert set(identifiers) == set(names) | tokens
    numeric = re.search(r"^numeric\s*::=(.*)$", GRAMMAR, re.M)[1]
    assert set(re.findall(r'"(\w+)"', numeric)) | {"count"} == SCALAR_AGGREGATES
    bundle = re.search(r"^bundle_name\s*::=(.*)$", GRAMMAR, re.M)[1]
    assert set(re.findall(r'"\.(\w+)"', bundle)) == _AGGREGATE_CALLS == {"aggregate"}


@pytest.fixture(scope="module")
def customer():
    config = source("postgres")
    config.source["db.packages.app.tables.invoice"].column("date", dtype="D")
    db = AsqueelDb(config)
    try:
        yield db.table("app.customer")
    finally:
        db.closeConnection()


def examples(heading):
    section = PAGE.split("## " + heading + "\n", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"^\| [^`\n]*`(@invoices[^`]+)`", section, re.M)


def test_opening_examples(customer):
    expressions = examples("Start with a customer")
    assert len(expressions) == 4
    for expr in expressions:
        args = {"minimum": 100} if ":minimum" in expr else {}
        sql = customer.query(expr, **args).compiled.sql
        assert "@invoices" not in sql
    assert "EXISTS" in customer.query("$id", where=expressions[0], minimum=100).compiled.sql


def test_rejected_examples(customer):
    expressions = examples("Check the boundary")
    assert len(expressions) == 5
    for expr in expressions:
        with pytest.raises((ValueError, UnsupportedFeatureError)):
            customer.query(expr).compiled


def test_projection_examples(customer):
    examples = re.findall(r"^@invoices\..*aggregate\(.*$", PAGE, re.M)
    assert len(examples) == 2
    assert "STRING_AGG" in customer.query(examples[0]).compiled.sql.upper()
    sql = customer.query(examples[1]).compiled.sql
    assert all(f"n_{year}" in sql for year in range(2022, 2026))
    assert "n_2026" not in sql
