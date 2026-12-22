"""Native read-only adapter for classic workflows (wf_* tables)."""

from typing import TYPE_CHECKING, Literal

from mcp.types import ToolAnnotations

from servicenow_mcp.capabilities.contracts import CapabilityResult
from servicenow_mcp.capabilities.workflow.workflow import WorkflowCapability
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
    capability = WorkflowCapability(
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
                "Use inspect to read one workflow version's activities, transitions and catalog items. "
                "Use trace to read the contexts and observed steps of one requested item."
            ),
            "name": "For inspect only: the exact workflow name. Pass name or sys_id, not both.",
            "sys_id": "For inspect only: the wf_workflow sys_id, for example from an AMBIGUOUS_MATCH candidate.",
            "version": (
                "For inspect only: published (default) or a wf_workflow_version sys_id, "
                "for example a workflow_version returned by trace."
            ),
            "include_scripts": (
                "For inspect only: set true to return the text of dictionary-confirmed script variables. "
                "script_references are returned either way. The default is false."
            ),
            "include_transitions": "For inspect only: set false to skip transitions. The default is true.",
            "record": "For trace only: a RITM number or sc_req_item sys_id.",
            "since": (
                "For trace only: UTC YYYY-MM-DD HH:mm:ss; read only contexts and history created at or after it. "
                "Required when the server's date policy covers wf_context or wf_history."
            ),
            "limit": {
                "description": "Maximum rows per section, up to the server limit. The default is 100.",
                "ge": 1,
            },
            "offset": {
                "description": "Rows to skip in each paged section; for trace, history only. Use a next_offset from truncation. The default is 0.",
                "ge": 0,
            },
        }
    )
    @tool_handler
    async def workflow(
        action: Literal["inspect", "trace"],
        name: str | None = None,
        sys_id: str | None = None,
        version: str | None = "published",
        include_scripts: bool | None = False,
        include_transitions: bool | None = True,
        record: str | None = None,
        since: str | None = None,
        limit: int | None = 100,
        offset: int | None = 0,
    ) -> CapabilityResult:
        """Inspect or trace classic workflows (wf_* tables). Use flow for Flow Designer.

        To debug a RITM: call trace with record, then inspect with the returned workflow
        sys_id and version=<workflow_version>. A missing row means no visible record, not absence.
        """
        return await capability.workflow(
            action=action,
            name=name,
            sys_id=sys_id,
            version=version,
            include_scripts=include_scripts,
            include_transitions=include_transitions,
            record=record,
            since=since,
            limit=limit,
            offset=offset,
        )
