"""Direct dependencies of an update set, as visible on the source instance only."""

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._script_names import (
    external_class_candidates,
    has_dynamic_reference,
)
from servicenow_mcp.capabilities._table_read import READ_ERRORS, SYS_ID, ref, text
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.records._query_by_ids import MAX_IDS, id_batches
from servicenow_mcp.capabilities.records._query_modes import (
    MAX_AUTO_BYTES,
    compact_json_bytes,
    run_auto_list,
)
from servicenow_mcp.capabilities.records._query_parsing import (
    AutoPagination,
    Projection,
)
from servicenow_mcp.capabilities.records._query_preparation import ListRequest
from servicenow_mcp.capabilities.update_set.xml import (
    OBJECT_NAME,
    WRITE_ACTIONS,
    SerializedRecord,
    parse_record,
)
from servicenow_mcp.errors import PolicyError
from servicenow_mcp.platform.metadata._dictionary_classification import (
    classify_script_field,
)
from servicenow_mcp.policy import (
    MASK_VALUE,
    check_table_access,
    enforce_query_safety,
    mask_record,
)
from servicenow_mcp.query_builder import ServiceNowQuery
from servicenow_mcp.validation import validate_identifier

if TYPE_CHECKING:
    from collections.abc import Iterable

    from servicenow_mcp.capabilities._table_read import Reader
    from servicenow_mcp.platform.client import ServiceNowClientProvider
    from servicenow_mcp.platform.metadata._dictionary_models import DictionaryField

_UPDATES: Final[str] = "sys_update_xml"
_INCLUDE: Final[str] = "sys_script_include"
_GLOBAL: Final[str] = "global"
_COLUMNS: Final[tuple[str, ...]] = ("name", "action")
_MAX_INDEX_ROWS: Final[int] = 10_000
_REFERENCE_TYPES: Final[frozenset[str]] = frozenset({"reference", "glide_list"})
_SYSTEM_FIELDS: Final[frozenset[str]] = frozenset(
    {
        *("sys_class_name", "sys_class_path", "sys_created_by", "sys_created_on"),
        *("sys_customer_update", "sys_domain", "sys_domain_path", "sys_id"),
        *("sys_mod_count", "sys_name", "sys_package", "sys_policy"),
        *("sys_replace_on_upgrade", "sys_scope", "sys_tags", "sys_update_name"),
        *("sys_updated_by", "sys_updated_on"),
    }
)


@dataclass(slots=True)
class SetIndex:
    """Every visible Customer Update of the set, keyed by the captured record."""

    actions: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    updates: dict[tuple[str, str], list[str]] = field(
        default_factory=lambda: defaultdict(list)
    )
    includes: dict[str, str] = field(default_factory=dict)
    unmapped: int = 0
    reasons: set[str] = field(default_factory=set)

    def state(self, table: str, sys_id: str) -> str | None:
        """Return the captured outcome for one record, or None if it is not listed."""
        actions = set(self.actions.get(sys_id, {}).get(table, ()))
        if not actions:
            return None
        if actions == {"DELETE"}:
            return "deleted_in_set"
        return "in_set" if actions <= set(WRITE_ACTIONS) else "ambiguous"

    def summary(self) -> dict[str, Any]:
        value: dict[str, Any] = {"complete": not self.reasons}
        if self.reasons:
            value["reasons"] = sorted(self.reasons)
        if self.unmapped:
            value["unmapped_updates"] = self.unmapped
        return value


@dataclass(slots=True)
class _Source:
    """The outgoing references and unreadable parts of one captured record."""

    origin: dict[str, str]
    status: str = "unreadable"
    scope: str | None = None
    references: list[tuple[str, str | None, str]] = field(default_factory=list)
    names: list[tuple[str, str]] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)

    def gap(self, code: str, **details: Any) -> None:
        self.gaps.append({"code": code, "from": self.origin, **details})


