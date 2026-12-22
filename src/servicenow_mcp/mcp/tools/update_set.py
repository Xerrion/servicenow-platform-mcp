"""Native read-only adapter for local and imported update sets."""

from typing import TYPE_CHECKING, Annotated, Literal

from mcp.types import ToolAnnotations
from pydantic import Field

from servicenow_mcp.capabilities.contracts import CapabilityResult
from servicenow_mcp.capabilities.update_set.update_set import UpdateSetCapability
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
    capability = UpdateSetCapability(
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
                "Use current alone to check REST session scope and update set. Unverified means the selection is unknown. "
                "Use list or inspect for local sets. Use compare for a page of Customer Updates or verify_capture for one record. "
                "Use transport_status or preview_problems for an imported set."
            ),
            "sys_id": "Omit for current and list. Otherwise, supply the sys_id of the local or imported update set.",
            "table": "For verify_capture only, supply the table name of the source record.",
            "record_id": "For verify_capture only, supply the sys_id of the source record, not the Customer Update.",
            "fields": (
                "For compare or verify_capture, specify one or more distinct direct field names. "
                "Omit to compare visible script fields."
            ),
            "limit": {
                "description": "Maximum rows per section, subject to the server limit. The default is 20.",
                "ge": 1,
            },
            "offset": {
                "description": "Number of rows to skip in each section. The default is 0.",
                "ge": 0,
            },
        }
    )
    @tool_handler
    async def update_set(
        action: Literal[
            "current",
            "list",
            "inspect",
            "compare",
            "verify_capture",
            "transport_status",
            "preview_problems",
        ],
        sys_id: str | None = None,
        table: str | None = None,
        record_id: str | None = None,
        fields: Annotated[
            list[str], Field(min_length=1, json_schema_extra={"uniqueItems": True})
        ]
        | None = None,
        limit: int | None = 20,
        offset: int | None = 0,
    ) -> CapabilityResult:
        """Inspect update sets or compare Customer Updates with current records without returning XML or script text.

        A transport status does not verify content. A missing match does not prove that a record is absent.
        """
        return await capability.update_set(
            action=action,
            sys_id=sys_id,
            table=table,
            record_id=record_id,
            fields=fields,
            limit=limit,
            offset=offset,
        )
