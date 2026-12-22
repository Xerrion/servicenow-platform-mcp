"""Journal field selection and date windows shared by the analysis actions."""

from datetime import UTC, datetime, timedelta
from typing import Final

from servicenow_mcp.validation import validate_identifier

DEFAULT_WINDOW_DAYS: Final[int] = 90
JOURNAL_FIELDS: Final[frozenset[str]] = frozenset(
    {"comments", "work_notes", "close_notes"}
)
JOURNAL_TYPES: Final[frozenset[str]] = frozenset(
    {"journal", "journal_input", "journal_list"}
)


def parse_since(since: str, window_days: int) -> tuple[str, int, bool]:
    """Return an ISO cutoff and its effective window metadata."""
    explicit_since = since.strip()
    if explicit_since:
        try:
            datetime.strptime(explicit_since, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError as exc:
            raise ValueError("since must use YYYY-MM-DD format.") from exc
        return explicit_since, 0, True
    if window_days < 0:
        raise ValueError("window_days must be zero or greater.")
    effective_window = window_days or DEFAULT_WINDOW_DAYS
    return (
        (datetime.now(UTC).date() - timedelta(days=effective_window)).isoformat(),
        effective_window,
        False,
    )


def journal_fields(fields: list[str]) -> list[str]:
    requested = list(fields) if fields else ["comments", "work_notes"]
    fields = list(dict.fromkeys(requested))
    if not fields:
        raise ValueError("fields must contain at least one journal field.")
    for field in fields:
        validate_identifier(field)
        if field not in JOURNAL_FIELDS:
            raise ValueError(
                f"Unsupported journal field {field!r}. Allowed fields: {sorted(JOURNAL_FIELDS)}."
            )
    return fields
