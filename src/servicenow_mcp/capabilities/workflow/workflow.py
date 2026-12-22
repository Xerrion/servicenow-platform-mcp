"""Validate and dispatch read-only classic workflow (wf_*) requests."""

import re
from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._table_read import SYS_ID, Reader
from servicenow_mcp.capabilities.contracts import (
    CapabilityError,
    CapabilityResult,
    result,
)
from servicenow_mcp.capabilities.records._query_by_ids import since_clause
from servicenow_mcp.capabilities.workflow.inspect import inspect
from servicenow_mcp.capabilities.workflow.trace import CONTEXT, HISTORY, trace
from servicenow_mcp.platform.client import ServiceNowClient, ServiceNowClientProvider
from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry
from servicenow_mcp.policy import enforce_query_safety

if TYPE_CHECKING:
    from servicenow_mcp.auth import OAuthPKCEProvider
    from servicenow_mcp.config import Settings

_RITM: Final[re.Pattern[str]] = re.compile(r"RITM\d{7,}", re.IGNORECASE)


def _reject(action: str, **values: Any) -> None:
    supplied = sorted(name for name, value in values.items() if value)
    if supplied:
        raise CapabilityError(
            f"Remove {', '.join(supplied)}; {action} does not accept these arguments."
        )


def _validate_inspect(
    name: str | None,
    sys_id: str | None,
    version: str,
    record: str | None,
    since: str | None,
) -> None:
    _reject("inspect", record=record is not None, since=since is not None)
    if name is None and sys_id is None:
        raise CapabilityError(
            "Pass name or sys_id of the workflow.", missing_arguments=["name", "sys_id"]
        )
    if name is not None and sys_id is not None:
        raise CapabilityError("Pass only one of name and sys_id.")
    if name is not None and not name.strip():
        raise CapabilityError("Pass the exact, non-empty workflow name.")
    if sys_id is not None and not SYS_ID.fullmatch(sys_id):
        raise CapabilityError(
            "Pass sys_id as a 32-character lowercase hex wf_workflow id."
        )
    if version != "published" and not SYS_ID.fullmatch(version):
        raise CapabilityError(
            "Pass version=published or a 32-character hex version id."
        )


def _validate_trace(
    name: str | None,
    sys_id: str | None,
    version: str,
    include_scripts: bool,
    include_transitions: bool,
    record: str | None,
) -> None:
    _reject(
        "trace",
        name=name is not None,
        sys_id=sys_id is not None,
        version=version != "published",
        include_scripts=include_scripts,
        include_transitions=not include_transitions,
    )
    if record is None:
        raise CapabilityError(
            "Pass record as a RITM number or sc_req_item sys_id.",
            missing_arguments=["record"],
        )
    if not (_RITM.fullmatch(record) or SYS_ID.fullmatch(record)):
        raise CapabilityError(
            "Pass record as a RITM number or 32-character lowercase hex sys_id."
        )


class WorkflowCapability:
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

    async def workflow(
        self,
        action: str,
        name: str | None = None,
        sys_id: str | None = None,
        version: str | None = None,
        include_scripts: bool | None = None,
        include_transitions: bool | None = None,
        record: str | None = None,
        since: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> CapabilityResult:
        version = "published" if version is None else version
        include_scripts = bool(include_scripts)
        include_transitions = include_transitions is not False
        limit = 100 if limit is None else limit
        offset = 0 if offset is None else offset
        if action == "inspect":
            _validate_inspect(name, sys_id, version, record, since)
        elif action == "trace":
            _validate_trace(
                name, sys_id, version, include_scripts, include_transitions, record
            )
        else:
            raise CapabilityError("Pass action=inspect or action=trace.")
        if not 1 <= limit <= self.settings.max_row_limit:
            raise CapabilityError(
                f"Pass limit from 1 to {self.settings.max_row_limit}."
            )
        if offset < 0:
            raise CapabilityError("Pass offset of 0 or more.")
        created = since_clause(since)
        if action == "trace":
            # Date policy must fail before the first request, with its own error.
            for table in (CONTEXT, HISTORY):
                enforce_query_safety(table, created, limit, self.settings)

        async with self.clients() as client:
            read = Reader(
                client, self.dictionary, self.settings, limit, offset, created
            )
            if action == "inspect":
                data = await inspect(
                    read, name, sys_id, version, include_scripts, include_transitions
                )
            else:
                assert record is not None
                data = await trace(read, record)
        return result(
            data,
            pagination={"limit": limit, "offset": offset},
            warnings=read.warnings or None,
            truncation=read.truncation or None,
        )
