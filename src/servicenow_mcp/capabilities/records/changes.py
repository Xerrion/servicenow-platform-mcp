"""Record change previews, dictionary checks, and one-request execution."""

from difflib import unified_diff
from io import StringIO
from typing import TYPE_CHECKING, Any

import httpx2

from servicenow_mcp.capabilities.changes.models import RecordCommand, fingerprint
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.records._artifact import validate_ui_macro_xml
from servicenow_mcp.capabilities.records._record_helpers import (
    _build_update_diff,
    _check_mandatory_fields,
)
from servicenow_mcp.capabilities.records.comparison import stored_value
from servicenow_mcp.capabilities.update_set import capture, context
from servicenow_mcp.errors import NotFoundError, ServiceNowMCPError
from servicenow_mcp.policy import (
    MASK_VALUE,
    is_sensitive_field,
    mask_record,
    mask_sensitive_fields,
)
from servicenow_mcp.validation import validate_sys_id

if TYPE_CHECKING:
    from servicenow_mcp.capabilities.changes.models import CaptureRevision
    from servicenow_mcp.config import Settings
    from servicenow_mcp.platform.client import ServiceNowClient
    from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry
    from servicenow_mcp.platform.metadata._dictionary_models import DictionaryField


def _string_limit(raw: object) -> int | None:
    if isinstance(raw, str) and raw.isascii() and raw.isdecimal():
        try:
            raw = int(raw)
        except ValueError:
            return None
    # A boolean or fractional limit is not an integer dictionary declaration.
    return raw if type(raw) is int and raw > 0 else None


async def validate_metadata(
    command: RecordCommand, client: ServiceNowClient, dictionary: DictionaryRegistry
) -> list[DictionaryField]:
    if command.data is None:
        return []
    fields = await dictionary.get_fields(command.table, list(command.data))
    for field in fields:
        content = command.data[field.name]
        if field.internal_type == "string" and isinstance(content, str):
            limit = _string_limit(field.metadata.get("max_length"))
            if limit is not None and len(content) > limit:
                raise CapabilityError(
                    f"Field {field.name!r} allows at most {limit} characters. "
                    f"Received {len(content)} characters.",
                    "FIELD_LENGTH_EXCEEDED",
                    outcome={
                        "field": field.name,
                        "max_length": limit,
                        "provided_length": len(content),
                    },
                )
        elif field.internal_type == "xml":
            if not isinstance(content, str):
                raise CapabilityError(
                    f"XML field {field.name!r} requires a string value."
                )
            error = validate_ui_macro_xml(content)
            if error:
                raise CapabilityError(f"Field {field.name!r}: {error}")
    if command.action == "create":
        missing = await _check_mandatory_fields(
            client, command.table, command.data, dictionary
        )
        if missing:
            raise CapabilityError(
                f"Missing mandatory fields for table '{command.table}': {', '.join(missing)}",
                "MISSING_MANDATORY_FIELDS",
                missing_fields=missing,
            )
    return fields


_MAX_DIFF_BYTES = 32 * 1024


def _unified_diff(name: str, old: str, new: str, context: int) -> dict[str, Any]:
    if old == new:
        return {"format": "unified_diff", "diff": "", "truncated": False}
    # Split on LF only: preserve CRLF and literal Unicode separators in scripts.
    lines = unified_diff(
        StringIO(old).readlines(),
        StringIO(new).readlines(),
        fromfile=f"a/{name}",
        tofile=f"b/{name}",
        n=context,
    )
    remaining = _MAX_DIFF_BYTES
    parts = []
    truncated = False
    for line in lines:
        if len(line) > remaining:
            truncated = True
            break
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        size = len(line.encode("utf-8"))
        if size > remaining:
            truncated = True
            break
        parts.append(line)
        remaining -= size
    return {"format": "unified_diff", "diff": "".join(parts), "truncated": truncated}


def _preview_diff(command: RecordCommand, current: dict[str, Any]) -> dict[str, Any]:
    submitted = command.data or {}
    entries = _build_update_diff(submitted, current)
    if command.preview_format == "full":
        return {name: entry.to_payload() for name, entry in entries.items()}

    context = 3 if command.context_lines is None else command.context_lines
    audit_sensitive = command.table == "sys_audit" and (
        is_sensitive_field(str(current.get("fieldname") or ""))
        or is_sensitive_field(str(submitted.get("fieldname") or ""))
    )
    diff = {}
    for name, entry in entries.items():
        if MASK_VALUE in (entry.old, entry.new) or (
            audit_sensitive and name in {"oldvalue", "newvalue"}
        ):
            diff[name] = {"old": MASK_VALUE, "new": MASK_VALUE}
        elif (
            name in current
            and isinstance(entry.old, str)
            and isinstance(entry.new, str)
        ):
            diff[name] = _unified_diff(name, entry.old, entry.new, context)
        else:
            diff[name] = mask_sensitive_fields(entry.to_payload())
    return diff


async def _check_context(
    command: RecordCommand, client: ServiceNowClient, dictionary: DictionaryRegistry
) -> None:
    if command.expected_scope is not None and command.expected_update_set is not None:
        await context.require_context(
            client, dictionary, command.expected_scope, command.expected_update_set
        )


