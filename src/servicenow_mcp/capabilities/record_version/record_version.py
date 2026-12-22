"""Validate and dispatch read-only sys_update_version requests."""

from typing import TYPE_CHECKING, Final

from servicenow_mcp.capabilities._table_read import Reader
from servicenow_mcp.capabilities.contracts import (
    CapabilityError,
    CapabilityResult,
    result,
)
from servicenow_mcp.capabilities.record_version.diff import diff
from servicenow_mcp.capabilities.record_version.history import VERSION, history
from servicenow_mcp.capabilities.records._query_by_ids import since_clause
from servicenow_mcp.platform.client import ServiceNowClient, ServiceNowClientProvider
from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry
from servicenow_mcp.policy import check_table_access, enforce_query_safety
from servicenow_mcp.validation import validate_identifier, validate_sys_id

if TYPE_CHECKING:
    from servicenow_mcp.auth import OAuthPKCEProvider
    from servicenow_mcp.config import Settings

_DEFAULT_LIMIT: Final[int] = 10


def _validate_target(table: str, sys_id: str) -> None:
    validate_identifier(table)
    if "." in table:
        raise CapabilityError("Pass a direct table name.")
    check_table_access(table)
    validate_sys_id(sys_id)


def _validate_history(
    field: str | None, version_a: str | None, version_b: str | None
) -> None:
    supplied = [
        name
        for name, value in (
            ("field", field),
            ("version_a", version_a),
            ("version_b", version_b),
        )
        if value is not None
    ]
    if supplied:
        raise CapabilityError(
            f"Remove {', '.join(supplied)}; history does not accept these arguments."
        )


def _validate_diff(
    field: str | None,
    version_a: str | None,
    version_b: str | None,
    limit: int,
    offset: int,
) -> tuple[str, str]:
    if not version_a or not version_b:
        raise CapabilityError(
            "Pass version_a and version_b, two version ids from action=history.",
            missing_arguments=[
                name
                for name, value in (("version_a", version_a), ("version_b", version_b))
                if not value
            ],
        )
    validate_sys_id(version_a)
    validate_sys_id(version_b)
    if version_a == version_b:
        raise CapabilityError("Pass two different version ids.")
    if limit != _DEFAULT_LIMIT or offset:
        raise CapabilityError("Remove limit and offset; diff does not accept them.")
    if field is not None:
        validate_identifier(field)
        if "." in field:
            raise CapabilityError("Pass a direct field name, not a dot-walked path.")
    return version_a, version_b


class RecordVersionCapability:
    def __init__(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        dictionary: DictionaryRegistry | None = None,
        client_factory: ServiceNowClientProvider | None = None,
    ) -> None:
        self.settings = settings
        self.clients = client_factory or (
            lambda: ServiceNowClient(settings, auth_provider)
        )
        self.dictionary = dictionary or DictionaryRegistry(
            settings, auth_provider, self.clients
        )

    async def record_version(
        self,
        action: str,
        table: str,
        sys_id: str,
        field: str | None = None,
        version_a: str | None = None,
        version_b: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
        since: str | None = None,
    ) -> CapabilityResult:
        limit = _DEFAULT_LIMIT if limit is None else limit
        offset = 0 if offset is None else offset
        if action not in ("history", "diff"):
            raise CapabilityError("Pass action=history or action=diff.")
        _validate_target(table, sys_id)
        versions = None
        if action == "history":
            _validate_history(field, version_a, version_b)
            if not 1 <= limit <= self.settings.max_row_limit:
                raise CapabilityError(
                    f"Pass limit from 1 to {self.settings.max_row_limit}."
                )
            if offset < 0:
                raise CapabilityError("Pass offset of 0 or more.")
        else:
            versions = _validate_diff(field, version_a, version_b, limit, offset)
        created = since_clause(since)
        # Date policy must fail before the first request, with its own error.
        enforce_query_safety(VERSION, created, limit, self.settings)

        async with self.clients() as client:
            read = Reader(
                client, self.dictionary, self.settings, limit, offset, created
            )
            if versions is None:
                data = await history(read, table, sys_id)
            else:
                data = await diff(read, table, sys_id, field, *versions)
        return result(
            data,
            pagination={"limit": limit, "offset": offset} if versions is None else None,
            warnings=read.warnings or None,
            truncation=read.truncation or None,
        )
