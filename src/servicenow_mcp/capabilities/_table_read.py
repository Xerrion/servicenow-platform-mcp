"""Bounded, dictionary-verified Table API reads shared by one read-only tool call."""

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

import httpx2
from pydantic import JsonValue

from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.records._query_by_ids import id_batches
from servicenow_mcp.capabilities.records._query_modes import replace_message
from servicenow_mcp.capabilities.records._query_parsing import join_query
from servicenow_mcp.errors import ServerError, ServiceNowMCPError
from servicenow_mcp.policy import enforce_query_safety, mask_record

if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterable

    from servicenow_mcp.config import Settings
    from servicenow_mcp.platform.client import ServiceNowClient
    from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry

MAX_CANDIDATES: Final[int] = 20
SYS_ID: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{32}")
READ_ERRORS: Final = (ServiceNowMCPError, httpx2.HTTPError)


def ref(value: Any) -> str | None:
    """Return the sys_id held by a raw or reference-object value."""
    if isinstance(value, dict):
        value = value.get("value")
    return value if isinstance(value, str) and SYS_ID.fullmatch(value) else None


def text(value: Any) -> str | None:
    """Return the raw string held by a plain or reference-object value."""
    if isinstance(value, dict):
        value = value.get("value")
    return value if isinstance(value, str) and value else None


def flag(value: Any) -> bool:
    return value is True or text(value) == "true"


def outcome(key: str, items: list[dict[str, Any]]) -> dict[str, JsonValue]:
    """Return a machine-readable error outcome holding at most MAX_CANDIDATES items."""
    values: list[JsonValue] = [*items[:MAX_CANDIDATES]]
    return {key: values}


def named(table: str, row: dict[str, Any]) -> dict[str, Any]:
    """Project a verified row to its masked id and name."""
    return mask_record(table, {"sys_id": row["sys_id"], "name": text(row.get("name"))})


@dataclass
class Reader:
    """Page bounds, date filter and completeness evidence for one tool call."""

    client: ServiceNowClient
    dictionary: DictionaryRegistry
    settings: Settings
    limit: int
    offset: int
    created: str = ""
    warnings: list[str] = field(default_factory=list)
    truncation: dict[str, Any] = field(default_factory=dict)

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    async def known(self, table: str) -> set[str]:
        try:
            return {f.name for f in await self.dictionary.get_all_fields(table)}
        except ServiceNowMCPError as exc:
            message = f"Retry later or check read access to the {table} dictionary."
            raise replace_message(exc, message) from None

    async def verify(self, table: str, names: Iterable[str]) -> None:
        """Stop before any data request when a needed column lacks dictionary evidence."""
        known = await self.known(table)
        missing = [name for name in names if name not in known]
        if missing:
            columns = ", ".join(f"{table}.{name}" for name in missing)
            raise CapabilityError(
                f"Stop: the dictionary does not show {columns}.", "SCHEMA_UNVERIFIED"
            )

    async def attempt[T](self, warning: str, read: Awaitable[T]) -> T | None:
        """Run an optional section read; a failure becomes one warning."""
        try:
            return await read
        except READ_ERRORS:
            self.warn(warning)
            return None

    async def rows(
        self, table: str, query: str, fields: list[str], limit: int, offset: int = 0
    ) -> tuple[list[dict[str, Any]], int]:
        """Read one page ordered by the query; the count is 0 when unknown."""
        enforce_query_safety(table, query, limit, self.settings)
        try:
            response = await self.client.query_records(
                table, query, fields=fields, limit=limit, offset=offset
            )
        except ServiceNowMCPError as exc:
            message = f"Retry later or check read access to {table}."
            raise replace_message(exc, message) from None
        rows = response["records"]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ServerError(f"Retry later: {table} did not return a record list.")
        return rows[:limit], response["count"]

    async def page(
        self, section: str, table: str, query: str, fields: list[str]
    ) -> list[dict[str, Any]]:
        """Read the caller's page of one section and record any shortfall."""
        rows, total = await self.rows(table, query, fields, self.limit, self.offset)
        end = self.offset + self.limit
        if total > end or (not total and len(rows) == self.limit):
            self.truncation[section] = {"reason": "page_limit", "next_offset": end}
            self.warn(f"{section}: more rows exist; call again with offset {end}.")
        if len(rows) < self.limit and total > self.offset + len(rows):
            self.truncation[section] = {"reason": "incomplete_visibility"}
            if total > end:
                self.truncation[section]["next_offset"] = end
            self.warn(f"{section}: some rows are not visible to this user.")
        return rows

    async def by_ids(
        self,
        table: str,
        column: str,
        ids: list[str],
        fields: list[str],
        where: str = "",
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read rows whose column is in ids, in sequential id-IN batches.

        Returns the rows and whether every batch was read completely.
        """
        rows: list[dict[str, Any]] = []
        complete = True
        for batch in id_batches(ids, self.settings):
            query = join_query(where, f"{column}IN{','.join(batch)}")
            found, total = await self.rows(
                table, f"{query}^ORDERBYsys_id", fields, self.settings.max_row_limit
            )
            rows.extend(found)
            complete = complete and not (
                total > len(found)
                or (not total and len(found) == self.settings.max_row_limit)
            )
        return rows, complete
