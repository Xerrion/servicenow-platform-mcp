"""Inspect local and imported update sets without changing platform state."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx2

from servicenow_mcp.capabilities._table_read import Reader
from servicenow_mcp.capabilities.contracts import (
    CapabilityError,
    CapabilityResult,
    result,
)
from servicenow_mcp.capabilities.update_set import context
from servicenow_mcp.capabilities.update_set.comparison import compare_update
from servicenow_mcp.capabilities.update_set.dependencies import direct_edges
from servicenow_mcp.capabilities.update_set.deployment import (
    ExpectedObject,
    validate_release,
    verify_deployment,
)
from servicenow_mcp.capabilities.update_set.xml import OBJECT_NAME
from servicenow_mcp.capabilities.update_set_transport.job import job_status
from servicenow_mcp.errors import ServerError, ServiceNowMCPError
from servicenow_mcp.platform.client import ServiceNowClient, ServiceNowClientProvider
from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry
from servicenow_mcp.policy import check_table_access, enforce_query_safety, mask_record
from servicenow_mcp.query_builder import ServiceNowQuery
from servicenow_mcp.validation import validate_identifier, validate_sys_id

if TYPE_CHECKING:
    from servicenow_mcp.auth import OAuthPKCEProvider
    from servicenow_mcp.config import Settings


_LOCAL = "sys_update_set"
_REMOTE = "sys_remote_update_set"
_UPDATES = "sys_update_xml"
_PROBLEMS = "sys_update_preview_problem"
_LOCAL_FIELDS = ("sys_id", "name", "application", "state", "parent", "sys_updated_on")
_REMOTE_FIELDS = ("sys_id", "name", "state", "sys_created_on", "sys_updated_on")
_UPDATE_FIELDS = ("sys_id", "name", "action", "target_name", "sys_updated_on")
_IMPORTED = {"transport_status", "preview_problems"}
_COMPARISONS = {"compare", "verify_capture"}
_UNPAGED = {"current", "job_status", "verify_deployment"}


def _validate(
    action: str,
    sys_id: str | None,
    table: str | None,
    record_id: str | None,
    fields: list[str] | None,
    limit: int,
    offset: int,
) -> None:
    if action not in {"list", "inspect", "dependencies", *_IMPORTED, *_COMPARISONS}:
        raise CapabilityError("Unknown update set action.")
    if limit < 1 or offset < 0:
        raise CapabilityError("limit must be positive and offset must not be negative.")
    required = {}
    if action != "list":
        required["sys_id"] = sys_id
    elif sys_id is not None:
        raise CapabilityError("list does not accept sys_id.")
    if action == "verify_capture":
        required.update(table=table, record_id=record_id)
    elif table is not None or record_id is not None:
        raise CapabilityError("Only verify_capture accepts table and record_id.")
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise CapabilityError(
            f"Missing required arguments: {', '.join(missing)}.",
            missing_arguments=missing,
        )
    if sys_id is not None:
        validate_sys_id(sys_id)
    if table is not None and record_id is not None:
        validate_identifier(table)
        if "." in table:
            raise CapabilityError("Provide a direct table name.")
        check_table_access(table)
        validate_sys_id(record_id)
    if fields is not None:
        if action not in _COMPARISONS:
            raise CapabilityError("Only compare and verify_capture accept fields.")
        if not fields or len(set(fields)) != len(fields):
            raise CapabilityError("Provide a non-empty list of unique fields.")
        for name in fields:
            validate_identifier(name)
            if "." in name:
                raise CapabilityError("Use direct field names, not dot-walked paths.")


def _identifier(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("value")
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value)
        else None
    )


def _public(table: str, row: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    # Restrict the output even if the Table API ignores sysparm_fields.
    return mask_record(table, {name: row[name] for name in names if name in row})


@dataclass
class _Read:
    """Page bounds and completeness evidence belong to one tool call."""

    client: ServiceNowClient
    dictionary: DictionaryRegistry
    settings: Settings
    limit: int
    offset: int
    warnings: list[str] = field(default_factory=list)
    truncation: dict[str, Any] = field(default_factory=dict)

    async def schema(self, table: str, names: tuple[str, ...]) -> None:
        check_table_access(table)
        known = {f.name for f in await self.dictionary.get_all_fields(table)}
        missing = [name for name in names if name != "sys_id" and name not in known]
        if missing:
            raise CapabilityError(
                f"Cannot verify {table} fields: {', '.join(missing)}.",
                "SCHEMA_UNVERIFIED",
            )

    async def root(self, sys_id: str, imported: bool) -> dict[str, Any]:
        table, names = (
            (_REMOTE, _REMOTE_FIELDS) if imported else (_LOCAL, _LOCAL_FIELDS)
        )
        await self.schema(table, names)
        row = await self.client.get_record(table, sys_id, fields=list(names))
        if not isinstance(row, dict) or row.get("sys_id") != sys_id:
            raise ServerError(
                "The update set lookup did not establish the requested identity."
            )
        return _public(table, row, names)

    async def _query(
        self,
        table: str,
        names: tuple[str, ...],
        query: ServiceNowQuery,
        limit: int,
        offset: int,
    ) -> tuple[list[dict[str, Any]], int]:
        encoded = query.order_by("sys_id").build()
        enforce_query_safety(table, encoded, limit, self.settings)
        await self.schema(table, names)
        response = await self.client.query_records(
            table, query=encoded, fields=list(names), limit=limit, offset=offset
        )
        rows = response["records"]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ServerError("The update set query did not return a record list.")
        return rows, response["count"]

    async def page(
        self,
        section: str,
        table: str,
        names: tuple[str, ...],
        relation: str | None = None,
        value: str | None = None,
    ) -> list[dict[str, Any]]:
        query = ServiceNowQuery()
        if relation and value:
            query.equals(relation, value)
        if table == _LOCAL:
            query.order_by("sys_updated_on", descending=True)
        rows, total = await self._query(table, names, query, self.limit, self.offset)
        end = self.offset + self.limit
        if (
            len(rows) > self.limit
            or total > end
            or (not total and len(rows) == self.limit)
        ):
            self.truncation[section] = {"next_offset": end, "reason": "page_limit"}
            self.warnings.append(f"{section}: more records may exist beyond this page.")
        if len(rows) < self.limit and total > self.offset + len(rows):
            self.warnings.append(
                f"{section}: the page has fewer visible rows than reported."
            )
            self.truncation[section] = {"reason": "incomplete_visibility"}
        return rows[: self.limit]

    async def related(
        self,
        data: dict[str, Any],
        section: str,
        table: str,
        names: tuple[str, ...],
        relation: str,
        sys_id: str,
        *,
        optional: bool,
    ) -> None:
        projection = names if relation in names else (*names, relation)
        try:
            rows = await self.page(section, table, projection, relation, sys_id)
        except ServiceNowMCPError, httpx2.HTTPError:
            if not optional:
                raise
            self.warnings.append(
                f"{section}: cannot verify or read {table}.{relation}."
            )
            return
        visible = [
            _public(table, row, names)
            for row in rows
            if _identifier(row.get(relation)) == sys_id
            and _identifier(row.get("sys_id"))
        ]
        if len(visible) != len(rows):
            self.warnings.append(
                f"{section}: some {table}.{relation} links could not be verified."
            )
        data[section] = visible

    async def inspect(self, data: dict[str, Any], sys_id: str, action: str) -> None:
        if action == "preview_problems":
            await self.related(
                data,
                "problems",
                _PROBLEMS,
                ("sys_id", "type", "status"),
                "remote_update_set",
                sys_id,
                optional=False,
            )
            return
        if action == "inspect":
            await self.related(
                data, "children", _LOCAL, _LOCAL_FIELDS, "parent", sys_id, optional=True
            )
        await self.related(
            data,
            "updates",
            _UPDATES,
            _UPDATE_FIELDS,
            "update_set" if action == "inspect" else "remote_update_set",
            sys_id,
            optional=True,
        )
        if action == "inspect" and "updates" in data:
            ids: dict[str, list[str]] = defaultdict(list)
            for row in data["updates"]:
                name = row.get("name")
                if isinstance(name, str) and name:
                    ids[name].append(row["sys_id"])
                else:
                    self.warnings.append(
                        "updates: a hidden name prevents duplicate detection."
                    )
            data["duplicates"] = {
                key: values for key, values in ids.items() if len(values) > 1
            }

    async def verify_capture(
        self,
        data: dict[str, Any],
        sys_id: str,
        name: str,
        fields: list[str] | None,
    ) -> None:
        # History is informational. Its offset, remote-only rows and page size
        # must not determine whether a specific local capture is unique.
        columns = (*_UPDATE_FIELDS, "update_set")
        history = await self.page("matches", _UPDATES, columns, "name", name)
        matches = []
        known_ids = set()
        incomplete = False
        for row in history:
            if row.get("name") != name or not _identifier(row.get("sys_id")):
                incomplete = True
                continue
            actual = _identifier(row.get("update_set"))
            item = _public(_UPDATES, row, _UPDATE_FIELDS)
            item["actual_update_set"] = actual
            matches.append(item)
            if actual == sys_id:
                known_ids.add(row["sys_id"])
            elif not actual:
                incomplete = True
        if incomplete:
            self.warnings.append(
                "matches: some history entries lack a visible identity or local set link."
            )
        data.update(
            name=name,
            expected_update_set=sys_id,
            matches=matches,
            capture_status="unverified",
            changed=[],
            unverified=[],
        )
        query = ServiceNowQuery().equals("name", name).equals("update_set", sys_id)
        rows, total = await self._query(
            _UPDATES,
            (*columns, "payload"),
            query,
            min(2, self.settings.max_row_limit),
            0,
        )
        if any(
            row.get("name") != name
            or _identifier(row.get("update_set")) != sys_id
            or not _identifier(row.get("sys_id"))
            for row in rows
        ):
            self.warnings.append(
                "Selected Customer Update identity or set link could not be verified."
            )
            return
        if len(rows) > 1 or len(known_ids) > 1:
            data["capture_status"] = "ambiguous"
            return
        if total != len(rows) or (
            known_ids and (not rows or rows[0]["sys_id"] not in known_ids)
        ):
            self.warnings.append(
                "Selected Customer Update results are incomplete or inconsistent."
            )
            return
        if not rows:
            if not incomplete and not self.offset and "matches" not in self.truncation:
                data["capture_status"] = "different_set" if matches else "not_observed"
            return
        selected = rows[0]
        data.update(customer_update_id=selected["sys_id"], actual_update_set=sys_id)
        data.update(await self.compare_one(selected, fields))

    async def compare(
        self,
        data: dict[str, Any],
        sys_id: str,
        fields: list[str] | None,
    ) -> None:
        rows = await self.page(
            "updates",
            _UPDATES,
            (*_UPDATE_FIELDS, "update_set", "payload"),
            "update_set",
            sys_id,
        )
        items = []
        candidates = []
        uncertain = False
        for row in rows:
            actual = _identifier(row.get("update_set"))
            item = _public(_UPDATES, row, _UPDATE_FIELDS)
            item["actual_update_set"] = actual
            items.append(item)
            if (
                not actual
                or not _identifier(item.get("sys_id"))
                or not isinstance(item.get("name"), str)
                or not item["name"]
            ):
                uncertain = True
                self.warnings.append(
                    "updates: a Customer Update identity or set link is unavailable."
                )
            elif actual == sys_id:
                candidates.append((item, row))
            else:
                uncertain = True
                self.warnings.append(
                    "updates: a returned Customer Update belongs to a different set."
                )
        data["updates"] = items
        complete = not (uncertain or self.offset or "updates" in self.truncation)
        if not complete:
            self.warnings.append(
                "updates: incomplete results cannot establish unique Customer Update names."
            )

        counts = Counter(item["name"] for item, _ in candidates)
        for item in items:
            item.update(
                expected_update_set=sys_id,
                capture_status="unverified",
                changed=[],
                unverified=[],
            )
        for item, row in candidates:
            if counts[item["name"]] > 1:
                item["capture_status"] = "ambiguous"
                continue
            item.update(await self.compare_one(row, fields))
            # A page can prove a difference, but cannot rule out another match.
            if not complete and item["capture_status"] == "verified":
                item["capture_status"] = "unverified"

    async def compare_one(
        self, row: dict[str, Any], fields: list[str] | None
    ) -> dict[str, Any]:
        name = row.get("name")
        match = OBJECT_NAME.fullmatch(name) if isinstance(name, str) else None
        action = row.get("action")
        payload = row.get("payload")
        if (
            not match
            or not isinstance(action, str)
            or not isinstance(payload, str)
            or not payload
        ):
            self.warnings.append(
                "updates: missing or unsupported Customer Update name, action or payload."
            )
            return {
                "capture_status": "unverified",
                "changed": [],
                "unverified": fields or [],
            }
        outcome = await compare_update(
            client=self.client,
            dictionary=self.dictionary,
            table=match[1],
            record_id=match[2],
            action=action,
            payload=payload,
            fields=fields,
        )
        self.warnings.extend(outcome.pop("warnings", []))
        return outcome


class UpdateSetCapability:
    def __init__(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        dictionary: DictionaryRegistry | None = None,
        client_factory: ServiceNowClientProvider | None = None,
    ) -> None:
        self.settings = settings
        self.clients = client_factory or (
            lambda: ServiceNowClient(settings, auth_provider)
        )
        self.dictionary = dictionary or DictionaryRegistry(
            settings, auth_provider, self.clients
        )

    async def update_set(
        self,
        action: str,
        sys_id: str | None = None,
        table: str | None = None,
        record_id: str | None = None,
        fields: list[str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        remote_ids: list[str] | None = None,
        expected: list[ExpectedObject] | None = None,
    ) -> CapabilityResult:
        if action != "verify_deployment" and (
            remote_ids is not None or expected is not None
        ):
            raise CapabilityError(
                "Only verify_deployment accepts remote_ids and expected."
            )
        if action in _UNPAGED:
            selectors = (table, record_id, fields)
            if action != "job_status":
                selectors = (sys_id, *selectors)
            if (
                any(value is not None for value in selectors)
                or limit not in (None, 20)
                or offset not in (None, 0)
            ):
                raise CapabilityError(
                    f"{action} does not accept these selectors or pagination."
                )
            if action == "job_status":
                if not sys_id:
                    raise CapabilityError(
                        "Missing required arguments: sys_id.",
                        missing_arguments=["sys_id"],
                    )
                return await job_status(self.clients, sys_id)
            if action == "verify_deployment":
                return await self._verify_deployment(remote_ids, expected)
            async with self.clients() as client:
                return result(await context.current_context(client))

        limit = 20 if limit is None else limit
        offset = 0 if offset is None else offset
        _validate(action, sys_id, table, record_id, fields, limit, offset)
        limit = min(limit, self.settings.max_row_limit)
        async with self.clients() as client:
            read = _Read(client, self.dictionary, self.settings, limit, offset)
            data: dict[str, Any] = {}
            try:
                if action == "list":
                    rows = await read.page("sets", _LOCAL, _LOCAL_FIELDS)
                    data["sets"] = [_public(_LOCAL, row, _LOCAL_FIELDS) for row in rows]
                else:
                    assert sys_id is not None
                    data["update_set"] = await read.root(sys_id, action in _IMPORTED)
                    if action == "verify_capture":
                        await read.verify_capture(
                            data, sys_id, f"{table}_{record_id}", fields
                        )
                    elif action == "compare":
                        await read.compare(data, sys_id, fields)
                    elif action == "dependencies":
                        reader = Reader(
                            client,
                            self.dictionary,
                            self.settings,
                            limit,
                            offset,
                            warnings=read.warnings,
                            truncation=read.truncation,
                        )
                        data.update(await direct_edges(reader, self.clients, sys_id))
                    else:
                        await read.inspect(data, sys_id, action)
            except CapabilityError:
                raise
            except ServiceNowMCPError as exc:
                raise type(exc)("Cannot read the update set or its metadata.") from None
        return result(
            data,
            pagination={"limit": limit, "offset": offset},
            warnings=read.warnings or None,
            truncation=read.truncation or None,
        )

    async def _verify_deployment(
        self, remote_ids: list[str] | None, expected: list[ExpectedObject] | None
    ) -> CapabilityResult:
        sets, objects = validate_release(remote_ids, expected)
        async with self.clients() as client:
            read = Reader(
                client, self.dictionary, self.settings, self.settings.max_row_limit, 0
            )
            data = await verify_deployment(read, self.clients, sets, objects)
        return result(
            data, warnings=read.warnings or None, truncation=read.truncation or None
        )
