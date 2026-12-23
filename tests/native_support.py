"""Use the same disposable PostgreSQL service for every acceptance suite."""
import os

from psycopg.conninfo import make_conninfo


def postgres_dsn():
    if os.environ.get('ASQUEEL_TEST_DSN'):
        return os.environ['ASQUEEL_TEST_DSN']
    parameters = {
        'host': os.environ.get('GNR_TEST_PG_HOST', '127.0.0.1'),
        'port': os.environ.get('GNR_TEST_PG_PORT', '5432'),
        'user': os.environ.get('GNR_TEST_PG_USER', 'postgres'),
        'dbname': 'postgres',
        'connect_timeout': 3,
    }
    if os.environ.get('GNR_TEST_PG_PASSWORD'):
        parameters['password'] = os.environ['GNR_TEST_PG_PASSWORD']
    return make_conninfo(**parameters)


def assert_single_detail_aggregate(db, query, detail):
    """Allow owner eligibility subplans while requiring a single grouped detail read."""
    with db._connection_state["connection"].cursor() as cur:
        cur.execute("EXPLAIN (FORMAT JSON) " + query.sqltext, dict(query.sqlparams))
        plan = cur.fetchone()[0][0]["Plan"]

    def nodes(node):
        yield node
        for child in node.get("Plans", []):
            yield from nodes(child)

    scans = [n for n in nodes(plan) if n.get("Relation Name") == detail]
    groups = [n for n in nodes(plan) if n["Node Type"] == "Aggregate" and n.get("Group Key")]
    assert len(scans) == 1, plan
    assert len(groups) == 1, plan
    assert any(n is scans[0] for n in nodes(groups[0])), plan
