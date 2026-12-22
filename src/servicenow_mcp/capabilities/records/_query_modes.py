"""Execute the single-record, aggregate, and list unified-query modes."""

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

import httpx2

from servicenow_mcp.capabilities.contracts import CapabilityError, CapabilityResult
from servicenow_mcp.capabilities.contracts import result as operation_result
from servicenow_mcp.capabilities.records._query_parsing import join_query
from servicenow_mcp.capabilities.records.presentation import (
    add_url,
    flatten_references,
    unconfirmed_warning,
)
from servicenow_mcp.errors import ServiceNowMCPError
from servicenow_mcp.policy import mask_record

if TYPE_CHECKING:
    from collections.abc import Mapping

    from servicenow_mcp.capabilities.records._query_parsing import (
        AutoPagination,
        Projection,
    )
    from servicenow_mcp.capabilities.records._query_preparation import (
        AggregateRequest,
        ListRequest,
    )
    from servicenow_mcp.platform.client import (
        ServiceNowClient,
        ServiceNowClientProvider,
    )

MAX_AUTO_PAGES: Final[int] = 100
MAX_AUTO_BYTES: Final[int] = 2 * 1024 * 1024
SNAPSHOT_WARNING: Final[str] = (
    "Automatic pagination reads each page in a separate request, so the result is not "
    "a transactional snapshot; rows can change, move, or repeat between page reads."
)


def _project_record(
    record: dict[str, object], fields: list[str] | None
) -> dict[str, object]:
    if fields is None:
        return record
    return {name: record[name] for name in fields if name in record}


def _present(
    record: dict[str, Any],
    table: str,
    sys_id: object,
    reference_types: Mapping[str, str] | None,
    url_host: str | None,
    unconfirmed: set[str],
) -> dict[str, Any]:
    """Present one masked, projected record; native defaults return it unchanged."""
    if reference_types is not None:
        record, names = flatten_references(record, reference_types)
        unconfirmed.update(names)
    if url_host is not None:
        record = add_url(record, url_host, table, sys_id)
    return record


async def run_single_record(
    table: str,
    sys_id: str,
    projection: Projection,
    display_values: bool,
    client_factory: ServiceNowClientProvider,
    reference_types: Mapping[str, str] | None = None,
    url_host: str | None = None,
) -> CapabilityResult:
    """Fetch, mask, project, and present one record."""
    async with client_factory() as client:
        record = await client.get_record(
            table, sys_id, fields=projection.fields, display_values=display_values
        )

    unconfirmed: set[str] = set()
    data = _present(
        _project_record(mask_record(table, record), projection.fields),
        table,
        sys_id,
        reference_types,
        url_host,
        unconfirmed,
    )
    warnings = [unconfirmed_warning(unconfirmed)] if unconfirmed else None
    return operation_result(data=data, warnings=warnings)


async def run_aggregate(
    table: str,
    encoded_query: str,
    request: AggregateRequest,
    client_factory: ServiceNowClientProvider,
    warnings: list[str],
) -> CapabilityResult:
    """Execute a prepared Stats API request."""
    async with client_factory() as client:
        result = await client.aggregate(
            table,
            encoded_query,
            group_by=",".join(request.group_fields) or None,
            avg_fields=request.plan.avg_fields or None,
            sum_fields=request.plan.sum_fields or None,
            min_fields=request.plan.min_fields or None,
            max_fields=request.plan.max_fields or None,
        )
    return operation_result(data=result, warnings=warnings or None)


async def run_list(
    table: str,
    encoded_query: str,
    request: ListRequest,
    offset: int,
    display_values: bool,
    client_factory: ServiceNowClientProvider,
    warnings: list[str],
    reference_types: Mapping[str, str] | None = None,
    url_host: str | None = None,
) -> CapabilityResult:
    """Execute a prepared record-list request, then mask, project, and present rows."""
    fields = request.projection.fields
    async with client_factory() as client:
        result = await client.query_records(
            table,
            encoded_query,
            fields=fields,
            limit=request.limit,
            offset=offset,
            order_by=request.order_by or None,
            display_values=display_values,
        )

    unconfirmed: set[str] = set()
    masked = _present_rows(
        result["records"], table, fields, reference_types, url_host, unconfirmed
    )
    if unconfirmed:
        warnings.append(unconfirmed_warning(unconfirmed))
    if not masked and result["count"] > offset:
        warnings.append(
            "ServiceNow returned an empty page although X-Total-Count reports more matching rows. "
            "The Table API applies limit before ACL evaluation, so row access or ordering can cause this; "
            "change order_by or offset before concluding that no records match.",
        )
    return operation_result(
        data=masked,
        pagination={"offset": offset, "limit": request.limit, "total": result["count"]},
        warnings=warnings or None,
    )


