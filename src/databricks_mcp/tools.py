"""MCP tool implementations.

Each tool is a plain sync function. ``register_tools`` attaches them to a
``FastMCP`` instance once the ``DatabricksReadClient`` has been built.
"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from .client import DatabricksReadClient
from .errors import ReadOnlyViolation
from .sql_guard import assert_readonly


def register_tools(mcp: FastMCP, client: DatabricksReadClient) -> None:
    @mcp.tool(
        name="run_sql",
        description=(
            "Execute a read-only SQL statement against the Databricks SQL "
            "warehouse and return the result set. "
            "Only SELECT / WITH / SHOW / DESCRIBE / EXPLAIN / set-operations "
            "are allowed; anything that writes, mutates, or changes session "
            "state is rejected before any HTTP call is made."
        ),
    )
    def run_sql(query: str, row_limit: int | None = None) -> dict[str, Any]:
        """
        Args:
            query: A single read-only SQL statement.
            row_limit: Optional maximum rows to return. Capped by the profile's max_rows.
        """
        try:
            assert_readonly(query)
        except ReadOnlyViolation as e:
            return {"error": "ReadOnlyViolation", "message": str(e)}

        result = client.execute_statement(query, row_limit=row_limit)
        return result.to_dict()

    @mcp.tool(
        name="list_catalogs",
        description="List all Unity Catalog catalogs visible to the configured Databricks principal.",
    )
    def list_catalogs() -> dict[str, Any]:
        return {"catalogs": client.list_catalogs()}

    @mcp.tool(
        name="list_schemas",
        description="List schemas (databases) inside a given Unity Catalog catalog.",
    )
    def list_schemas(catalog: str) -> dict[str, Any]:
        """
        Args:
            catalog: Catalog name (e.g. 'client_catalog').
        """
        return {"schemas": client.list_schemas(catalog)}

    @mcp.tool(
        name="list_tables",
        description="List tables and views inside a given catalog.schema.",
    )
    def list_tables(catalog: str, schema: str) -> dict[str, Any]:
        """
        Args:
            catalog: Catalog name.
            schema: Schema (database) name within the catalog.
        """
        return {"tables": client.list_tables(catalog, schema)}

    @mcp.tool(
        name="describe_table",
        description=(
            "Return column-level metadata for a Unity Catalog table or view. "
            "Pass the fully-qualified name 'catalog.schema.table'."
        ),
    )
    def describe_table(full_name: str) -> dict[str, Any]:
        """
        Args:
            full_name: Fully-qualified table name, e.g. 'client_catalog.dev.fct_keyword_metrics'.
        """
        return client.get_table(full_name)
