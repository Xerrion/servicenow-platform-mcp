"""Native analysis adapter."""

from typing import TYPE_CHECKING, Literal

from mcp.types import ToolAnnotations

from servicenow_mcp.capabilities.catalog.analysis import AnalysisCapability
from servicenow_mcp.capabilities.contracts import CapabilityResult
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
    capability = AnalysisCapability(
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
                "Select ritm_variables, journal_history, request_trace, or describe. "
                "To see why an item looks stuck: call request_trace with its number; "
                "check observations first."
            ),
            "table": (
                "Target table for journal_history, such as incident. For request_trace: "
                "sc_request, sc_req_item or sc_task, with sys_id instead of number."
            ),
            "sys_id": "Record sys_id; use a requested-item ID for ritm_variables.",
            "fields": (
                "Journal fields: comments, work_notes, or close_notes. "
                "For request_trace only with include journals."
            ),
            "since": {
                "description": (
                    "Cutoff date; overrides window_days for journals. For request_trace "
                    "also required when the server's date policy covers a table it reads."
                ),
                "format": "date",
                "pattern": r"^\d{4}-\d{2}-\d{2}$",
            },
            "window_days": "Recent journal window in days; default is 90.",
            "limit": (
                "Maximum journal rows to return. For request_trace: rows per section, "
                "up to the server limit."
            ),
            "offset": (
                "Zero-based journal result offset. For request_trace: rows to skip in "
                "each section; use a next_offset from truncation."
            ),
            "number": (
                "For request_trace only: a REQ, RITM or SCTASK number. "
                "Pass number, or table with sys_id."
            ),
            "include": (
                "For request_trace only: sections to read from items, tasks, approvals, "
                "variables, journals, attachments, workflow, assets. Default: items, "
                "tasks, approvals. For workflow history, call the workflow tool with "
                "action trace."
            ),
        }
    )
    @tool_handler
    async def analysis(
        action: Literal[
            "ritm_variables", "journal_history", "request_trace", "describe"
        ],
        table: str | None = None,
        sys_id: str | None = None,
        fields: list[str] | None = None,
        since: str | None = None,
        window_days: int | None = None,
        limit: int | None = None,
        offset: int | None = 0,
        number: str | None = None,
        include: list[str] | None = None,
    ) -> CapabilityResult:
        """Read requested item answers, record journal entries, or one request tree.

        Use audit for field change history. A missing row means no visible record, not absence.
        """
        return await capability.analysis(
            action=action,
            table=table,
            sys_id=sys_id,
            fields=fields,
            since=since,
            window_days=window_days,
            limit=limit,
            offset=offset,
            number=number,
            include=include,
        )
