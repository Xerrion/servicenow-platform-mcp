"""Native record read and fingerprint adapters."""

from typing import TYPE_CHECKING, Annotated, Literal

from mcp.types import ToolAnnotations
from pydantic import Field

from servicenow_mcp.capabilities.contracts import CapabilityResult
from servicenow_mcp.capabilities.records.comparison import ExpectedFingerprint
from servicenow_mcp.capabilities.records.presentation import ReferenceFormat
from servicenow_mcp.capabilities.records.record_read import RecordReadCapability
from servicenow_mcp.mcp.handlers import tool_handler
from servicenow_mcp.mcp.inputs import describe_tool_parameters

if TYPE_CHECKING:
    from mcp.server import MCPServer

    from servicenow_mcp.auth import OAuthPKCEProvider
    from servicenow_mcp.config import Settings
    from servicenow_mcp.platform.client import ServiceNowClientProvider
    from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry


_READ_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)


def register_tools(
    mcp: MCPServer,
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
    dictionary: DictionaryRegistry | None = None,
    client_factory: ServiceNowClientProvider | None = None,
) -> None:
    capability = RecordReadCapability(
        settings=settings,
        auth_provider=auth_provider,
        dictionary=dictionary,
        client_factory=client_factory,
    )

    @mcp.tool(annotations=_READ_ANNOTATIONS)
    @describe_tool_parameters(
        {
            "table": "ServiceNow table name.",
            "sys_id": "Record sys_id; mutually exclusive with name.",
            "name": "Exact record name; mutually exclusive with sys_id.",
            "fields": "Field projection array; * returns all masked fields.",
            "reference_format": "native keeps reference objects; value returns the stored sys_id for fields the dictionary types as reference.",
            "include_url": "Add record_url, the form link on the configured instance, beside sys_id.",
        }
    )
    @tool_handler
    async def record_read(
        table: str,
        sys_id: str | None = None,
        name: str | None = None,
        fields: list[str] | Literal["*"] | None = None,
        reference_format: ReferenceFormat | None = "native",
        include_url: bool | None = False,
    ) -> CapabilityResult:
        """Read one record by sys_id or exact name, with sensitive fields masked. Use query for multiple records or encoded filters."""
        return await capability.record_read(
            table=table,
            sys_id=sys_id,
            name=name,
            fields=fields,
            reference_format=reference_format,
            include_url=include_url,
        )

    @mcp.tool(annotations=_READ_ANNOTATIONS)
    @describe_tool_parameters(
        {
            "table": "ServiceNow table name.",
            "sys_id": "The sys_id of the record to fingerprint.",
            "fields": {
                "description": "Specify at least one direct field name. Do not repeat names or use wildcards or dot notation.",
                "uniqueItems": True,
            },
            "expected": "For comparison, supply only table, sys_id, and fields from a previous result for the same record.",
        }
    )
    @tool_handler
    async def record_fingerprint(
        table: str,
        sys_id: str,
        fields: Annotated[list[str], Field(min_length=1)],
        expected: ExpectedFingerprint | None = None,
    ) -> CapabilityResult:
        """Return SHA-256 hashes, byte lengths, and types without field values.

        If you supply expected, changed lists fields whose hashes or types differ.
        Check unverified for fields that lack a reliable fingerprint on either side.
        """
        return await capability.record_fingerprint(
            table=table, sys_id=sys_id, fields=fields, expected=expected
        )
