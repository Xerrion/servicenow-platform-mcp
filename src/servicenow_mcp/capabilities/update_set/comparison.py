"""Compare a selected Customer Update with the corresponding stored record."""

import re
from typing import TYPE_CHECKING, Any

import httpx2

from servicenow_mcp.capabilities.records.comparison import (
    ExpectedFingerprint,
    compare_fields,
)
from servicenow_mcp.capabilities.update_set.xml import parse_update
from servicenow_mcp.errors import ServiceNowMCPError
from servicenow_mcp.platform.metadata._dictionary_classification import (
    UNAMBIGUOUS_SCRIPT_TYPES,
    classify_script_field,
)
from servicenow_mcp.policy import MASK_VALUE, check_table_access, mask_record

if TYPE_CHECKING:
    from servicenow_mcp.platform.client import ServiceNowClient
    from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry
    from servicenow_mcp.platform.metadata._dictionary_models import DictionaryField


_COMPARABLE_TYPES = UNAMBIGUOUS_SCRIPT_TYPES | {
    "boolean",
    "choice",
    "html",
    "json",
    "reference",
    "string",
    "text",
    "translated_html",
    "translated_text",
    "url",
    "xml",
}
_FIELD_NAME = re.compile(r"[a-z0-9_]+")
_AUDIT_VALUES = frozenset({"newvalue", "oldvalue", "new_value", "old_value"})


def _unverified(fields: list[str] | None, warning: str) -> dict[str, Any]:
    return {
        "capture_status": "unverified",
        "changed": [],
        "unverified": fields or [],
        "warnings": [warning],
    }


def _masked(
    table: str, record: dict[str, Any], projection: list[str]
) -> dict[str, Any]:
    selected = {name: record[name] for name in projection if name in record}
    if table == "sys_audit":
        # Audit masking depends on the logical field, not the value column.
        logical = selected.get("fieldname")
        if not isinstance(logical, str) or logical in ("", MASK_VALUE):
            for name in (*_AUDIT_VALUES, "fieldname", "field"):
                selected.pop(name, None)
    return mask_record(table, selected)


def _with_related(result: dict[str, Any], excluded: int) -> dict[str, Any]:
    if excluded:
        result["related_records_excluded"] = excluded
        result.setdefault("warnings", []).append(
            "Comparison covers only the primary record, not related records."
        )
    return result


def _capture(
    table: str, record_id: str, action: str, payload: str, fields: list[str] | None
) -> tuple[dict[str, str], int] | dict[str, Any]:
    """Return fields and sibling count, or a final result if no comparison is needed."""
    try:
        check_table_access(table)
    except ServiceNowMCPError:
        return _unverified(fields, "The target table was unavailable.")
    parsed = parse_update(payload, table, record_id, action)
    if parsed is None:
        return _unverified(
            fields, "The Customer Update XML did not establish one matching record."
        )
    if action != "DELETE":
        return parsed
    # This verifies capture of the deletion, not physical absence.
    _, excluded = parsed
    return _with_related(
        {"capture_status": "verified", "changed": [], "unverified": []}, excluded
    )


def compare_saved(
    table: str,
    record_id: str,
    action: str,
    payload: str,
    fields: list[str],
    saved: dict[str, Any] | None,
    metadata: list[DictionaryField],
    *,
    deleted: bool,
) -> dict[str, Any]:
    """Compare capture with the mutation's readback without another target request."""
    if deleted != (action == "DELETE"):
        return _unverified(fields, "The Customer Update action did not match.")
    if deleted and saved is not None:
        return _unverified(fields, "The deleted record was still visible on readback.")
    parsed = _capture(table, record_id, action, payload, fields)
    if isinstance(parsed, dict):
        return parsed
    captured, excluded = parsed
    if saved is None:
        return _with_related(
            _unverified(fields, "The target record could not be read."), excluded
        )
    known = {field.name: field.internal_type for field in metadata}
    selected, projection = _selection(table, fields, known)
    result = _compare_values(
        table,
        record_id,
        captured,
        saved,
        selected,
        projection,
        carriage_returns="\r" in payload,
    )
    return _with_related(result, excluded)


def script_names(definitions: list[DictionaryField]) -> list[str]:
    return [
        field.name for field in definitions if classify_script_field(field) is not None
    ]


def compare_deployed(
    table: str,
    captured: dict[str, str] | None,
    live: dict[str, Any] | None,
    expected: ExpectedFingerprint,
    definitions: list[DictionaryField],
    *,
    carriage_returns: bool,
) -> dict[str, list[str]]:
    """Return field names by finding; an absent side adds no finding of its own.

    Script fields outside the expected selection are compared between the capture
    and the target, so an unselected old script cannot pass unnoticed.
    """
    known = {field.name: field.internal_type for field in definitions} | {
        "sys_id": "string"
    }
    findings: dict[str, list[str]] = {}
    unverified: list[str] = []
    if live is not None:
        selected = {name: known.get(name, "") for name in expected.fields}
        found = compare_fields(_masked(table, live, [*selected]), selected, expected)
        findings["live_differs"] = found["changed"]
        unverified += found["unverified"]
    if captured is not None:
        selected, projection = _selection(table, [*expected.fields], known)
        differs, unknown = _captured_changes(
            _masked(table, captured, projection), selected, expected, carriage_returns
        )
        findings["captured_differs"] = differs
        unverified += unknown
    if captured is not None and live is not None:
        others = [
            name for name in script_names(definitions) if name not in expected.fields
        ]
        unverified += [name for name in others if not _FIELD_NAME.fullmatch(name)]
        others = [name for name in others if _FIELD_NAME.fullmatch(name)]
        selected, projection = _selection(table, others, known)
        current = compare_fields(_masked(table, live, projection), selected, None)
        differs, unknown = _captured_changes(
            _masked(table, captured, projection),
            {name: selected[name] for name in current["fields"]},
            ExpectedFingerprint(table=table, sys_id="", fields=current["fields"]),
            carriage_returns,
        )
        findings["live_drifted"] = differs
        unverified += current["unverified"] + unknown
    findings["fields_unverified"] = list(dict.fromkeys(unverified))
    return {code: names for code, names in findings.items() if names}


