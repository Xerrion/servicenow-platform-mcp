"""Inspect one classic workflow version: activities, transitions and scripts."""

from collections import defaultdict
from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._script_names import class_candidates
from servicenow_mcp.capabilities._table_read import (
    MAX_CANDIDATES,
    flag,
    named,
    outcome,
    ref,
    text,
)
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.workflow._scripts import ScriptBudget
from servicenow_mcp.capabilities.workflow._transitions import ACTIVITY, transitions
from servicenow_mcp.platform.metadata._dictionary_classification import (
    UNAMBIGUOUS_SCRIPT_TYPES,
)
from servicenow_mcp.policy import MASK_VALUE, is_sensitive_field
from servicenow_mcp.query_builder import ServiceNowQuery

if TYPE_CHECKING:
    from servicenow_mcp.capabilities._table_read import Reader

WORKFLOW: Final[str] = "wf_workflow"
VERSION: Final[str] = "wf_workflow_version"
VALUE: Final[str] = "sys_variable_value"
DEFINITION: Final[str] = "var_dictionary"
CATALOG: Final[str] = "sc_cat_item"
_UNCONFIRMED: Final[str] = "activities: script variable types unconfirmed."
_CANDIDATES: Final[str] = (
    "script_references: candidates from script text, not execution evidence."
)


async def inspect(
    read: Reader,
    name: str | None,
    sys_id: str | None,
    version: str,
    include_scripts: bool,
    include_transitions: bool,
) -> dict[str, Any]:
    workflow = await _workflow(read, name, sys_id)
    versions = await _versions(read, workflow["sys_id"])
    selected = _select(versions, version)
    for item in versions:
        item["selected"] = item["sys_id"] == selected["sys_id"]
    data: dict[str, Any] = {
        "workflow": workflow,
        "versions": versions,
        "selected_version": selected,
        "activities": await _activities(read, selected["sys_id"]),
    }
    references = await _variables(read, data["activities"], include_scripts)
    if include_transitions:
        found = await read.attempt(
            "transitions: cannot verify or read wf_transition.",
            transitions(read, selected["sys_id"], "transitions", paged=True),
        )
        if found is not None:
            data["transitions"] = found
    items = await read.attempt(
        "catalog_items: cannot verify or read sc_cat_item.",
        _catalog_items(read, workflow["sys_id"]),
    )
    if items is not None:
        data["catalog_items"] = items
    if references is not None:
        data["script_references"] = references
        if references:
            read.warn(_CANDIDATES)
    return data


async def _workflow(
    read: Reader, name: str | None, sys_id: str | None
) -> dict[str, Any]:
    await read.verify(WORKFLOW, ("name",))
    column, value = ("sys_id", sys_id) if sys_id else ("name", name)
    assert value is not None
    query = ServiceNowQuery().equals(column, value).order_by("sys_id").build()
    limit = min(MAX_CANDIDATES + 1, read.settings.max_row_limit)
    rows, _ = await read.rows(WORKFLOW, query, ["sys_id", "name"], limit)
    matches = [
        named(WORKFLOW, row)
        for row in rows
        if ref(row.get("sys_id")) and text(row.get(column)) == value
    ]
    if not matches:
        raise CapabilityError(f"No visible workflow matches the {column}.")
    if len(matches) > 1:
        raise CapabilityError(
            "Several visible workflows match the name; repeat the call with one candidate sys_id.",
            "AMBIGUOUS_MATCH",
            outcome=outcome("candidates", matches),
        )
    return matches[0]


async def _versions(read: Reader, workflow: str) -> list[dict[str, Any]]:
    """Read every visible version; selection needs all of them, not one page."""
    names = ["sys_id", "workflow", "published", "active"]
    await read.verify(VERSION, names[1:])
    query = ServiceNowQuery().equals("workflow", workflow).order_by("sys_id").build()
    rows, total = await read.rows(VERSION, query, names, read.settings.max_row_limit)
    if total > len(rows) or (not total and len(rows) == read.settings.max_row_limit):
        read.truncation["versions"] = {"reason": "incomplete_visibility"}
        read.warn(
            "versions: some versions are not visible; selection may be incomplete."
        )
    return sorted(
        (
            {
                "sys_id": sys_id,
                "published": flag(row.get("published")),
                "active": flag(row.get("active")),
            }
            for row in rows
            if (sys_id := ref(row.get("sys_id")))
            and ref(row.get("workflow")) == workflow
        ),
        key=lambda item: item["sys_id"],
    )


def _select(versions: list[dict[str, Any]], version: str) -> dict[str, Any]:
    if version != "published":
        for item in versions:
            if item["sys_id"] == version:
                return dict(item)
        raise CapabilityError(
            "Pass version=published or one of the version ids in outcome.versions.",
            outcome=outcome("versions", versions),
        )
    published = [item for item in versions if item["published"]]
    if not published:
        raise CapabilityError(
            "No visible version is published; pass version=<one of the ids in outcome.versions>.",
            "NO_PUBLISHED_VERSION",
            outcome=outcome("versions", versions),
        )
    if len(published) > 1:
        raise CapabilityError(
            "Several versions are published; repeat the call with version=<one candidate sys_id>.",
            "AMBIGUOUS_MATCH",
            outcome=outcome("candidates", published),
        )
    return dict(published[0])


