"""Conservative expression recognition against the actual model objects."""
import pytest

from asqueel import AsqueelDb, SqlDatabaseConfig
from asqueel._expressions import DatePart, Field, local_expression


@pytest.fixture
def model():
    config = SqlDatabaseConfig()
    root = config.source.db("sample", implementation="sqlite")
    root.connection("main", database=":memory:")
    pkg = root.packages().package("app", sqlprefix=False)
    for name in ("payment", "invoice"):
        t = pkg.table(name, pkey="id")
        t.column("id", dtype="I")
        t.column("day", dtype="D", sqlname="booked_on")
        t.column("instant", dtype="DH")
        t.formulaColumn("year", " ( eXtRaCt ( yEaR FrOm ($day) ) ) ", dtype="I")
        t.formulaColumn("copy", "$year", dtype="I")
        t.aliasColumn("alias", relation_path="$copy")
        t.formulaColumn("timestamp_year", "EXTRACT(YEAR FROM $instant)")
        t.formulaColumn("cast_year", "CAST(EXTRACT(YEAR FROM $day) AS INTEGER)")
        t.formulaColumn("shift", "EXTRACT(YEAR FROM $day) + :shift", var_shift=1)
        t.formulaColumn("literal", "'EXTRACT(YEAR FROM $day)'")
        t.formulaColumn("dynamic", sql_formula=True)
        t.formulaColumn("cycle", "$other")
        t.formulaColumn("other", "$cycle")
    owner = AsqueelDb(config)
    try:
        yield owner
    finally:
        owner.close()


def test_logical_year_is_local_and_preserves_the_physical_name(model):
    payment = model.model.table("app.payment")
    year = DatePart("YEAR", Field("app.payment", "day", "D"))
    assert local_expression(payment, "day", "YEAR") == year
    assert local_expression(payment, "year") == local_expression(payment, "alias") == year
    assert local_expression(model.model.table("app.invoice"), "year") != year
    sql = model.table("app.payment").query("$alias").sqltext
    assert "strftime" in sql and '"booked_on"' in sql


def test_unknown_expressions_stay_opaque_and_cycles_keep_diagnostics(model):
    table = model.model.table("app.payment")
    for name in ("timestamp_year", "cast_year", "shift", "literal", "dynamic", "cycle", "unknown"):
        assert local_expression(table, name) is None
    assert local_expression(table, "year", "YEAR") is None
    q = model.table("app.payment").query("$shift")
    assert "EXTRACT" in q.sqltext and list(q.compiled.params.values()) == [1]
    with pytest.raises(ValueError, match="Cyclic formula/alias"):
        model.table("app.payment").query("$cycle").compiled
