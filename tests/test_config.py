"""Tests for the YAML config loader and profile resolver."""

from __future__ import annotations

from pathlib import Path

import pytest

from databricks_mcp.auth import StaticBearerAuth
from databricks_mcp.config import AppConfig, load_config, resolve_profile
from databricks_mcp.errors import ConfigError

GOOD_YAML = """
default_profile: beta
profiles:
  beta:
    host: https://adb-1234567890123456.7.azuredatabricks.net
    warehouse_id: abcdef1234567890
    auth:
      method: token
      token_env: DATABRICKS_TOKEN_BETA
    default_catalog: client_catalog
    max_rows: 500
  prod:
    host: https://adb-prod.azuredatabricks.net
    http_path: /sql/1.0/warehouses/prodwarehouseid
    auth:
      token_env: DATABRICKS_TOKEN_PROD
"""


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(GOOD_YAML)
    return p


def test_load_config_parses(config_path: Path) -> None:
    cfg = load_config(config_path)
    assert isinstance(cfg, AppConfig)
    assert set(cfg.profiles) == {"beta", "prod"}
    # http_path -> warehouse_id derivation
    assert cfg.profiles["prod"].warehouse_id == "prodwarehouseid"


def test_load_config_strips_trailing_slash(tmp_path: Path) -> None:
    yaml_text = GOOD_YAML.replace(
        "https://adb-1234567890123456.7.azuredatabricks.net",
        "https://adb-1234567890123456.7.azuredatabricks.net/",
    )
    p = tmp_path / "config.yaml"
    p.write_text(yaml_text)
    cfg = load_config(p)
    assert cfg.profiles["beta"].host.endswith("net")
    assert not cfg.profiles["beta"].host.endswith("/")


def test_load_config_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


def test_load_config_invalid_yaml(tmp_path: Path) -> None:
    p = tmp_path / "bad.yaml"
    p.write_text("profiles: [::: not yaml")
    with pytest.raises(ConfigError, match="parse YAML"):
        load_config(p)


def test_load_config_validation_error(tmp_path: Path) -> None:
    p = tmp_path / "missing-host.yaml"
    p.write_text(
        """
profiles:
  beta:
    warehouse_id: abc
    auth:
      token_env: T
"""
    )
    with pytest.raises(ConfigError, match="Invalid config"):
        load_config(p)


def test_load_config_allows_omitting_warehouse(tmp_path: Path) -> None:
    """warehouse_id is now optional; it can be auto-resolved at runtime."""
    p = tmp_path / "no-wh.yaml"
    p.write_text(
        """
profiles:
  beta:
    host: https://x.cloud.databricks.com
    auth:
      token_env: T
"""
    )
    cfg = load_config(p)
    assert cfg.profiles["beta"].warehouse_id is None
    assert cfg.profiles["beta"].warehouse_name is None


def test_load_config_requires_scheme(tmp_path: Path) -> None:
    p = tmp_path / "no-scheme.yaml"
    p.write_text(
        """
profiles:
  beta:
    host: adb-1234.azuredatabricks.net
    warehouse_id: w
    auth:
      token_env: T
"""
    )
    with pytest.raises(ConfigError):
        load_config(p)


def test_load_config_default_profile_must_exist(tmp_path: Path) -> None:
    p = tmp_path / "bad-default.yaml"
    p.write_text(
        """
default_profile: nonexistent
profiles:
  beta:
    host: https://x.cloud.databricks.com
    warehouse_id: w
    auth:
      token_env: T
"""
    )
    with pytest.raises(ConfigError):
        load_config(p)


