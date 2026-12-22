"""Optional request-trace sections read in id-IN batches across the whole tree."""

from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._table_read import READ_ERRORS, ref, text
from servicenow_mcp.capabilities.catalog._journals import JOURNAL_TYPES
from servicenow_mcp.capabilities.catalog._trace_tree import (
    ITEM,
    Collected,
    collect,
    row_id,
)
from servicenow_mcp.capabilities.catalog._variables import (
    SubmittedVariablesSnapshot,
    submitted_answers,
)
from servicenow_mcp.policy import MASK_VALUE, is_sensitive_field
from servicenow_mcp.query_builder import ServiceNowQuery
from servicenow_mcp.validation import resolve_ref_value

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from servicenow_mcp.capabilities._table_read import Reader

APPROVAL: Final[str] = "sysapproval_approver"
_MTOM: Final[str] = "sc_item_option_mtom"
_OPTION: Final[str] = "sc_item_option"
_DEFINITION: Final[str] = "item_option_new"
_MRVS: Final[str] = "sc_multi_row_question_answer"
_JOURNAL: Final[str] = "sys_journal_field"
_ATTACHMENT: Final[str] = "sys_attachment"
_CONTEXT: Final[str] = "wf_context"
_ASSET: Final[str] = "alm_asset"

# Section -> table -> columns the section reads; each needs dictionary evidence.
COLUMNS: Final[dict[str, dict[str, tuple[str, ...]]]] = {
    "approvals": {APPROVAL: ("sysapproval", "state", "approver", "sys_created_on")},
    "variables": {
        _MTOM: ("request_item", "sc_item_option"),
        _OPTION: ("item_option_new", "value"),
        _DEFINITION: ("name", "question_text", "type", "reference", "variable_set"),
        _MRVS: ("parent_id", "parent_table_name"),
    },
    "journals": {
        _JOURNAL: (
            "name",
            "element",
            "element_id",
            "value",
            "sys_created_on",
            "sys_created_by",
        )
    },
    "attachments": {
        _ATTACHMENT: (
            "table_name",
            "table_sys_id",
            "file_name",
            "content_type",
            "size_bytes",
            "sys_created_on",
        )
    },
    "workflow": {_CONTEXT: ("table", "id", "state", "workflow_version")},
    "assets": {_ASSET: ("request_line",)},
}

type Section = tuple[list[dict[str, Any]], str | None]


async def usable(read: Reader, section: str) -> bool:
    """Check the section's columns in the dictionary; a gap omits it with one warning."""
    missing: list[str] = []
    for table, columns in COLUMNS[section].items():
        known = await read.attempt(
            f"{section}: cannot read the {table} dictionary; section omitted.",
            read.known(table),
        )
        if known is None:
            return False
        missing += [f"{table}.{name}" for name in columns if name not in known]
    if missing:
        read.warn(
            f"{section}: the dictionary does not show {', '.join(missing)}; section omitted."
        )
    return not missing


async def guarded(
    read: Reader, section: str, load: Callable[[], Awaitable[Section]]
) -> Section | None:
    """Run one section read; a platform failure omits the section with one warning."""
    try:
        return await load()
    except READ_ERRORS:
        read.warn(f"{section}: the read failed; section omitted. Retry later.")
        return None


def _worst(*reads: Collected) -> str | None:
    reasons = {read.reason for read in reads} - {None}
    return "read_limit" if "read_limit" in reasons else next(iter(reasons), None)


def _fields(section: str, table: str) -> list[str]:
    return ["sys_id", *COLUMNS[section][table]]


async def approvals(read: Reader, documents: dict[str, str]) -> Section:
    """Approvals whose sysapproval is the root or one of its items."""
    found = await collect(
        read,
        APPROVAL,
        "sysapproval",
        list(documents),
        _fields("approvals", APPROVAL),
    )
    rows = [
        {
            "sys_id": row_id(row),
            "document": document,
            "table": documents[document],
            "state": text(row.get("state")),
            "approver": ref(row.get("approver")),
            "at": text(row.get("sys_created_on")),
        }
        for row in found.rows
        if (document := ref(row.get("sysapproval"))) in documents
    ]
    rows.sort(key=lambda row: (row["at"] or "", row["sys_id"]))
    return rows, found.reason


