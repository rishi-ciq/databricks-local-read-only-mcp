"""Allow/deny tests for the SQL read-only guard."""

from __future__ import annotations

import pytest

from databricks_mcp.errors import ReadOnlyViolation
from databricks_mcp.sql_guard import assert_readonly

ALLOW = [
    "SELECT 1",
    "select 1",
    "  SELECT 1  ",
    "-- comment line\nSELECT 1",
    "/* leading block comment */ SELECT 1",
    "SELECT * FROM client_catalog.dev.fct_keyword_metrics LIMIT 10",
    "WITH x AS (SELECT 1) SELECT * FROM x",
    "WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM t WHERE n<10) SELECT * FROM t",
    "WITH a AS (SELECT 1), b AS (SELECT 2) SELECT * FROM a, b",
    "EXPLAIN SELECT 1",
    "EXPLAIN SELECT * FROM client_catalog.dev.fct_keyword_metrics",
    "SHOW TABLES IN client_catalog.dev",
    "SHOW DATABASES",
    "SHOW SCHEMAS IN client_catalog",
    "DESCRIBE TABLE client_catalog.dev.fct_keyword_metrics",
    "SELECT * FROM t UNION ALL SELECT * FROM s",
    "SELECT * FROM t INTERSECT SELECT * FROM s",
    "SELECT * FROM t EXCEPT SELECT * FROM s",
    "SELECT 1; ",  # single statement, trailing semicolon
]

DENY = [
    "",
    "   ",
    None,
    "INSERT INTO t VALUES (1)",
    "UPDATE t SET x = 1",
    "DELETE FROM t WHERE id = 1",
    "MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN UPDATE SET *",
    "DROP TABLE foo",
    "CREATE TABLE foo (a INT)",
    "CREATE OR REPLACE TABLE foo AS SELECT 1",
    "ALTER TABLE foo ADD COLUMN c INT",
    "TRUNCATE TABLE foo",
    "USE CATALOG foo",
    "USE SCHEMA bar",
    "SET spark.sql.shuffle.partitions = 200",
    "GRANT SELECT ON TABLE foo TO `user@example.com`",
    "REVOKE SELECT ON TABLE foo FROM `user@example.com`",
    "COPY INTO target FROM 's3://bucket' FILEFORMAT = CSV",
    "/* SELECT */ DROP TABLE x",
    "SELECT 1; DROP TABLE x",
    "DROP TABLE x; SELECT 1",
    "WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x",
    "WITH x AS (DELETE FROM t) SELECT * FROM x",
    "WITH x AS (UPDATE t SET a=1 RETURNING *) SELECT * FROM x",
    "EXPLAIN INSERT INTO t VALUES (1)",
    "EXPLAIN DROP TABLE foo",
    "REFRESH TABLE foo",
    "OPTIMIZE foo",
    "VACUUM foo",
    "not even sql at all $$%%",
]


@pytest.mark.parametrize("sql", ALLOW)
def test_allow(sql: str) -> None:
    assert_readonly(sql)  # must not raise


@pytest.mark.parametrize("sql", DENY)
def test_deny(sql: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        assert_readonly(sql)


def test_violation_message_is_informative() -> None:
    with pytest.raises(ReadOnlyViolation, match="not allowed|allow-list|Forbidden|Multi-statement"):
        assert_readonly("DROP TABLE foo")