@dataclass(slots=True)
class _Includes:
    """Script Include ids by (name, scope); captured names replace live names."""

    captured: dict[tuple[str, str], dict[str, str]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    live: dict[tuple[str, str], dict[str, str]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    failure: str | None = None


async def direct_edges(
    read: Reader,
    clients: ServiceNowClientProvider,
    sys_id: str,
    relation: str = "update_set",
) -> dict[str, Any]:
    """Return the direct edges from one page of Customer Updates.

    The caller must confirm the set. For an imported set, pass
    relation="remote_update_set". Membership uses the whole set, not the page.
    """
    index = await read_index(read, clients, sys_id, relation)
    rows = await read.page(
        "updates",
        _UPDATES,
        _set_query(relation, sys_id),
        ["sys_id", *_COLUMNS, relation, "payload"],
    )
    sources, groups = await row_edges(
        read, index, rows, sys_id, relation, captured_names=True
    )
    return _assemble(read, index, sources, groups)


async def row_edges(
    read: Reader,
    index: SetIndex,
    rows: list[dict[str, Any]],
    sys_id: str,
    relation: str,
    *,
    captured_names: bool,
) -> tuple[list[_Source], list[list[dict[str, Any]]]]:
    """Return each row's source record and, in the same order, its direct edges.

    After a commit, live Script Include names are current and captured names can be
    superseded. Pass captured_names=False to match class names only on live records.
    """
    sources = [await _source(read, index, row, sys_id, relation) for row in rows]
    failures = await _visible(read, index, sources)
    includes = _Includes()
    names = {
        name for source in sources for _, raw in source.names if (name := _bare(raw))
    }
    if names:
        if captured_names:
            await _captured_includes(read, index, includes, rows, relation, sys_id)
        await _live_includes(read, index, includes, sorted(names))
    groups = [
        [
            *[
                await _reference(read, index, failures, source, *r)
                for r in source.references
            ],
            *[_script(index, includes, source, *item) for item in source.names],
        ]
        for source in sources
    ]
    return sources, groups


def _assemble(
    read: Reader,
    index: SetIndex,
    sources: list[_Source],
    groups: list[list[dict[str, Any]]],
) -> dict[str, Any]:
    """Keep whole source records within the byte limit and state completeness."""
    edges: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    size = kept = 0
    for source, found in zip(sources, groups, strict=True):
        size += compact_json_bytes([found, source.gaps])
        if size > MAX_AUTO_BYTES:
            if not kept:
                raise CapabilityError(
                    f"The dependencies of one record exceed the {MAX_AUTO_BYTES}-byte result limit.",
                    "PAGE_TOO_LARGE",
                )
            following = read.offset + kept
            read.truncation["updates"] = {
                "reason": "size_limit",
                "next_offset": following,
            }
            read.warn(
                f"updates: size limit reached; call again with offset {following}."
            )
            break
        edges.extend(found)
        gaps.extend(source.gaps)
        kept += 1
    inconclusive = any(
        edge.get("reason", "not_visible") != "not_visible" for edge in edges
    )
    if index.reasons:
        read.warn(
            "set_index: incomplete; an edge that is not in_set can still point into the set."
        )
    if gaps:
        read.warn(
            "edges: some dependencies could not be read; data.gaps names the sources."
        )
    if inconclusive:
        read.warn("edges: some lookups were inconclusive; see reason on the edge.")
    statuses = [source.status for source in sources[:kept]]
    return {
        "evidence": {
            "instance": "source",
            "target_checked": False,
            "script_detection": "literal_new_only",
        },
        "complete": not (
            read.offset or read.truncation or index.reasons or gaps or inconclusive
        ),
        "set_index": index.summary(),
        "updates": {
            key: statuses.count(key) for key in ("analyzed", "deleted", "unreadable")
        },
        "edges": edges,
        "gaps": gaps,
    }


def _set_query(relation: str, sys_id: str) -> str:
    return ServiceNowQuery().equals(relation, sys_id).order_by("sys_id").build()


async def read_related(
    read: Reader,
    clients: ServiceNowClientProvider,
    table: str,
    columns: tuple[str, ...],
    relation: str,
    sys_id: str,
) -> tuple[list[dict[str, Any]], str | None]:
    """Read every visible row linked to a set; the reason tells why rows can be missing."""
    query = _set_query(relation, sys_id)
    width = read.settings.max_row_limit
    enforce_query_safety(table, query, width, read.settings)
    listing = (
        await run_auto_list(
            table,
            query,
            ListRequest(
                projection=Projection(fields=["sys_id", *columns, relation]),
                limit=width,
                order_by="",
            ),
            0,
            AutoPagination(mode="auto", page_size=width, max_records=_MAX_INDEX_ROWS),
            False,
            clients,
            [],
        )
    ).to_payload()
    complete = listing["pagination"].get("complete")
    return listing["data"], None if complete else listing["truncation"]["reason"]


async def read_index(
    read: Reader, clients: ServiceNowClientProvider, sys_id: str, relation: str
) -> SetIndex:
    await read.verify(_UPDATES, (*_COLUMNS, relation, "payload"))
    rows, shortfall = await read_related(
        read, clients, _UPDATES, _COLUMNS, relation, sys_id
    )
    index = SetIndex()
    if shortfall:
        index.reasons.add(shortfall)
    for row in rows:
        update_id, name = ref(row.get("sys_id")), text(row.get("name"))
        if not update_id or not name or ref(row.get(relation)) != sys_id:
            index.reasons.add("hidden_update_identity")
            continue
        match = OBJECT_NAME.fullmatch(name)
        if match is None:
            index.unmapped += 1
            index.reasons.add("unmapped_update_name")
            continue
        table, record_id = match.groups()
        tables = index.actions.setdefault(record_id, {})
        tables.setdefault(table, []).append(text(row.get("action")) or "")
        index.updates[table, record_id].append(update_id)
        if table == _INCLUDE:
            index.includes[update_id] = record_id
    return index


async def _source(
    read: Reader, index: SetIndex, row: dict[str, Any], sys_id: str, relation: str
) -> _Source:
    update_id, name = ref(row.get("sys_id")), text(row.get("name"))
    unidentified = _Source({"customer_update": update_id} if update_id else {})
    if not update_id or not name or ref(row.get(relation)) != sys_id:
        unidentified.gap("hidden_update_identity")
        return unidentified
    match = OBJECT_NAME.fullmatch(name)
    if match is None:
        unidentified.gap("unmapped_update_name")
        return unidentified
    table, record_id = match.groups()
    source = _Source({"table": table, "sys_id": record_id})
    captured = index.actions.get(record_id, {}).get(table, ())
    if len(captured) > 1:
        source.gap("duplicate_updates")
    elif not captured and not index.reasons:
        index.reasons.add("changed_during_read")
    if text(row.get("action")) == "DELETE":
        # A deleted record has no outgoing dependencies to transport.
        source.status = "deleted"
        return source
    try:
        check_table_access(table)
    except PolicyError:
        source.gap("policy_blocked")
        return source
    record = _parse(row, table, record_id)
    if record is None:
        source.gap("unreadable_payload")
        return source
    try:
        definitions = await read.dictionary.get_all_fields(table)
    except READ_ERRORS:
        definitions = []
    if not definitions:
        source.gap("dictionary_unavailable")
        return source
    source.status = "analyzed"
    _extract(source, record, definitions)
    return source


def _parse(row: dict[str, Any], table: str, record_id: str) -> SerializedRecord | None:
    action, payload = text(row.get("action")), text(row.get("payload"))
    if not payload or (action not in WRITE_ACTIONS and action != "DELETE"):
        return None
    return parse_record(payload, table, record_id, action)


def _extract(
    source: _Source, record: SerializedRecord, definitions: list[DictionaryField]
) -> None:
    """Collect references and class names; every unusable field becomes a gap."""
    values = mask_record(source.origin["table"], record.fields)
    source.scope = _scope(values.get("sys_scope"))
    unreadable: list[str] = []
    foreign: list[str] = []
    dynamic: list[str] = []
    relevant: set[str] = set()
    for item in definitions:
        name = item.name
        is_reference = item.internal_type in _REFERENCE_TYPES
        if name in _SYSTEM_FIELDS or not (is_reference or classify_script_field(item)):
            continue
        relevant.add(name)
        value = values.get(name)
        # A column without serialized text is unknown, not empty.
        if value is None or value == MASK_VALUE:
            unreadable.append(name)
        elif is_reference:
            target = _target(item)
            parts = value.split(",") if item.internal_type == "glide_list" else [value]
            for part in dict.fromkeys(part.strip() for part in parts):
                if SYS_ID.fullmatch(part):
                    source.references.append((name, target, part))
                elif part and name not in foreign:
                    foreign.append(name)
        else:
            source.names.extend((name, key) for key in external_class_candidates(value))
            if has_dynamic_reference(value):
                dynamic.append(name)
    known = {item.name for item in definitions} | _SYSTEM_FIELDS
    for code, fields in (
        ("unreadable_fields", unreadable),
        (
            "unknown_fields",
            [*record.fields.keys() - known, *set(record.structured) - known],
        ),
        ("non_sys_id_reference", foreign),
        ("dynamic_reference", dynamic),
    ):
        if fields:
            source.gap(code, fields=sorted(fields))
    if record.related:
        source.gap("related_records_excluded", count=record.related)


def _scope(value: Any) -> str | None:
    return _GLOBAL if value == _GLOBAL else ref(value)


def _target(item: DictionaryField) -> str | None:
    target = text(item.metadata.get("reference"))
    if target is None:
        return None
    try:
        validate_identifier(target)
    except ValueError:
        return None
    return None if "." in target else target


async def _member(
    read: Reader, index: SetIndex, target: str | None, sys_id: str
) -> tuple[str, str] | None:
    """Return the captured table and state of a referenced record, if listed."""
    tables = index.actions.get(sys_id)
    if tables is None:
        return None
    matches = []
    for table in tables:
        state = index.state(table, sys_id)
        assert state is not None
        if target in (None, table):
            matches.append((table, state))
            continue
        # The reference can name a base table while the update names its subclass.
        try:
            chain = await read.dictionary.get_inheritance(table)
        except READ_ERRORS:
            matches.append((table, "ambiguous"))
            continue
        if target in chain.tables:
            matches.append((table, state))
        elif not chain.complete:
            matches.append((table, "ambiguous"))
    if not matches:
        return None
    return matches[0] if len(matches) == 1 else (target or matches[0][0], "ambiguous")


async def _visible(
    read: Reader, index: SetIndex, sources: list[_Source]
) -> dict[tuple[str, str], str | None]:
    """Look up referenced records outside the set; None means visible, else a reason."""
    wanted: dict[str, dict[str, None]] = defaultdict(dict)
    for source in sources:
        for _, target, sys_id in source.references:
            if target and await _member(read, index, target, sys_id) is None:
                wanted[target][sys_id] = None
    found: dict[tuple[str, str], str | None] = {}
    for table, ids in wanted.items():
        reason: str = "not_visible"
        visible: set[str | None] = set()
        try:
            rows, _ = await read.by_ids(table, "sys_id", list(ids), ["sys_id"])
            visible = {ref(row.get("sys_id")) for row in rows}
        except PolicyError:
            reason = "policy_blocked"
        except READ_ERRORS:
            reason = "lookup_failed"
        for sys_id in ids:
            found[table, sys_id] = None if sys_id in visible else reason
    return found


async def _reference(
    read: Reader,
    index: SetIndex,
    found: dict[tuple[str, str], str | None],
    source: _Source,
    name: str,
    target: str | None,
    sys_id: str,
) -> dict[str, Any]:
    reason = None
    member = await _member(read, index, target, sys_id)
    if member is not None:
        target, resolution = member
        if resolution == "ambiguous":
            reason = "conflicting_updates"
    elif target is None:
        resolution, reason = "unresolved", "target_table_unknown"
    else:
        reason = found[target, sys_id]
        resolution = "unresolved" if reason else "visible_on_source"
    to = {"sys_id": sys_id} if target is None else {"table": target, "sys_id": sys_id}
    return _edge(source, to, name, "reference", resolution, reason)


def _edge(
    source: _Source,
    to: dict[str, Any],
    name: str,
    kind: str,
    resolution: str,
    reason: str | None,
) -> dict[str, Any]:
    edge = {
        "from": source.origin,
        "to": to,
        "field": name,
        "kind": kind,
        "resolution": resolution,
    }
    if reason:
        edge["reason"] = reason
    return edge


def _bare(name: str) -> str | None:
    """Accept `Name` and `global.Name`; other qualifiers have no verified scope."""
    prefix, _, last = name.rpartition(".")
    return last if prefix in ("", _GLOBAL) else None


async def _captured_includes(
    read: Reader,
    index: SetIndex,
    includes: _Includes,
    page: list[dict[str, Any]],
    relation: str,
    sys_id: str,
) -> None:
    """Read the names of all Script Includes in the set, including deleted ones."""
    held = {ref(row.get("sys_id")): row for row in page}
    pending = [update_id for update_id in index.includes if update_id not in held]
    if len(pending) > MAX_IDS:
        pending = pending[:MAX_IDS]
        index.reasons.add("script_include_limit")
    _capture(index, includes, held.values(), relation, sys_id)
    fields = ["sys_id", *_COLUMNS, relation, "payload"]
    # Release each batch of payloads before the next one is read.
    for batch in id_batches(pending, read.settings):
        try:
            rows, _ = await read.by_ids(_UPDATES, "sys_id", batch, fields)
        except READ_ERRORS:
            break
        _capture(index, includes, rows, relation, sys_id)
    captured = {key for ids in includes.captured.values() for key in ids}
    if not captured.issuperset(index.includes.values()):
        index.reasons.add("unreadable_script_include")


def _capture(
    index: SetIndex,
    includes: _Includes,
    rows: Iterable[dict[str, Any]],
    relation: str,
    sys_id: str,
) -> None:
    for row in rows:
        record_id = index.includes.get(ref(row.get("sys_id")) or "")
        if (
            record_id is None
            or text(row.get("name")) != f"{_INCLUDE}_{record_id}"
            or ref(row.get(relation)) != sys_id
        ):
            continue
        record = _parse(row, _INCLUDE, record_id)
        state = index.state(_INCLUDE, record_id)
        if record is None or state is None:
            continue
        name, scope = record.fields.get("name"), _scope(record.fields.get("sys_scope"))
        if name and scope:
            includes.captured[name, scope][record_id] = state


async def _live_includes(
    read: Reader, index: SetIndex, includes: _Includes, names: list[str]
) -> None:
    try:
        await read.verify(_INCLUDE, ("name", "sys_scope"))
        rows, complete = await read.by_ids(
            _INCLUDE, "name", names, ["sys_id", "name", "sys_scope"]
        )
    except PolicyError:
        includes.failure = "policy_blocked"
        return
    except CapabilityError:
        includes.failure = "schema_unverified"
        return
    except READ_ERRORS:
        includes.failure = "lookup_failed"
        return
    captured = {key for ids in includes.captured.values() for key in ids}
    for row in rows:
        sys_id, name = ref(row.get("sys_id")), text(row.get("name"))
        scope = _scope(text(row.get("sys_scope")))
        if not sys_id or not name or not scope:
            complete = False
        elif sys_id not in captured:
            includes.live[name, scope][sys_id] = (
                index.state(_INCLUDE, sys_id) or "visible_on_source"
            )
    if not complete:
        includes.failure = "lookup_incomplete"


def _script(
    index: SetIndex, includes: _Includes, source: _Source, name: str, raw: str
) -> dict[str, Any]:
    """Match one class name within the source scope, or explicitly in global."""
    to: dict[str, Any] = {"table": _INCLUDE, "name": raw}
    bare = _bare(raw)
    scope = source.scope if bare == raw else _GLOBAL
    resolution, reason = "unresolved", None
    if bare is None:
        reason = "unsupported_qualifier"
    elif scope is None:
        reason = "scope_unknown"
    else:
        to.update(name=bare, scope=scope)
        key = (bare, scope)
        matches = {**includes.captured.get(key, {}), **includes.live.get(key, {})}
        # A deleted namesake is not a second candidate for a surviving record.
        active = {k: v for k, v in matches.items() if v != "deleted_in_set"} or matches
        if len(active) > 1:
            resolution = "ambiguous"
            to["candidates"] = sorted(active)
        elif active:
            ((to["sys_id"], resolution),) = active.items()
            if resolution == "ambiguous":
                reason = "conflicting_updates"
            elif includes.failure:
                # One visible match does not establish that the name is unique.
                resolution, reason = "unresolved", includes.failure
        else:
            reason = includes.failure or "not_visible"
    return _edge(source, to, name, "script_candidate", resolution, reason)
