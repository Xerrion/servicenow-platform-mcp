"""List the visible versions of one record without returning their payload."""

from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._table_read import SYS_ID, named, ref, text
from servicenow_mcp.capabilities.records._query_parsing import join_query
from servicenow_mcp.capabilities.update_set.xml import parse_record
from servicenow_mcp.query_builder import ServiceNowQuery

if TYPE_CHECKING:
    from servicenow_mcp.capabilities._table_read import Reader

VERSION: Final[str] = "sys_update_version"
UPDATE_SET: Final[str] = "sys_update_set"
_COLUMNS: Final[tuple[str, ...]] = (
    "name",
    "state",
    "source",
    "sys_recorded_at",
    "sys_created_on",
)


async def history(read: Reader, table: str, sys_id: str) -> dict[str, Any]:
    await read.verify(VERSION, _COLUMNS)
    known = await read.known(VERSION)
    extra = [name for name in ("source_table", "payload") if name in known]
    name = f"{table}_{sys_id}"
    query = join_query(ServiceNowQuery().equals("name", name).build(), read.created)
    rows = await read.page(
        "versions",
        VERSION,
        f"{query}^ORDERBYDESCsys_recorded_at^ORDERBYsys_id",
        ["sys_id", *_COLUMNS, *extra],
    )
    visible = [
        row for row in rows if ref(row.get("sys_id")) and text(row.get("name")) == name
    ]
    if len(visible) != len(rows):
        read.warn("versions: some rows have no visible id or matching name.")
    if not visible:
        read.warn(
            "versions: no visible version; this is not evidence that none exists."
        )
    versions = [_version(row, table, sys_id) for row in visible]
    if any(item["object_updated_on"] is None for item in versions):
        read.warn(
            "versions: object_updated_on is null where the payload did not establish this record."
        )
    await _resolve_sources(read, versions)
    return {"versions": versions}


def _version(row: dict[str, Any], table: str, sys_id: str) -> dict[str, Any]:
    payload = text(row.get("payload"))
    record = parse_record(payload, table, sys_id) if payload else None
    return {
        "sys_id": ref(row["sys_id"]),
        "state": text(row.get("state")),
        "source": text(row.get("source")),
        "source_table": text(row.get("source_table")),
        "source_update_set": None,
        "sys_recorded_at": text(row.get("sys_recorded_at")),
        "sys_created_on": text(row.get("sys_created_on")),
        "object_updated_on": (record.fields.get("sys_updated_on") or None)
        if record
        else None,
    }


async def _resolve_sources(read: Reader, versions: list[dict[str, Any]]) -> None:
    """Link a version to an update set only when its source id names a visible one."""
    # A source without a visible type can still be proven by its unique id.
    pending = [
        item
        for item in versions
        if item["source"] and item["source_table"] in (None, UPDATE_SET)
    ]
    ids = list(
        dict.fromkeys(
            item["source"] for item in pending if SYS_ID.fullmatch(item["source"])
        )
    )
    warning = (
        "versions: source_update_set is null where source did not resolve to one "
        "visible sys_update_set."
    )
    found = await read.attempt(warning, _update_sets(read, ids)) if ids else None
    for item in pending:
        item["source_update_set"] = (found or {}).get(item["source"])
        if item["source_update_set"] is None:
            read.warn(warning)


async def _update_sets(read: Reader, ids: list[str]) -> dict[str, dict[str, Any]]:
    await read.verify(UPDATE_SET, ("name",))
    rows, _ = await read.by_ids(UPDATE_SET, "sys_id", ids, ["sys_id", "name"])
    return {
        sys_id: named(UPDATE_SET, row)
        for row in rows
        if (sys_id := ref(row.get("sys_id")))
    }
