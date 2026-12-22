"""Update set previews use GETs only. Apply starts exactly one platform job."""

from collections import Counter
from typing import TYPE_CHECKING, Any, Final

import httpx2

from servicenow_mcp.capabilities._table_read import (
    READ_ERRORS,
    SYS_ID,
    Reader,
    flag,
    ref,
    text,
)
from servicenow_mcp.capabilities.changes.models import UpdateSetCommand, fingerprint
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.records._query_modes import (
    replace_message,
    run_auto_list,
)
from servicenow_mcp.capabilities.records._query_parsing import (
    AutoPagination,
    Projection,
)
from servicenow_mcp.capabilities.records._query_preparation import ListRequest
from servicenow_mcp.capabilities.update_set.dependencies import direct_edges
from servicenow_mcp.capabilities.update_set.xml import OBJECT_NAME
from servicenow_mcp.capabilities.update_set_transport.job import (
    job_state,
    job_view,
    started_job,
)
from servicenow_mcp.errors import (
    AuthError,
    PolicyError,
    ServerError,
    ServiceNowMCPError,
)
from servicenow_mcp.policy import DENIED_TABLES, enforce_query_safety, gate_write
from servicenow_mcp.query_builder import ServiceNowQuery

if TYPE_CHECKING:
    from pydantic import JsonValue

    from servicenow_mcp.config import Settings
    from servicenow_mcp.platform.client import (
        ServiceNowClient,
        ServiceNowClientProvider,
    )
    from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry

REMOTE_SET: Final[str] = "sys_remote_update_set"
_SOURCE: Final[str] = "sys_update_set_source"
_UPDATES: Final[str] = "sys_update_xml"
_PROBLEMS: Final[str] = "sys_update_preview_problem"
_SOURCE_FIELDS: Final = ("instance_id", "instance_name", "url", "type", "active")
_SET_FIELDS: Final = (
    *("name", "state", "update_source", "remote_sys_id"),
    *("parent", "remote_parent_id", "sys_mod_count", "sys_updated_on"),
)
_UPDATE_FIELDS: Final = (
    *("name", "action", "target_name", "remote_update_set"),
    *("sys_mod_count", "sys_updated_on"),
)
_PROBLEM_FIELDS: Final = ("remote_update_set", "type", "status", "sys_mod_count")
_READY_STATES: Final[dict[str, tuple[str, ...]]] = {
    "preview_import": ("loaded", "previewed"),
    "commit": ("previewed",),
}
_BUSY_STATES: Final[frozenset[str]] = frozenset({"loading", "previewing", "committing"})
_RESOLVED: Final[frozenset[str]] = frozenset({"ignored", "skipped", "skip_collision"})
_MAX_ROWS: Final[int] = 10_000
_MAX_LISTED: Final[int] = 100
_MAX_EVIDENCE: Final[int] = 20

_AUTO_PREVIEW: Final[str] = (
    "The request sends auto_preview=false. The target property glide.update_set.auto_preview "
    "can still start a platform preview."
)
LIMITATIONS: Final[dict[str, tuple[str, ...]]] = {
    "retrieve": (
        (
            "The target cannot read the source set before retrieval. Its name, contents, revision, "
            "and completion state are unverified."
        ),
        _AUTO_PREVIEW,
    ),
    "preview_import": (
        (
            "The platform preview changes ServiceNow. It starts only at apply and can replace "
            "existing preview problems and their resolutions."
        ),
    ),
    "commit": (
        "This server cannot roll back a commit.",
        "Target changes made after the platform preview are not checked for conflicts.",
        "Preview problems that ServiceNow hides from both rows and counts cannot be detected.",
    ),
}


def require_allowed(command: UpdateSetCommand, settings: Settings) -> None:
    """Accept only an explicitly configured target and source pair."""
    allowed = settings.update_set_allowed_sources.get(settings.servicenow_instance_url)
    if not allowed:
        raise CapabilityError(
            "This target has no approved sources in UPDATE_SET_ALLOWED_SOURCES.",
            "TARGET_NOT_ALLOWED",
        )
    if command.source_id is not None:
        _require_source(command.source_id, allowed)


