"""Native preview and apply tools for every mutating capability."""

from typing import TYPE_CHECKING, Literal

from mcp.types import ToolAnnotations
from pydantic import JsonValue

from servicenow_mcp.capabilities.attachments.common import (
    MAX_ATTACHMENT_BYTES,
    decode_content_base64,
    ensure_attachment_size_within_limit,
)
from servicenow_mcp.capabilities.catalog.contracts import (
    CatalogChangeAction,
    CatalogView,
)
from servicenow_mcp.capabilities.changes.models import (
    MAX_DIFF_CONTEXT_LINES,
    AttachmentCommand,
    CatalogCommand,
    RecordCommand,
    RecordPreviewFormat,
    UpdateSetChangeAction,
    UpdateSetCommand,
)
from servicenow_mcp.capabilities.contracts import CapabilityResult
from servicenow_mcp.mcp.handlers import tool_handler
from servicenow_mcp.mcp.inputs import describe_tool_parameters

if TYPE_CHECKING:
    from mcp.server import MCPServer

    from servicenow_mcp.capabilities.changes.coordinator import ChangeCoordinator


PREVIEW_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)
APPLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
)


def register_tools(mcp: MCPServer, coordinator: ChangeCoordinator) -> None:
    if "records" in coordinator.families:

        @mcp.tool(annotations=PREVIEW_ANNOTATIONS)
        @describe_tool_parameters(
            {
                "action": "Choose create, update, or delete.",
                "table": "Target ServiceNow table.",
                "sys_id": "Record sys_id for update/delete; omit for create.",
                "data": "Native field/value object for create/update; include mandatory fields.",
                "preview_format": "The default is full. Only update accepts unified_diff to show changes in visible text fields.",
                "context_lines": {
                    "description": "For unified_diff only, set the number of unchanged lines on each side of a change. The default is 3.",
                    "strict": True,
                    "ge": 0,
                    "le": MAX_DIFF_CONTEXT_LINES,
                },
                "expected_scope": "Supply global or a scope sys_id with expected_update_set. The server must verify both before it writes.",
                "expected_update_set": "Supply the update set sys_id with expected_scope. The server does not switch the active update set.",
                "verify_capture": {
                    "description": "Check update set capture after the write. The server always checks capture when you supply both expectations.",
                    "strict": True,
                },
            }
        )
        @tool_handler
        async def record_preview(
            action: Literal["create", "update", "delete"],
            table: str,
            sys_id: str | None = None,
            data: dict[str, JsonValue] | None = None,
            preview_format: RecordPreviewFormat | None = "full",
            context_lines: int | None = None,
            expected_scope: str | None = None,
            expected_update_set: str | None = None,
            verify_capture: bool | None = False,
        ) -> CapabilityResult:
            """Preview a record create, update, or delete without writing it. Review the result and pass its preview_token to apply_change."""
            return await coordinator.preview(
                RecordCommand(
                    action=action,
                    table=table,
                    sys_id=sys_id,
                    data=data,
                    preview_format="full" if preview_format is None else preview_format,
                    context_lines=context_lines,
                    expected_scope=expected_scope,
                    expected_update_set=expected_update_set,
                    verify_capture=False if verify_capture is None else verify_capture,
                )
            )

    if "attachments" in coordinator.families:

        @mcp.tool(annotations=PREVIEW_ANNOTATIONS)
        @describe_tool_parameters(
            {
                "action": "Choose upload or delete.",
                "table": "Parent table for upload.",
                "table_sys_id": "Parent record sys_id for upload.",
                "file_name": "Attachment file name for upload.",
                "content_base64": "Actual file bytes encoded as base64; upload only, maximum 10 MiB decoded.",
                "content_type": "Upload MIME type; defaults to application/octet-stream.",
                "sys_id": "Attachment sys_id for delete.",
            }
        )
        @tool_handler
        async def attachment_preview(
            action: Literal["upload", "delete"],
            table: str | None = None,
            table_sys_id: str | None = None,
            file_name: str | None = None,
            content_base64: str | None = None,
            content_type: str | None = "application/octet-stream",
            sys_id: str | None = None,
        ) -> CapabilityResult:
            """Preview an attachment upload or deletion without changing ServiceNow. Review the result and pass its preview_token to apply_change."""
            if content_base64 is not None and len(content_base64) > 4 * (
                (MAX_ATTACHMENT_BYTES + 2) // 3
            ):
                raise ValueError(
                    "Attachment exceeds the maximum supported size of 10 MiB."
                )
            content = (
                decode_content_base64(content_base64)
                if content_base64 is not None
                else None
            )
            if content is not None:
                ensure_attachment_size_within_limit(content, operation="upload")
            command = AttachmentCommand(
                action=action,
                table=table,
                table_sys_id=table_sys_id,
                file_name=file_name,
                content=content,
                content_type=content_type or "application/octet-stream",
                sys_id=sys_id,
            )
            return await coordinator.preview(command)

    if "catalog" in coordinator.families:

        @mcp.tool(annotations=PREVIEW_ANNOTATIONS)
        @describe_tool_parameters(
            {
                "action": "Choose an order, producer, guide, wishlist, or cart operation.",
                "item_sys_id": "Catalog item sys_id for item and guide operations.",
                "variables": "Native object mapping catalog variable names to values.",
                "quantity": "Non-negative item quantity.",
                "requested_for": "User sys_id for whom to place the request.",
                "also_request_for": "Additional user sys_id array; 1-50 entries.",
                "cart_item_id": "Cart item sys_id for update or delete.",
                "cart_sys_id": "Cart sys_id for cart_empty.",
                "items": "Guide checkout items; each has sys_id, sysparm_quantity, and variables.",
                "view": "Optional catalog view: desktop, mobile, or both.",
                "api_version": {
                    "description": "Optional endpoint version, such as v1.",
                    "pattern": r"^v[1-9][0-9]*$",
                },
            }
        )
        @tool_handler
        async def service_catalog_preview(
            action: CatalogChangeAction,
            item_sys_id: str | None = None,
            variables: dict[str, JsonValue] | None = None,
            quantity: int | None = None,
            requested_for: str | None = None,
            also_request_for: list[str] | None = None,
            cart_item_id: str | None = None,
            cart_sys_id: str | None = None,
            items: list[dict[str, JsonValue]] | None = None,
            view: CatalogView | None = None,
            api_version: str | None = None,
        ) -> CapabilityResult:
            """Preview a catalog or cart change without submitting it. Read item variables or cart state first, then pass the reviewed preview_token to apply_change."""
            return await coordinator.preview(
                CatalogCommand(
                    action=action,
                    item_sys_id=item_sys_id,
                    variables=variables,
                    quantity=quantity,
                    requested_for=requested_for,
                    also_request_for=also_request_for,
                    cart_item_id=cart_item_id,
                    cart_sys_id=cart_sys_id,
                    items=items,
                    view=view,
                    api_version=api_version,
                ),
            )

    if "update_set" in coordinator.families:

        @mcp.tool(annotations=PREVIEW_ANNOTATIONS)
        @describe_tool_parameters(
            {
                "action": (
                    "retrieve copies one completed set from an approved source to this instance. "
                    "preview_import starts the platform preview of one imported set. "
                    "commit applies one previewed set that has no unresolved problems."
                ),
                "sys_id": (
                    "For retrieve, supply the sys_update_set sys_id on the source instance. "
                    "Otherwise, supply the sys_remote_update_set sys_id on this instance."
                ),
                "source_id": "For retrieve only, supply the sys_update_set_source sys_id on this instance.",
            }
        )
        @tool_handler
        async def update_set_preview(
            action: UpdateSetChangeAction,
            sys_id: str,
            source_id: str | None = None,
        ) -> CapabilityResult:
            """Check one update set transport step without starting it. Review the result and pass its preview_token to apply_change.

            Use a separate preview and token for each step. apply_change starts one asynchronous job and returns job.id.
            Wait until the job ends before the next step. The job state does not verify content.
            """
            return await coordinator.preview(
                UpdateSetCommand(action=action, sys_id=sys_id, source_id=source_id)
            )

    @mcp.tool(annotations=APPLY_ANNOTATIONS)
    @describe_tool_parameters(
        {
            "preview_token": "Exact token returned by a preview tool; expires after 300 seconds and is single-use.",
        }
    )
    @tool_handler
    async def apply_change(preview_token: str) -> CapabilityResult:
        """Apply a reviewed record, attachment, catalog, or update set change using its preview_token. Tokens expire after 300 seconds and are single-use, including after failure."""
        return await coordinator.apply(preview_token)
