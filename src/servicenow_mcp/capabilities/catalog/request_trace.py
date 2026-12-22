"""Trace one service-catalog request tree REQ -> RITM -> SCTASK with explicit observations."""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._table_read import SYS_ID, ref, text
from servicenow_mcp.capabilities.catalog import _trace_sections as sections
from servicenow_mcp.capabilities.catalog._journals import journal_fields, parse_since
from servicenow_mcp.capabilities.catalog._trace_observations import (
    CHOICE,
    STAMPS,
    Evidence,
    observe,
)
from servicenow_mcp.capabilities.catalog._trace_tree import (
    CORE,
    ITEM,
    REQUEST,
    TASK,
    boolean,
    ordered,
    resolve,
    row_id,
)
from servicenow_mcp.capabilities.contracts import CapabilityError

if TYPE_CHECKING:
    from servicenow_mcp.capabilities._table_read import Reader
    from servicenow_mcp.config import Settings

SECTIONS: Final[tuple[str, ...]] = (
    "items",
    "tasks",
    "approvals",
    "variables",
    "journals",
    "attachments",
    "workflow",
    "assets",
)
DEFAULT_INCLUDE: Final[tuple[str, ...]] = ("items", "tasks", "approvals")
_OPTIONAL: Final[tuple[str, ...]] = SECTIONS[2:]
_TASK_SECTIONS: Final[frozenset[str]] = frozenset({"tasks", "journals", "attachments"})
_NUMBER: Final[re.Pattern[str]] = re.compile(r"(REQ|RITM|SCTASK)\d+")
_PREFIX: Final[dict[str, str]] = {"REQ": REQUEST, "RITM": ITEM, "SCTASK": TASK}
_ITEM_EXTRAS: Final[tuple[str, ...]] = ("stage", "cat_item")
_REASON_WARNINGS: Final[dict[str, str]] = {
    "incomplete_visibility": "{section}: some rows are not visible to this user.",
    "read_limit": "{section}: more rows exist than one call reads; the section is incomplete.",
}


@dataclass(frozen=True)
class TraceRequest:
    """Validated request_trace arguments; building one makes no request."""

    table: str
    number: str | None
    sys_id: str | None
    include: tuple[str, ...]
    limit: int
    offset: int
    created: str
    fields: list[str]
    cutoff: str


def prepare_trace(
    settings: Settings,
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
) -> TraceRequest:
    """Check every argument and the date policy before any platform request."""
    table, number = _entry(number, table, sys_id)
    chosen = _include(include)
    if "journals" not in chosen:
        supplied = [
            name
            for name, value in (("fields", fields), ("window_days", window_days))
            if value
        ]
        if supplied:
            raise CapabilityError(
                f"Remove {', '.join(supplied)}; they apply only with include journals."
            )
    limit = limit or settings.max_row_limit
    if not 1 <= limit <= settings.max_row_limit:
        raise CapabilityError(f"Pass limit from 1 to {settings.max_row_limit}.")
    offset = offset or 0
    if offset < 0:
        raise CapabilityError("Pass offset of 0 or more.")
    since = since or None
    try:
        cutoff = parse_since(since or "", window_days or 0)[0]
        journal = journal_fields(fields or [])
    except ValueError as exc:
        raise CapabilityError(str(exc)) from None
    covered = sorted(_tables(table, chosen) & settings.date_filter_required_table_set)
    if covered and since is None:
        raise CapabilityError(
            f"Pass since as YYYY-MM-DD; the date policy covers {', '.join(covered)}.",
            missing_arguments=["since"],
        )
    return TraceRequest(
        table=table,
        number=number,
        sys_id=sys_id if number is None else None,
        include=chosen,
        limit=limit,
        offset=offset,
        created=f"sys_created_on>={since}" if since else "",
        fields=journal,
        cutoff=cutoff,
    )


def _entry(
    number: str | None, table: str | None, sys_id: str | None
) -> tuple[str, str | None]:
    if number is not None:
        if table is not None or sys_id is not None:
            raise CapabilityError("Pass number, or table with sys_id; not both.")
        value = number.upper()
        match = _NUMBER.fullmatch(value)
        if match is None:
            raise CapabilityError(
                "Pass number as REQ, RITM or SCTASK followed by digits, "
                "or pass table sc_task with its sys_id for other task numbers."
            )
        return _PREFIX[match[1]], value
    if table is None or sys_id is None:
        missing = [
            name for name, value in (("table", table), ("sys_id", sys_id)) if not value
        ]
        raise CapabilityError(
            "Pass number, or table with sys_id.",
            missing_arguments=["number", *missing] if len(missing) == 2 else missing,
        )
    if table not in _PREFIX.values():
        raise CapabilityError("Pass table as sc_request, sc_req_item or sc_task.")
    if not SYS_ID.fullmatch(sys_id):
        raise CapabilityError("Pass sys_id as a 32-character lowercase hex id.")
    return table, None


def _include(include: list[str] | None) -> tuple[str, ...]:
    requested = DEFAULT_INCLUDE if include is None else include
    unknown = sorted(set(requested) - set(SECTIONS))
    if unknown:
        raise CapabilityError(
            f"Remove include values {', '.join(unknown)}; use {', '.join(SECTIONS)}."
        )
    return tuple(section for section in SECTIONS if section in requested)


