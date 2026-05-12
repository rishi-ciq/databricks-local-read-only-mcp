"""Configuration loader: YAML file with named profiles.

The config file lives at ``~/.databricks-mcp/config.yaml`` by default,
overridable via the ``DATABRICKS_MCP_CONFIG`` env var.

Profile selection precedence:
    1. explicit ``--profile`` CLI flag (passed in by ``server.main``)
    2. ``DATABRICKS_MCP_PROFILE`` env var
    3. ``default_profile`` field in the YAML

Two auth methods are supported per profile:

* ``token``         — read a Personal Access Token from an env var named by
                      ``auth.token_env``. ``host`` must be set in the YAML.
* ``databricks_cli`` — delegate to a profile in ``~/.databrickscfg`` via the
                      Databricks SDK. ``host`` is sourced from that profile;
                      the SDK handles PAT/OAuth/Azure-CLI/etc. and refresh.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, Union

import httpx
import yaml
from pydantic import BaseModel, Field, ValidationError, model_validator

from .auth import DatabricksSdkAuth, StaticBearerAuth
from .errors import ConfigError

DEFAULT_CONFIG_PATH = Path.home() / ".databricks-mcp" / "config.yaml"


# ----------------------------------------------------------------- YAML schema


class TokenAuthConfig(BaseModel):
    method: Literal["token"] = "token"
    token_env: str = Field(
        ...,
        description="Name of the env var that holds the Databricks PAT.",
        min_length=1,
    )


class CliAuthConfig(BaseModel):
    method: Literal["databricks_cli"]
    cli_profile: str = Field(
        ...,
        description="Profile name in ~/.databrickscfg.",
        min_length=1,
    )


AuthConfig = Annotated[
    Union[TokenAuthConfig, CliAuthConfig],
    Field(discriminator="method"),
]


class ProfileConfig(BaseModel):
    host: str | None = Field(
        default=None,
        description="Workspace URL. Required for method=token; "
        "ignored for method=databricks_cli (sourced from ~/.databrickscfg).",
    )
    warehouse_id: str | None = None
    warehouse_name: str | None = Field(
        default=None,
        description="Look up the warehouse by name at startup. Ignored when "
        "warehouse_id (or http_path) is set.",
    )
    http_path: str | None = None
    auth: AuthConfig
    default_catalog: str | None = None
    max_rows: int = Field(default=1000, ge=1, le=100_000)

    @model_validator(mode="after")
    def _validate(self) -> "ProfileConfig":
        # Warehouse: either pin an id (directly or via http_path), or auto-
        # resolve at runtime (by name, or unique-warehouse discovery).
        if not self.warehouse_id and self.http_path:
            self.warehouse_id = self.http_path.rstrip("/").rsplit("/", 1)[-1]

        # Host validation depends on auth method.
        if isinstance(self.auth, TokenAuthConfig):
            if not self.host:
                raise ValueError("'host' is required when auth.method=token.")
            if not self.host.startswith(("http://", "https://")):
                raise ValueError(f"host must include scheme (got {self.host!r}).")
            self.host = self.host.rstrip("/")
        else:
            # databricks_cli: host comes from ~/.databrickscfg. If the user
            # specified one here too, normalize it but don't require it.
            if self.host:
                if not self.host.startswith(("http://", "https://")):
                    raise ValueError(f"host must include scheme (got {self.host!r}).")
                self.host = self.host.rstrip("/")
        return self


class AppConfig(BaseModel):
    default_profile: str | None = None
    profiles: dict[str, ProfileConfig]

    @model_validator(mode="after")
    def _check_profiles(self) -> "AppConfig":
        if not self.profiles:
            raise ValueError("At least one profile must be defined.")
        if self.default_profile and self.default_profile not in self.profiles:
            raise ValueError(
                f"default_profile '{self.default_profile}' is not in profiles."
            )
        return self


# --------------------------------------------------------------- runtime models


@dataclass
class ResolvedProfile:
    """A profile ready to be used by the client."""

    name: str
    host: str
    warehouse_id: str
    auth: httpx.Auth
    default_catalog: str | None
    max_rows: int
    auth_method: str  # "token" or "databricks_cli", for logging


# -------------------------------------------------------------------- loaders


def load_config(path: Path | str | None = None) -> AppConfig:
    """Load the YAML config file. Raises :class:`ConfigError` on any problem."""
    resolved_path = Path(
        path
        or os.environ.get("DATABRICKS_MCP_CONFIG")
        or DEFAULT_CONFIG_PATH
    ).expanduser()

    if not resolved_path.exists():
        raise ConfigError(
            f"Config file not found at {resolved_path}. "
            f"Create one or set DATABRICKS_MCP_CONFIG."
        )

    try:
        raw = yaml.safe_load(resolved_path.read_text())
    except yaml.YAMLError as e:
        raise ConfigError(f"Could not parse YAML at {resolved_path}: {e}") from e

    if not isinstance(raw, dict):
        raise ConfigError(f"Config root must be a mapping, got {type(raw).__name__}.")

    _default_auth_methods(raw)

    try:
        return AppConfig.model_validate(raw)
    except ValidationError as e:
        raise ConfigError(f"Invalid config at {resolved_path}:\n{e}") from e


def _default_auth_methods(raw: dict) -> None:
    """If a profile's auth block omits ``method``, default it to ``token`` so
    callers don't have to spell out the discriminator for the common case."""
    profiles = raw.get("profiles") or {}
    if not isinstance(profiles, dict):
        return
    for prof in profiles.values():
        if not isinstance(prof, dict):
            continue
        auth = prof.get("auth")
        if isinstance(auth, dict) and "method" not in auth:
            auth["method"] = "token"


