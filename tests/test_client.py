"""Tests for DatabricksReadClient — HTTP layer mocked with respx."""

from __future__ import annotations

import httpx
import pytest
import respx

from databricks_mcp.auth import StaticBearerAuth
from databricks_mcp.client import DatabricksReadClient, list_warehouses
from databricks_mcp.config import ResolvedProfile
from databricks_mcp.errors import DatabricksApiError

HOST = "https://adb-test.azuredatabricks.net"


@pytest.fixture
def profile() -> ResolvedProfile:
    return ResolvedProfile(
        name="test",
        host=HOST,
        warehouse_id="warehouse123",
        auth=StaticBearerAuth("dapi-test-token"),
        default_catalog="client_catalog",
        max_rows=500,
        auth_method="token",
    )


@pytest.fixture
def client(profile: ResolvedProfile) -> DatabricksReadClient:
    c = DatabricksReadClient(profile)
    yield c
    c.close()


@respx.mock
def test_execute_statement_succeeded_inline(client: DatabricksReadClient) -> None:
    respx.post(f"{HOST}/api/2.0/sql/statements").mock(
        return_value=httpx.Response(
            200,
            json={
                "statement_id": "stmt-1",
                "status": {"state": "SUCCEEDED"},
                "manifest": {
                    "schema": {
                        "columns": [
                            {"name": "n", "type_text": "INT", "position": 0},
                            {"name": "s", "type_text": "STRING", "position": 1},
                        ]
                    },
                    "truncated": False,
                },
                "result": {"data_array": [[1, "a"], [2, "b"]]},
            },
        )
    )

    result = client.execute_statement("SELECT 1", row_limit=10)

    assert result.row_count == 2
    assert result.columns == [
        {"name": "n", "type": "INT", "position": 0},
        {"name": "s", "type": "STRING", "position": 1},
    ]
    assert result.rows == [[1, "a"], [2, "b"]]
    assert result.statement_id == "stmt-1"
    assert result.truncated is False


@respx.mock
def test_execute_statement_polls_pending(client: DatabricksReadClient) -> None:
    """First POST returns PENDING, then a GET returns SUCCEEDED."""
    respx.post(f"{HOST}/api/2.0/sql/statements").mock(
        return_value=httpx.Response(
            200,
            json={"statement_id": "stmt-2", "status": {"state": "PENDING"}},
        )
    )
    respx.get(f"{HOST}/api/2.0/sql/statements/stmt-2").mock(
        return_value=httpx.Response(
            200,
            json={
                "statement_id": "stmt-2",
                "status": {"state": "SUCCEEDED"},
                "manifest": {"schema": {"columns": []}, "truncated": False},
                "result": {"data_array": []},
            },
        )
    )

    result = client.execute_statement("SELECT 1", poll_interval_s=0.01)
    assert result.row_count == 0
    assert result.statement_id == "stmt-2"


@respx.mock
def test_execute_statement_failed_state(client: DatabricksReadClient) -> None:
    respx.post(f"{HOST}/api/2.0/sql/statements").mock(
        return_value=httpx.Response(
            200,
            json={
                "statement_id": "stmt-3",
                "status": {
                    "state": "FAILED",
                    "error": {"message": "Table not found"},
                },
            },
        )
    )
    with pytest.raises(DatabricksApiError, match="Table not found"):
        client.execute_statement("SELECT * FROM nope")


@respx.mock
def test_execute_statement_http_error(client: DatabricksReadClient) -> None:
    respx.post(f"{HOST}/api/2.0/sql/statements").mock(
        return_value=httpx.Response(401, json={"message": "Unauthorized"})
    )
    with pytest.raises(DatabricksApiError, match="401"):
        client.execute_statement("SELECT 1")


