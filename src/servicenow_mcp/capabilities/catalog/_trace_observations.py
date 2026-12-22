"""Facts about stored request-tree values; emitted only from complete, verified reads."""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._table_read import ref, text
from servicenow_mcp.capabilities.catalog._trace_tree import (
    TASK,
    Tree,
    boolean,
    dated,
    row_id,
)
from servicenow_mcp.query_builder import ServiceNowQuery

if TYPE_CHECKING:
    from servicenow_mcp.capabilities._table_read import Reader

CHOICE: Final[str] = "sys_choice"
CODES: Final[tuple[str, ...]] = (
    "CLOSED_ITEM_OPEN_TASK",
    "CLOSED_ITEM_SKIPPED_TASK",
    "ACTIVE_REQUEST_NO_OPEN_ITEMS",
    "APPROVED_NO_ACTIVITY",
    "UNRESOLVED_RELATION",
)
STAMPS: Final[tuple[str, ...]] = ("sys_created_on", "sys_updated_on")
_SKIPPED_STATE: Final[str] = "7"
_SKIPPED_LABEL: Final[re.Pattern[str]] = re.compile(r"skip", re.IGNORECASE)
_CHOICE_COLUMNS: Final[tuple[str, ...]] = ("name", "element", "value", "label")


@dataclass(frozen=True)
class Evidence:
    """The reads one call made, with what the dictionary confirmed."""

    tree: Tree
    include: frozenset[str]
    items: list[dict[str, Any]]
    tasks: list[dict[str, Any]]
    approvals: tuple[list[dict[str, Any]], str | None] | None
    anchors: frozenset[str]
    stamps: bool


async def observe(read: Reader, evidence: Evidence) -> list[dict[str, Any]]:
    """Return observations in a fixed code order with sorted ids."""
    found: dict[str, list[str]] = {}
    skipped: list[str] = []
    tree, include = evidence.tree, evidence.include
    root = tree.root
    spine = root is not None and tree.items.reason is None
    tasks = spine and tree.tasks is not None and tree.tasks.reason is None
    active = {row_id(row): boolean(row.get("active")) for row in evidence.items}

    if {"items", "tasks"} <= include:
        if tasks:
            closed = [
                task
                for task in evidence.tasks
                if active.get(ref(task.get("request_item")) or "") is False
            ]
            found["CLOSED_ITEM_OPEN_TASK"] = [
                row_id(task) for task in closed if boolean(task.get("active")) is True
            ]
            skipped_tasks = [
                row_id(task)
                for task in closed
                if text(task.get("state")) == _SKIPPED_STATE
            ]
            if skipped_tasks and await _skipped_state(read):
                found["CLOSED_ITEM_SKIPPED_TASK"] = skipped_tasks
        else:
            skipped += ["CLOSED_ITEM_OPEN_TASK", "CLOSED_ITEM_SKIPPED_TASK"]

    if "items" in include:
        if root is None or not spine or None in active.values():
            skipped.append("ACTIVE_REQUEST_NO_OPEN_ITEMS")
        elif boolean(root.get("active")) is True and True not in active.values():
            found["ACTIVE_REQUEST_NO_OPEN_ITEMS"] = [row_id(root)]

    if {"items", "tasks"} <= include and evidence.approvals is not None:
        approvals, reason = evidence.approvals
        approved = [row for row in approvals if row["state"] == "approved"]
        if approved and not (tasks and reason is None):
            skipped.append("APPROVED_NO_ACTIVITY")
        elif approved:
            found["APPROVED_NO_ACTIVITY"] = _quiet_approvals(read, evidence, approved)

    found["UNRESOLVED_RELATION"] = tree.unresolved
    if skipped:
        read.warn(
            f"observations: skipped {', '.join(dict.fromkeys(skipped))}; "
            "a section they need is incomplete."
        )
    return [
        {"code": code, "ids": sorted(set(found[code]))}
        for code in CODES
        if found.get(code)
    ]


def _quiet_approvals(
    read: Reader, evidence: Evidence, approved: list[dict[str, Any]]
) -> list[str]:
    """Approved approvals with no item or task created or updated after approval_set."""
    if not evidence.stamps:
        read.warn(
            "observations: APPROVED_NO_ACTIVITY not evaluated; sys_created_on and "
            "sys_updated_on are not verified on sc_req_item and sc_task."
        )
        return []
    unverified = sorted({row["table"] for row in approved} - evidence.anchors)
    if unverified:
        columns = ", ".join(f"{table}.approval_set" for table in unverified)
        read.warn(
            f"observations: APPROVED_NO_ACTIVITY not evaluated where the dictionary does not show {columns}."
        )
    records = [*evidence.items, *evidence.tasks]
    stamps = [text(row.get(column)) for row in records for column in STAMPS]
    if None in stamps:
        read.warn(
            "observations: skipped APPROVED_NO_ACTIVITY; some item or task timestamps are not visible."
        )
        return []
    latest = max((stamp for stamp in stamps if stamp), default="")
    assert evidence.tree.root is not None
    anchor = {
        row_id(row): text(row.get("approval_set"))
        for row in [evidence.tree.root, *evidence.items]
    }
    return [
        row["sys_id"]
        for row in approved
        if row["table"] in evidence.anchors
        and (at := anchor.get(row["document"]))
        and latest <= at
    ]


async def _skipped_state(read: Reader) -> bool:
    """Confirm in sys_choice that sc_task.state 7 is labelled as skipped."""
    message = (
        "observations: CLOSED_ITEM_SKIPPED_TASK not emitted; "
        "sys_choice does not confirm sc_task.state 7 as skipped."
    )
    known = await read.attempt(message, read.known(CHOICE))
    if known is None or not set(_CHOICE_COLUMNS) <= known:
        read.warn(message)
        return False
    query = (
        ServiceNowQuery()
        .in_list("name", [TASK, "task"])
        .equals("element", "state")
        .equals("value", _SKIPPED_STATE)
    )
    if "inactive" in known:
        query = query.equals("inactive", "false")
    extra = ["language"] if "language" in known else []
    limit = min(50, read.settings.max_row_limit)
    page = await read.attempt(
        message,
        read.rows(
            CHOICE,
            f"{dated(read, CHOICE, query.build())}^ORDERBYsys_id",
            ["sys_id", "name", "label", *extra],
            limit,
        ),
    )
    if page is None:
        return False
    rows, total = page
    # A table's own choice list replaces the one it inherits from task.
    own = [row for row in rows if text(row.get("name")) == TASK] or [
        row for row in rows if text(row.get("name")) == "task"
    ]
    english = [row for row in own if text(row.get("language")) in {None, "en"}]
    labels = [text(row.get("label")) or "" for row in english or own]
    confirmed = (
        total <= len(rows)
        and bool(labels)
        and all(_SKIPPED_LABEL.search(label) for label in labels)
    )
    if not confirmed:
        read.warn(message)
    return confirmed
