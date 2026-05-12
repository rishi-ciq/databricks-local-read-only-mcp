# Databricks Read-Only MCP Server — Plan & Decisions

This is the design record for the repo. It captures *what was decided*,
*what was built*, and *what we explicitly left out*. The README is the
user-facing surface; this file is the rationale.

## Context

We wanted an MCP server that lets an LLM (Claude Code, Claude Desktop)
inspect Databricks safely — browse Unity Catalog and run ad-hoc `SELECT`
queries — with a hard guarantee that no statement can write, mutate,
drop, or change session state.

The neoiq-data-platform repo already had a Databricks REST client
(`scripts/dbx_rest_client.py`) and a SQL-connector query runner
(`dagster_code/utils/databricks_query_runner.py`), but both were embedded
in data-platform code, did no statement filtering, and weren't packaged
for reuse. This is a **standalone repo** so it has no coupling to that
codebase, can be installed independently (`pip install -e .` /
eventually `uvx databricks-readonly-mcp`), and isn't accidentally given
write paths by a future refactor.

**Outcome:** a `databricks-readonly-mcp` package, runnable as
`python -m databricks_mcp` over stdio, exposing read-only Unity Catalog
browse tools and a SQL execution tool that is gated by an AST allow-list.
Operationally backstopped by a read-only Databricks principal (or just by
the OAuth-logged-in user's existing grants).

## Decisions

| Decision                 | Choice                                                 |
|--------------------------|--------------------------------------------------------|
| Repo layout              | Brand-new standalone repo (`databricks-readonly-mcp-server`) |
| Tool surfaces            | (1) Read-only SQL execution, (2) Unity Catalog browse  |
| SQL guard                | sqlglot AST allow-list + (recommended) read-only principal |
| Transport                | stdio only                                             |
| Config                   | YAML file with named profiles                          |
| Auth methods             | `token` (PAT in env var) **and** `databricks_cli` (delegates to `~/.databrickscfg` via Databricks SDK) |
| Warehouse selection      | `warehouse_id` ▶ `http_path` ▶ `warehouse_name` ▶ auto-pick |
| Multi-environment usage  | One MCP server entry per profile (`databricks-beta` and `databricks-prod` in Claude Code's `mcpServers` config) |

### Why two auth methods

- `token`: works in CI / headless boxes where there is no
  `~/.databrickscfg`. Reads a PAT from an env var named by `token_env`.
  Never stores the secret in the YAML.
- `databricks_cli`: laptop / interactive use. Delegates to a profile in
  `~/.databrickscfg` via `databricks.sdk.core.Config`. PAT, OAuth U2M,
  Azure CLI, etc. all work, and the SDK refreshes OAuth tokens. Host
  comes from `~/.databrickscfg` so the YAML stays terse.

### Why CTEs are allowed (and what isn't)

The guard recurses into `WITH … <inner>` and validates the inner
statement, so `WITH x AS (SELECT …) SELECT * FROM x` passes while
`WITH x AS (SELECT …) INSERT …` is blocked. Same recursion for
`EXPLAIN` and set operations (`UNION` / `INTERSECT` / `EXCEPT`).

`SHOW` and `EXPLAIN` fall back to `Command` nodes in sqlglot's
Databricks dialect — the guard whitelists those two verbs explicitly and
re-parses `EXPLAIN`'s body for validation. Anything else that lands as a
raw `Command` is rejected.

## Repo layout

```
databricks-readonly-mcp-server/
├── pyproject.toml          # hatchling; entry point databricks-readonly-mcp
├── README.md               # user-facing docs
├── docs/PLAN.md            # this file
├── examples/
│   └── config.example.yaml # template with beta + prod profiles
├── src/databricks_mcp/
│   ├── __init__.py
│   ├── __main__.py         # `python -m databricks_mcp` -> server.main()
│   ├── server.py           # stdio entrypoint + --list-warehouses / --pick-warehouse modes
│   ├── tools.py            # FastMCP tool registration
│   ├── client.py           # DatabricksReadClient + list_warehouses helper
│   ├── sql_guard.py        # assert_readonly: sqlglot AST allow-list
│   ├── config.py           # YAML loader, profile + auth + warehouse resolution
│   ├── auth.py             # StaticBearerAuth, DatabricksSdkAuth (httpx.Auth flavours)
│   └── errors.py           # typed exceptions
└── tests/                  # 95 tests across guard / config / client / tools / server modes
    ├── test_sql_guard.py
    ├── test_config.py
    ├── test_client.py
    ├── test_tools.py
    └── test_server_modes.py
```

## Configuration

**Location:** `~/.databricks-mcp/config.yaml` by default; override with
`DATABRICKS_MCP_CONFIG=/path/to/file`. Profile selected via
`--profile <name>` CLI flag, `DATABRICKS_MCP_PROFILE` env var, or
`default_profile` in the YAML — in that order.

**Schema** (Pydantic v2, see `src/databricks_mcp/config.py`):

```yaml
default_profile: beta
profiles:
  beta:
    # warehouse picker — pick one (or omit for auto):
    warehouse_id: bd6e1945574f6d03      # 1. pin directly (fastest)
    # warehouse_name: esm_etl_wh        # 2. resolve at startup via API
    # http_path: /sql/1.0/warehouses/…  # 3. http_path -> warehouse_id
    # (omit all) -> 4. auto-pick the single visible warehouse

    default_catalog: client_catalog
    max_rows: 1000
    auth:
      method: databricks_cli            # or: token
      cli_profile: ciq-beta             # name in ~/.databrickscfg
      # token_env: DATABRICKS_TOKEN_BETA  # when method=token
```

Secrets (PATs) are **never** stored in the YAML — only the *name* of the
env var (for `method: token`) or the cli profile name (for
`method: databricks_cli`).

## Components

### `sql_guard.py` — `assert_readonly(sql)`

Uses `sqlglot.parse(sql, read="databricks")`. Raises
`ReadOnlyViolation` (subclass of `ValueError`) with a clear message on
any failure.

**Rules:**
1. Empty / whitespace SQL → reject.
2. `sqlglot.parse` raises → reject ("could not parse — refusing for safety").
3. More than one statement → reject.
4. Root must be one of: `Select`, `SetOperation`, `Describe`, or a
   `Command` whose verb is `SHOW` or `EXPLAIN`.
5. For `Command(EXPLAIN, body)`: re-parse the body and recurse.
6. Deep walk: reject any of `Insert`, `Update`, `Delete`, `Merge`,
   `Drop`, `Create`, `Alter`, `AlterColumn`, `TruncateTable`, `Use`,
   `Set`, `SetItem`, `Pragma`, `Copy`, `Grant`, `Revoke` appearing
   *anywhere* in the tree.

Test coverage: 50 cases including CTE-wrapped writes
(`WITH x AS (DELETE …)`), comment-prefixed writes
(`/* SELECT */ DROP …`), `EXPLAIN <write>`, multi-statement bodies,
`MERGE`, `USE CATALOG`, `SET`, `REFRESH`, `OPTIMIZE`, `VACUUM`,
unparseable junk.

### `auth.py` — httpx auth flavours

- `StaticBearerAuth(token)` — fixed `Authorization: Bearer <token>` on
  every request. Used by `auth.method: token`.
- `DatabricksSdkAuth(cli_profile)` — wraps `databricks.sdk.core.Config`
  per request, so OAuth U2M / M2M / Azure CLI tokens are refreshed by
  the SDK. Exposes `.host` so the config layer can read the workspace
  host from `~/.databrickscfg`.

### `config.py` — loader + resolution

Discriminated union (`method: token | databricks_cli`) via Pydantic
discriminator on the `auth` sub-object. `load_config` injects
`method: token` as a default when omitted, for backward compatibility.

`select_profile_name(config, requested) -> str` applies the
flag/env/default precedence.

`resolve_auth(config, requested) -> (name, profile, host, auth, auth_method)`
builds the httpx auth and host without resolving the warehouse. Used by
`resolve_profile` *and* by the warehouse-picker CLI modes.

`resolve_profile(config, requested) -> ResolvedProfile` adds warehouse
resolution. Picks `profile.warehouse_id` if set, otherwise calls
`_discover_warehouse_id` which:
- lists warehouses via `/api/2.0/sql/warehouses`,
- filters by `warehouse_name` (case-insensitive) if provided,
- accepts a single-warehouse-only-option auto-pick,
- errors with the full list otherwise.

### `client.py` — `DatabricksReadClient` + `list_warehouses`

Thin sync httpx-based client. Constructor takes a `ResolvedProfile`
which carries an `httpx.Auth` instance, so the same client works for
both PAT and SDK-driven auth without branching.

Methods (all read-only):

| Method                  | Endpoint                                       |
|-------------------------|------------------------------------------------|
| `execute_statement`     | `POST /api/2.0/sql/statements` + poll          |
| `list_catalogs`         | `GET /api/2.1/unity-catalog/catalogs`          |
| `list_schemas`          | `GET /api/2.1/unity-catalog/schemas`           |
| `list_tables`           | `GET /api/2.1/unity-catalog/tables`            |
| `get_table`             | `GET /api/2.1/unity-catalog/tables/{full_name}`|

`list_warehouses(host, auth)` is also exposed as a top-level helper so
`config._discover_warehouse_id` and the CLI helper modes can call it
without needing a client (chicken-and-egg: we don't yet know
`warehouse_id`).

`execute_statement` calls the Statement Execution API with
`wait_timeout=30s`, `disposition=INLINE`, `format=JSON_ARRAY`, and
`row_limit` clamped to the profile's `max_rows`. Polls if
`PENDING`/`RUNNING` is returned; gives up after 5 minutes.

### `tools.py` — MCP tools

All tools are sync; the MCP stdio server is single-threaded.

| Tool             | Args                                | Notes                                                                                          |
|------------------|-------------------------------------|------------------------------------------------------------------------------------------------|
| `run_sql`        | `query: str, row_limit?: int`       | Calls `assert_readonly` first; returns `{error: "ReadOnlyViolation", message: …}` on rejection. |
| `list_catalogs`  | —                                   | Returns `{catalogs: […]}`.                                                                     |
| `list_schemas`   | `catalog: str`                      | Returns `{schemas: […]}`.                                                                      |
| `list_tables`    | `catalog: str, schema: str`         | Returns `{tables: […]}`.                                                                       |
| `describe_table` | `full_name: str`                    | Returns column-level metadata.                                                                 |

No mutable session state, no `set_default_profile` — the server is
stateless.

### `server.py` — stdio entrypoint + CLI helper modes

Three modes from a single argument parser:

| Invocation                                              | Behavior                                                                    |
|---------------------------------------------------------|-----------------------------------------------------------------------------|
| `databricks-readonly-mcp [--profile NAME]`              | Start the MCP server over stdio. Default.                                   |
| `databricks-readonly-mcp --list-warehouses [...]`       | Print the visible SQL warehouses with state and exit. Non-interactive.      |
| `databricks-readonly-mcp --pick-warehouse [...]`        | Print the list, prompt for a selection, print a YAML snippet to paste. TTY only. |

The helper modes exist because `~/.databrickscfg`-authenticated users
often see many warehouses in a workspace; auto-pick fails with the full
list and is hostile to discover. These modes are one-shot CLI helpers,
not new MCP tools — they don't affect the running server's tool surface.

## Multi-environment pattern (Claude Code)

One MCP server entry per profile in `~/.claude.json`:

```json
{
  "mcpServers": {
    "databricks-beta": {
      "command": "<repo>/.venv/bin/databricks-readonly-mcp",
      "args": ["--profile", "beta"]
    },
    "databricks-prod": {
      "command": "<repo>/.venv/bin/databricks-readonly-mcp",
      "args": ["--profile", "prod"]
    }
  }
}
```

Tools are namespaced by server name (`mcp__databricks-beta__run_sql` vs
`mcp__databricks-prod__run_sql`), so Claude can't silently target the
wrong environment. Each process is ~30 MB resident — running both is
cheap. This is the MCP idiom (one server per resource) and was chosen
over a single server with a per-call `profile` argument for that
namespacing reason.

## Read-only Databricks principal (recommended, documented in README)

The AST guard is robust but software. The README points operators at a
defense-in-depth principal:

```sql
GRANT USE CATALOG ON CATALOG client_catalog TO `databricks-mcp-readonly`;
GRANT USE SCHEMA  ON ALL SCHEMAS IN CATALOG client_catalog TO `databricks-mcp-readonly`;
GRANT SELECT      ON ALL TABLES  IN CATALOG client_catalog TO `databricks-mcp-readonly`;
GRANT CAN USE     ON WAREHOUSE <warehouse_id>             TO `databricks-mcp-readonly`;
-- explicitly: no MODIFY, no CREATE, no warehouse mgmt.
```

For laptop/interactive use, OAuth-via-`databricks auth login` against a
user account with similarly narrow grants is the equivalent.

## Verification (live, against real workspaces)

| Check                                                                                | beta | prod |
|--------------------------------------------------------------------------------------|------|------|
| `databricks_cli` auth via SDK                                                        | ✅   | ✅   |
| `list_catalogs`                                                                      | ✅ 15 catalogs | ✅ 10 catalogs |
| `list_schemas`                                                                       | ✅   | ✅ 180 schemas in `client_catalog` |
| `run_sql("SELECT current_user(), current_timestamp()")`                              | ✅   | ✅   |
| `--list-warehouses`                                                                  | ✅ 14 warehouses listed (RUNNING first) | ✅ 40 warehouses listed |
| Read-only guard blocks `DROP TABLE …` before HTTP                                    | ✅   | ✅   |
| Test suite (`pytest`)                                                                | 95/95 passing | — |

## Out of scope (v1)

- Job / cluster / warehouse management tools — not exposed.
- HTTP / SSE transport — stdio only.
- Multi-statement bodies, transactions — refused.
- dbt artifact lookup (was tentatively scoped, dropped) — can be added
  later if there's demand.
- Anything that writes, anywhere — refused.

## Notable adjustments from the original design sketch

- **sqlglot 30 renamed `AlterTable` → `Alter`** — forbidden list updated.
- **Databricks dialect parses `SHOW`/`EXPLAIN` as `Command` nodes**
  (not dedicated `Show` / wrapped `Select`). The guard handles `Command`
  explicitly: `SHOW` is allowed; `EXPLAIN` is recursed; anything else
  with a `Command` root is rejected.
- **`Union/Intersect/Except`** covered via their shared
  `SetOperation` base class.
- **`databricks_cli` auth method added after v1 scoping** — the original
  plan was PAT-only. Adding SDK-delegated auth removed the need to
  manage PAT env vars at all on developer laptops.
- **`warehouse_id` made optional** — original plan required pinning.
  Auto-discover / `warehouse_name` / `--list-warehouses` /
  `--pick-warehouse` were added when prod turned out to have 40+
  warehouses and asking users to know an ID up-front was hostile.
- **All logs go to stderr** — stdout is reserved for JSON-RPC under
  stdio transport.
