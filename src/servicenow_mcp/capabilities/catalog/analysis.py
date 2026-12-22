"""Read-only composed analysis of requested items, journals and request trees."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, NoReturn

from servicenow_mcp.capabilities._table_read import Reader
from servicenow_mcp.capabilities.catalog._journals import (
    JOURNAL_TYPES,
    journal_fields,
    parse_since,
)
from servicenow_mcp.capabilities.catalog._variables import (
    SubmittedVariablesSnapshot,
    assemble_submitted_variables,
)
from servicenow_mcp.capabilities.catalog.request_trace import (
    prepare_trace,
    request_trace,
)
from servicenow_mcp.capabilities.contracts import CapabilityError, CapabilityResult
from servicenow_mcp.capabilities.contracts import result as operation_result
from servicenow_mcp.errors import NotFoundError
from servicenow_mcp.platform.client import ServiceNowClient, ServiceNowClientProvider
from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry
from servicenow_mcp.policy import MASK_VALUE, check_table_access, is_sensitive_field
from servicenow_mcp.query_builder import ServiceNowQuery
from servicenow_mcp.validation import (
    resolve_ref_value,
    validate_identifier,
    validate_sys_id,
)

if TYPE_CHECKING:
    from servicenow_mcp.auth import OAuthPKCEProvider
    from servicenow_mcp.config import Settings


_VALID_ACTIONS: Final[frozenset[str]] = frozenset(
    {"ritm_variables", "journal_history", "request_trace", "describe"}
)

_ACTION_REGISTRY: Final[dict[str, dict[str, Any]]] = {
    "ritm_variables": {
        "description": (
            "Return paginated submitted variable answers for one sc_req_item record, with "
            "data.unsupported_features.multi_row_variable_sets presence metadata."
        ),
        "params": {
            "sys_id": "str (32-char)",
            "limit": "int (optional)",
            "offset": "int (optional)",
        },
    },
    "journal_history": {
        "description": "Return date-bounded sys_journal_field entries; audit.history remains field-change history.",
        "params": {
            "table": "str",
            "sys_id": "str (32-char)",
            "fields": "comments,work_notes,close_notes (optional)",
            "since": "YYYY-MM-DD (optional, overrides window_days)",
            "window_days": "int (optional, default 90)",
            "limit": "int (optional)",
            "offset": "int (optional)",
        },
    },
    "request_trace": {
        "description": (
            "To see why an item looks stuck: call request_trace with its number; check "
            "observations first. Returns the REQ -> RITM -> SCTASK tree; objects chain by sys_id."
        ),
        "params": {
            "number": "REQ, RITM or SCTASK number; or pass table and sys_id",
            "table": "sc_request, sc_req_item or sc_task (with sys_id)",
            "sys_id": "str (32-char)",
            "include": (
                "items,tasks,approvals (default),variables,journals,attachments,workflow,assets"
            ),
            "fields": "journal fields with include journals (optional)",
            "since": "YYYY-MM-DD (optional; required when the date policy covers a read table)",
            "window_days": "int, journals only (optional, default 90)",
            "limit": "int per section (optional, at most the server row limit)",
            "offset": "int per section (optional)",
        },
    },
    "describe": {
        "description": "Return this action registry without platform I/O.",
        "params": {},
    },
}


def _error(message: str) -> NoReturn:
    raise CapabilityError(message)


def _records(result: dict[str, Any]) -> list[dict[str, Any]]:
    records = result.get("records")
    return list(records) if isinstance(records, list) else []


def _effective_page(limit: int, offset: int, settings: Settings) -> tuple[int, int]:
    if offset < 0:
        raise ValueError("offset must be zero or greater.")
    if limit < 0:
        raise ValueError("limit must be zero or greater.")
    effective_limit = limit or settings.max_row_limit
    return min(effective_limit, settings.max_row_limit), offset


async def _ritm_variables(
    client: ServiceNowClient,
    *,
    sys_id: str,
    limit: int,
    offset: int,
    settings: Settings,
) -> CapabilityResult:
    for table in (
        "sc_req_item",
        "sc_item_option_mtom",
        "sc_item_option",
        "item_option_new",
        "sc_multi_row_question_answer",
    ):
        check_table_access(table)
    validate_sys_id(sys_id)
    effective_limit, effective_offset = _effective_page(limit, offset, settings)
    try:
        target = await client.get_record("sc_req_item", sys_id, fields=["sys_id"])
    except NotFoundError:
        return _error("Requested item was not found.")

    mrvs_result = await client.query_records(
        "sc_multi_row_question_answer",
        ServiceNowQuery()
        .equals("parent_id", sys_id)
        .equals("parent_table_name", "sc_req_item")
        .order_by("sys_id")
        .build(),
        fields=["sys_id"],
        limit=min(effective_limit, 1),
    )
    has_mrvs = bool(_records(mrvs_result))

    links_result = await client.query_records(
        "sc_item_option_mtom",
        ServiceNowQuery().equals("request_item", sys_id).order_by("sys_id").build(),
        fields=["sys_id", "sc_item_option"],
        limit=effective_limit,
        offset=effective_offset,
    )
    links = _records(links_result)
    option_ids = [
        value
        for value in dict.fromkeys(
            resolve_ref_value(row.get("sc_item_option")) for row in links
        )
        if value
    ]
    options = (
        _records(
            await client.query_records(
                "sc_item_option",
                ServiceNowQuery().in_list("sys_id", option_ids).build(),
                fields=["sys_id", "item_option_new", "value"],
                limit=len(option_ids),
            ),
        )
        if option_ids
        else []
    )
    definition_ids = [
        value
        for value in dict.fromkeys(
            resolve_ref_value(row.get("item_option_new")) for row in options
        )
        if value
    ]
    definitions = (
        _records(
            await client.query_records(
                "item_option_new",
                ServiceNowQuery().in_list("sys_id", definition_ids).build(),
                fields=[
                    "sys_id",
                    "name",
                    "question_text",
                    "type",
                    "reference",
                    "variable_set",
                ],
                limit=len(definition_ids),
                display_values=False,
            ),
        )
        if definition_ids
        else []
    )
    snapshot = SubmittedVariablesSnapshot(
        sys_id=resolve_ref_value(target.get("sys_id")) or sys_id,
        links=links,
        options=options,
        definitions=definitions,
        has_mrvs=has_mrvs,
        total=int(links_result.get("count", len(links))),
        effective_limit=effective_limit,
        effective_offset=effective_offset,
    )
    return assemble_submitted_variables(snapshot)


async def _journal_history(
    client: ServiceNowClient,
    *,
    table: str,
    sys_id: str,
    fields: list[str],
    since: str,
    window_days: int,
    limit: int,
    offset: int,
    settings: Settings,
    dictionary: DictionaryRegistry,
) -> CapabilityResult:
    validate_identifier(table)
    check_table_access(table)
    check_table_access("sys_journal_field")
    validate_sys_id(sys_id)
    effective_limit, effective_offset = _effective_page(limit, offset, settings)
    requested_fields = journal_fields(fields)
    cutoff, effective_window, is_explicit_since = parse_since(since, window_days)
    dictionary_fields = {
        field.name: field for field in await dictionary.get_all_fields(table)
    }
    invalid = [
        name
        for name in requested_fields
        if name not in dictionary_fields
        or dictionary_fields[name].internal_type not in JOURNAL_TYPES
    ]
    if invalid:
        return _error(
            f"Field(s) are not journal-compatible on table {table!r}: {','.join(invalid)}."
        )

    target = await client.query_records(
        table,
        ServiceNowQuery().equals("sys_id", sys_id).build(),
        fields=["sys_id"],
        limit=1,
    )
    if not _records(target):
        return _error("Target record was not found.")
    query = (
        ServiceNowQuery()
        .equals("name", table)
        .equals("element_id", sys_id)
        .in_list("element", requested_fields)
        .greater_or_equal("sys_created_on", cutoff)
        .order_by("sys_created_on")
        .order_by("sys_id")
        .build()
    )
    result = await client.query_records(
        "sys_journal_field",
        query,
        fields=[
            "sys_id",
            "element",
            "element_id",
            "sys_created_on",
            "sys_created_by",
            "value",
        ],
        limit=effective_limit,
        offset=effective_offset,
    )
    entries = _records(result)
    for entry in entries:
        if is_sensitive_field(resolve_ref_value(entry.get("element"))):
            entry["value"] = MASK_VALUE
    total = int(result.get("count", len(entries)))
    return operation_result(
        data={
            "table": table,
            "sys_id": sys_id,
            "fields": requested_fields,
            "window": {
                "since": cutoff,
                "window_days": effective_window,
                "explicit_since": is_explicit_since,
            },
            "entry_count": len(entries),
            "entries": entries,
        },
        pagination={
            "offset": effective_offset,
            "limit": effective_limit,
            "total": total,
        },
        warnings=[
            "ServiceNow row and field ACLs and journal retention govern completeness."
        ],
    )


class AnalysisCapability:
    def __init__(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        dictionary: DictionaryRegistry | None = None,
        client_factory: ServiceNowClientProvider | None = None,
    ) -> None:
        """Bind the operation's platform and metadata dependencies."""
        client_factory = client_factory or (
            lambda: ServiceNowClient(settings, auth_provider)
        )
        dictionary_registry = dictionary or DictionaryRegistry(
            settings, auth_provider, client_factory
        )

        self.auth_provider = auth_provider
        self.client_factory = client_factory
        self.dictionary = dictionary
        self.dictionary_registry = dictionary_registry
        self.settings = settings

    async def analysis(
        self,
        action: str,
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
        """Execute the analysis capability with native typed inputs."""
        if action == "request_trace":
            return await self._request_trace(
                number=number,
                table=table,
                sys_id=sys_id,
                include=include,
                fields=fields,
                since=since,
                window_days=window_days,
                limit=limit,
                offset=offset,
            )
        supplied = [
            name
            for name, value in (("number", number), ("include", include))
            if value is not None
        ]
        if supplied and action in _VALID_ACTIONS:
            return _error(
                f"Remove {', '.join(supplied)}; {action} does not accept these arguments."
            )
        table = "" if table is None else table
        sys_id = "" if sys_id is None else sys_id
        fields = [] if fields is None else fields
        since = "" if since is None else since
        window_days = 0 if window_days is None else window_days
        limit = 0 if limit is None else limit
        offset = 0 if offset is None else offset

        if action not in _VALID_ACTIONS:
            return _error(
                f"Unknown action {action!r}. Expected one of: {sorted(_VALID_ACTIONS)}."
            )
        if action == "describe":
            return operation_result(data={"actions": _ACTION_REGISTRY})
        if not sys_id:
            return _error(f"sys_id is required for action={action!r}.")
        async with self.client_factory() as client:
            if action == "ritm_variables":
                return await _ritm_variables(
                    client,
                    sys_id=sys_id,
                    limit=limit,
                    offset=offset,
                    settings=self.settings,
                )
            if not table:
                return _error("table is required for action='journal_history'.")
            return await _journal_history(
                client,
                table=table,
                sys_id=sys_id,
                fields=fields,
                since=since,
                window_days=window_days,
                limit=limit,
                offset=offset,
                settings=self.settings,
                dictionary=self.dictionary_registry,
            )

    async def _request_trace(
        self,
        *,
        number: str | None,
        table: str | None,
        sys_id: str | None,
        include: list[str] | None,
        fields: list[str] | None,
        since: str | None,
        window_days: int | None,
        limit: int | None,
        offset: int | None,
    ) -> CapabilityResult:
        request = prepare_trace(
            self.settings,
            number=number,
            table=table,
            sys_id=sys_id,
            include=include,
            fields=fields,
            since=since,
            window_days=window_days,
            limit=limit,
            offset=offset,
        )
        async with self.client_factory() as client:
            read = Reader(
                client,
                self.dictionary_registry,
                self.settings,
                request.limit,
                request.offset,
                request.created,
            )
            data = await request_trace(read, request)
        return operation_result(
            data=data,
            pagination={"limit": request.limit, "offset": request.offset},
            warnings=read.warnings or None,
            truncation=read.truncation or None,
        )
