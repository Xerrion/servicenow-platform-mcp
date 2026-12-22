"""Native read-only adapter for local and imported update sets."""

from typing import TYPE_CHECKING, Annotated, Literal

from mcp.types import ToolAnnotations
from pydantic import Field

from servicenow_mcp.capabilities.contracts import CapabilityResult
from servicenow_mcp.capabilities.records.comparison import ExpectedFingerprint
from servicenow_mcp.capabilities.update_set.deployment import (
    MAX_OBJECTS,
    MAX_SETS,
    ExpectedDeletion,
)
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
                "Use dependencies for direct references and Script Include candidates of the records in a local set. "
                "Use transport_status or preview_problems for an imported set. "
                "Use job_status for a job id returned by apply_change after an update_set_preview. "
                "Use verify_deployment on the target instance after the last commit of a release."
            ),
            "sys_id": (
                "Omit for current, list and verify_deployment. For job_status, supply the job id. "
                "Otherwise, supply the sys_id of the local or imported update set."
            ),
            "table": "For verify_capture only, supply the table name of the source record.",
            "record_id": "For verify_capture only, supply the sys_id of the source record, not the Customer Update.",
            "fields": (
                "For compare or verify_capture, specify one or more distinct direct field names. "
                "Omit to compare visible script fields."
            ),
            "limit": {
                "description": (
                    "Maximum rows per section, subject to the server limit. The default is 20. "
                    "For dependencies, a row is a Customer Update, not an edge."
                ),
                "ge": 1,
            },
            "offset": {
                "description": "Number of rows to skip in each section. The default is 0.",
                "ge": 0,
            },
            "remote_ids": (
                "For verify_deployment only, supply the sys_ids of all imported sets of the release in the intended commit order. "
                "The last set that contains a record supplies its final version."
            ),
            "expected": (
                "For verify_deployment only, list every record of the release once. "
                "For a written record, supply only table, sys_id and fields from record_fingerprint on the source instance. "
                "For a deleted record, supply table, sys_id and action DELETE."
            ),
        }
    )
    @tool_handler
    async def update_set(
        action: Literal[
            "current",
            "list",
            "inspect",
            "compare",
            "dependencies",
            "verify_capture",
            "transport_status",
            "preview_problems",
            "job_status",
            "verify_deployment",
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
        remote_ids: Annotated[
            list[str],
            Field(
                min_length=1,
                max_length=MAX_SETS,
                json_schema_extra={"uniqueItems": True},
            ),
        ]
        | None = None,
        expected: Annotated[
            list[ExpectedFingerprint | ExpectedDeletion],
            Field(min_length=1, max_length=MAX_OBJECTS),
        ]
        | None = None,
    ) -> CapabilityResult:
        """Inspect update sets or compare Customer Updates with current records without returning XML or script text.

        A transport status does not verify content. A missing match does not prove that a record is absent.
        For dependencies, resolution describes this source instance, never the target instance.
        If complete is false, edges can be missing. If set_index.complete is false, an edge that is not in_set can still point into the set.
        For verify_deployment, act on verdict: mismatch is an established difference, verified means complete agreement, and unverified means missing evidence.
        The reasons on each set and object name the cause. A record that is not visible never proves a deletion.
        """
        return await capability.update_set(
            action=action,
            sys_id=sys_id,
            table=table,
            record_id=record_id,
            fields=fields,
            limit=limit,
            offset=offset,
            remote_ids=remote_ids,
            expected=expected,
        )