def _require_source(source_id: str, allowed: list[str]) -> None:
    if source_id not in allowed:
        raise CapabilityError(
            "The update source is not approved for this target.", "SOURCE_NOT_ALLOWED"
        )


async def preview(
    command: UpdateSetCommand,
    client: ServiceNowClient,
    clients: ServiceNowClientProvider,
    dictionary: DictionaryRegistry,
    settings: Settings,
) -> tuple[dict[str, Any], str]:
    """Observe the exact state that apply must find again."""
    limit = min(settings.max_row_limit, _MAX_LISTED)
    read = Reader(client, dictionary, settings, limit, 0)
    if command.action == "retrieve":
        return await _observe_source(command, read)
    return await _observe_import(command, read, clients)


async def apply(
    command: UpdateSetCommand,
    expected: str | None,
    client: ServiceNowClient,
    clients: ServiceNowClientProvider,
    dictionary: DictionaryRegistry,
    settings: Settings,
) -> dict[str, Any]:
    """Recheck the observed state, then send one request that is never replayed."""
    summary, current = await preview(command, client, clients, dictionary, settings)
    if current != expected:
        raise CapabilityError(
            "The update set, its problems, or its source changed since preview. "
            "Create a new preview.",
            "STALE_PREVIEW",
        )
    follow_up = _follow_up(command, summary)
    job = await _start(command, client, follow_up)
    output: dict[str, Any] = {
        "action": command.action,
        "sys_id": command.sys_id,
        "job": job,
        "job_check": {
            "tool": "update_set",
            "arguments": {"action": "job_status", "sys_id": job["id"]},
        },
        **follow_up,
    }
    if command.action == "retrieve":
        output["limitations"] = [_AUTO_PREVIEW]
    else:
        output["revision"] = summary["revision"]
    return output


def _follow_up(command: UpdateSetCommand, summary: dict[str, Any]) -> dict[str, Any]:
    """Name the separate read that shows the platform state after the job."""
    if command.action != "retrieve":
        return {
            "state_check": {
                "tool": "update_set",
                "arguments": {"action": "transport_status", "sys_id": command.sys_id},
            }
        }
    # The retrieve response does not name the imported set.
    query = (
        ServiceNowQuery()
        .equals("remote_sys_id", command.sys_id)
        .equals("update_source", command.source_id or "")
        .order_by("sys_created_on", descending=True)
    )
    return {
        "imported_set_check": {
            "tool": "query",
            "arguments": {
                "table": REMOTE_SET,
                "encoded_query": query.build(),
                "fields": ["sys_id", "name", "state", "sys_created_on"],
            },
            "existing_ids": [row["sys_id"] for row in summary["existing_imports"]],
            "existing_ids_complete": summary["existing_imports_complete"],
        }
    }


async def _start(
    command: UpdateSetCommand, client: ServiceNowClient, follow_up: dict[str, Any]
) -> dict[str, Any]:
    outcome: dict[str, JsonValue] = {
        "action": command.action,
        "sys_id": command.sys_id,
        **follow_up,
    }
    unknown = CapabilityError(
        "The remote outcome is unknown. The request was not replayed. Check the platform "
        "state before another preview.",
        "UNKNOWN_OUTCOME",
        outcome=outcome,
    )
    try:
        if command.action == "retrieve":
            value = await client.retrieve_update_set(
                command.sys_id, command.source_id or ""
            )
        elif command.action == "preview_import":
            value = await client.preview_update_set(command.sys_id)
        else:
            value = await client.commit_update_set(command.sys_id)
    except httpx2.HTTPError, ServerError:
        raise unknown from None
    except AuthError, PolicyError:
        raise
    except ServiceNowMCPError as exc:
        raise CapabilityError(
            "ServiceNow rejected the request. Check the ids and the sn_cicd.sys_ci_automation role.",
            "TRANSPORT_REJECTED",
            outcome={"action": command.action, "http_status": exc.status_code},
        ) from None
    identifier = started_job(value)
    if identifier is not None:
        return job_view(value, identifier)
    state = job_state(value)
    if state in {"failed", "canceled"}:
        raise CapabilityError(
            "ServiceNow reported an unsuccessful job without a job id. Check the platform state "
            "before another preview.",
            "TRANSPORT_FAILED",
            outcome={**outcome, "state": state},
        )
    raise unknown


