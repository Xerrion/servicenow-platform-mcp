"""Trace the classic workflow contexts and observed steps of one requested item."""

from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._table_read import (
    MAX_CANDIDATES,
    READ_ERRORS,
    SYS_ID,
    outcome,
    ref,
    text,
)
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.records._query_parsing import join_query
from servicenow_mcp.capabilities.workflow._transitions import ACTIVITY, transitions
from servicenow_mcp.query_builder import ServiceNowQuery

if TYPE_CHECKING:
    from servicenow_mcp.capabilities._table_read import Reader

RECORD: Final[str] = "sc_req_item"
CONTEXT: Final[str] = "wf_context"
HISTORY: Final[str] = "wf_history"
_CONTEXT_COLUMNS: Final[tuple[str, ...]] = ("table", "id", "state", "workflow_version")
_OPTIONAL_CONTEXT_COLUMNS: Final[tuple[str, ...]] = ("workflow", "started", "ended")
_HISTORY_COLUMNS: Final[tuple[str, ...]] = (
    "context",
    "activity",
    "state",
    "sys_created_on",
)


async def trace(read: Reader, record: str) -> dict[str, Any]:
    item = await _record(read, record)
    contexts = await _contexts(read, item["sys_id"])
    history, available = await _history(read, [c["sys_id"] for c in contexts])
    return {
        "record": item,
        "contexts": contexts,
        "history": history,
        "history_available": available,
    }


async def _record(read: Reader, record: str) -> dict[str, Any]:
    await read.verify(RECORD, ("number",))
    by_id = bool(SYS_ID.fullmatch(record))
    column, value = ("sys_id", record) if by_id else ("number", record.upper())
    query = ServiceNowQuery().equals(column, value).order_by("sys_id").build()
    limit = min(MAX_CANDIDATES + 1, read.settings.max_row_limit)
    rows, _ = await read.rows(RECORD, query, ["sys_id", "number"], limit)
    matches: list[dict[str, Any]] = [
        {"sys_id": sys_id, "number": text(row.get("number"))}
        for row in rows
        if (sys_id := ref(row.get("sys_id")))
        and (sys_id if by_id else (text(row.get("number")) or "").upper()) == value
    ]
    if not matches:
        raise CapabilityError("No visible record matches.")
    if len(matches) > 1:
        raise CapabilityError(
            "Several visible records match the number; repeat the call with one candidate sys_id as record.",
            "AMBIGUOUS_MATCH",
            outcome=outcome("candidates", matches),
        )
    return matches[0]


async def _contexts(read: Reader, record: str) -> list[dict[str, Any]]:
    """Read the record's contexts with the version each one actually ran."""
    await read.verify(CONTEXT, _CONTEXT_COLUMNS)
    known = await read.known(CONTEXT)
    extra = [name for name in _OPTIONAL_CONTEXT_COLUMNS if name in known]
    query = join_query(
        ServiceNowQuery().equals("table", RECORD).equals("id", record).build(),
        read.created,
    )
    # Contexts scope the history, so the caller's history page must not move them.
    cap = read.settings.max_row_limit
    rows, total = await read.rows(
        CONTEXT,
        f"{query}^ORDERBYsys_id",
        ["sys_id", *_CONTEXT_COLUMNS, *extra],
        cap,
    )
    if total > len(rows) or (not total and len(rows) == cap):
        reason = "row_limit" if len(rows) == cap else "incomplete_visibility"
        read.truncation["contexts"] = {"reason": reason}
        read.warn(
            "contexts: not all contexts were read; history covers only the listed ones."
        )
    contexts = []
    for row in rows:
        sys_id = ref(row.get("sys_id"))
        if (
            not sys_id
            or ref(row.get("id")) != record
            or text(row.get("table")) != RECORD
        ):
            read.warn("contexts: some record links are not visible.")
            continue
        context: dict[str, Any] = {
            "sys_id": sys_id,
            "state": text(row.get("state")),
            "workflow_version": ref(row.get("workflow_version")),
        }
        if "workflow" in extra:
            context["workflow"] = ref(row.get("workflow"))
        context.update(
            {name: text(row.get(name)) for name in extra if name != "workflow"}
        )
        contexts.append(context)
    contexts.sort(key=lambda context: context["sys_id"])
    cache: dict[str, list[dict[str, Any]] | None] = {}
    for context in contexts:
        version = context["workflow_version"]
        if version is None:
            read.warn(
                "contexts: a workflow_version is not visible; possible_transitions omitted."
            )
            continue
        if version not in cache:
            cache[version] = await read.attempt(
                "possible_transitions: cannot verify or read wf_transition; omitted.",
                transitions(read, version, "possible_transitions", paged=False),
            )
        found = cache[version]
        if found is not None:
            context["possible_transitions"] = [
                {"from": t["from"], "to": t["to"], "condition": t["condition"]}
                for t in found
            ]
    return contexts


async def _history(
    read: Reader, contexts: list[str]
) -> tuple[list[dict[str, Any]], bool]:
    """Read observed steps; unverified or unreadable history is reported, not guessed."""
    missing = (
        "history: wf_history is unverified or unreadable; execution steps are missing."
    )
    try:
        await read.verify(HISTORY, _HISTORY_COLUMNS)
        named = "name" in await read.known(ACTIVITY)
    except READ_ERRORS:
        read.warn(missing)
        return [], False
    if not contexts:
        return [], True
    fields = ["sys_id", *_HISTORY_COLUMNS, *(["activity.name"] if named else [])]
    query = join_query(
        ServiceNowQuery().in_list("context", contexts).build(), read.created
    )
    rows = await read.attempt(
        missing,
        read.page(
            "history", HISTORY, f"{query}^ORDERBYsys_created_on^ORDERBYsys_id", fields
        ),
    )
    if rows is None:
        return [], False
    wanted = set(contexts)
    steps = sorted(
        (
            (text(row.get("sys_created_on")) or "", sys_id, row)
            for row in rows
            if (sys_id := ref(row.get("sys_id"))) and ref(row.get("context")) in wanted
        ),
        key=lambda step: step[:2],
    )
    if len(steps) != len(rows):
        read.warn("history: some context links are not visible.")
    return [
        {
            "context": ref(row.get("context")),
            "activity": ref(row.get("activity")),
            "activity_name": text(row.get("activity.name")),
            "state": text(row.get("state")),
            "at": at or None,
        }
        for at, _, row in steps
    ], True
