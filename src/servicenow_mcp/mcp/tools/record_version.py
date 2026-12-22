"""Native read-only adapter for stored record versions (sys_update_version)."""

from typing import TYPE_CHECKING, Literal

from mcp.types import ToolAnnotations

from servicenow_mcp.capabilities.contracts import CapabilityResult
from servicenow_mcp.capabilities.record_version.record_version import (
    RecordVersionCapability,
)
from servicenow_mcp.mcp.handlers import tool_handler
from servicenow_mcp.mcp.inputs import describe_tool_parameters

if TYPE_CHECKING:
    from mcp.server import MCPServer

    from servicenow_mcp.auth import OAuthPKCEProvider
    from servicenow_mcp.config import Settings
    from servicenow_mcp.platform.client import ServiceNowClientProvider
    from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry


def register_tools(
    mcp: MCPServer,
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
    dictionary: DictionaryRegistry | None = None,
    client_factory: ServiceNowClientProvider | None = None,
) -> None:
    capability = RecordVersionCapability(
        settings=settings,
        auth_provider=auth_provider,
        dictionary=dictionary,
        client_factory=client_factory,
    )

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )
    @describe_tool_parameters(
        {
            "action": (
                "Use history to list the versions of one record, newest sys_recorded_at first. "
                "Use diff to compare two of those versions."
            ),
            "table": "Table of the versioned record, for example sys_script_include.",
            "sys_id": "The sys_id of the versioned record, not of a version.",
            "field": (
                "For diff only: one direct script field. Adds field_diff with a unified diff and "
                "added or removed method names. Omit to get field names only."
            ),
            "version_a": "For diff only: the older version sys_id from history.",
            "version_b": (
                "For diff only: the newer version sys_id from history. "
                "Added and removed describe the change from version_a to version_b."
            ),
            "limit": {
                "description": "For history only: maximum versions, up to the server limit. The default is 10.",
                "ge": 1,
            },
            "offset": {
                "description": "For history only: versions to skip. Use next_offset from truncation. The default is 0.",
                "ge": 0,
            },
            "since": (
                "UTC YYYY-MM-DD HH:mm:ss; read only versions with sys_created_on at or after it. "
                "Required when the server's date policy covers sys_update_version."
            ),
        }
    )
    @tool_handler
    async def record_version(
        action: Literal["history", "diff"],
        table: str,
        sys_id: str,
        field: str | None = None,
        version_a: str | None = None,
        version_b: str | None = None,
        limit: int | None = 10,
        offset: int | None = 0,
        since: str | None = None,
    ) -> CapabilityResult:
        """List or compare stored versions of one configuration record on this instance.

        sys_recorded_at is an opaque ordering counter, not a time. sys_created_on is when the
        version row was stored on this instance; object_updated_on is the sys_updated_on inside
        the stored record. A version does not prove a production commit, and an empty list does
        not prove that no version exists.
        """
        return await capability.record_version(
            action=action,
            table=table,
            sys_id=sys_id,
            field=field,
            version_a=version_a,
            version_b=version_b,
            limit=limit,
            offset=offset,
            since=since,
        )
