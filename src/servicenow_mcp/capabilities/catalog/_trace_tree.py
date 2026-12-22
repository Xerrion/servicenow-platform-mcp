"""Resolve and read the REQ -> RITM -> SCTASK spine of one request trace."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._table_read import MAX_CANDIDATES, outcome, ref, text
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.records._query_by_ids import id_batches
from servicenow_mcp.capabilities.records._query_parsing import join_query
from servicenow_mcp.query_builder import ServiceNowQuery

if TYPE_CHECKING:
    from servicenow_mcp.capabilities._table_read import Reader

REQUEST: Final[str] = "sc_request"
ITEM: Final[str] = "sc_req_item"
TASK: Final[str] = "sc_task"
# Child table -> (reference column, parent table).
PARENT: Final[dict[str, tuple[str, str]]] = {
    ITEM: ("request", REQUEST),
    TASK: ("request_item", ITEM),
}
CORE: Final[dict[str, tuple[str, ...]]] = {
    REQUEST: ("number", "active", "state"),
    ITEM: ("number", "request", "active", "state"),
    TASK: ("number", "request_item", "active", "state"),
}
PARENT_HIDDEN: Final[str] = "parent_not_visible"
_MAX_PAGES: Final[int] = 5


def boolean(value: Any) -> bool | None:
    """Return the stored true/false flag; None when the value is not visible."""
    raw = text(value)
    return True if raw == "true" else False if raw == "false" else None


def dated(read: Reader, table: str, query: str) -> str:
    """Add the caller's creation-date filter only where the date policy requires one."""
    if table in read.settings.date_filter_required_table_set:
        return join_query(query, read.created)
    return query


@dataclass(frozen=True)
class Collected:
    """Rows of one relation read; reason is None only when every match was read."""

    rows: list[dict[str, Any]]
    reason: str | None


async def collect(
    read: Reader,
    table: str,
    column: str,
    ids: list[str],
    fields: list[str],
    where: str = "",
) -> Collected:
    """Read every row whose column is in ids: id-IN batches, a few pages each."""
    found: dict[str, dict[str, Any]] = {}
    reason: str | None = None
    size = read.settings.max_row_limit
    for batch in id_batches(sorted(set(ids)), read.settings):
        query = dated(read, table, join_query(where, f"{column}IN{','.join(batch)}"))
        seen = total = 0
        for page in range(_MAX_PAGES):
            rows, total = await read.rows(
                table, f"{query}^ORDERBYsys_id", fields, size, page * size
            )
            seen += len(rows)
            for row in rows:
                if sys_id := ref(row.get("sys_id")):
                    found.setdefault(sys_id, row)
            if not (total > (page + 1) * size if total else len(rows) == size):
                break
        else:
            reason = "read_limit"
            continue
        if total > seen and reason is None:
            reason = "incomplete_visibility"
    return Collected(list(found.values()), reason)


async def _lookup(
    read: Reader, table: str, column: str, value: str, fields: list[str]
) -> list[dict[str, Any]]:
    query = dated(read, table, ServiceNowQuery().equals(column, value).build())
    limit = min(MAX_CANDIDATES + 1, read.settings.max_row_limit)
    rows, _ = await read.rows(table, f"{query}^ORDERBYsys_id", fields, limit)
    return [
        row
        for row in rows
        if (sys_id := ref(row.get("sys_id")))
        and (
            sys_id == value
            if column == "sys_id"
            else (text(row.get("number")) or "").upper() == value
        )
    ]


async def entry(
    read: Reader,
    table: str,
    number: str | None,
    sys_id: str | None,
    fields: list[str],
) -> dict[str, Any]:
    """Read the one visible record named by number or by sys_id."""
    if number is not None:
        matches = await _lookup(read, table, "number", number, fields)
    else:
        assert sys_id is not None
        matches = await _lookup(read, table, "sys_id", sys_id, fields)
    if not matches:
        raise CapabilityError("No visible record matches.", "NOT_FOUND")
    if len(matches) > 1:
        raise CapabilityError(
            "Several visible records match the number; repeat the call with table and one candidate sys_id.",
            "AMBIGUOUS_MATCH",
            outcome=outcome(
                "candidates",
                [
                    {
                        "table": table,
                        "sys_id": ref(row.get("sys_id")),
                        "number": text(row.get("number")),
                    }
                    for row in matches
                ],
            ),
        )
    return matches[0]


@dataclass(frozen=True)
class Tree:
    """The selected record, the visible root and the raw spine rows."""

    selected: dict[str, Any]
    root: dict[str, Any] | None
    items: Collected
    tasks: Collected | None
    unresolved: list[str]


async def resolve(
    read: Reader,
    table: str,
    number: str | None,
    sys_id: str | None,
    fields: dict[str, list[str]],
    *,
    items: bool,
    tasks: bool,
) -> Tree:
    """Follow parent references to the root, then read all its items and tasks."""
    row = await entry(read, table, number, sys_id, fields[table])
    selected = {
        "table": table,
        "sys_id": ref(row.get("sys_id")),
        "number": text(row.get("number")),
    }
    chain = {table: row}
    unresolved: list[str] = []
    while table in PARENT:
        column, parent = PARENT[table]
        target = ref(row.get(column))
        found = (
            await read.attempt(
                f"parent not visible: the {parent} read failed; retry later or check access.",
                _lookup(read, parent, "sys_id", target, fields[parent]),
            )
            if target
            else []
        )
        if not found:
            if target:
                unresolved.append(row_id(row))
                read.warn("parent not visible; the rest of the tree is not inferred.")
            else:
                read.warn(
                    "no visible parent reference; the rest of the tree is not inferred."
                )
            break
        table, row = parent, found[0]
        chain[table] = row
    root = chain.get(REQUEST)
    if root is None:
        return Tree(
            selected,
            None,
            Collected([chain[ITEM]] if ITEM in chain else [], PARENT_HIDDEN),
            Collected([chain[TASK]] if TASK in chain else [], PARENT_HIDDEN),
            unresolved,
        )
    item_rows = (
        await collect(read, ITEM, "request", [row_id(root)], fields[ITEM])
        if items
        else Collected([], None)
    )
    task_rows = (
        await collect(
            read,
            TASK,
            "request_item",
            [row_id(item) for item in item_rows.rows],
            fields[TASK],
        )
        if tasks
        else None
    )
    return Tree(selected, root, item_rows, task_rows, unresolved)


def row_id(row: dict[str, Any]) -> str:
    """Return the sys_id of a row already validated by its read."""
    sys_id = ref(row.get("sys_id"))
    assert sys_id is not None
    return sys_id


def ordered(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order spine rows by number, then sys_id."""
    return sorted(rows, key=lambda row: (text(row.get("number")) or "", row_id(row)))
