"""Policy engine for query safety, deny lists, field masking and write gating."""

import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from servicenow_mcp.errors import PolicyError, QuerySafetyError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from servicenow_mcp.config import Settings


_change_policy: ContextVar[Callable[[], None] | None] = ContextVar(
    "change_policy", default=None
)


@contextmanager
def require_change_policy(check: Callable[[], None]) -> Generator[None]:
    """Recheck a staged command's policy when obtaining request headers."""
    token = _change_policy.set(check)
    try:
        yield
    finally:
        _change_policy.reset(token)


def check_change_policy() -> None:
    check = _change_policy.get()
    if check is not None:
        check()


# Tables that must never be accessed via the MCP server
DENIED_TABLES: set[str] = {
    "sys_user_has_password",
    "oauth_credential",
    "oauth_entity",
    "sys_certificate",
    "sys_ssh_key",
    "sys_credentials",
    "discovery_credentials",
    "sys_user_token",
}

# Field name patterns that trigger masking
_SENSITIVE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"password", re.IGNORECASE),
    re.compile(r"token", re.IGNORECASE),
    re.compile(r"secret", re.IGNORECASE),
    re.compile(r"credential", re.IGNORECASE),
    re.compile(r"api_key", re.IGNORECASE),
    re.compile(r"private_key", re.IGNORECASE),
]

MASK_VALUE = "***MASKED***"

# A sensitive or Authorization key, its separator, and a quoted or unquoted value.
_SENSITIVE_ASSIGNMENT: re.Pattern[str] = re.compile(
    r"((?:"
    + "|".join(pattern.pattern for pattern in _SENSITIVE_PATTERNS)
    + r"|authorization)[\w.-]*\\?[\"']?\s*[:=]\s*)"
    r"(?:\"[^\"]*\"?|'[^']*'?|[^\r\n,;&}]+)",
    re.IGNORECASE,
)

# Standard limit for internal/metadata queries (not user-facing)
INTERNAL_QUERY_LIMIT: int = 1000

# Date field patterns used to detect date-bounded filters
_DATE_FIELD_PATTERNS: list[str] = [
    "sys_created_on",
    "sys_updated_on",
    "opened_at",
    "closed_at",
    "sys_recorded_at",
]

# Regex to match: a date field name following a condition separator, with a comparison operator
_DATE_CONSTRAINT_RE: re.Pattern[str] = re.compile(
    r"(?:^|\^(?:OR)?)"  # start of string or ^ or ^OR separator
    r"("
    + "|".join(re.escape(f) for f in _DATE_FIELD_PATTERNS)
    + r")"  # date field name
    r"(>=?|<=?|BETWEEN|javascript:gs\.\w+Ago)",  # comparison operator
)


def check_table_access(table: str) -> None:
    """Raise PolicyError if the table is on the deny list.

    Returns None if access is allowed.
    """
    if table.lower() in DENIED_TABLES:
        raise PolicyError(f"Access to table '{table}' is denied by policy")


def is_sensitive_field(field_name: str) -> bool:
    """Check if a field name matches sensitive patterns."""
    return any(pattern.search(field_name) for pattern in _SENSITIVE_PATTERNS)


