"""Configuration settings for the ServiceNow MCP server."""

import math
import re
from functools import cached_property
from typing import ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEFAULT_DATE_FILTER_REQUIRED_TABLES = (
    "syslog,sys_audit,syslog_transaction,sys_email_log"
)


def _https_origin(value: str, name: str) -> str:
    """Return an HTTPS origin without a trailing slash, or reject the value."""
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise ValueError("Invalid ServiceNow HTTPS origin") from None
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
        or any(char.isspace() for char in value)
        or (port is not None and port == 0)
    ):
        raise ValueError(
            f"{name} must be an https:// origin without credentials, path or query"
        )
    return value.rstrip("/")


class Settings(BaseSettings):
    """ServiceNow MCP server configuration loaded from environment variables."""

    servicenow_instance_url: str
    servicenow_username: str = ""
    servicenow_password: SecretStr = SecretStr("")
    servicenow_api_key: SecretStr = SecretStr("")
    servicenow_oauth_client_id: str
    servicenow_oauth_scope: str = "useraccount"
    servicenow_oauth_redirect_uri: str = "http://127.0.0.1:8765/oauth/callback"
    servicenow_oauth_timeout_seconds: int = 180
    servicenow_oauth_cache: Literal["memory", "os"] = "memory"
    mcp_tool_package: str = "readonly"
    servicenow_env: str = "prod"
    max_row_limit: int = 100
    date_filter_required_tables: str = _DEFAULT_DATE_FILTER_REQUIRED_TABLES
    httpx_timeout_seconds: float = 30.0
    metadata_cache_ttl_seconds: int = 300
    update_set_allowed_sources: dict[str, list[str]] = {}

    sentry_dsn: str = ""
    sentry_environment: str = ""

    model_config: ClassVar[SettingsConfigDict] = SettingsConfigDict(
        env_file=[".env", ".env.local"],
        env_file_encoding="utf-8",
        env_prefix="",
        extra="ignore",
        hide_input_in_errors=True,
    )

    @field_validator("servicenow_instance_url")
    @classmethod
    def strip_trailing_slash(cls, v: str) -> str:
        """Strip trailing slash and validate HTTPS scheme."""
        return _https_origin(v, "servicenow_instance_url")

    @field_validator("update_set_allowed_sources")
    @classmethod
    def validate_update_set_sources(
        cls, v: dict[str, list[str]]
    ) -> dict[str, list[str]]:
        """Require exact target origins and sys_update_set_source sys_ids."""
        approved: dict[str, list[str]] = {}
        for target, sources in v.items():
            origin = _https_origin(target, "Each update_set_allowed_sources key")
            if origin in approved:
                raise ValueError("update_set_allowed_sources repeats a target origin")
            if not all(re.fullmatch(r"[0-9a-f]{32}", source) for source in sources):
                raise ValueError(
                    "update_set_allowed_sources values must be lists of sys_update_set_source sys_ids"
                )
            approved[origin] = sources
        return approved

    @model_validator(mode="after")
    def validate_auth_credentials(self) -> Settings:
        """Reject authentication settings unsupported by public OAuth."""
        if (
            self.servicenow_api_key.get_secret_value()
            or self.servicenow_username
            or self.servicenow_password.get_secret_value()
        ):
            raise ValueError(
                "Basic Auth and API keys are no longer supported. Remove SERVICENOW_USERNAME, "
                "SERVICENOW_PASSWORD and SERVICENOW_API_KEY; configure ServiceNow OAuth authorization-code flow.",
            )
        return self

    @field_validator("servicenow_oauth_client_id")
    @classmethod
    def validate_oauth_client_id(cls, v: str) -> str:
        """Require a non-empty printable ASCII client ID."""
        if (
            not v.strip()
            or not v.isascii()
            or any(ord(char) < 32 or ord(char) == 127 for char in v)
        ):
            raise ValueError("OAuth client ID must be non-empty printable ASCII")
        return v.strip()

    @field_validator("servicenow_oauth_scope")
    @classmethod
    def validate_oauth_scope(cls, v: str) -> str:
        """Require one or more printable ASCII OAuth scope tokens."""
        if not re.fullmatch(
            r"[\x21\x23-\x5B\x5D-\x7E]+(?: [\x21\x23-\x5B\x5D-\x7E]+)*", v
        ):
            raise ValueError(
                "OAuth scope must contain printable ASCII scope tokens separated by single spaces"
            )
        return v

    @field_validator("servicenow_oauth_redirect_uri")
    @classmethod
    def validate_oauth_redirect(cls, v: str) -> str:
        """Accept only the fixed callback path on an explicit IPv4 loopback port."""
        try:
            url = urlsplit(v)
            port = url.port
        except ValueError:
            raise ValueError("Invalid OAuth loopback redirect URI") from None
        if (
            url.scheme != "http"
            or url.hostname != "127.0.0.1"
            or port is None
            or not 1024 <= port <= 65535
            or v != f"http://127.0.0.1:{port}/oauth/callback"
        ):
            raise ValueError(
                "OAuth redirect URI must be http://127.0.0.1:<port>/oauth/callback (port 1024-65535)"
            )
        return v

    @field_validator("servicenow_oauth_timeout_seconds")
    @classmethod
    def validate_oauth_timeout(cls, v: int) -> int:
        """Bound the interactive authorization wait."""
        if not 1 <= v <= 600:
            raise ValueError("OAuth timeout must be between 1 and 600 seconds")
        return v

    @field_validator("max_row_limit")
    @classmethod
    def validate_max_row_limit(cls, v: int) -> int:
        """Ensure max_row_limit is between 1 and 10000."""
        if v < 1 or v > 10000:
            raise ValueError("max_row_limit must be between 1 and 10000")
        return v

    @field_validator("httpx_timeout_seconds")
    @classmethod
    def validate_httpx_timeout(cls, v: float) -> float:
        """Ensure httpx_timeout_seconds is finite and between 1.0 and 600.0."""
        if not math.isfinite(v) or v < 1.0 or v > 600.0:
            raise ValueError("httpx_timeout_seconds must be between 1.0 and 600.0")
        return v

    @field_validator("metadata_cache_ttl_seconds")
    @classmethod
    def validate_metadata_cache_ttl(cls, v: int) -> int:
        """Ensure metadata_cache_ttl_seconds is between 1 second and 24 hours."""
        if v < 1 or v > 86400:
            raise ValueError("metadata_cache_ttl_seconds must be between 1 and 86400")
        return v

    @field_validator("mcp_tool_package")
    @classmethod
    def validate_mcp_tool_package(cls, v: str) -> str:
        """Validate mcp_tool_package against known packages or comma-separated groups."""
        from servicenow_mcp.packages import get_package

        try:
            get_package(v)
        except ValueError as e:
            raise ValueError(f"Invalid mcp_tool_package: {e}") from e
        return v

    @field_validator("servicenow_env")
    @classmethod
    def validate_environment(cls, value: str) -> str:
        normalized = value.lower()
        if normalized not in {"dev", "test", "prod", "production"}:
            raise ValueError("Environment must be dev, test, or prod.")
        return "prod" if normalized == "production" else normalized

    @cached_property
    def date_filter_required_table_set(self) -> frozenset[str]:
        """Parse the configured tables that require date-bounded query filters."""
        return frozenset(
            t.strip() for t in self.date_filter_required_tables.split(",") if t.strip()
        )

    @property
    def is_production(self) -> bool:
        """Return True if the environment is production."""
        return self.servicenow_env.lower() not in {"dev", "test"}
