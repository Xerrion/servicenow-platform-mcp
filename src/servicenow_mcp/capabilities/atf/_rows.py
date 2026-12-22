"""Verified ATF projections and root lookups shared by definitions and results."""

from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._table_read import ref, text
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.records._query_modes import replace_message
from servicenow_mcp.errors import NotFoundError, ServiceNowMCPError
from servicenow_mcp.policy import check_table_access, mask_sensitive_text

if TYPE_CHECKING:
    from servicenow_mcp.capabilities._table_read import Reader

MAX_TEXT: Final[int] = 2000


async def columns(
    read: Reader, table: str, required: tuple[str, ...], optional: tuple[str, ...] = ()
) -> list[str]:
    """Return sys_id and the verified columns; warn about each omitted optional one."""
    await read.verify(table, required)
    known = await read.known(table)
    missing = [name for name in optional if name not in known]
    if missing:
        names = ", ".join(f"{table}.{name}" for name in missing)
        read.warn(f"The dictionary does not show {names}; omitted.")
    return ["sys_id", *required, *(name for name in optional if name in known)]


async def root(
    read: Reader, table: str, sys_id: str, fields: list[str], hint: str
) -> dict[str, Any]:
    """Read one record by id; an unreadable root is an error, never an empty result."""
    check_table_access(table)
    missing = CapabilityError(
        f"No visible {table} has this sys_id. {hint}", "NOT_FOUND"
    )
    try:
        row = await read.client.get_record(table, sys_id, fields=fields)
    except NotFoundError:
        raise missing from None
    except ServiceNowMCPError as exc:
        message = f"Retry later or check read access to {table}."
        raise replace_message(exc, message) from None
    if ref(row.get("sys_id")) != sys_id:
        raise missing
    return row


def linked(
    read: Reader, section: str, rows: list[dict[str, Any]], column: str, parent: str
) -> list[tuple[str, dict[str, Any]]]:
    """Keep rows with a visible id and a visible link to their parent."""
    kept = [
        (sys_id, row)
        for row in rows
        if (sys_id := ref(row.get("sys_id"))) and ref(row.get(column)) == parent
    ]
    if len(kept) != len(rows):
        read.warn(f"{section}: some record links are not visible; rows omitted.")
    return kept


def safe_text(value: Any) -> tuple[str | None, bool]:
    """Bound free text and mask its credential assignments; tell whether it was cut."""
    raw = text(value)
    if raw is None:
        return None, False
    return mask_sensitive_text(raw[:MAX_TEXT]), len(raw) > MAX_TEXT


def boolean(value: Any) -> bool | None:
    """Return a stored boolean, or None when it is not visible."""
    if isinstance(value, bool):
        return value
    return {"true": True, "false": False}.get(text(value) or "")


def integer(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raw = text(value)
    return int(raw) if raw and raw.isascii() and raw.isdigit() else None