def mask_sensitive_fields(record: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the record with sensitive fields masked.

    Recurses into nested dicts and lists so sensitive keys are masked at any depth.
    """
    masked: dict[str, Any] = {}
    for key, value in record.items():
        if is_sensitive_field(key):
            masked[key] = MASK_VALUE
        elif isinstance(value, dict):
            masked[key] = mask_sensitive_fields(value)
        elif isinstance(value, list):
            masked[key] = [_mask_value(v) for v in value]
        else:
            masked[key] = value
    return masked


def mask_sensitive_text(text: str) -> str:
    """Mask values assigned to sensitive names in free text, such as ``password=x``."""
    return _SENSITIVE_ASSIGNMENT.sub(lambda match: match[1] + MASK_VALUE, text)


def _mask_value(value: Any) -> Any:
    """Recursively mask sensitive fields inside arbitrary nested values."""
    if isinstance(value, dict):
        return mask_sensitive_fields(value)
    if isinstance(value, list):
        return [_mask_value(v) for v in value]
    return value


def mask_audit_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of an audit-style entry with values masked when the field name is sensitive.

    In sys_audit rows the actual field name is stored in a metadata key
    (``fieldname`` or ``field``) while the data lives in ``oldvalue``/``newvalue``
    (or ``old_value``/``new_value``).  Standard ``mask_sensitive_fields`` would
    not catch these because the *dict keys* are generic.  This helper inspects
    the field-name value and, if it matches a sensitive pattern, masks the
    corresponding value keys.
    """
    masked = dict(entry)

    # Determine the field name from whichever key is present
    field_name = masked.get("fieldname") or masked.get("field") or ""

    if is_sensitive_field(field_name):
        for key in ("oldvalue", "newvalue", "old_value", "new_value"):
            if key in masked:
                masked[key] = MASK_VALUE

    return masked


def _has_date_filter(query: str) -> bool:
    """Check if the query contains a structural date-bounded filter.

    Verifies that a recognized date field appears with a comparison operator
    (>, >=, <, <=, BETWEEN, or gs.*Ago functions), not merely as a substring.
    """
    return bool(_DATE_CONSTRAINT_RE.search(query))


def enforce_query_safety(
    table: str,
    query: str,
    limit: int | None,
    settings: Settings,
) -> dict[str, Any]:
    """Validate and enforce query safety constraints.

    Returns a dict with the validated 'limit' value.
    Raises QuerySafetyError if constraints are violated.
    """
    check_table_access(table)

    # Cap limit at max_row_limit
    effective_limit = (
        settings.max_row_limit
        if limit is None or limit > settings.max_row_limit
        else limit
    )

    # Floor limit at 1 to prevent zero or negative values
    effective_limit = max(1, effective_limit)

    # Configured tables require date-bounded filters.
    if table in settings.date_filter_required_table_set and not _has_date_filter(query):
        raise QuerySafetyError(
            f"Table '{table}' is large and requires a date-bounded filter "
            f"(e.g., sys_created_on>=YYYY-MM-DD). "
            f"Add a date field constraint to your query.",
        )

    return {"limit": effective_limit}


def write_gate(table: str, settings: Settings) -> None:
    """Reject a change blocked by environment or table policy."""
    reason = write_blocked_reason(table, settings)
    if reason:
        raise PolicyError(reason)


def production_write_blocked(settings: Settings) -> None:
    """Reject production changes before metadata requests."""
    if not settings.is_production:
        return
    raise PolicyError("Write operations are blocked in production environments")


def write_blocked_reason(table: str, settings: Settings) -> str | None:
    """Pre-flight local policy check for write operations.

    Checks local policy only (denied tables, production env).
    ServiceNow-side ACL denials will surface as ForbiddenError
    from the HTTP layer and should be handled by callers.

    Returns a reason string if writes are blocked, or None if allowed.
    """
    if table.lower() in DENIED_TABLES:
        return f"Write operations are blocked for table '{table}' (restricted table)"
    if settings.is_production:
        return "Write operations are blocked in production environments"
    return None


def gate_write(table: str, settings: Settings) -> None:
    """Validate a target and reject changes that violate policy."""
    from servicenow_mcp.validation import validate_identifier

    validate_identifier(table)
    check_table_access(table)
    return write_gate(table, settings)


def mask_record(table: str, record: dict[str, Any]) -> dict[str, Any]:
    """Dispatch masking based on table.

    ``sys_audit`` rows use audit-specific masking (the field name is stored
    in a metadata key); all other tables use plain sensitive-field masking.
    """
    if table == "sys_audit":
        return mask_audit_entry(record)
    return mask_sensitive_fields(record)