async def _activities(read: Reader, version: str) -> list[dict[str, Any]]:
    await read.verify(ACTIVITY, ("name", "workflow_version"))
    query = (
        ServiceNowQuery().equals("workflow_version", version).order_by("sys_id").build()
    )
    rows = await read.page(
        "activities", ACTIVITY, query, ["sys_id", "name", "workflow_version"]
    )
    activities = [
        named(ACTIVITY, row)
        for row in rows
        if ref(row.get("sys_id")) and ref(row.get("workflow_version")) == version
    ]
    if len(activities) != len(rows):
        read.warn("activities: some workflow_version links are not visible.")
    return sorted(activities, key=lambda item: item["sys_id"])


async def _catalog_items(read: Reader, workflow: str) -> list[dict[str, Any]]:
    await read.verify(CATALOG, ("name", "workflow"))
    query = ServiceNowQuery().equals("workflow", workflow).order_by("sys_id").build()
    rows = await read.page(
        "catalog_items", CATALOG, query, ["sys_id", "name", "workflow"]
    )
    return [
        named(CATALOG, row)
        for row in rows
        if ref(row.get("sys_id")) and ref(row.get("workflow")) == workflow
    ]


async def _variables(
    read: Reader, activities: list[dict[str, Any]], include_scripts: bool
) -> list[dict[str, Any]] | None:
    """Attach variable names and, when requested, bounded confirmed script text.

    Returns script_references from confirmed script text, or None when unreadable.
    """
    rows = await read.attempt(
        "activities: cannot verify or read sys_variable_value; variables omitted.",
        _variable_rows(read, [item["sys_id"] for item in activities]),
    )
    if rows is None:
        return None
    by_activity: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_activity[row["activity"]].append(row)
    budget = ScriptBudget()
    references: list[dict[str, Any]] = []
    for index, activity in enumerate(activities):
        found = sorted(
            by_activity[activity["sys_id"]],
            key=lambda row: (row["name"], row["sys_id"]),
        )
        activity["variables"] = sorted({row["name"] for row in found})
        scripts = [row for row in found if _confirmed(read, row)]
        for row in scripts:
            if not is_sensitive_field(row["name"]):
                references.extend(
                    {
                        "activity": activity["sys_id"],
                        "variable": row["name"],
                        "class": name,
                    }
                    for name in class_candidates(row["value"])
                )
        if include_scripts:
            activity["scripts"] = _bounded(
                read, activity["sys_id"], read.offset + index, scripts, budget
            )
    return references


def _bounded(
    read: Reader,
    activity: str,
    position: int,
    rows: list[dict[str, Any]],
    budget: ScriptBudget,
) -> list[dict[str, Any]]:
    """Return masked script entries within the budget; record what the budget cut."""
    scripts = []
    for row in rows:
        name = row["name"]
        if is_sensitive_field(name):
            scripts.append({"variable": name, "text": MASK_VALUE, "truncated": False})
            continue
        taken = budget.take(row["value"])
        if budget.exhausted:
            cut = read.truncation.setdefault(
                "scripts",
                {"reason": "size_limit", "next_offset": position, "dropped": []},
            )
            read.warn(
                "scripts: script text exceeds the 128 KiB budget; see truncation.scripts."
            )
            if taken is None:
                cut["dropped"].append({"activity": activity, "variable": name})
        if taken is not None:
            scripts.append({"variable": name, "text": taken[0], "truncated": taken[1]})
    return scripts


def _confirmed(read: Reader, row: dict[str, Any]) -> bool:
    """Accept only a dictionary-confirmed script type; an unknown type warns."""
    if row["type"] is None:
        read.warn(_UNCONFIRMED)
    return row["type"] in UNAMBIGUOUS_SCRIPT_TYPES


async def _variable_rows(read: Reader, activities: list[str]) -> list[dict[str, Any]]:
    """Read visible variable values of the activities, keyed by logical name.

    A script type is confirmed only by the type of the variable's own dictionary
    definition (var_dictionary.internal_type via sys_variable_value.variable).
    """
    columns = ["document", "document_key", "variable", "value"]
    definition = ["element", "internal_type"]
    await read.verify(VALUE, columns)
    await read.verify(DEFINITION, definition)
    if not activities:
        return []
    fields = ["sys_id", *columns, *(f"variable.{name}" for name in definition)]
    rows, complete = await read.by_ids(
        VALUE, "document_key", activities, fields, f"document={ACTIVITY}"
    )
    if not complete:
        read.truncation["variables"] = {"reason": "incomplete_visibility"}
        read.warn("activities: some variables are not visible or exceed the row limit.")
    wanted = set(activities)
    found = []
    for row in rows:
        activity = ref(row.get("document_key"))
        name = text(row.get("variable.element"))
        sys_id = ref(row.get("sys_id"))
        if text(row.get("document")) != ACTIVITY or activity not in wanted:
            continue
        if not name or not sys_id:
            read.warn("activities: some variable names are not visible.")
            continue
        kind = text(row.get("variable.internal_type"))
        found.append(
            {
                "activity": activity,
                "sys_id": sys_id,
                "name": name,
                "type": kind.lower() if kind else None,
                "value": text(row.get("value")) or "",
            }
        )
    return found
