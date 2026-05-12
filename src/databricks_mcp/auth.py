"""httpx auth flows for Databricks.

Two flavours:

* :class:`StaticBearerAuth` — a fixed PAT (used by the legacy ``token``
  auth method).
* :class:`DatabricksSdkAuth` — delegates to ``databricks.sdk.core.Config``
  per request, so OAuth U2M / M2M / Azure CLI tokens are refreshed by the
  SDK as needed.
"""

from __future__ import annotations

from typing import Generator

import httpx

from .errors import ConfigError


class StaticBearerAuth(httpx.Auth):
    """Send a fixed ``Authorization: Bearer <token>`` on every request."""

    def __init__(self, token: str):
        self._token = token

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        request.headers["Authorization"] = f"Bearer {self._token}"
        yield request


class DatabricksSdkAuth(httpx.Auth):
    """Authenticate via a profile in ``~/.databrickscfg``.

    The Databricks SDK's :class:`Config` object resolves credentials from the
    named profile (PAT, OAuth U2M, Azure CLI, etc.) and caches/refreshes them
    on its own. We just ask it for the request headers on each call.
    """

    def __init__(self, cli_profile: str):
        # Import here so the dependency is only required when the user picks
        # the databricks_cli auth method.
        try:
            from databricks.sdk.core import Config
        except ImportError as e:  # pragma: no cover - covered by package install
            raise ConfigError(
                "databricks-sdk is required for auth.method=databricks_cli. "
                "Install with: pip install databricks-sdk"
            ) from e

        try:
            self._config = Config(profile=cli_profile)
        except Exception as e:
            raise ConfigError(
                f"Could not initialize Databricks SDK Config for profile "
                f"'{cli_profile}': {e}"
            ) from e
        self._profile_name = cli_profile

    @property
    def host(self) -> str:
        """Workspace host as configured in ~/.databrickscfg for this profile."""
        host = self._config.host
        if not host:
            raise ConfigError(
                f"~/.databrickscfg profile '{self._profile_name}' has no host. "
                f"Run: databricks auth login --profile {self._profile_name}"
            )
        return host.rstrip("/")

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        try:
            headers = self._config.authenticate()
        except Exception as e:
            raise ConfigError(
                f"Databricks SDK could not authenticate profile "
                f"'{self._profile_name}': {e}. "
                f"Try: databricks auth login --profile {self._profile_name}"
            ) from e
        for k, v in headers.items():
            request.headers[k] = v
        yield request