def _needs_tasks(table: str, include: tuple[str, ...]) -> bool:
    return table == TASK or not _TASK_SECTIONS.isdisjoint(include)


def _tables(table: str, include: tuple[str, ...]) -> set[str]:
    """Every table one call may query for these sections."""
    tables = {REQUEST, ITEM, *([TASK] if _needs_tasks(table, include) else [])}
    if "tasks" in include:
        tables.add(CHOICE)
    for section in _OPTIONAL:
        if section in include:
            tables.update(sections.COLUMNS[section])
    return tables


async def request_trace(read: Reader, request: TraceRequest) -> dict[str, Any]:
    include = request.include
    needs_tasks = _needs_tasks(request.table, include)
    for table in (REQUEST, ITEM, *([TASK] if needs_tasks else [])):
        await read.verify(table, CORE[table])
    usable = [s for s in _OPTIONAL if s in include and await sections.usable(read, s)]
    fields = {table: ["sys_id", *CORE[table]] for table in (REQUEST, ITEM, TASK)}
    extras = [name for name in _ITEM_EXTRAS if name in await read.known(ITEM)]
    fields[ITEM] += extras
    anchors: set[str] = set()
    stamps = False
    if "approvals" in usable and {"items", "tasks"} <= set(include):
        for table in (REQUEST, ITEM):
            if "approval_set" in await read.known(table):
                anchors.add(table)
                fields[table].append("approval_set")
        stamps = set(STAMPS) <= await read.known(ITEM) and set(STAMPS) <= (
            await read.known(TASK)
        )
        if stamps:
            fields[ITEM] += STAMPS
            fields[TASK] += STAMPS

    tree = await resolve(
        read,
        request.table,
        request.number,
        request.sys_id,
        fields,
        items=bool(include),
        tasks=needs_tasks,
    )
    items = ordered(tree.items.rows)
    tasks = ordered(tree.tasks.rows) if tree.tasks else []
    item_ids = [row_id(row) for row in items]
    documents = {row_id(tree.root): REQUEST} if tree.root else {}
    documents |= dict.fromkeys(item_ids, ITEM)
    records = documents | dict.fromkeys(map(row_id, tasks), TASK)

    root = tree.root
    partial = tree.items.reason
    data: dict[str, Any] = {
        "root": None
        if root is None
        else {
            "table": REQUEST,
            "sys_id": row_id(root),
            "number": text(root.get("number")),
            "active": boolean(root.get("active")),
            "state": text(root.get("state")),
        },
        "selected": tree.selected,
    }
    if "items" in include:
        shaped = [_item(row, extras) for row in items]
        data["items"] = _page(read, "items", shaped, tree.items.reason)
    if "tasks" in include and tree.tasks is not None:
        shaped = [_task(row) for row in tasks]
        data["tasks"] = _page(read, "tasks", shaped, tree.tasks.reason or partial)

    loaders = {
        "approvals": lambda: sections.approvals(read, documents),
        "variables": lambda: sections.variables(read, item_ids),
        "journals": lambda: sections.journals(
            read, records, request.fields, request.cutoff
        ),
        "attachments": lambda: sections.attachments(read, records),
        "workflow": lambda: sections.workflow(read, item_ids),
        "assets": lambda: sections.assets(read, item_ids),
    }
    approvals = None
    for section in usable:
        loaded = await sections.guarded(read, section, loaders[section])
        if loaded is None:
            continue
        rows, reason = loaded
        # A section read from an incomplete spine is itself incomplete.
        reason = reason or partial
        if section in _TASK_SECTIONS and tree.tasks is not None:
            reason = reason or tree.tasks.reason
        if section == "approvals":
            approvals = (rows, reason)
        data[section] = _page(read, section, rows, reason)

    data["observations"] = await observe(
        read,
        Evidence(
            tree=tree,
            include=frozenset(include),
            items=items,
            tasks=tasks,
            approvals=approvals,
            anchors=frozenset(anchors),
            stamps=stamps,
        ),
    )
    return data


def _item(row: dict[str, Any], extras: list[str]) -> dict[str, Any]:
    item = {
        "sys_id": row_id(row),
        "number": text(row.get("number")),
        "request": ref(row.get("request")),
        "active": boolean(row.get("active")),
        "state": text(row.get("state")),
    }
    if "stage" in extras:
        item["stage"] = text(row.get("stage"))
    if "cat_item" in extras:
        item["cat_item"] = ref(row.get("cat_item"))
    return item


def _task(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "sys_id": row_id(row),
        "number": text(row.get("number")),
        "request_item": ref(row.get("request_item")),
        "active": boolean(row.get("active")),
        "state": text(row.get("state")),
    }


def _page(
    read: Reader, section: str, rows: list[dict[str, Any]], reason: str | None
) -> list[dict[str, Any]]:
    """Return the caller's page of one section and record why it may be partial."""
    end = read.offset + read.limit
    truncation: dict[str, Any] = {}
    if reason:
        truncation["reason"] = reason
        if reason in _REASON_WARNINGS:
            read.warn(_REASON_WARNINGS[reason].format(section=section))
    if len(rows) > end:
        truncation.setdefault("reason", "page_limit")
        truncation["next_offset"] = end
        read.warn(f"{section}: more rows exist; call again with offset {end}.")
    if truncation:
        read.truncation[section] = truncation
    return rows[read.offset : end]
