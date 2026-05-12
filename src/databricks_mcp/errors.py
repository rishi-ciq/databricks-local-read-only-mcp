class DatabricksMcpError(Exception):
    """Base class for all databricks-mcp errors."""


class ReadOnlyViolation(DatabricksMcpError, ValueError):
    """Raised when SQL is rejected by the read-only guard."""


class ConfigError(DatabricksMcpError):
    """Raised for invalid or missing configuration."""


class DatabricksApiError(DatabricksMcpError):
    """Raised when the Databricks REST API returns an error."""

    def __init__(self, message: str, status_code: int | None = None, body: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body
