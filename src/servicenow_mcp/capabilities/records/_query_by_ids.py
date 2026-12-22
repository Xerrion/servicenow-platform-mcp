"""Read known records by sys_id in bounded, sequential id-IN batches."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

import httpx2

from servicenow_mcp.capabilities.contracts import CapabilityError, CapabilityResult
from servicenow_mcp.capabilities.contracts import result as operation_result
from servicenow_mcp.capabilities.records._query_modes import (
    MAX_AUTO_BYTES,
    compact_json_bytes,
    present_record,
    replace_message,
)
from servicenow_mcp.capabilities.records._query_parsing import join_query
from servicenow_mcp.capabilities.records._query_preparation import prepare_table
from servicenow_mcp.capabilities.records.presentation import unconfirmed_warning
from servicenow_mcp.errors import ServiceNowMCPError
from servicenow_mcp.policy import enforce_query_safety
from servicenow_mcp.validation import validate_identifier, validate_sys_id

if TYPE_CHECKING:
    from collections.abc import Mapping

    from servicenow_mcp.config import Settings
    from servicenow_mcp.platform.client import (
        ServiceNowClient,
        ServiceNowClientProvider,
    )

MAX_IDS: Final[int] = 1000
BATCH_SIZE: Final[int] = 50
_SINCE_FORMAT: Final[str] = "%Y-%m-%d %H:%M:%S"
_SINCE_RE: Final[re.Pattern[str]] = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}"
)
UNRESOLVED_WARNING: Final[str] = (
    "unresolved_ids lists ids that returned no record: each record is missing or "
    "not visible to the caller."
)


@dataclass(frozen=True, slots=True)
class IdsRequest:
    """A validated by-id read: unique ids, projection, and one query per batch."""

    table: str
    ids: list[str]
    fields: list[str]
    request_fields: list[str]
    batches: list[list[str]]
    queries: list[str]


def prepare_ids_request(
    table: str,
    sys_ids: list[str],
    fields: list[str],
    since: str | None,
    settings: Settings,
) -> IdsRequest:
    """Validate every input and apply query policy before any platform request."""
    prepare_table(table)
    ids = _unique_ids(sys_ids)
    projection = _unique_fields(fields)
    created = since_clause(since)
    batches = id_batches(ids, settings)
    queries = [join_query(f"sys_idIN{','.join(batch)}", created) for batch in batches]
    enforce_query_safety(table, queries[0], len(batches[0]), settings)
    request_fields = projection if "sys_id" in projection else [*projection, "sys_id"]
    return IdsRequest(table, ids, projection, request_fields, batches, queries)


def _unique_ids(sys_ids: list[str]) -> list[str]:
    """Check the raw count and every id, then drop repeats in first-seen order."""
    if not 1 <= len(sys_ids) <= MAX_IDS:
        raise CapabilityError(
            f"sys_ids must contain 1 to {MAX_IDS} ids; got {len(sys_ids)}."
        )
    for sys_id in sys_ids:
        validate_sys_id(sys_id)
    return list(dict.fromkeys(sys_ids))


def _unique_fields(fields: list[str]) -> list[str]:
    """Require explicit field names and drop repeats in first-seen order."""
    if not fields:
        raise CapabilityError(
            "fields must list at least one field name.", missing_arguments=["fields"]
        )
    if "*" in fields:
        raise CapabilityError("fields must name explicit fields; '*' is not accepted.")
    for name in fields:
        validate_identifier(name)
    return list(dict.fromkeys(fields))


def id_batches(ids: list[str], settings: Settings) -> list[list[str]]:
    """Split ids into consecutive batches that fit one id-IN query and page."""
    size = min(BATCH_SIZE, settings.max_row_limit)
    return [ids[start : start + size] for start in range(0, len(ids), size)]


def since_clause(since: str | None) -> str:
    """Return the creation-time filter for a UTC `YYYY-MM-DD HH:mm:ss` value."""
    if since is None:
        return ""
    if _SINCE_RE.fullmatch(since):
        try:
            datetime.strptime(since, _SINCE_FORMAT).replace(tzinfo=UTC)
        except ValueError:
            pass
        else:
            return f"sys_created_on>={since}"
    raise CapabilityError(
        "since must be a valid UTC date and time in the form YYYY-MM-DD HH:mm:ss."
    )


async def run_query_by_ids(
    request: IdsRequest,
    client_factory: ServiceNowClientProvider,
    reference_types: Mapping[str, str] | None,
    url_host: str | None,
) -> CapabilityResult:
    """Read every batch in order, then present matches in input order."""
    found: dict[str, dict[str, Any]] = {}
    async with client_factory() as client:
        for number, (batch, query) in enumerate(
            zip(request.batches, request.queries, strict=True), start=1
        ):
            rows = await _read_batch(client, request, batch, query, number)
            _match_rows(found, rows, set(batch))

    unconfirmed: set[str] = set()
    records = [
        present_record(
            found[sys_id],
            request.table,
            request.fields,
            reference_types,
            url_host,
            unconfirmed,
            url_id=sys_id,
        )
        for sys_id in request.ids
        if sys_id in found
    ]
    if compact_json_bytes(records) > MAX_AUTO_BYTES:
        raise CapabilityError(
            f"The records exceed the {MAX_AUTO_BYTES}-byte result limit; "
            "request fewer fields or ids.",
            code="PAGE_TOO_LARGE",
        )
    unresolved = [sys_id for sys_id in request.ids if sys_id not in found]
    return operation_result(
        data={
            "records": records,
            "unresolved_ids": unresolved,
            "batches_read": len(request.batches),
        },
        warnings=_warnings(unresolved, unconfirmed) or None,
    )


async def _read_batch(
    client: ServiceNowClient,
    request: IdsRequest,
    batch: list[str],
    query: str,
    number: int,
) -> list[dict[str, Any]]:
    """Read one batch; a failure discards all records and names only the batch."""
    try:
        page = await client.query_records(
            request.table,
            query,
            fields=request.request_fields,
            limit=len(batch),
            offset=0,
            order_by=None,
        )
    except (ServiceNowMCPError, httpx2.HTTPError) as exc:
        message = (
            f"Batch {number} of {len(request.batches)} could not be read; "
            "no records were returned."
        )
        raise replace_message(exc, message) from None
    return page["records"]


def _match_rows(
    found: dict[str, dict[str, Any]], rows: list[dict[str, Any]], requested: set[str]
) -> None:
    """Key rows by their raw sys_id; skip unrequested ids and keep the first row."""
    for row in rows:
        sys_id = row.get("sys_id")
        if isinstance(sys_id, str) and sys_id in requested and sys_id not in found:
            found[sys_id] = row


def _warnings(unresolved: list[str], unconfirmed: set[str]) -> list[str]:
    warnings: list[str] = []
    if unconfirmed:
        warnings.append(unconfirmed_warning(unconfirmed))
    if unresolved:
        warnings.append(UNRESOLVED_WARNING)
    return warnings
