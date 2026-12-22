"""Unified ``attachment`` read action-dispatching tool.

``attachment(action, ...)`` dispatches on ``action``: list / get / download /
download_by_name / extract_text.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, NoReturn

from servicenow_mcp.capabilities.attachments import pdf_text
from servicenow_mcp.capabilities.attachments.common import (
    build_attachment_download_payload,
    ensure_attachment_size_value_within_limit,
    ensure_attachment_size_within_limit,
    get_attachment_size_bytes,
    get_attachment_sys_id,
    get_attachment_table_name,
)
from servicenow_mcp.capabilities.contracts import CapabilityError, CapabilityResult
from servicenow_mcp.capabilities.contracts import result as operation_result
from servicenow_mcp.errors import NotFoundError
from servicenow_mcp.platform.client import ServiceNowClient, ServiceNowClientProvider
from servicenow_mcp.policy import check_table_access, mask_sensitive_fields
from servicenow_mcp.query_builder import ServiceNowQuery
from servicenow_mcp.validation import (
    resolve_ref_value,
    validate_identifier,
    validate_sys_id,
)

if TYPE_CHECKING:
    from servicenow_mcp.auth import OAuthPKCEProvider
    from servicenow_mcp.config import Settings


_VALID_READ_ACTIONS: Final[frozenset[str]] = frozenset(
    {"list", "get", "download", "download_by_name", "extract_text"}
)


# ---------------------------------------------------------------------------
# Error helpers
# ---------------------------------------------------------------------------


def _err(message: str) -> NoReturn:
    """Return a application error with the given message."""
    raise CapabilityError(message)


# ---------------------------------------------------------------------------
# Read-side argument parsing (parse-don't-validate)
# ---------------------------------------------------------------------------


def _validate_read_args(
    action: str,
    sys_id: str,
    table: str,
    table_sys_id: str,
    file_name: str,
    pages: list[int] | None,
) -> None:
    """Reject an invalid action, missing required input, or invalid pages."""
    if action not in _VALID_READ_ACTIONS:
        return _err(
            f"Unknown action {action!r}. Valid actions: {sorted(_VALID_READ_ACTIONS)}.",
        )
    if pages is not None and action != "extract_text":
        return _err("pages is valid only for action='extract_text'.")

    if action == "list":
        if not table:
            return _err("table is required for action='list'.")
        if not table_sys_id:
            return _err("table_sys_id is required for action='list'.")
        return None

    if action == "get":
        if not sys_id:
            return _err("sys_id is required for action='get'.")
        return None

    if action == "download":
        if not sys_id:
            return _err("sys_id is required for action='download'.")
        return None

    if action == "extract_text":
        if not sys_id:
            raise CapabilityError(
                "sys_id is required for action='extract_text'.",
                missing_arguments=["sys_id"],
            )
        if table or table_sys_id or file_name:
            return _err(
                "action='extract_text' accepts only sys_id and pages. Use action='list' to find the sys_id."
            )
        return pdf_text.validate_pages(pages)

    # download_by_name
    if not table:
        return _err("table is required for action='download_by_name'.")
    if not table_sys_id:
        return _err("table_sys_id is required for action='download_by_name'.")
    if not file_name:
        return _err("file_name is required for action='download_by_name'.")
    return None


# ---------------------------------------------------------------------------
# Read-side identifier validation + dispatch
# ---------------------------------------------------------------------------


def _validate_read_identifier_shapes(
    action: str,
    sys_id: str,
    table_sys_id: str,
    table: str,
) -> None:
    """Validate identifier shapes and table access for the read-side actions.

    Raises ``ValueError`` from ``validate_sys_id`` / ``validate_identifier`` and
    ``PolicyError`` from ``check_table_access`` so the MCP boundary reports the failure.
    ``_validate_read_args`` has already confirmed which identifiers are required for the requested action.
    """
    if sys_id:
        validate_sys_id(sys_id)
    if table_sys_id:
        validate_sys_id(table_sys_id)
    if action in {"list", "download_by_name"}:
        validate_identifier(table)
        check_table_access(table)


async def _dispatch_read_action(
    client: ServiceNowClient,
    action: str,
    sys_id: str,
    table: str,
    table_sys_id: str,
    file_name: str,
    pages: list[int] | None,
) -> CapabilityResult:
    """Dispatch a validated read-side action to its ``_run_*`` helper."""
    if action == "list":
        return await _run_list(client, table, table_sys_id)
    if action == "get":
        return await _run_get(client, sys_id)
    if action == "download":
        return await _run_download(client, sys_id)
    if action == "extract_text":
        return await _run_extract_text(client, sys_id, pages)
    # download_by_name - implicit final branch matches _validate_read_args.
    return await _run_download_by_name(client, table, table_sys_id, file_name)


# ---------------------------------------------------------------------------
# Read-side execution helpers
# ---------------------------------------------------------------------------


async def _run_list(
    client: ServiceNowClient,
    table: str,
    table_sys_id: str,
) -> CapabilityResult:
    """Execute the ``list`` action: list attachment metadata for a parent record."""
    query = (
        ServiceNowQuery()
        .equals("table_name", table)
        .equals("table_sys_id", table_sys_id)
        .build()
    )
    result = await client.list_attachments(query=query, limit=100, offset=0)
    masked = [mask_sensitive_fields(record) for record in result["records"]]
    return operation_result(
        data=masked,
        pagination={"offset": 0, "limit": 100, "total": len(masked)},
    )


async def _run_get(client: ServiceNowClient, sys_id: str) -> CapabilityResult:
    """Execute the ``get`` action: return masked metadata for a single attachment."""
    metadata = await client.get_attachment(sys_id)
    check_table_access(get_attachment_table_name(metadata))
    return operation_result(data=mask_sensitive_fields(metadata))


async def _fetch_content(
    client: ServiceNowClient, sys_id: str, metadata: dict[str, Any]
) -> bytes:
    """Download content, enforcing the size limit before and after the transfer."""
    ensure_attachment_size_value_within_limit(
        get_attachment_size_bytes(metadata), operation="download"
    )
    content = await client.download_attachment(sys_id)
    if not isinstance(content, bytes):
        raise TypeError("Attachment download content must be bytes")
    ensure_attachment_size_within_limit(content, operation="download")
    return content


async def _run_download(client: ServiceNowClient, sys_id: str) -> CapabilityResult:
    """Execute the ``download`` action: metadata-first then payload."""
    metadata = await client.get_attachment(sys_id)
    check_table_access(get_attachment_table_name(metadata))
    content = await _fetch_content(client, sys_id, metadata)

    return operation_result(
        data=build_attachment_download_payload(
            mask_sensitive_fields(metadata), content
        ),
    )


async def _run_extract_text(
    client: ServiceNowClient, sys_id: str, pages: list[int] | None
) -> CapabilityResult:
    """Execute the ``extract_text`` action: return PDF text per page, never the file."""
    binary = pdf_text.find_extractor()
    metadata = await client.get_attachment(sys_id)
    check_table_access(get_attachment_table_name(metadata))
    content_type = resolve_ref_value(metadata.get("content_type", ""))
    if content_type.partition(";")[0].strip().lower() != "application/pdf":
        pdf_text.fail("not_pdf", "The attachment content type is not application/pdf.")

    content = await _fetch_content(client, sys_id, metadata)
    data, warnings, truncation = await pdf_text.extract_text(binary, content, pages)
    return operation_result(
        data={"sys_id": sys_id, **data}, warnings=warnings, truncation=truncation
    )


async def _run_download_by_name(
    client: ServiceNowClient,
    table: str,
    table_sys_id: str,
    file_name: str,
) -> CapabilityResult:
    """Execute the ``download_by_name`` action: resolve via metadata then download.

    The metadata lookup is the source of truth for the attachment ``sys_id`` and
    its owning table; we never trust the caller-supplied path.
    """
    base_query = (
        ServiceNowQuery()
        .equals("table_name", table)
        .equals("table_sys_id", table_sys_id)
        .equals("file_name", file_name)
        .build()
    )
    order_clause = ServiceNowQuery().order_by("sys_created_on").build()
    query = f"{base_query}^{order_clause}"

    result = await client.query_records(
        "sys_attachment",
        query,
        fields=[
            "sys_id",
            "table_name",
            "table_sys_id",
            "file_name",
            "content_type",
            "size_bytes",
        ],
        limit=2,
    )
    records = result["records"]
    if not records:
        raise NotFoundError(
            f"Attachment '{file_name}' was not found for table '{table}' and record '{table_sys_id}'"
        )

    metadata = records[0]
    attachment_sys_id = get_attachment_sys_id(metadata)
    check_table_access(get_attachment_table_name(metadata))
    content = await _fetch_content(client, attachment_sys_id, metadata)

    warnings: list[str] | None = None
    if len(records) > 1:
        warnings = [
            "Multiple attachments matched; returned the earliest created attachment"
        ]

    return operation_result(
        data=build_attachment_download_payload(
            mask_sensitive_fields(metadata), content
        ),
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------


class AttachmentCapability:
    def __init__(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        client_factory: ServiceNowClientProvider | None = None,
    ) -> None:
        """Bind the operation's platform and metadata dependencies."""
        client_factory = client_factory or (
            lambda: ServiceNowClient(settings, auth_provider)
        )

        self.auth_provider = auth_provider
        self.client_factory = client_factory
        self.settings = settings

    async def attachment(
        self,
        action: str,
        sys_id: str | None = None,
        table: str | None = None,
        table_sys_id: str | None = None,
        file_name: str | None = None,
        pages: list[int] | None = None,
    ) -> CapabilityResult:
        """Execute the attachment capability with native typed inputs."""
        sys_id = sys_id or ""
        table = table or ""
        table_sys_id = table_sys_id or ""
        file_name = file_name or ""

        # --- 1. Argument validation (early exit) -------------------------
        _validate_read_args(action, sys_id, table, table_sys_id, file_name, pages)

        # --- 2. Identifier-shape + table-access validation ---------------
        _validate_read_identifier_shapes(action, sys_id, table_sys_id, table)

        # --- 3. Dispatch -------------------------------------------------
        async with self.client_factory() as client:
            return await _dispatch_read_action(
                client, action, sys_id, table, table_sys_id, file_name, pages
            )