async def _observe_source(
    command: UpdateSetCommand, read: Reader
) -> tuple[dict[str, Any], str]:
    source_id = command.source_id or ""
    await read.verify(_SOURCE, _SOURCE_FIELDS)
    source = await _record(read, _SOURCE, source_id, _SOURCE_FIELDS)
    if not text(source.get("url")) or "active" not in source:
        raise CapabilityError(
            "Cannot read the URL and active flag of the update source.",
            "SOURCE_UNVERIFIED",
        )
    if not flag(source["active"]):
        raise CapabilityError("The update source is not active.", "SOURCE_INACTIVE")
    await read.verify(REMOTE_SET, ("remote_sys_id", "update_source", "name", "state"))
    query = (
        ServiceNowQuery()
        .equals("remote_sys_id", command.sys_id)
        .equals("update_source", source_id)
        .order_by("sys_id")
        .build()
    )
    fields = ["sys_id", "name", "state", "remote_sys_id", "update_source"]
    rows = await read.page("existing_imports", REMOTE_SET, query, fields)
    imports = [
        {key: row.get(key) for key in ("sys_id", "name", "state")}
        for row in rows
        if ref(row.get("sys_id"))
        and text(row.get("remote_sys_id")) == command.sys_id
        and ref(row.get("update_source")) == source_id
    ]
    busy = [row for row in imports if row["state"] in _BUSY_STATES]
    if busy:
        raise CapabilityError(
            "A platform job for this source set is still running.",
            "UPDATE_SET_STATE",
            outcome={"sys_id": busy[0]["sys_id"], "state": busy[0]["state"]},
        )
    summary: dict[str, Any] = {
        "target": read.settings.servicenow_instance_url,
        "source": source,
        "source_update_set": command.sys_id,
        "existing_imports": imports,
        "existing_imports_complete": len(imports) == len(rows) and not read.truncation,
    }
    return summary, fingerprint(summary)


async def _observe_import(
    command: UpdateSetCommand, read: Reader, clients: ServiceNowClientProvider
) -> tuple[dict[str, Any], str]:
    sys_id = command.sys_id
    await read.verify(REMOTE_SET, _SET_FIELDS)
    root = await _root(command, read)
    await _require_standalone(read, root)
    dependencies, edges = await _dependencies(read, clients, sys_id)
    updates = await _updates(read, clients, sys_id)
    summary: dict[str, Any] = {
        "target": read.settings.servicenow_instance_url,
        "update_set": root,
        "revision": fingerprint([*updates]),
        "objects": _listed(updates),
        "actions": dict(Counter(row["action"] for row in updates)),
        "deletions": _listed([row for row in updates if row["action"] == "DELETE"]),
        "dependencies": dependencies,
    }
    problems: list[dict[str, Any]] = []
    if command.action == "commit":
        _require_writable(updates, read.settings)
        # Compare raw UTC values. The set changes state when its platform preview ends.
        if max(row["sys_updated_on"] for row in updates) > root["sys_updated_on"]:
            raise CapabilityError(
                "A Customer Update changed after the platform preview. Run preview_import again.",
                "PREVIEW_OUTDATED",
            )
        problems = await _problems(read, clients, sys_id)
        summary["problems"] = {
            "total": len(problems),
            "unresolved": 0,
            "resolutions": dict(Counter(row["status"] for row in problems)),
        }
    # The reads above can take seconds. Confirm that they describe one state of the set.
    if await _root(command, read) != root:
        raise CapabilityError(
            "The update set changed during the check. Create a new preview.",
            "STALE_PREVIEW",
        )
    observed: dict[str, Any] = {
        "root": root,
        "updates": updates,
        "dependencies": dependencies,
        "edges": edges,
        "problems": problems,
    }
    return summary, fingerprint(observed)


