"""Compare stored field values without returning the values themselves."""

import re
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Any, ClassVar, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from servicenow_mcp.policy import MASK_VALUE, is_sensitive_field

NUMERIC_TYPES: Final[frozenset[str]] = frozenset(
    {"integer", "longint", "decimal", "float", "percent_complete"}
)
_PLAIN_NUMBER: Final = re.compile(r"-?[0-9]+(\.[0-9]+)?")


class FieldFingerprint(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        frozen=True, extra="forbid", hide_input_in_errors=True
    )

    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    length: int = Field(strict=True, ge=0)
    type: Literal["text", "bool", "null"]


class ExpectedFingerprint(BaseModel):
    """The identity and selected digests from a previous read."""

    model_config: ClassVar[ConfigDict] = ConfigDict(
        frozen=True, extra="forbid", hide_input_in_errors=True
    )

    table: str
    sys_id: str
    fields: dict[Annotated[str, Field(pattern=r"^[a-z0-9_]+$")], FieldFingerprint] = (
        Field(json_schema_extra={"additionalProperties": False})
    )


def stored_value(value: Any, internal_type: str | None) -> Any:
    """Normalize only dictionary-confirmed reference, boolean and number encodings."""
    if internal_type == "reference" and isinstance(value, dict):
        value = value.get("value", MASK_VALUE)
    if isinstance(value, dict | list):
        return MASK_VALUE
    if internal_type == "boolean" and isinstance(value, int | str):
        if value in (1, "1", "true"):
            return True
        if value in (0, "0", "false"):
            return False
    if internal_type in NUMERIC_TYPES:
        return _canonical_number(value)
    return value


def _canonical_number(value: Any) -> Any:
    """Give one numeric value one text form; ServiceNow returns stored numbers as strings."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return value
    if isinstance(value, str) and not _PLAIN_NUMBER.fullmatch(value):
        return value
    number = Decimal(str(value))
    if not number.is_finite():
        return value
    text = format(number, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _field_fingerprint(value: Any, internal_type: str) -> FieldFingerprint | None:
    if isinstance(value, dict) and value.get("truncated"):
        return None
    value = stored_value(value, internal_type)
    if value is None:
        kind, encoded = "null", b"null"
    elif isinstance(value, bool):
        kind, encoded = "bool", b"true" if value else b"false"
    elif isinstance(value, str) and value != MASK_VALUE:
        kind, encoded = "text", value.encode("utf-8")
    else:
        return None
    return FieldFingerprint(
        sha256=sha256(encoded).hexdigest(), length=len(encoded), type=kind
    )


def compare_fields(
    record: dict[str, Any],
    field_types: dict[str, str],
    expected: ExpectedFingerprint | None,
) -> dict[str, Any]:
    """Compare only positively identified, visible fields in request order."""
    fingerprints = {}
    unverified = []
    changed = []
    for name, internal_type in field_types.items():
        if not internal_type or name not in record or is_sensitive_field(name):
            unverified.append(name)
            continue
        actual = _field_fingerprint(record[name], internal_type)
        if actual is None:
            unverified.append(name)
            continue
        fingerprints[name] = actual.model_dump()
        if expected is not None:
            prior = expected.fields.get(name)
            if prior is None:
                unverified.append(name)
            elif prior.type != actual.type or prior.sha256 != actual.sha256:
                changed.append(name)
    if expected is not None:
        unverified.extend(name for name in expected.fields if name not in field_types)
    return {"fields": fingerprints, "unverified": unverified, "changed": changed}