async def variables(read: Reader, items: list[str]) -> Section:
    """Submitted answers per item, masked exactly like ritm_variables."""
    links = await collect(
        read, _MTOM, "request_item", items, _fields("variables", _MTOM)
    )
    option_ids = list(
        dict.fromkeys(
            value
            for row in links.rows
            if (value := resolve_ref_value(row.get("sc_item_option")))
        )
    )
    options = await collect(
        read, _OPTION, "sys_id", option_ids, _fields("variables", _OPTION)
    )
    definition_ids = list(
        dict.fromkeys(
            value
            for row in options.rows
            if (value := resolve_ref_value(row.get("item_option_new")))
        )
    )
    definitions = await collect(
        read,
        _DEFINITION,
        "sys_id",
        definition_ids,
        _fields("variables", _DEFINITION),
    )
    mrvs = await collect(
        read,
        _MRVS,
        "parent_id",
        items,
        ["sys_id", "parent_id"],
        ServiceNowQuery().equals("parent_table_name", ITEM).build(),
    )
    with_mrvs = {text(row.get("parent_id")) for row in mrvs.rows}
    options_by_id = {row_id(row): row for row in options.rows}
    rows = []
    for item in items:
        item_links = sorted(
            (row for row in links.rows if ref(row.get("request_item")) == item),
            key=row_id,
        )
        item_options = [
            options_by_id[option]
            for option in dict.fromkeys(
                resolve_ref_value(row.get("sc_item_option")) for row in item_links
            )
            if option in options_by_id
        ]
        answers, warnings = submitted_answers(
            SubmittedVariablesSnapshot(
                sys_id=item,
                links=item_links,
                options=item_options,
                definitions=definitions.rows,
                has_mrvs=item in with_mrvs,
                total=len(item_links),
                effective_limit=len(item_links),
                effective_offset=0,
            )
        )
        for warning in warnings:
            read.warn(f"variables: {warning}")
        rows.append({"request_item": item, "answers": answers})
    return rows, _worst(links, options, definitions, mrvs)


async def journals(
    read: Reader, documents: dict[str, str], fields: list[str], cutoff: str
) -> Section:
    """Journal entries of the tree's records at or after the cutoff date."""
    tables = sorted(set(documents.values()))
    journal_columns: dict[str, set[str]] = {}
    for table in tables:
        journal_columns[table] = {
            column.name
            for column in await read.dictionary.get_all_fields(table)
            if column.internal_type in JOURNAL_TYPES
        }
    elements = [
        name for name in fields if any(name in journal_columns[t] for t in tables)
    ]
    for name in fields:
        if name not in elements:
            read.warn(f"journals: {name} is not a journal field here; skipped.")
    if not elements or not documents:
        return [], None
    where = (
        ServiceNowQuery()
        .in_list("name", tables)
        .in_list("element", elements)
        .greater_or_equal("sys_created_on", cutoff)
        .build()
    )
    found = await collect(
        read,
        _JOURNAL,
        "element_id",
        list(documents),
        _fields("journals", _JOURNAL),
        where,
    )
    entries = []
    for row in found.rows:
        document = text(row.get("element_id"))
        if document not in documents:
            continue
        element = text(row.get("element")) or ""
        at = text(row.get("sys_created_on"))
        entry = {
            "document": document,
            "table": text(row.get("name")),
            "field": element,
            "at": at,
            "by": text(row.get("sys_created_by")),
            "text": MASK_VALUE
            if is_sensitive_field(element)
            else text(row.get("value")),
        }
        entries.append((at or "", row_id(row), entry))
    entries.sort(key=lambda entry: entry[:2])
    return [entry for *_, entry in entries], found.reason


def _size(value: Any) -> int | None:
    raw = text(value)
    return int(raw) if raw is not None and raw.isdigit() else None


async def attachments(read: Reader, documents: dict[str, str]) -> Section:
    """Attachment metadata of the tree's records; content is never read."""
    found = await collect(
        read,
        _ATTACHMENT,
        "table_sys_id",
        list(documents),
        _fields("attachments", _ATTACHMENT),
        ServiceNowQuery()
        .in_list("table_name", sorted(set(documents.values())))
        .build(),
    )
    rows = [
        {
            "sys_id": row_id(row),
            "table_name": text(row.get("table_name")),
            "table_sys_id": document,
            "file_name": text(row.get("file_name")),
            "content_type": text(row.get("content_type")),
            "size_bytes": _size(row.get("size_bytes")),
            "at": text(row.get("sys_created_on")),
        }
        for row in found.rows
        if (document := text(row.get("table_sys_id"))) in documents
    ]
    rows.sort(key=lambda row: (row["at"] or "", row["sys_id"]))
    return rows, found.reason


async def workflow(read: Reader, items: list[str]) -> Section:
    """Classic workflow contexts per item; history stays with the workflow tool."""
    found = await collect(
        read,
        _CONTEXT,
        "id",
        items,
        _fields("workflow", _CONTEXT),
        ServiceNowQuery().equals("table", ITEM).build(),
    )
    wanted = set(items)
    contexts: dict[str, list[dict[str, Any]]] = {}
    for row in sorted(found.rows, key=row_id):
        item = ref(row.get("id"))
        if item in wanted and text(row.get("table")) == ITEM:
            contexts.setdefault(item, []).append(
                {
                    "sys_id": row_id(row),
                    "state": text(row.get("state")),
                    "workflow_version": ref(row.get("workflow_version")),
                }
            )
    read.warn(
        "workflow: for execution history, call the workflow tool with action=trace "
        "and record=<request_item>."
    )
    return [
        {"request_item": item, "contexts": contexts[item]}
        for item in items
        if item in contexts
    ], found.reason


async def assets(read: Reader, items: list[str]) -> Section:
    """Asset ids whose request_line is one of the tree's items."""
    found = await collect(
        read, _ASSET, "request_line", items, _fields("assets", _ASSET)
    )
    wanted = set(items)
    rows = [
        {"sys_id": row_id(row), "request_line": line}
        for row in sorted(found.rows, key=row_id)
        if (line := ref(row.get("request_line"))) in wanted
    ]
    return rows, found.reason