async def preview(
    command: RecordCommand,
    client: ServiceNowClient,
    dictionary: DictionaryRegistry,
    settings: Settings,
) -> tuple[dict[str, Any], str | None, tuple[CaptureRevision, ...] | None]:
    await _check_context(command, client, dictionary)
    await validate_metadata(command, client, dictionary)
    summary: dict[str, Any] = {"table": command.table, "sys_id": command.sys_id}
    before = None
    if command.capture_requested:
        before = await capture.snapshot(command, client, dictionary, settings)
        summary["capture"] = {
            "verify_capture": True,
            "expected_scope": command.expected_scope,
            "expected_update_set": command.expected_update_set,
        }
        if before is None:
            summary["capture"]["warning"] = (
                "The Customer Update baseline is incomplete. Capture cannot be verified."
            )
    if command.action == "create":
        summary["data"] = mask_sensitive_fields(command.data or {})
        return summary, None, before
    current = await client.get_record(command.table, command.sys_id or "")
    if command.action == "update":
        summary["diff"] = _preview_diff(command, current)
    else:
        summary["record_snapshot"] = mask_record(command.table, current)
    return summary, fingerprint(current), before


def _field_differences(
    submitted: dict[str, Any], stored: dict[str, Any], metadata: list[DictionaryField]
) -> dict[str, dict[str, str]]:
    field_types = {field.name: field.internal_type for field in metadata}
    differences = {}
    for name, value in submitted.items():
        internal_type = field_types.get(name)
        expected = stored_value(value, internal_type)
        actual = stored_value(stored.get(name, MASK_VALUE), internal_type)
        if is_sensitive_field(name) or MASK_VALUE in (expected, actual):
            differences[name] = {"status": "unverified", "reason": "not_visible"}
        elif type(expected) is not type(actual) or expected != actual:
            truncated = (
                isinstance(expected, str)
                and isinstance(actual, str)
                and actual != ""
                and expected.startswith(actual)
            )
            differences[name] = {
                "status": "mismatch",
                "reason": "possible_truncation" if truncated else "value_changed",
            }
    return differences


async def _readback(
    command: RecordCommand,
    client: ServiceNowClient,
    response_id: str,
    metadata: list[DictionaryField],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    # An update response cannot redirect verification to a different record.
    target = command.sys_id or response_id
    wrong_id = target != response_id
    unavailable = (
        {"status": "mismatch" if wrong_id else "unverified", "fields": {}},
        None,
    )
    submitted = command.data or {}
    projection = list(submitted)
    if "sys_id" not in submitted:
        projection.append("sys_id")
    if command.table == "sys_audit" and "fieldname" not in submitted:
        projection.append("fieldname")
    try:
        if not isinstance(target, str):
            return unavailable
        validate_sys_id(target)
        saved = await client.get_record(command.table, target, fields=projection)
    except NotFoundError:
        if command.action == "delete":
            return {"status": "not_visible", "fields": {}}, None
        return unavailable
    except ServiceNowMCPError, httpx2.HTTPError, TimeoutError, ValueError:
        return unavailable
    if not isinstance(saved, dict):
        return unavailable
    if command.action == "delete":
        return {"status": "mismatch" if saved else "unverified", "fields": {}}, None
    if saved.get("sys_id", target) != target:
        return {"status": "mismatch", "fields": {}}, None
    differences = _field_differences(
        submitted, mask_record(command.table, saved), metadata
    )
    status = "unverified" if differences else "verified"
    if wrong_id or any(item["status"] == "mismatch" for item in differences.values()):
        status = "mismatch"
    return {"status": status, "fields": differences}, saved if not wrong_id else None


async def apply(
    command: RecordCommand,
    expected: str | None,
    client: ServiceNowClient,
    dictionary: DictionaryRegistry,
    settings: Settings,
    capture_before: tuple[CaptureRevision, ...] | None,
) -> dict[str, Any]:
    dictionary.flush(command.table)
    metadata = await validate_metadata(command, client, dictionary)
    fields = list(command.data or {}) if command.capture_requested else []
    digests = None
    if capture_before:
        digests = await capture.baseline_digests(
            command, capture_before, client, dictionary, settings
        )
    if command.action != "create":
        current = await client.get_record(command.table, command.sys_id or "")
        if fingerprint(current) != expected:
            raise CapabilityError(
                "The record changed since preview. Create a new preview.",
                "STALE_PREVIEW",
            )
        if command.capture_requested and command.action == "update":
            fields = list(
                _field_differences(
                    command.data or {}, mask_record(command.table, current), metadata
                )
            )

    await _check_context(command, client, dictionary)
    output: dict[str, Any] = {"action": command.action, "table": command.table}
    if command.action == "delete":
        response_id = command.sys_id or ""
        await client.delete_record(command.table, response_id)
        output["deleted"] = True
    else:
        if command.action == "create":
            record = await client.create_record(command.table, command.data or {})
        else:
            record = await client.update_record(
                command.table, command.sys_id or "", command.data or {}
            )
        if not isinstance(record, dict) or not record.get("sys_id"):
            raise CapabilityError(
                "Change response was incomplete. Remote outcome is unknown. Check the record before another preview.",
                "UNKNOWN_OUTCOME",
            )
        response_id = record["sys_id"]
        output["record"] = mask_record(command.table, record)
    verification, saved = await _readback(command, client, response_id, metadata)
    if command.capture_requested:
        if command.action == "delete" and verification["status"] != "not_visible":
            capture_before = None
        verification["capture"] = await capture.verify(
            command,
            command.sys_id or response_id,
            capture_before,
            digests if digests is not None else {},
            saved,
            fields,
            metadata,
            client,
            dictionary,
            settings,
        )
    output.update(sys_id=response_id, verification=verification)
    return output