def _captured_changes(
    record: dict[str, Any],
    selected: dict[str, str],
    expected: ExpectedFingerprint,
    carriage_returns: bool,
) -> tuple[list[str], list[str]]:
    found = compare_fields(record, selected, expected)
    changed: list[str] = [*found["changed"]]
    if changed and carriage_returns:
        # XML parsing turns a serialized CRLF into LF; that is not a content change.
        restored = {name: record[name].replace("\n", "\r\n") for name in changed}
        types = {name: selected[name] for name in changed}
        changed = [*compare_fields(restored, types, expected)["changed"]]
    return changed, [*found["unverified"]]


async def compare_update(
    client: ServiceNowClient,
    dictionary: DictionaryRegistry,
    table: str,
    record_id: str,
    action: str,
    payload: str,
    fields: list[str] | None,
) -> dict[str, Any]:
    """Report field names only; unavailable related evidence must not fail the page."""
    parsed = _capture(table, record_id, action, payload, fields)
    if isinstance(parsed, dict):
        return parsed
    captured, excluded = parsed
    result = await _compare_record(
        client,
        dictionary,
        table,
        record_id,
        captured,
        fields,
        carriage_returns="\r" in payload,
    )
    return _with_related(result, excluded)


async def _compare_record(
    client: ServiceNowClient,
    dictionary: DictionaryRegistry,
    table: str,
    record_id: str,
    captured: dict[str, str],
    fields: list[str] | None,
    *,
    carriage_returns: bool,
) -> dict[str, Any]:
    try:
        definitions = await dictionary.get_all_fields(table)
    except ServiceNowMCPError, httpx2.HTTPError:
        return _unverified(fields, "The target dictionary was unavailable.")

    if fields is None:
        fields = script_names(definitions)
        if any(not _FIELD_NAME.fullmatch(name) for name in fields):
            return _unverified(
                None, "The script field projection could not be verified."
            )
    known = {field.name: field.internal_type for field in definitions}
    if definitions:
        known["sys_id"] = "string"
    selected, projection = _selection(table, fields, known)
    live = None
    if projection:
        if "sys_id" not in selected:
            projection.insert(0, "sys_id")
        try:
            live = await client.get_record(table, record_id, fields=projection)
        except ServiceNowMCPError, httpx2.HTTPError:
            return _unverified(fields, "The target record could not be read.")
    return _compare_values(
        table,
        record_id,
        captured,
        live,
        selected,
        projection,
        carriage_returns=carriage_returns,
    )


def _selection(
    table: str, fields: list[str], known: dict[str, str]
) -> tuple[dict[str, str], list[str]]:
    selected = {
        name: known[name]
        if known.get(name) in _COMPARABLE_TYPES and "." not in name
        else ""
        for name in fields
    }
    projection = [name for name, kind in selected.items() if kind]
    if (
        table == "sys_audit"
        and not _AUDIT_VALUES.isdisjoint(projection)
        and known.get("fieldname") == "string"
        and "fieldname" not in projection
    ):
        projection.append("fieldname")
    return selected, projection


def _compare_values(
    table: str,
    record_id: str,
    captured: dict[str, str],
    live: dict[str, Any] | None,
    selected: dict[str, str],
    projection: list[str],
    *,
    carriage_returns: bool,
) -> dict[str, Any]:
    if not projection:
        return _unverified(list(selected), "No comparable target fields were visible.")
    if not isinstance(live, dict) or live.get("sys_id") != record_id:
        return _unverified(
            list(selected), "The target record identity could not be verified."
        )

    before = _masked(table, captured, projection)
    current = _masked(table, live, projection)
    if table == "sys_audit" and before.get("fieldname") != current.get("fieldname"):
        for name in _AUDIT_VALUES.intersection(selected):
            selected[name] = ""

    prior = compare_fields(before, selected, None)
    expected = ExpectedFingerprint(
        table=table, sys_id=record_id, fields=prior["fields"]
    )
    comparison = compare_fields(current, selected, expected)
    changed = comparison["changed"]
    unverified = comparison["unverified"]
    if changed and carriage_returns:
        types = {name: selected[name] for name in changed}
        stored = ExpectedFingerprint(
            table=table,
            sys_id=record_id,
            fields=compare_fields(current, types, None)["fields"],
        )
        changed, _ = _captured_changes(before, types, stored, carriage_returns)
    status = "verified"
    if changed:
        status = "mismatch"
    elif unverified:
        status = "unverified"
    result: dict[str, Any] = {
        "capture_status": status,
        "changed": changed,
        "unverified": unverified,
    }
    if unverified:
        result["warnings"] = [
            "Some target fields could not be compared with the Customer Update."
        ]
    return result