def _present_rows(
    records: list[dict[str, Any]],
    table: str,
    fields: list[str] | None,
    reference_types: Mapping[str, str] | None,
    url_host: str | None,
    unconfirmed: set[str],
) -> list[dict[str, Any]]:
    """Mask, project, and present raw Table API rows."""
    return [
        present_record(record, table, fields, reference_types, url_host, unconfirmed)
        for record in records
    ]


def present_record(
    record: dict[str, Any],
    table: str,
    fields: list[str] | None,
    reference_types: Mapping[str, str] | None,
    url_host: str | None,
    unconfirmed: set[str],
    url_id: str | None = None,
) -> dict[str, Any]:
    """Mask, project, and present one raw row; the link uses url_id when given."""
    safe = mask_record(table, record)
    return _present(
        _project_record(safe, fields),
        table,
        safe.get("sys_id") if url_id is None else url_id,
        reference_types,
        url_host,
        unconfirmed,
    )


def compact_json_bytes(value: object) -> int:
    """Return the UTF-8 size of the compact JSON encoding used for result limits."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def auto_order_query(encoded_query: str, order_by: str) -> str:
    """Append the caller's order and a stable sys_id tie-breaker to the query."""
    query = encoded_query
    if order_by:
        prefix = "ORDERBYDESC" if order_by.startswith("-") else "ORDERBY"
        query = join_query(query, f"{prefix}{order_by.lstrip('-')}")
    clauses = query.split("^")
    if "ORDERBYsys_id" in clauses or "ORDERBYDESCsys_id" in clauses:
        return query
    return join_query(query, "ORDERBYsys_id")


@dataclass(slots=True)
class _AutoPages:
    """Accumulated rows and completeness evidence for one automatic read."""

    start: int
    page_size: int
    max_records: int
    next_offset: int
    rows: list[dict[str, Any]] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    unconfirmed: set[str] = field(default_factory=set)
    size: int = 0
    pages_read: int = 0
    total: int | None = None
    covered: bool = False
    stop: str | None = None
    stop_offset: int = 0
    gap: bool = False
    duplicates: int = 0
    total_changed: bool = False

    @property
    def incomplete(self) -> bool:
        return self.gap or bool(self.duplicates) or self.total_changed

    @property
    def complete(self) -> bool:
        return self.covered and self.start == 0 and not self.incomplete


async def run_auto_list(
    table: str,
    encoded_query: str,
    request: ListRequest,
    offset: int,
    pagination: AutoPagination,
    display_values: bool,
    client_factory: ServiceNowClientProvider,
    warnings: list[str],
    reference_types: Mapping[str, str] | None = None,
    url_host: str | None = None,
) -> CapabilityResult:
    """Read consecutive list pages and report whether the range was fully covered."""
    query = auto_order_query(encoded_query, request.order_by)
    state = _AutoPages(
        start=offset,
        page_size=request.limit,
        max_records=pagination.max_records,
        next_offset=offset,
    )
    async with client_factory() as client:
        while state.stop is None and not state.covered:
            page_offset = state.next_offset
            width = min(state.page_size, state.max_records - len(state.rows))
            page = await _read_page(
                client,
                table,
                query,
                request.projection.fields,
                width,
                page_offset,
                display_values,
            )
            state.pages_read += 1
            presented, unconfirmed, page_ids = _present_page(
                state.seen, page["records"], table, request, reference_types, url_host
            )
            if _exceeds_size(state, presented, page_offset):
                break
            state.unconfirmed.update(unconfirmed)
            state.duplicates += len(page["records"]) - len(presented)
            state.seen.update(page_ids)
            _accept_page(state, page, width, page_offset)
    return _auto_result(state, warnings)


async def _read_page(
    client: ServiceNowClient,
    table: str,
    query: str,
    fields: list[str] | None,
    width: int,
    offset: int,
    display_values: bool,
) -> dict[str, Any]:
    """Read one page; a failure discards all rows and names only the offset."""
    try:
        return await client.query_records(
            table,
            query,
            fields=fields,
            limit=width,
            offset=offset,
            order_by=None,
            display_values=display_values,
        )
    except (ServiceNowMCPError, httpx2.HTTPError) as exc:
        raise _page_error(exc, offset) from None


def _page_error[E: BaseException](exc: E, offset: int) -> E:
    """Copy the failure with a message that names only the page offset."""
    return replace_message(
        exc, f"Page at offset {offset} could not be read; no rows were returned."
    )


def replace_message[E: BaseException](exc: E, message: str) -> E:
    """Copy the failure type and attributes with a message that echoes no response data."""
    error = type(exc).__new__(type(exc))
    error.__dict__.update(exc.__dict__)
    error.args = (message,)
    return error