def select_profile_name(config: AppConfig, requested: str | None = None) -> str:
    """Apply the --profile / env / default precedence and return a known name."""
    name = (
        requested
        or os.environ.get("DATABRICKS_MCP_PROFILE")
        or config.default_profile
    )
    if not name:
        raise ConfigError(
            "No profile specified. Pass --profile, set DATABRICKS_MCP_PROFILE, "
            "or set 'default_profile' in the config."
        )
    if name not in config.profiles:
        available = ", ".join(sorted(config.profiles)) or "(none)"
        raise ConfigError(
            f"Profile '{name}' not found. Available profiles: {available}."
        )
    return name


def resolve_auth(
    config: AppConfig, requested: str | None = None
) -> tuple[str, ProfileConfig, str, httpx.Auth, str]:
    """Build host + httpx.Auth for a profile, without resolving the warehouse.

    Returns ``(name, profile, host, auth, auth_method)``. Used by both the
    full ``resolve_profile`` and the warehouse-picker CLI modes.
    """
    name = select_profile_name(config, requested)
    profile = config.profiles[name]

    if isinstance(profile.auth, TokenAuthConfig):
        token = os.environ.get(profile.auth.token_env)
        if not token:
            raise ConfigError(
                f"Env var '{profile.auth.token_env}' is empty or unset. "
                f"It must contain the Databricks PAT for profile '{name}'."
            )
        assert profile.host is not None
        return name, profile, profile.host, StaticBearerAuth(token), "token"

    sdk_auth = DatabricksSdkAuth(profile.auth.cli_profile)
    host = profile.host or sdk_auth.host
    return (
        name,
        profile,
        host,
        sdk_auth,
        f"databricks_cli({profile.auth.cli_profile})",
    )


def resolve_profile(
    config: AppConfig, requested: str | None = None
) -> ResolvedProfile:
    """Select a profile and produce a runtime-ready :class:`ResolvedProfile`."""
    name, profile, host, auth, auth_method = resolve_auth(config, requested)

    warehouse_id = profile.warehouse_id or _discover_warehouse_id(
        name, host, auth, profile.warehouse_name
    )

    return ResolvedProfile(
        name=name,
        host=host,
        warehouse_id=warehouse_id,
        auth=auth,
        default_catalog=profile.default_catalog,
        max_rows=profile.max_rows,
        auth_method=auth_method,
    )


def _discover_warehouse_id(
    profile_name: str,
    host: str,
    auth: httpx.Auth,
    warehouse_name: str | None,
) -> str:
    """Auto-resolve a warehouse_id by name or by 'there's only one'."""
    # Local import: avoids module-level circular dependency with client.py.
    from .client import list_warehouses
    from .errors import DatabricksApiError

    try:
        warehouses = list_warehouses(host, auth)
    except DatabricksApiError as e:
        raise ConfigError(
            f"Profile '{profile_name}': could not auto-resolve warehouse_id "
            f"(no warehouse_id or http_path set). {e}"
        ) from e

    if warehouse_name:
        wn = warehouse_name.casefold()
        matches = [w for w in warehouses if (w.get("name") or "").casefold() == wn]
        if not matches:
            available = ", ".join(repr(w.get("name")) for w in warehouses) or "(none)"
            raise ConfigError(
                f"Profile '{profile_name}': no warehouse named "
                f"{warehouse_name!r} found. Available: {available}."
            )
        if len(matches) > 1:
            ids = ", ".join(w.get("id") or "?" for w in matches)
            raise ConfigError(
                f"Profile '{profile_name}': warehouse name {warehouse_name!r} "
                f"is ambiguous (matches: {ids}). Set warehouse_id directly."
            )
        return matches[0]["id"]

    if len(warehouses) == 0:
        raise ConfigError(
            f"Profile '{profile_name}': no SQL warehouses are visible to this "
            f"principal. Set warehouse_id in the YAML or request CAN VIEW on "
            f"a warehouse."
        )
    if len(warehouses) > 1:
        listing = "\n".join(
            f"  - id={w.get('id'):<20} name={w.get('name')!r:<32} state={w.get('state')}"
            for w in warehouses
        )
        raise ConfigError(
            f"Profile '{profile_name}': multiple SQL warehouses are visible; "
            f"set warehouse_id or warehouse_name in the YAML. Available:\n{listing}"
        )
    return warehouses[0]["id"]