async def _record(
    read: Reader, table: str, sys_id: str, names: tuple[str, ...]
) -> dict[str, Any]:
    """Read one record and return only the requested, returned columns."""
    fields = ("sys_id", *names)
    try:
        row = await read.client.get_record(table, sys_id, fields=list(fields))
    except AuthError:
        raise
    except ServiceNowMCPError as exc:
        raise replace_message(
            exc, f"Cannot read the {table} record. Check its sys_id and read access."
        ) from None
    if not isinstance(row, dict) or row.get("sys_id") != sys_id:
        raise ServerError(f"The {table} response does not identify the record.")
    return {name: row[name] for name in fields if name in row}


async def _root(command: UpdateSetCommand, read: Reader) -> dict[str, Any]:
    row = await _record(read, REMOTE_SET, command.sys_id, _SET_FIELDS)
    source_id = ref(row.get("update_source"))
    if source_id is None:
        raise CapabilityError(
            "The imported set has no visible update source.", "SOURCE_UNVERIFIED"
        )
    settings = read.settings
    _require_source(
        source_id,
        settings.update_set_allowed_sources.get(settings.servicenow_instance_url, []),
    )
    # A column that ServiceNow omits is unknown, not empty.
    if (
        any(name not in row for name in ("parent", "remote_parent_id"))
        or not SYS_ID.fullmatch(text(row.get("remote_sys_id")) or "")
        or not all(
            text(row.get(name)) for name in ("state", "sys_mod_count", "sys_updated_on")
        )
    ):
        raise CapabilityError(
            "Cannot read the identity and revision of the imported set.",
            "REVISION_UNVERIFIED",
        )
    row["update_source"] = source_id
    required = _READY_STATES[command.action]
    if row["state"] not in required:
        raise CapabilityError(
            f"{command.action} requires state {' or '.join(required)}.",
            "UPDATE_SET_STATE",
            outcome={
                "sys_id": command.sys_id,
                "state": row["state"],
                "required": [*required],
            },
        )
    return row


async def _require_standalone(read: Reader, root: dict[str, Any]) -> None:
    """Refuse batches, because one platform call would act on several sets."""
    query = (
        ServiceNowQuery()
        .equals("parent", root["sys_id"])
        .or_equals("remote_parent_id", root["remote_sys_id"])
        .order_by("sys_id")
        .build()
    )
    rows, total = await read.rows(REMOTE_SET, query, ["sys_id"], 1)
    if root["parent"] or root["remote_parent_id"] or rows or total:
        raise CapabilityError(
            "The set belongs to a batch. Only a set without parent and children is supported.",
            "UPDATE_SET_BATCH",
        )


async def _listing(
    read: Reader,
    clients: ServiceNowClientProvider,
    table: str,
    query: str,
    names: tuple[str, ...],
) -> tuple[list[dict[str, Any]], bool]:
    width = read.settings.max_row_limit
    enforce_query_safety(table, query, width, read.settings)
    listing = (
        await run_auto_list(
            table,
            query,
            ListRequest(
                projection=Projection(fields=["sys_id", *names]),
                limit=width,
                order_by="",
            ),
            0,
            AutoPagination(mode="auto", page_size=width, max_records=_MAX_ROWS),
            False,
            clients,
            [],
        )
    ).to_payload()
    return listing["data"], bool(listing["pagination"].get("complete"))


async def _updates(
    read: Reader, clients: ServiceNowClientProvider, sys_id: str
) -> list[dict[str, Any]]:
    """Read the identity and revision of every Customer Update in the set."""
    await read.verify(_UPDATES, _UPDATE_FIELDS)
    # Not documented; it detects a payload change that leaves the revision untouched.
    optional = ("payload_hash",) if "payload_hash" in await read.known(_UPDATES) else ()
    names = (*_UPDATE_FIELDS, *optional)
    query = ServiceNowQuery().equals("remote_update_set", sys_id).build()
    rows, complete = await _listing(read, clients, _UPDATES, query, names)
    identified = all(
        ref(row.get("sys_id"))
        and ref(row.get("remote_update_set")) == sys_id
        and all(
            text(row.get(name))
            for name in ("name", "action", "sys_mod_count", "sys_updated_on")
        )
        for row in rows
    )
    if not rows or not complete or not identified:
        raise CapabilityError(
            "Cannot read every Customer Update of the set.",
            "REVISION_UNVERIFIED",
            outcome={"visible": len(rows), "maximum": _MAX_ROWS},
        )
    kept = [name for name in _UPDATE_FIELDS if name != "remote_update_set"]
    return [
        {
            "sys_id": row["sys_id"],
            **{name: text(row.get(name)) for name in kept},
            **{name: row.get(name) for name in optional},
        }
        for row in rows
    ]