def _present_page(
    seen: set[str],
    records: list[dict[str, Any]],
    table: str,
    request: ListRequest,
    reference_types: Mapping[str, str] | None,
    url_host: str | None,
) -> tuple[list[dict[str, Any]], set[str], set[str]]:
    """Drop rows already returned by an earlier page, then present the rest."""
    kept: list[dict[str, Any]] = []
    page_ids: set[str] = set()
    for record in records:
        sys_id = record.get("sys_id")
        if isinstance(sys_id, str) and sys_id:
            if sys_id in seen:
                continue
            page_ids.add(sys_id)
        kept.append(record)
    unconfirmed: set[str] = set()
    presented = _present_rows(
        kept,
        table,
        request.projection.fields,
        reference_types,
        url_host,
        unconfirmed,
    )
    return presented, unconfirmed, page_ids


def _exceeds_size(
    state: _AutoPages, presented: list[dict[str, Any]], page_offset: int
) -> bool:
    """Add a whole page within the byte budget, or stop before it."""
    page_bytes = compact_json_bytes(presented)
    if state.size + page_bytes <= MAX_AUTO_BYTES:
        state.size += page_bytes
        state.rows.extend(presented)
        return False
    if state.pages_read == 1:
        raise CapabilityError(
            f"The first page exceeds the {MAX_AUTO_BYTES}-byte result limit; "
            "request fewer fields or a smaller pagination.page_size.",
            code="PAGE_TOO_LARGE",
        )
    state.stop = "size_limit"
    state.stop_offset = page_offset
    return True


def _accept_page(
    state: _AutoPages, page: dict[str, Any], width: int, page_offset: int
) -> None:
    """Record coverage evidence for an included page and decide whether to stop."""
    _record_total(state, page["count"])
    state.next_offset = page_offset + width
    received = len(page["records"])
    if state.total is None:
        short = received < width
    else:
        short = received < min(width, max(state.total - page_offset, 0))
        state.gap = state.gap or short
    if state.total is not None and state.next_offset >= state.total:
        state.covered = True
    elif len(state.rows) >= state.max_records:
        _stop(state, "max_records")
    elif state.pages_read >= MAX_AUTO_PAGES:
        _stop(state, "max_pages")
    elif state.total is None and short:
        _stop(state, "coverage_unknown")


def _record_total(state: _AutoPages, count: int) -> None:
    """Keep the latest known X-Total-Count and flag any change between pages."""
    if state.pages_read == 1:
        state.total = count or None
        return
    if state.total is None:
        return
    if count != state.total:
        state.total_changed = True
    if count:
        state.total = count


def _stop(state: _AutoPages, reason: str) -> None:
    state.stop = reason
    state.stop_offset = state.next_offset


def _auto_result(state: _AutoPages, warnings: list[str]) -> CapabilityResult:
    """Assemble rows, completeness metadata, and the reasons for any shortfall."""
    truncation: dict[str, Any] | None = None
    if state.stop is not None:
        truncation = {"reason": state.stop, "next_offset": state.stop_offset}
    elif state.incomplete:
        truncation = {"reason": "incomplete_pages", "next_offset": state.next_offset}

    pagination: dict[str, int | bool] = {
        "offset": state.start,
        "limit": state.page_size,
    }
    if state.total is not None:
        pagination["total"] = state.total
    pagination["pages_read"] = state.pages_read
    pagination["returned"] = len(state.rows)
    pagination["complete"] = state.complete
    if truncation is not None:
        pagination["next_offset"] = truncation["next_offset"]

    if state.unconfirmed:
        warnings.append(unconfirmed_warning(state.unconfirmed))
    warnings.extend(_auto_warnings(state))
    warnings.append(SNAPSHOT_WARNING)
    return operation_result(
        data=state.rows,
        pagination=pagination,
        warnings=warnings,
        truncation=truncation,
    )


def _auto_warnings(state: _AutoPages) -> list[str]:
    """Explain each completeness problem once."""
    reasons: list[str] = []
    if state.gap:
        reasons.append(
            "At least one page returned fewer rows than X-Total-Count implies. The Table API applies "
            "limit before ACL evaluation, so hidden rows or changed data can cause this; the result is "
            "not complete."
        )
    if state.duplicates:
        reasons.append(
            f"Dropped {state.duplicates} duplicate row(s) whose sys_id already appeared on an earlier page; "
            "data changed between page reads, so other rows may be missing."
        )
    if state.total_changed:
        reasons.append(
            "X-Total-Count changed between pages; matching data changed during the read, so the "
            "result is not complete."
        )
    stop_reasons = {
        "max_records": f"Stopped at pagination.max_records={state.max_records} rows.",
        "max_pages": f"Stopped at the {MAX_AUTO_PAGES}-page limit.",
        "size_limit": f"Stopped before a page that would exceed the {MAX_AUTO_BYTES}-byte result limit.",
        "coverage_unknown": (
            "ServiceNow reported no X-Total-Count and a page returned fewer rows than requested; "
            "because the Table API applies limit before ACL evaluation, more rows may exist."
        ),
    }
    if state.stop is not None:
        reasons.append(
            f"{stop_reasons[state.stop]} Continue with offset {state.stop_offset}."
        )
    return reasons