def test_resolve_profile_explicit(config_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABRICKS_TOKEN_PROD", "secret-prod")
    cfg = load_config(config_path)
    resolved = resolve_profile(cfg, requested="prod")
    assert resolved.name == "prod"
    assert isinstance(resolved.auth, StaticBearerAuth)
    assert resolved.warehouse_id == "prodwarehouseid"
    assert resolved.auth_method == "token"


def test_resolve_profile_falls_back_to_env(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABRICKS_TOKEN_BETA", "secret-beta")
    monkeypatch.setenv("DATABRICKS_MCP_PROFILE", "beta")
    cfg = load_config(config_path)
    resolved = resolve_profile(cfg)
    assert resolved.name == "beta"


def test_resolve_profile_falls_back_to_default(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DATABRICKS_MCP_PROFILE", raising=False)
    monkeypatch.setenv("DATABRICKS_TOKEN_BETA", "secret-beta")
    cfg = load_config(config_path)
    resolved = resolve_profile(cfg)
    assert resolved.name == "beta"  # default_profile: beta
    assert resolved.max_rows == 500


def test_resolve_profile_unknown_name(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABRICKS_TOKEN_BETA", "secret")
    cfg = load_config(config_path)
    with pytest.raises(ConfigError, match="not found"):
        resolve_profile(cfg, requested="qa")


def test_resolve_profile_missing_token_env(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DATABRICKS_TOKEN_BETA", raising=False)
    cfg = load_config(config_path)
    with pytest.raises(ConfigError, match="DATABRICKS_TOKEN_BETA"):
        resolve_profile(cfg, requested="beta")


def test_load_config_cli_auth_no_host_ok(tmp_path: Path) -> None:
    """For auth.method=databricks_cli, 'host' is optional (sourced from
    ~/.databrickscfg)."""
    p = tmp_path / "cli.yaml"
    p.write_text(
        """
profiles:
  via-cli:
    warehouse_id: w123
    auth:
      method: databricks_cli
      cli_profile: DEFAULT
"""
    )
    cfg = load_config(p)
    prof = cfg.profiles["via-cli"]
    assert prof.host is None
    assert prof.auth.cli_profile == "DEFAULT"  # type: ignore[union-attr]


def test_load_config_token_auth_requires_host(tmp_path: Path) -> None:
    p = tmp_path / "no-host.yaml"
    p.write_text(
        """
profiles:
  beta:
    warehouse_id: w
    auth:
      method: token
      token_env: T
"""
    )
    with pytest.raises(ConfigError, match="host"):
        load_config(p)


def test_resolve_profile_cli_uses_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """resolve_profile with databricks_cli builds a DatabricksSdkAuth and
    sources the host from the SDK config."""
    from databricks_mcp.auth import DatabricksSdkAuth

    fake_host = "https://dbc-cli-fake.cloud.databricks.com"

    class _FakeSdkCfg:
        def __init__(self, profile: str) -> None:
            self.host = fake_host
            self.profile = profile

        def authenticate(self) -> dict[str, str]:
            return {"Authorization": "Bearer fake-from-sdk"}

    # Patch the SDK Config import inside DatabricksSdkAuth.__init__.
    import databricks.sdk.core as sdk_core

    monkeypatch.setattr(sdk_core, "Config", _FakeSdkCfg)

    p = tmp_path / "cli.yaml"
    p.write_text(
        """
profiles:
  via-cli:
    warehouse_id: w123
    default_catalog: client_catalog
    auth:
      method: databricks_cli
      cli_profile: DEFAULT
"""
    )
    cfg = load_config(p)
    resolved = resolve_profile(cfg, requested="via-cli")

    assert resolved.name == "via-cli"
    assert resolved.host == fake_host
    assert isinstance(resolved.auth, DatabricksSdkAuth)
    assert resolved.auth_method == "databricks_cli(DEFAULT)"


def test_resolve_profile_auto_warehouse_single(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If only one warehouse is visible and YAML omits warehouse_id, use it."""
    p = tmp_path / "auto.yaml"
    p.write_text(
        """
profiles:
  beta:
    host: https://x.cloud.databricks.com
    auth:
      token_env: T
"""
    )
    monkeypatch.setenv("T", "tok")
    import databricks_mcp.config as cfg_mod

    monkeypatch.setattr(
        cfg_mod,
        "_discover_warehouse_id",
        lambda *a, **kw: "auto-resolved-warehouse",
    )
    cfg = load_config(p)
    resolved = resolve_profile(cfg, requested="beta")
    assert resolved.warehouse_id == "auto-resolved-warehouse"


def test_discover_warehouse_id_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    from databricks_mcp.auth import StaticBearerAuth
    from databricks_mcp.config import _discover_warehouse_id
    import databricks_mcp.config as cfg_mod

    monkeypatch.setattr(
        cfg_mod,
        "list_warehouses",
        # Patched via the local-imported name in config._discover_warehouse_id;
        # instead patch the function in client module which it imports.
        lambda *a, **kw: [
            {"id": "w-a", "name": "Shared", "state": "RUNNING"},
            {"id": "w-b", "name": "Personal", "state": "STOPPED"},
        ],
        raising=False,
    )
    # _discover_warehouse_id imports list_warehouses from client module
    # locally; patch there instead.
    import databricks_mcp.client as client_mod

    monkeypatch.setattr(
        client_mod,
        "list_warehouses",
        lambda host, auth: [
            {"id": "w-a", "name": "Shared", "state": "RUNNING"},
            {"id": "w-b", "name": "Personal", "state": "STOPPED"},
        ],
    )
    wid = _discover_warehouse_id(
        "beta", "https://x", StaticBearerAuth("t"), warehouse_name="personal"
    )
    assert wid == "w-b"  # case-insensitive match


def test_discover_warehouse_id_no_match(monkeypatch: pytest.MonkeyPatch) -> None:
    from databricks_mcp.auth import StaticBearerAuth
    from databricks_mcp.config import _discover_warehouse_id
    import databricks_mcp.client as client_mod

    monkeypatch.setattr(
        client_mod,
        "list_warehouses",
        lambda host, auth: [{"id": "w-a", "name": "Shared", "state": "RUNNING"}],
    )
    with pytest.raises(ConfigError, match="no warehouse named"):
        _discover_warehouse_id(
            "beta", "https://x", StaticBearerAuth("t"), warehouse_name="nonexistent"
        )


def test_discover_warehouse_id_multiple_no_name(monkeypatch: pytest.MonkeyPatch) -> None:
    from databricks_mcp.auth import StaticBearerAuth
    from databricks_mcp.config import _discover_warehouse_id
    import databricks_mcp.client as client_mod

    monkeypatch.setattr(
        client_mod,
        "list_warehouses",
        lambda host, auth: [
            {"id": "w-a", "name": "Shared", "state": "RUNNING"},
            {"id": "w-b", "name": "Personal", "state": "RUNNING"},
        ],
    )
    with pytest.raises(ConfigError, match="multiple SQL warehouses"):
        _discover_warehouse_id("beta", "https://x", StaticBearerAuth("t"), warehouse_name=None)


def test_discover_warehouse_id_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    from databricks_mcp.auth import StaticBearerAuth
    from databricks_mcp.config import _discover_warehouse_id
    import databricks_mcp.client as client_mod

    monkeypatch.setattr(client_mod, "list_warehouses", lambda host, auth: [])
    with pytest.raises(ConfigError, match="no SQL warehouses are visible"):
        _discover_warehouse_id("beta", "https://x", StaticBearerAuth("t"), warehouse_name=None)


def test_resolve_profile_no_default_and_no_request(tmp_path: Path) -> None:
    p = tmp_path / "no-default.yaml"
    p.write_text(
        """
profiles:
  only:
    host: https://x.cloud.databricks.com
    warehouse_id: w
    auth:
      token_env: T
"""
    )
    cfg = load_config(p)
    with pytest.raises(ConfigError, match="No profile specified"):
        resolve_profile(cfg)
