"""stdio MCP server entrypoint, plus a couple of one-shot CLI helpers.

Run modes:
    databricks-readonly-mcp [--profile NAME]
        Start the MCP server over stdio.

    databricks-readonly-mcp --list-warehouses [--profile NAME]
        Print the SQL warehouses visible to the profile, with state, then exit.

    databricks-readonly-mcp --pick-warehouse [--profile NAME]
        Same listing, then prompt for a selection and print a YAML snippet
        ready to paste into config.yaml. Requires a TTY.
"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Any

from mcp.server.fastmcp import FastMCP

from .client import DatabricksReadClient, list_warehouses
from .config import (
    load_config,
    resolve_auth,
    resolve_profile,
)
from .errors import DatabricksMcpError
from .tools import register_tools

log = logging.getLogger("databricks_mcp")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="databricks-readonly-mcp",
        description="Read-only Databricks MCP server (stdio) + warehouse picker.",
    )
    parser.add_argument(
        "--profile",
        help="Profile name from the config file. "
        "Overrides DATABRICKS_MCP_PROFILE and the file's default_profile.",
    )
    parser.add_argument(
        "--config",
        help="Path to config YAML. Overrides DATABRICKS_MCP_CONFIG. "
        "Defaults to ~/.databricks-mcp/config.yaml.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--list-warehouses",
        action="store_true",
        help="Print the SQL warehouses for the selected profile and exit.",
    )
    mode.add_argument(
        "--pick-warehouse",
        action="store_true",
        help="Interactively pick a warehouse and print a YAML snippet to paste.",
    )
    return parser


# ----------------------------------------------------------------------- modes


def _sort_warehouses(warehouses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """RUNNING first, then STARTING, then everything else, alphabetical inside each group."""
    priority = {"RUNNING": 0, "STARTING": 1, "STOPPING": 2, "STOPPED": 3, "DELETED": 4}
    return sorted(
        warehouses,
        key=lambda w: (priority.get(w.get("state") or "", 99), (w.get("name") or "").lower()),
    )


def _print_warehouses_table(warehouses: list[dict[str, Any]]) -> None:
    if not warehouses:
        print("  (no warehouses visible to this profile)", file=sys.stderr)
        return
    name_w = max((len(w.get("name") or "") for w in warehouses), default=4)
    id_w = max((len(w.get("id") or "") for w in warehouses), default=2)
    print(f"  {'#':>3}  {'name'.ljust(name_w)}  {'state'.ljust(9)}  {'id'.ljust(id_w)}  type", file=sys.stderr)
    print(f"  {'-'*3}  {'-'*name_w}  {'-'*9}  {'-'*id_w}  ----", file=sys.stderr)
    for i, w in enumerate(warehouses, start=1):
        print(
            f"  {i:>3}  {(w.get('name') or '').ljust(name_w)}  "
            f"{(w.get('state') or '?').ljust(9)}  {(w.get('id') or '').ljust(id_w)}  "
            f"{w.get('warehouse_type') or ''}",
            file=sys.stderr,
        )


def _mode_list_warehouses(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    name, _profile, host, auth, auth_method = resolve_auth(cfg, requested=args.profile)
    print(f"Profile '{name}' [{auth_method}] @ {host}", file=sys.stderr)
    warehouses = _sort_warehouses(list_warehouses(host, auth))
    _print_warehouses_table(warehouses)
    return 0


def _mode_pick_warehouse(args: argparse.Namespace) -> int:
    if not sys.stdin.isatty():
        print(
            "--pick-warehouse needs a TTY (interactive prompt). "
            "Use --list-warehouses for non-interactive output.",
            file=sys.stderr,
        )
        return 2

    cfg = load_config(args.config)
    name, _profile, host, auth, auth_method = resolve_auth(cfg, requested=args.profile)
    print(f"Profile '{name}' [{auth_method}] @ {host}", file=sys.stderr)
    warehouses = _sort_warehouses(list_warehouses(host, auth))
    _print_warehouses_table(warehouses)
    if not warehouses:
        return 1

    while True:
        choice = input("\nPick a warehouse by number (q to quit): ").strip()
        if choice.lower() in {"q", "quit", ""}:
            print("Cancelled.", file=sys.stderr)
            return 1
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(warehouses):
                picked = warehouses[idx - 1]
                break
        print(f"  Not a valid choice. Enter 1-{len(warehouses)} or 'q'.", file=sys.stderr)

    snippet = (
        f"\n# Paste under the '{name}' profile in your config.yaml:\n"
        f"warehouse_id: {picked['id']}        # {picked['name']} [{picked.get('state')}]\n"
        f"# or, equivalently:\n"
        f"# warehouse_name: {picked['name']}\n"
    )
    print(snippet)
    return 0


# ---------------------------------------------------------------------- server


def main() -> None:
    args = _build_parser().parse_args()

    # MCP stdio uses stdout for JSON-RPC, so route all logs to stderr.
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    try:
        if args.list_warehouses:
            sys.exit(_mode_list_warehouses(args))
        if args.pick_warehouse:
            sys.exit(_mode_pick_warehouse(args))

        cfg = load_config(args.config)
        profile = resolve_profile(cfg, requested=args.profile)
    except DatabricksMcpError as e:
        log.error("Startup failed: %s", e)
        sys.exit(2)

    log.info(
        "Starting databricks-readonly-mcp [profile=%s host=%s warehouse=%s catalog=%s max_rows=%d]",
        profile.name,
        profile.host,
        profile.warehouse_id,
        profile.default_catalog,
        profile.max_rows,
    )

    client = DatabricksReadClient(profile)
    mcp = FastMCP(
        name="databricks-readonly-mcp",
        instructions=(
            "Read-only Databricks access. Use list_catalogs / list_schemas / "
            "list_tables / describe_table to explore Unity Catalog, and run_sql "
            "for SELECT-style queries. Writes are rejected before being sent."
        ),
    )
    register_tools(mcp, client)
    try:
        mcp.run(transport="stdio")
    finally:
        client.close()


if __name__ == "__main__":
    main()
