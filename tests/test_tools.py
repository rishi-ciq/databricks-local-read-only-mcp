"""Tests for the MCP tool wrappers. Client is mocked; we exercise the
register_tools function and the underlying tool callables via the FastMCP
tool registry."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from mcp.server.fastmcp import FastMCP

from databricks_mcp.client import DatabricksReadClient, StatementResult
from databricks_mcp.tools import register_tools


@pytest.fixture
def fake_client() -> MagicMock:
    c = MagicMock(spec=DatabricksReadClient)
    c.execute_statement.return_value = StatementResult(
        columns=[{"name": "x", "type": "INT", "position": 0}],
        rows=[[1]],
        row_count=1,
        truncated=False,
        statement_id="stmt-1",
        execution_time_ms=10,
    )
    c.list_catalogs.return_value = [{"name": "client_catalog"}]
    c.list_schemas.return_value = [{"name": "dev"}]
    c.list_tables.return_value = [{"name": "foo"}]
    c.get_table.return_value = {"full_name": "client_catalog.dev.foo", "columns": []}
    return c


@pytest.fixture
def server(fake_client: MagicMock) -> FastMCP:
    mcp = FastMCP(name="test")
    register_tools(mcp, fake_client)
    return mcp


def _call(server: FastMCP, name: str, **kwargs: Any) -> Any:
    """Invoke a registered tool by name through FastMCP's internal manager."""
    tool = server._tool_manager.get_tool(name)
    assert tool is not None, f"Tool {name!r} not registered"
    return tool.fn(**kwargs)


def test_run_sql_blocks_write(server: FastMCP, fake_client: MagicMock) -> None:
    out = _call(server, "run_sql", query="DROP TABLE foo")
    assert out["error"] == "ReadOnlyViolation"
    assert "not allowed" in out["message"] or "Forbidden" in out["message"]
    fake_client.execute_statement.assert_not_called()


def test_run_sql_blocks_write_inside_cte(server: FastMCP, fake_client: MagicMock) -> None:
    out = _call(
        server,
        "run_sql",
        query="WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x",
    )
    assert out["error"] == "ReadOnlyViolation"
    fake_client.execute_statement.assert_not_called()


def test_run_sql_allows_select(server: FastMCP, fake_client: MagicMock) -> None:
    out = _call(server, "run_sql", query="SELECT 1 AS x")
    assert out["row_count"] == 1
    assert out["columns"][0]["name"] == "x"
    fake_client.execute_statement.assert_called_once()


def test_run_sql_passes_row_limit(server: FastMCP, fake_client: MagicMock) -> None:
    _call(server, "run_sql", query="SELECT 1", row_limit=42)
    fake_client.execute_statement.assert_called_once_with("SELECT 1", row_limit=42)


def test_list_catalogs(server: FastMCP, fake_client: MagicMock) -> None:
    out = _call(server, "list_catalogs")
    assert out == {"catalogs": [{"name": "client_catalog"}]}
    fake_client.list_catalogs.assert_called_once_with()


def test_list_schemas(server: FastMCP, fake_client: MagicMock) -> None:
    out = _call(server, "list_schemas", catalog="client_catalog")
    assert out == {"schemas": [{"name": "dev"}]}
    fake_client.list_schemas.assert_called_once_with("client_catalog")


def test_list_tables(server: FastMCP, fake_client: MagicMock) -> None:
    out = _call(server, "list_tables", catalog="client_catalog", schema="dev")
    assert out == {"tables": [{"name": "foo"}]}
    fake_client.list_tables.assert_called_once_with("client_catalog", "dev")


def test_describe_table(server: FastMCP, fake_client: MagicMock) -> None:
    out = _call(server, "describe_table", full_name="client_catalog.dev.foo")
    assert out["full_name"] == "client_catalog.dev.foo"
    fake_client.get_table.assert_called_once_with("client_catalog.dev.foo")


def test_all_tools_are_registered(server: FastMCP) -> None:
    names = {t.name for t in server._tool_manager.list_tools()}
    assert names == {"run_sql", "list_catalogs", "list_schemas", "list_tables", "describe_table"}
