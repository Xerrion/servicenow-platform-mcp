"""Transitions of one workflow version with their visible conditions."""

from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._table_read import named, ref
from servicenow_mcp.query_builder import ServiceNowQuery

if TYPE_CHECKING:
    from servicenow_mcp.capabilities._table_read import Reader

ACTIVITY: Final[str] = "wf_activity"
TRANSITION: Final[str] = "wf_transition"
CONDITION: Final[str] = "wf_condition"
_FIELDS: Final[list[str]] = ["sys_id", "from", "to", "condition"]


async def transitions(
    read: Reader, version: str, section: str, *, paged: bool
) -> list[dict[str, Any]]:
    """Read transitions whose source activity belongs to the version.

    A paged read uses the caller's limit and offset; otherwise the server row limit applies.
    """
    await read.verify(ACTIVITY, ("workflow_version",))
    await read.verify(TRANSITION, ("from", "to", "condition"))
    query = (
        ServiceNowQuery()
        .equals("from.workflow_version", version)
        .order_by("sys_id")
        .build()
    )
    if paged:
        rows = await read.page(section, TRANSITION, query, _FIELDS)
    else:
        cap = read.settings.max_row_limit
        rows, total = await read.rows(TRANSITION, query, _FIELDS, cap)
        if total > len(rows) or (not total and len(rows) == cap):
            read.truncation[section] = {"reason": "row_limit"}
            read.warn(f"{section}: more transitions exist than the server row limit.")
    links = [
        (sys_id, source, target, ref(row.get("condition")))
        for row in rows
        if (sys_id := ref(row.get("sys_id")))
        and (source := ref(row.get("from")))
        and (target := ref(row.get("to")))
    ]
    if len(links) != len(rows):
        read.warn(f"{section}: some transition links are not visible.")
    ids = sorted({condition for *_, condition in links if condition})
    conditions = await _conditions(read, ids, section) if ids else {}
    return [
        {
            "sys_id": sys_id,
            "from": source,
            "to": target,
            "condition": conditions.get(condition) if condition else None,
        }
        for sys_id, source, target, condition in sorted(links)
    ]


async def _conditions(
    read: Reader, ids: list[str], section: str
) -> dict[str, dict[str, Any]]:
    """Map visible condition ids to their names; unreadable conditions stay null."""

    async def load() -> dict[str, dict[str, Any]]:
        await read.verify(CONDITION, ("name",))
        rows, _ = await read.by_ids(CONDITION, "sys_id", ids, ["sys_id", "name"])
        return {
            sys_id: named(CONDITION, row)
            for row in rows
            if (sys_id := ref(row.get("sys_id"))) in ids
        }

    found = await read.attempt(f"{section}: cannot read wf_condition.", load())
    if found is None or len(found) < len(ids):
        read.warn(f"{section}: condition is null where wf_condition is not visible.")
    return found or {}
