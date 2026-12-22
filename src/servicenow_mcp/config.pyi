from os import PathLike
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings

_DEFAULT_DATE_FILTER_REQUIRED_TABLES: str

type EnvFilePath = str | PathLike[str]
type EnvFileValue = EnvFilePath | list[EnvFilePath] | tuple[EnvFilePath, ...] | None

class Settings(BaseSettings):
    servicenow_instance_url: str
    servicenow_username: str
    servicenow_password: SecretStr
    servicenow_api_key: SecretStr
    servicenow_oauth_client_id: str
    servicenow_oauth_scope: str
    servicenow_oauth_redirect_uri: str
    servicenow_oauth_timeout_seconds: int
    servicenow_oauth_cache: Literal["memory", "os"]
    mcp_tool_package: str
    servicenow_env: str
    max_row_limit: int
    date_filter_required_tables: str
    httpx_timeout_seconds: float
    metadata_cache_ttl_seconds: int
    update_set_allowed_sources: dict[str, list[str]]
    sentry_dsn: str
    sentry_environment: str
    def __init__(
        self,
        *,
        servicenow_instance_url: str = ...,
        servicenow_username: str = ...,
        servicenow_password: SecretStr = ...,
        servicenow_api_key: SecretStr = ...,
        servicenow_oauth_client_id: str = ...,
        servicenow_oauth_scope: str = ...,
        servicenow_oauth_redirect_uri: str = ...,
        servicenow_oauth_timeout_seconds: int = ...,
        servicenow_oauth_cache: Literal["memory", "os"] = ...,
        mcp_tool_package: str = ...,
        servicenow_env: str = ...,
        max_row_limit: int = ...,
        date_filter_required_tables: str = ...,
        httpx_timeout_seconds: float = ...,
        metadata_cache_ttl_seconds: int = ...,
        update_set_allowed_sources: dict[str, list[str]] = ...,
        sentry_dsn: str = ...,
        sentry_environment: str = ...,
        _env_file: EnvFileValue = ...,
    ) -> None: ...
    @classmethod
    def strip_trailing_slash(cls, v: str) -> str: ...
    @classmethod
    def validate_update_set_sources(
        cls, v: dict[str, list[str]]
    ) -> dict[str, list[str]]: ...
    def validate_auth_credentials(self) -> Settings: ...
    @classmethod
    def validate_oauth_client_id(cls, v: str) -> str: ...
    @classmethod
    def validate_oauth_scope(cls, v: str) -> str: ...
    @classmethod
    def validate_oauth_redirect(cls, v: str) -> str: ...
    @classmethod
    def validate_oauth_timeout(cls, v: int) -> int: ...
    @classmethod
    def validate_max_row_limit(cls, v: int) -> int: ...
    @classmethod
    def validate_httpx_timeout(cls, v: float) -> float: ...
    @classmethod
    def validate_metadata_cache_ttl(cls, v: int) -> int: ...
    @classmethod
    def validate_mcp_tool_package(cls, v: str) -> str: ...
    @classmethod
    def validate_environment(cls, value: str) -> str: ...
    @property
    def date_filter_required_table_set(self) -> frozenset[str]: ...
    @property
    def is_production(self) -> bool: ...
