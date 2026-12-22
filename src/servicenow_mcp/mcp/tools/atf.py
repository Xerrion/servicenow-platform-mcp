"""Native read-only adapter for the Automated Test Framework (sys_atf_* tables)."""

from typing import TYPE_CHECKING, Literal

from mcp.types import ToolAnnotations

from servicenow_mcp.capabilities.atf.atf import AtfCapability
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
    capability = AtfCapability(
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
                "Use list_tests to list test definitions, inspect_test to read one definition and its ordered steps, "
                "get_result to read the outcome of one execution, and get_step_results to read its steps."
            ),
            "sys_id": (
                "For inspect_test: a sys_atf_test id (definition). For get_result and get_step_results: "
                "a sys_atf_test_result id (execution). Do not pass it with list_tests."
            ),
            "limit": {
                "description": "Maximum rows, up to the server limit. Not accepted by get_result. The default is 20.",
                "ge": 1,
            },
            "offset": {
                "description": (
                    "Rows to skip. Use next_offset from truncation. Not accepted by get_result. The default is 0."
                ),
                "ge": 0,
            },
        }
    )
    @tool_handler
    async def atf(
        action: Literal["list_tests", "inspect_test", "get_result", "get_step_results"],
        sys_id: str | None = None,
        limit: int | None = 20,
        offset: int | None = 0,
    ) -> CapabilityResult:
        """Read Automated Test Framework (ATF) tests and results. This tool does not start tests.

        To find the executions of a test, query sys_atf_test_result with test=<test>.
        state is the stored status. outcome is passed, failed, running or unknown; treat only
        passed as success. outcome_reason is set for unknown, and for failed when state is success.
        """
        return await capability.atf(
            action=action, sys_id=sys_id, limit=limit, offset=offset
        )
