"""Present already masked records: flat reference ids and direct UI links."""

import re
from collections.abc import Mapping
from typing import Any, Literal

from servicenow_mcp.validation import validate_identifier

ReferenceFormat = Literal["native", "value"]

_SYS_ID = re.compile(r"[0-9a-f]{32}")
URL_FIELD = "record_url"


def record_url(instance_url: str, table: str, sys_id: object) -> str | None:
    """Return the form URL on the configured instance, or None without a valid id.

    A masked, empty or malformed id gives no link. The host always comes from
    settings, never from a value in the record.
    """
    if not isinstance(sys_id, str) or not _SYS_ID.fullmatch(sys_id):
        return None
    validate_identifier(table)
    return f"{instance_url.rstrip('/')}/{table}.do?sys_id={sys_id}"


def flatten_references(
    record: dict[str, Any], types: Mapping[str, str]
) -> tuple[dict[str, Any], list[str]]:
    """Replace confirmed reference objects with their stored value.

    Only a field the dictionary types as `reference`, holding an object with a
    string `value`, is changed. Empty and masked values stay as returned. An
    object-shaped value whose field type is unknown stays unchanged, and its
    name is returned so the caller can warn.
    """
    presented = dict(record)
    unconfirmed: list[str] = []
    for name, value in record.items():
        if not isinstance(value, dict) or not isinstance(value.get("value"), str):
            continue
        field_type = types.get(name)
        if field_type == "reference":
            presented[name] = value["value"]
        elif field_type is None:
            unconfirmed.append(name)
    return presented, unconfirmed


def unconfirmed_warning(fields: set[str] | list[str]) -> str:
    names = ", ".join(sorted(set(fields)))
    return (
        f"reference_format='value' left unchanged because the type is not confirmed "
        f"for: {names}."
    )


def add_url(
    record: dict[str, Any], instance_url: str, table: str, sys_id: object
) -> dict[str, Any]:
    """Add `record_url` unless the id is unusable or the name is taken."""
    if URL_FIELD in record:
        return record
    url = record_url(instance_url, table, sys_id)
    return record if url is None else {**record, URL_FIELD: url}
