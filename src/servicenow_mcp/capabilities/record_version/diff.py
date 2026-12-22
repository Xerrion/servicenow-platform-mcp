"""Compare two stored versions of the same record from their serialized fields."""

from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._table_read import ref, text
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.record_version._methods import method_candidates
from servicenow_mcp.capabilities.record_version.history import VERSION
from servicenow_mcp.capabilities.records.text_diff import text_diff
from servicenow_mcp.capabilities.update_set.xml import SerializedRecord, parse_record
from servicenow_mcp.platform.metadata._dictionary_classification import (
    classify_script_field,
)
from servicenow_mcp.policy import MASK_VALUE, mask_record

if TYPE_CHECKING:
    from pydantic import JsonValue

    from servicenow_mcp.capabilities._table_read import Reader

_COLUMNS: Final[tuple[str, ...]] = ("name", "payload", "sys_recorded_at")
_DIFF_CONTEXT: Final[int] = 3


async def diff(
    read: Reader,
    table: str,
    sys_id: str,
    field: str | None,
    version_a: str,
    version_b: str,
) -> dict[str, Any]:
    await read.verify(VERSION, _COLUMNS)
    is_script = field is not None and await _is_script(read, table, field)
    rows = await _versions(read, [version_a, version_b], f"{table}_{sys_id}")
    records = _records(rows, table, sys_id)
    before, after = (mask_record(table, record.fields) for record in records)
    hidden = {
        name
        for side in (before, after)
        for name, value in side.items()
        if value == MASK_VALUE
    }.union(*(record.structured for record in records))
    groups = _compare(before, after, hidden)
    data: dict[str, Any] = {
        "version_a": _side(version_a, rows[0], records[0]),
        "version_b": _side(version_b, rows[1], records[1]),
        "fields": groups,
        "unverified": sorted(hidden),
    }
    if hidden:
        read.warn("unverified: masked or structured fields were not compared.")
    if any(record.related for record in records):
        read.warn("fields: covers only the primary record, not related records.")
    if any(record.operation == "DELETE" for record in records):
        read.warn(
            "fields: a version with operation DELETE holds the last values of a deleted record."
        )
    if field is not None:
        data["field_diff"] = _field_diff(
            read, field, before, after, groups, hidden, is_script=is_script
        )
    return data


async def _is_script(read: Reader, table: str, field: str) -> bool:
    """Require dictionary evidence for the field; report whether it holds a script."""
    await read.verify(table, (field,))
    return any(
        item.name == field and classify_script_field(item) is not None
        for item in await read.dictionary.get_all_fields(table)
    )


async def _versions(read: Reader, ids: list[str], name: str) -> list[dict[str, Any]]:
    """Return both rows in request order, or fail with the affected version ids."""
    found, _ = await read.by_ids(
        VERSION, "sys_id", ids, ["sys_id", *_COLUMNS], read.created
    )
    by_id = {ref(row.get("sys_id")): row for row in found}
    missing: list[JsonValue] = [sys_id for sys_id in ids if sys_id not in by_id]
    if missing:
        raise CapabilityError(
            "No visible version matches the ids in outcome.unresolved_ids.",
            "NOT_FOUND",
            outcome={"unresolved_ids": missing},
        )
    other: list[JsonValue] = [
        sys_id for sys_id in ids if text(by_id[sys_id].get("name")) != name
    ]
    if other:
        raise CapabilityError(
            "The versions in outcome.version_ids do not belong to this table and sys_id; "
            "use ids from action=history.",
            "VERSION_OBJECT_MISMATCH",
            outcome={"version_ids": other},
        )
    return [by_id[sys_id] for sys_id in ids]


def _records(
    rows: list[dict[str, Any]], table: str, sys_id: str
) -> list[SerializedRecord]:
    records = []
    unreadable: list[JsonValue] = []
    for row in rows:
        payload = text(row.get("payload"))
        record = parse_record(payload, table, sys_id) if payload else None
        if record is None:
            unreadable.append(ref(row["sys_id"]))
        else:
            records.append(record)
    if unreadable:
        raise CapabilityError(
            "The payload of the versions in outcome.version_ids does not contain "
            "exactly one complete copy of this record.",
            "VERSION_UNREADABLE",
            outcome={"version_ids": unreadable},
        )
    return records


def _side(
    version: str, row: dict[str, Any], record: SerializedRecord
) -> dict[str, Any]:
    return {
        "sys_id": version,
        "operation": record.operation,
        "sys_recorded_at": text(row.get("sys_recorded_at")),
        "object_updated_on": record.fields.get("sys_updated_on") or None,
    }


def _compare(
    before: dict[str, Any], after: dict[str, Any], hidden: set[str]
) -> dict[str, list[str]]:
    """Name differing fields; a missing field is never treated as an empty value."""
    old, new = before.keys() - hidden, after.keys() - hidden
    return {
        "added": sorted(new - old),
        "removed": sorted(old - new),
        "changed": sorted(name for name in old & new if before[name] != after[name]),
    }


def _field_diff(
    read: Reader,
    field: str,
    before: dict[str, Any],
    after: dict[str, Any],
    groups: dict[str, list[str]],
    hidden: set[str],
    *,
    is_script: bool,
) -> dict[str, Any]:
    if field in hidden:
        return {"status": "unverified"}
    old, new = before.get(field), after.get(field)
    if old is None and new is None:
        return {"status": "absent"}
    status = next((key for key, names in groups.items() if field in names), "unchanged")
    if not is_script:
        read.warn(
            "field_diff: text is omitted because the dictionary does not confirm a script field."
        )
        return {"status": status}
    read.warn(
        "field_diff: methods_added and methods_removed are heuristic matches of "
        "declarations at line start."
    )
    old_methods, new_methods = (
        method_candidates(old or ""),
        method_candidates(new or ""),
    )
    return {
        "status": status,
        **text_diff(field, old, new, _DIFF_CONTEXT),
        "methods_added": sorted(new_methods - old_methods),
        "methods_removed": sorted(old_methods - new_methods),
    }
