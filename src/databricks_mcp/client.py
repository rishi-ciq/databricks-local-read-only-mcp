"""Databricks REST client — read-only surface only.

Wraps two Databricks REST surfaces:
  * Statement Execution API   (POST /api/2.0/sql/statements)
  * Unity Catalog browse API  (GET /api/2.1/unity-catalog/*)

Synchronous on purpose: the MCP stdio server is single-threaded and tool
handlers are sync callables. httpx handles HTTP/2, retries, and connection
reuse cleanly.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .config import ResolvedProfile
from .errors import DatabricksApiError

log = logging.getLogger(__name__)

_STATEMENT_PATH = "/api/2.0/sql/statements"
_WAREHOUSES_PATH = "/api/2.0/sql/warehouses"
_UC_BASE = "/api/2.1/unity-catalog"


def list_warehouses(host: str, auth: httpx.Auth, timeout: float = 30.0) -> list[dict[str, Any]]:
    """Standalone helper to list SQL warehouses with arbitrary auth.

    Used at startup by ``config.resolve_profile`` to auto-discover a warehouse
    when the YAML doesn't pin one. Returns the raw items as the API returned
    them, sliced to fields we care about.
    """
    with httpx.Client(
        base_url=host,
        auth=auth,
        timeout=timeout,
        headers={"Content-Type": "application/json"},
    ) as c:
        try:
            resp = c.get(_WAREHOUSES_PATH)
        except httpx.HTTPError as e:
            raise DatabricksApiError(f"Could not list warehouses: {e}") from e
    if resp.status_code >= 400:
        message = resp.text
        try:
            j = resp.json()
            message = j.get("message") or message
        except Exception:
            pass
        raise DatabricksApiError(
            f"Could not list warehouses: HTTP {resp.status_code}: {message}",
            status_code=resp.status_code,
            body=resp.text,
        )
    body = resp.json()
    return [
        {
            "id": w.get("id"),
            "name": w.get("name"),
            "state": w.get("state"),
            "cluster_size": w.get("cluster_size"),
            "warehouse_type": w.get("warehouse_type"),
        }
        for w in body.get("warehouses", [])
    ]


@dataclass
class StatementResult:
    columns: list[dict[str, Any]]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    statement_id: str
    execution_time_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "columns": self.columns,
            "rows": self.rows,
            "row_count": self.row_count,
            "truncated": self.truncated,
            "statement_id": self.statement_id,
            "execution_time_ms": self.execution_time_ms,
        }


class DatabricksReadClient:
    """Thin sync REST client. One instance per resolved profile."""

    def __init__(
        self,
        profile: ResolvedProfile,
        http_client: httpx.Client | None = None,
        request_timeout: float = 60.0,
    ):
        self._profile = profile
        self._timeout = request_timeout
        self._client = http_client or httpx.Client(
            base_url=profile.host,
            headers={"Content-Type": "application/json"},
            auth=profile.auth,
            timeout=request_timeout,
        )
        self._owns_client = http_client is None

    # ------------------------------------------------------------------ lifecycle

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "DatabricksReadClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ----------------------------------------------------------- statement execution

    def execute_statement(
        self,
        sql: str,
        row_limit: int | None = None,
        wait_seconds: int = 30,
        poll_interval_s: float = 1.0,
        max_poll_seconds: int = 300,
    ) -> StatementResult:
        """Execute SQL via the Statement Execution API and return results.

        The guard MUST have validated the SQL before this method is called.
        """
        effective_limit = min(row_limit or self._profile.max_rows, self._profile.max_rows)
        payload: dict[str, Any] = {
            "warehouse_id": self._profile.warehouse_id,
            "statement": sql,
            "wait_timeout": f"{wait_seconds}s",
            "on_wait_timeout": "CONTINUE",
            "disposition": "INLINE",
            "format": "JSON_ARRAY",
            "row_limit": effective_limit,
        }
        if self._profile.default_catalog:
            payload["catalog"] = self._profile.default_catalog

        start = time.monotonic()
        body = self._post(_STATEMENT_PATH, payload)
        statement_id: str = body.get("statement_id", "")
        body = self._wait_for_terminal(body, statement_id, poll_interval_s, max_poll_seconds)
        elapsed_ms = int((time.monotonic() - start) * 1000)

        status = body.get("status", {})
        state = status.get("state")
        if state != "SUCCEEDED":
            err = status.get("error", {})
            message = err.get("message") or f"Statement ended in state {state}."
            raise DatabricksApiError(
                f"Databricks statement {statement_id} {state}: {message}",
                body=str(body),
            )

        manifest = body.get("manifest", {}) or {}
        schema = manifest.get("schema", {}) or {}
        columns = [
            {
                "name": c.get("name"),
                "type": c.get("type_text") or c.get("type_name"),
                "position": c.get("position"),
            }
            for c in schema.get("columns", [])
        ]
        result = body.get("result", {}) or {}
        rows: list[list[Any]] = result.get("data_array", []) or []
        truncated = bool(manifest.get("truncated", False)) or bool(result.get("truncated", False))

        return StatementResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            statement_id=statement_id,
            execution_time_ms=elapsed_ms,
        )

    def _wait_for_terminal(
        self,
        body: dict[str, Any],
        statement_id: str,
        poll_interval_s: float,
        max_poll_seconds: int,
    ) -> dict[str, Any]:
        terminal = {"SUCCEEDED", "FAILED", "CANCELED", "CLOSED"}
        deadline = time.monotonic() + max_poll_seconds
        while body.get("status", {}).get("state") not in terminal:
            if time.monotonic() > deadline:
                raise DatabricksApiError(
                    f"Statement {statement_id} did not reach terminal state "
                    f"within {max_poll_seconds}s."
                )
            time.sleep(poll_interval_s)
            body = self._get(f"{_STATEMENT_PATH}/{statement_id}")
        return body

    # -------------------------------------------------------------- Unity Catalog

    def list_catalogs(self) -> list[dict[str, Any]]:
        body = self._get(f"{_UC_BASE}/catalogs")
        return [
            {
                "name": c.get("name"),
                "comment": c.get("comment"),
                "owner": c.get("owner"),
                "catalog_type": c.get("catalog_type"),
            }
            for c in body.get("catalogs", [])
        ]

    def list_schemas(self, catalog: str) -> list[dict[str, Any]]:
        body = self._get(f"{_UC_BASE}/schemas", params={"catalog_name": catalog})
        return [
            {
                "name": s.get("name"),
                "full_name": s.get("full_name"),
                "comment": s.get("comment"),
                "owner": s.get("owner"),
            }
            for s in body.get("schemas", [])
        ]

    def list_tables(self, catalog: str, schema: str) -> list[dict[str, Any]]:
        body = self._get(
            f"{_UC_BASE}/tables",
            params={"catalog_name": catalog, "schema_name": schema},
        )
        return [
            {
                "name": t.get("name"),
                "full_name": t.get("full_name"),
                "table_type": t.get("table_type"),
                "data_source_format": t.get("data_source_format"),
                "comment": t.get("comment"),
                "owner": t.get("owner"),
            }
            for t in body.get("tables", [])
        ]

    def get_table(self, full_name: str) -> dict[str, Any]:
        body = self._get(f"{_UC_BASE}/tables/{full_name}")
        # Trim to fields useful for describe; keep raw under "raw" for power users.
        columns = [
            {
                "name": c.get("name"),
                "type_text": c.get("type_text"),
                "nullable": c.get("nullable"),
                "comment": c.get("comment"),
                "position": c.get("position"),
            }
            for c in body.get("columns", [])
        ]
        return {
            "full_name": body.get("full_name"),
            "table_type": body.get("table_type"),
            "data_source_format": body.get("data_source_format"),
            "comment": body.get("comment"),
            "owner": body.get("owner"),
            "columns": columns,
            "properties": body.get("properties"),
        }

    # ------------------------------------------------------------------ http core

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            resp = self._client.get(path, params=params)
        except httpx.HTTPError as e:
            raise DatabricksApiError(f"HTTP error GET {path}: {e}") from e
        return self._handle(resp, path)

    def _post(self, path: str, json_body: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = self._client.post(path, json=json_body)
        except httpx.HTTPError as e:
            raise DatabricksApiError(f"HTTP error POST {path}: {e}") from e
        return self._handle(resp, path)

    @staticmethod
    def _handle(resp: httpx.Response, path: str) -> dict[str, Any]:
        if resp.status_code >= 400:
            message = resp.text
            try:
                j = resp.json()
                message = j.get("message") or j.get("error") or message
            except Exception:
                pass
            raise DatabricksApiError(
                f"Databricks API {resp.status_code} on {path}: {message}",
                status_code=resp.status_code,
                body=resp.text,
            )
        try:
            return resp.json()
        except ValueError as e:
            raise DatabricksApiError(
                f"Non-JSON response from {path}: {resp.text[:200]}"
            ) from e