def _listed(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Name a bounded part of the rows and always state the total."""
    return {
        "total": len(rows),
        "truncated": len(rows) > _MAX_LISTED,
        "items": [
            {key: row[key] for key in ("name", "action", "target_name")}
            for row in rows[:_MAX_LISTED]
        ],
    }


def _require_writable(updates: list[dict[str, Any]], settings: Settings) -> None:
    """Apply the table write policy to every object that the commit changes."""
    for row in updates:
        name = row["name"]
        match = OBJECT_NAME.fullmatch(name)
        if match:
            gate_write(match[1], settings)
            continue
        for table in DENIED_TABLES:
            if name.startswith(f"{table}_"):
                gate_write(table, settings)


async def _dependencies(
    read: Reader, clients: ServiceNowClientProvider, sys_id: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Report references that neither the set nor this target resolves."""
    try:
        value = await direct_edges(read, clients, sys_id, "remote_update_set")
    except READ_ERRORS as exc:
        reason = exc.code if isinstance(exc, CapabilityError) else "READ_FAILED"
        return {"status": "unavailable", "reason": reason}, []
    edges = [
        {**edge, "resolution": "visible_on_target"}
        if edge["resolution"] == "visible_on_source"
        else edge
        for edge in value["edges"]
    ]
    open_edges = [
        edge
        for edge in edges
        if edge["resolution"] not in {"in_set", "visible_on_target"}
    ]
    return {
        "status": "complete" if value["complete"] else "partial",
        "resolutions": dict(Counter(edge["resolution"] for edge in edges)),
        "unresolved_total": len(open_edges),
        "unresolved": open_edges[:_MAX_EVIDENCE],
    }, edges


async def _problems(
    read: Reader, clients: ServiceNowClientProvider, sys_id: str
) -> list[dict[str, Any]]:
    """Return every preview problem, or stop if one is unresolved or unreadable."""
    await read.verify(_PROBLEMS, _PROBLEM_FIELDS)
    query = ServiceNowQuery().equals("remote_update_set", sys_id).build()
    try:
        # An empty page alone cannot distinguish no problems from an unknown count.
        reported = _count(await read.client.aggregate(_PROBLEMS, query))
        rows, _ = await _listing(read, clients, _PROBLEMS, query, _PROBLEM_FIELDS)
    except AuthError, PolicyError:
        raise
    except READ_ERRORS:
        raise CapabilityError(
            "Cannot read the preview problems of the set.",
            "PREVIEW_PROBLEMS_UNVERIFIED",
        ) from None
    unresolved = [row for row in rows if row.get("status") == ""]
    if unresolved:
        raise CapabilityError(
            "Resolve every preview problem in ServiceNow before commit.",
            "PREVIEW_PROBLEMS_UNRESOLVED",
            outcome={
                "unresolved_total": len(unresolved),
                "unresolved": [
                    {"sys_id": row.get("sys_id"), "type": row.get("type")}
                    for row in unresolved[:_MAX_EVIDENCE]
                ],
            },
        )
    readable = [
        row
        for row in rows
        if ref(row.get("sys_id"))
        and ref(row.get("remote_update_set")) == sys_id
        and text(row.get("status")) in _RESOLVED
        and text(row.get("type"))
    ]
    if len(readable) != len(rows) or len(rows) != reported:
        raise CapabilityError(
            "Some preview problems are hidden or have an unknown status.",
            "PREVIEW_PROBLEMS_UNVERIFIED",
            outcome={"readable": len(readable), "reported": reported},
        )
    return [
        {name: row.get(name) for name in ("sys_id", "type", "status", "sys_mod_count")}
        for row in rows
    ]


def _count(value: Any) -> int | None:
    stats = value.get("stats") if isinstance(value, dict) else None
    count = stats.get("count") if isinstance(stats, dict) else None
    try:
        return int(count) if isinstance(count, str | int) else None
    except ValueError:
        return None