@respx.mock
def test_execute_statement_applies_max_rows(
    profile: ResolvedProfile, client: DatabricksReadClient
) -> None:
    """A row_limit beyond profile.max_rows must be clamped."""
    route = respx.post(f"{HOST}/api/2.0/sql/statements").mock(
        return_value=httpx.Response(
            200,
            json={
                "statement_id": "stmt-4",
                "status": {"state": "SUCCEEDED"},
                "manifest": {"schema": {"columns": []}},
                "result": {"data_array": []},
            },
        )
    )
    client.execute_statement("SELECT 1", row_limit=99_999)
    sent_body = route.calls.last.request.read()
    assert b'"row_limit":500' in sent_body  # profile.max_rows == 500 (httpx serializes compactly)


@respx.mock
def test_list_catalogs(client: DatabricksReadClient) -> None:
    respx.get(f"{HOST}/api/2.1/unity-catalog/catalogs").mock(
        return_value=httpx.Response(
            200,
            json={
                "catalogs": [
                    {"name": "client_catalog", "owner": "x", "catalog_type": "MANAGED_CATALOG"},
                    {"name": "main"},
                ]
            },
        )
    )
    out = client.list_catalogs()
    assert [c["name"] for c in out] == ["client_catalog", "main"]


@respx.mock
def test_list_schemas(client: DatabricksReadClient) -> None:
    route = respx.get(f"{HOST}/api/2.1/unity-catalog/schemas").mock(
        return_value=httpx.Response(
            200,
            json={"schemas": [{"name": "dev", "full_name": "client_catalog.dev"}]},
        )
    )
    out = client.list_schemas("client_catalog")
    assert out[0]["full_name"] == "client_catalog.dev"
    assert route.calls.last.request.url.params["catalog_name"] == "client_catalog"


@respx.mock
def test_list_tables(client: DatabricksReadClient) -> None:
    route = respx.get(f"{HOST}/api/2.1/unity-catalog/tables").mock(
        return_value=httpx.Response(
            200,
            json={
                "tables": [
                    {
                        "name": "fct_keyword_metrics",
                        "full_name": "client_catalog.dev.fct_keyword_metrics",
                        "table_type": "MANAGED",
                        "data_source_format": "DELTA",
                    }
                ]
            },
        )
    )
    out = client.list_tables("client_catalog", "dev")
    assert out[0]["table_type"] == "MANAGED"
    params = route.calls.last.request.url.params
    assert params["catalog_name"] == "client_catalog"
    assert params["schema_name"] == "dev"


@respx.mock
def test_list_warehouses_standalone() -> None:
    """list_warehouses is a free function used at startup for auto-discovery."""
    respx.get(f"{HOST}/api/2.0/sql/warehouses").mock(
        return_value=httpx.Response(
            200,
            json={
                "warehouses": [
                    {"id": "w-a", "name": "Shared", "state": "RUNNING", "cluster_size": "Small"},
                    {"id": "w-b", "name": "Personal", "state": "STOPPED"},
                ]
            },
        )
    )
    out = list_warehouses(HOST, StaticBearerAuth("dapi-x"))
    assert [w["id"] for w in out] == ["w-a", "w-b"]
    assert out[0]["state"] == "RUNNING"


@respx.mock
def test_list_warehouses_http_error() -> None:
    respx.get(f"{HOST}/api/2.0/sql/warehouses").mock(
        return_value=httpx.Response(403, json={"message": "Forbidden"})
    )
    with pytest.raises(DatabricksApiError, match="403"):
        list_warehouses(HOST, StaticBearerAuth("dapi-x"))


@respx.mock
def test_get_table(client: DatabricksReadClient) -> None:
    full = "client_catalog.dev.fct_keyword_metrics"
    respx.get(f"{HOST}/api/2.1/unity-catalog/tables/{full}").mock(
        return_value=httpx.Response(
            200,
            json={
                "full_name": full,
                "table_type": "MANAGED",
                "data_source_format": "DELTA",
                "columns": [
                    {"name": "id", "type_text": "BIGINT", "nullable": False, "position": 0},
                    {"name": "ts", "type_text": "TIMESTAMP", "nullable": True, "position": 1},
                ],
            },
        )
    )
    out = client.get_table(full)
    assert out["full_name"] == full
    assert [c["name"] for c in out["columns"]] == ["id", "ts"]
