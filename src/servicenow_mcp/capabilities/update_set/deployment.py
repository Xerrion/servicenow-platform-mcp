"""Reconcile a deployed release: imported sets, expected objects and target records."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import pairwise
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal

from pydantic import BaseModel, ConfigDict

from servicenow_mcp.capabilities._table_read import READ_ERRORS, ref, text
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.records._query_by_ids import BATCH_SIZE, id_batches
from servicenow_mcp.capabilities.records.comparison import ExpectedFingerprint
from servicenow_mcp.capabilities.update_set.comparison import (
    compare_deployed,
    script_names,
)
from servicenow_mcp.capabilities.update_set.dependencies import (
    SetIndex,
    read_index,
    read_related,
    row_edges,
)
from servicenow_mcp.capabilities.update_set.xml import parse_record
from servicenow_mcp.errors import PolicyError
from servicenow_mcp.policy import check_table_access, mask_record
from servicenow_mcp.validation import validate_identifier, validate_sys_id

if TYPE_CHECKING:
    from servicenow_mcp.capabilities._table_read import Reader
    from servicenow_mcp.platform.client import ServiceNowClientProvider
    from servicenow_mcp.platform.metadata._dictionary_models import DictionaryField

_REMOTE: Final[str] = "sys_remote_update_set"
_UPDATES: Final[str] = "sys_update_xml"
_PROBLEMS: Final[str] = "sys_update_preview_problem"
_LINK: Final[str] = "remote_update_set"
_NOT_COMMITTED: Final[frozenset[str]] = frozenset(
    {"loading", "loaded", "previewing", "previewed", "partial", "backedout"}
)
_SKIPPED: Final[frozenset[str]] = frozenset({"skipped", "skip_collision"})
_DATE_TIME: Final[re.Pattern[str]] = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}"
)
_CAPTURED: Final[dict[str, str]] = {
    "in_set": "write",
    "deleted_in_set": "delete",
    "ambiguous": "ambiguous",
}
_MAX_LISTED: Final[int] = 200
MAX_SETS: Final[int] = 50
MAX_OBJECTS: Final[int] = 500

type Verdict = Literal["verified", "mismatch", "unverified"]


class ExpectedDeletion(BaseModel):
    """A record that the release deletes."""

    model_config: ClassVar[ConfigDict] = ConfigDict(
        frozen=True, extra="forbid", hide_input_in_errors=True
    )

    table: str
    sys_id: str
    action: Literal["DELETE"]


type ExpectedObject = ExpectedFingerprint | ExpectedDeletion


@dataclass(slots=True)
class _Findings:
    """Established differences and evidence gaps, as stable codes."""

    mismatch: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)

    def public(self) -> dict[str, Any]:
        value: dict[str, Any] = {"status": _verdict(self.mismatch, self.gaps)}
        if reasons := [*self.mismatch, *self.gaps]:
            value["reasons"] = reasons
        return value


@dataclass(slots=True)
class _Set:
    sys_id: str
    row: dict[str, Any]
    findings: _Findings
    index: SetIndex | None = None
    # All updates that can name a record by table and sys_id were visible.
    named_complete: bool = False


@dataclass(frozen=True, slots=True)
class _Final:
    """The last capture of one record in the caller's set order."""

    position: int
    state: str
    updates: list[str]
    # False if this set or a later one can hold a capture that was not visible.
    certain: bool


def _verdict(mismatch: object, gaps: object) -> Verdict:
    if mismatch:
        return "mismatch"
    return "unverified" if gaps else "verified"


def validate_release(
    remote_ids: list[str] | None, expected: list[ExpectedObject] | None
) -> tuple[list[str], list[ExpectedObject]]:
    """Check every id and the unique object list before any platform request."""
    given = {"remote_ids": remote_ids, "expected": expected}
    missing = [name for name, value in given.items() if not value]
    if not remote_ids or not expected:
        raise CapabilityError(
            f"Missing required arguments: {', '.join(missing)}.",
            missing_arguments=missing,
        )
    if len(remote_ids) > MAX_SETS or len(expected) > MAX_OBJECTS:
        raise CapabilityError(
            f"Supply at most {MAX_SETS} remote_ids and {MAX_OBJECTS} expected objects."
        )
    for sys_id in remote_ids:
        validate_sys_id(sys_id)
    if len(set(remote_ids)) != len(remote_ids):
        raise CapabilityError("remote_ids must not repeat an id.")
    for item in expected:
        validate_identifier(item.table)
        if "." in item.table:
            raise CapabilityError("Provide a direct table name.")
        validate_sys_id(item.sys_id)
        check_table_access(item.table)
        if isinstance(item, ExpectedFingerprint) and not item.fields:
            raise CapabilityError(
                "Each expected object needs at least one field, or action DELETE."
            )
    if len({(item.table, item.sys_id) for item in expected}) != len(expected):
        raise CapabilityError("expected must not repeat a table and sys_id pair.")
    return remote_ids, expected


async def verify_deployment(
    read: Reader,
    clients: ServiceNowClientProvider,
    remote_ids: list[str],
    expected: list[ExpectedObject],
) -> dict[str, Any]:
    """Compare validated expectations with the last captures and the live records."""
    sets = await _roots(read, remote_ids)
    items = [await _inspect_set(read, clients, entry) for entry in sets]
    order = _order(sets)
    if order == "unverified":
        read.warn("order_status: commit_date does not prove the commit order.")
    release = _Release(read, sets, _finals(sets), expected)
    await release.run()
    objects = [release.results[key] for key in release.expected]
    extras = release.unexpected()
    dependencies = release.dependencies()
    statuses = {
        order,
        dependencies["status"],
        *(item["status"] for item in (*items, *objects, *extras)),
    }
    return {
        "verdict": _verdict("mismatch" in statuses, "unverified" in statuses),
        "order_status": order,
        "sets": items,
        # The input bounds the expected objects, so every one is always listed.
        "objects": [*objects, *_listed(read, "objects", extras)],
        "dependencies": dependencies,
    }


def _listed(
    read: Reader, section: str, values: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Bound a list after its status is known."""
    omitted = len(values) - _MAX_LISTED
    if omitted > 0:
        read.truncation[section] = {"reason": "item_limit", "omitted": omitted}
        read.warn(f"{section}: {omitted} entries are not listed.")
    return values[:_MAX_LISTED]


async def _roots(read: Reader, remote_ids: list[str]) -> list[_Set]:
    await read.verify(_REMOTE, ("name", "state"))
    fields = ["sys_id", "name", "state"]
    if "commit_date" in await read.known(_REMOTE):
        fields.append("commit_date")
    rows, _ = await read.by_ids(_REMOTE, "sys_id", remote_ids, fields)
    found = {ref(row.get("sys_id")): row for row in rows}
    hidden = [sys_id for sys_id in remote_ids if sys_id not in found]
    if hidden:
        raise CapabilityError(
            "Some remote_ids have no visible imported update set.",
            "NOT_FOUND",
            outcome={"remote_ids": [*hidden]},
        )
    return [
        _Set(
            sys_id,
            mask_record(
                _REMOTE, {k: found[sys_id][k] for k in fields if k in found[sys_id]}
            ),
            _Findings(),
        )
        for sys_id in remote_ids
    ]


def _commit_date(entry: _Set) -> str | None:
    value = text(entry.row.get("commit_date"))
    return value if value and _DATE_TIME.fullmatch(value) else None


def _order(sets: list[_Set]) -> Verdict:
    """Only strictly increasing commit dates prove the caller's order."""
    dates = [date for entry in sets if (date := _commit_date(entry))]
    pairs = list(pairwise(dates))
    return _verdict(
        any(before > after for before, after in pairs),
        len(dates) < len(sets) or any(before == after for before, after in pairs),
    )


async def _inspect_set(
    read: Reader, clients: ServiceNowClientProvider, entry: _Set
) -> dict[str, Any]:
    findings = entry.findings
    state = text(entry.row.get("state"))
    if state in _NOT_COMMITTED:
        findings.mismatch.append("not_committed")
    elif state != "committed":
        findings.gaps.append("state_unconfirmed")
    if _commit_date(entry) is None:
        findings.gaps.append("commit_date_unavailable")
    data = dict(entry.row)
    try:
        index = await read_index(read, clients, entry.sys_id, _LINK)
    except READ_ERRORS:
        findings.gaps.append("updates_unreadable")
    else:
        entry.index = index
        findings.gaps.extend(sorted(index.reasons))
        entry.named_complete = index.reasons <= {"unmapped_update_name"}
        data["updates"] = {
            "complete": not index.reasons,
            "mapped": sum(len(ids) for ids in index.updates.values()),
            "unmapped": index.unmapped,
        }
    if entry.index is None or entry.index.reasons:
        read.warn(f"sets: some {_UPDATES}.{_LINK} rows could not be read or mapped.")
    data["problems"] = await _problems(read, clients, entry.sys_id, findings)
    return data | findings.public()


async def _problems(
    read: Reader, clients: ServiceNowClientProvider, sys_id: str, findings: _Findings
) -> dict[str, Any]:
    """Count preview problems by stored status; `unresolved` stands for an empty status."""
    rows: list[dict[str, Any]] = []
    try:
        await read.verify(_PROBLEMS, ("status", _LINK))
        rows, shortfall = await read_related(
            read, clients, _PROBLEMS, ("status",), _LINK, sys_id
        )
        if not rows and shortfall == "coverage_unknown":
            shortfall = await _confirm_empty(read, sys_id)
    except READ_ERRORS:
        shortfall = "unreadable"
    statuses: Counter[str] = Counter()
    for row in rows:
        if not ref(row.get("sys_id")) or ref(row.get(_LINK)) != sys_id:
            shortfall = "hidden_identity"
        elif "status" not in row:
            statuses["hidden"] += 1
        else:
            statuses[text(row["status"]) or "unresolved"] += 1
    if shortfall:
        findings.gaps.append("problems_incomplete")
        read.warn(f"sets: {_PROBLEMS}.{_LINK} rows could not be read completely.")
    if statuses["unresolved"]:
        findings.gaps.append("unresolved_problems")
    # A skipped update was not committed, whatever the state of its set says.
    if not _SKIPPED.isdisjoint(statuses):
        findings.gaps.append("skipped_updates")
    if statuses.keys() - _SKIPPED - {"ignored", "unresolved"}:
        findings.gaps.append("problem_status_unknown")
    return {"complete": not shortfall, "statuses": dict(statuses)}


async def _confirm_empty(read: Reader, sys_id: str) -> str | None:
    """The row query cannot tell a zero count from a missing one; the Stats API can."""
    response = await read.client.aggregate(_PROBLEMS, f"{_LINK}={sys_id}")
    stats = response.get("stats") if isinstance(response, dict) else None
    count = stats.get("count") if isinstance(stats, dict) else None
    return None if count in ("0", 0) else "hidden_rows"


def _finals(sets: list[_Set]) -> dict[tuple[str, str], _Final]:
    uncertain = max(
        (n for n, entry in enumerate(sets) if not entry.named_complete), default=-1
    )
    finals: dict[tuple[str, str], _Final] = {}
    for position, entry in enumerate(sets):
        if entry.index is None:
            continue
        for key, updates in entry.index.updates.items():
            state = entry.index.state(*key)
            assert state is not None
            finals[key] = _Final(
                position,
                state if len(updates) == 1 else "ambiguous",
                updates,
                position > uncertain,
            )
    return finals


class _Release:
    """Read each final capture once; older captures of the same record are superseded."""

    def __init__(
        self,
        read: Reader,
        sets: list[_Set],
        finals: dict[tuple[str, str], _Final],
        expected: list[ExpectedObject],
    ) -> None:
        self.read = read
        self.sets = sets
        self.finals = finals
        self.expected = {(item.table, item.sys_id): item for item in expected}
        self.results: dict[tuple[str, str], dict[str, Any]] = {}
        self.captured: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for table, sys_id in finals:
            self.captured[sys_id].append((table, sys_id))
        self.resolved: Counter[str] = Counter()
        self.unresolved: list[dict[str, Any]] = []
        self.gaps: list[dict[str, Any]] = []

    async def run(self) -> None:
        owners: dict[int, dict[str, tuple[str, str]]] = defaultdict(dict)
        for key, final in self.finals.items():
            owners[final.position].update(dict.fromkeys(final.updates, key))
        for position, keys in owners.items():
            for batch in id_batches([*keys], self.read.settings):
                rows = await self._payloads(position, batch, keys)
                await self._check(
                    {
                        key: rows.get(update_id)
                        for update_id in batch
                        if (key := keys[update_id]) in self.expected
                    }
                )
        rest = [key for key in self.expected if key not in self.results]
        size = min(BATCH_SIZE, self.read.settings.max_row_limit)
        for start in range(0, len(rest), size):
            await self._check(dict.fromkeys(rest[start : start + size]))

    async def _payloads(
        self, position: int, batch: list[str], keys: dict[str, tuple[str, str]]
    ) -> dict[str, dict[str, Any]]:
        """Return confirmed rows by id, after collecting their direct edges."""
        entry = self.sets[position]
        assert entry.index is not None
        columns = ["sys_id", "name", "action", _LINK, "payload"]
        try:
            found, _ = await self.read.by_ids(_UPDATES, "sys_id", batch, columns)
        except READ_ERRORS:
            found = []
        rows = {}
        for row in found:
            update_id = ref(row.get("sys_id"))
            if (
                update_id in batch
                and text(row.get("name")) == "_".join(keys[update_id])
                and ref(row.get(_LINK)) == entry.sys_id
            ):
                rows[update_id] = row
        if len(rows) < len(batch):
            self.gaps.append(
                {
                    "code": "unreadable_updates",
                    _LINK: entry.sys_id,
                    "count": len(batch) - len(rows),
                }
            )
        sources, groups = await row_edges(
            self.read,
            entry.index,
            [*rows.values()],
            entry.sys_id,
            _LINK,
            captured_names=False,
        )
        for source in sources:
            self.gaps.extend(source.gaps)
        for group in groups:
            for edge in group:
                self._resolve(edge)
        return rows

    def _resolve(self, edge: dict[str, Any]) -> None:
        """Restate one edge for the whole release on this target."""
        resolution = edge["resolution"]
        if resolution != "ambiguous" and (
            keys := self.captured.get(edge["to"].get("sys_id", ""))
        ):
            states = {self.finals[key].state for key in keys}
            resolution = {
                ("in_set",): "in_release",
                ("deleted_in_set",): "deleted_in_release",
            }.get(tuple(states), "ambiguous")
        elif resolution == "visible_on_source":
            resolution = "visible_on_target"
        if resolution in ("in_release", "visible_on_target"):
            self.resolved[resolution] += 1
        else:
            self.unresolved.append({**edge, "resolution": resolution})

    async def _check(
        self, captures: dict[tuple[str, str], dict[str, Any] | None]
    ) -> None:
        """Compare one bounded batch of expected objects with the target."""
        tables: dict[str, list[ExpectedObject]] = defaultdict(list)
        for key in captures:
            if key not in self.results:
                tables[key[0]].append(self.expected[key])
        for table, items in tables.items():
            definitions, live, failure = await self._live(table, items)
            for item in items:
                key = (table, item.sys_id)
                self.results[key] = self._object(
                    item, captures[key], live.get(item.sys_id), definitions, failure
                )

    async def _live(
        self, table: str, items: list[ExpectedObject]
    ) -> tuple[list[DictionaryField], dict[str, dict[str, Any]], str | None]:
        """Read the selected and script fields of the target records in one query."""
        definitions: list[DictionaryField] = []
        projection = {"sys_id": None}
        writes = [item for item in items if isinstance(item, ExpectedFingerprint)]
        if writes:
            try:
                definitions = await self.read.dictionary.get_all_fields(table)
            except READ_ERRORS:
                definitions = []
            if not definitions:
                return [], {}, "dictionary_unavailable"
            known = {item.name for item in definitions}
            names = [name for item in writes for name in item.fields if name in known]
            projection |= dict.fromkeys([*names, *script_names(definitions)])
        try:
            rows, _ = await self.read.by_ids(
                table, "sys_id", [item.sys_id for item in items], [*projection]
            )
        except PolicyError:
            return definitions, {}, "policy_blocked"
        except READ_ERRORS:
            return definitions, {}, "lookup_failed"
        live = {sys_id: row for row in rows if (sys_id := ref(row.get("sys_id")))}
        return definitions, live, None

    def _object(
        self,
        item: ExpectedObject,
        row: dict[str, Any] | None,
        live: dict[str, Any] | None,
        definitions: list[DictionaryField],
        failure: str | None,
    ) -> dict[str, Any]:
        findings = _Findings()
        data: dict[str, Any] = {"table": item.table, "sys_id": item.sys_id}
        final = self.finals.get((item.table, item.sys_id))
        deletion = isinstance(item, ExpectedDeletion)
        captured: dict[str, str] | None = None
        # A difference from a capture is established only for the last capture.
        differs = findings.gaps
        if final is None:
            self._missing(item, findings)
        else:
            data[_LINK] = self.sets[final.position].sys_id
            if final.certain:
                differs = findings.mismatch
            else:
                findings.gaps.append("last_capture_uncertain")
            if final.state == "ambiguous":
                findings.gaps.append("ambiguous_updates")
            elif deletion != (final.state == "deleted_in_set"):
                differs.append("action_differs")
            else:
                captured = _captured(item, row)
                if captured is None:
                    findings.gaps.append("unreadable_payload")
        if failure:
            findings.gaps.append(failure)
        elif deletion:
            if live is not None:
                findings.mismatch.append("still_visible")
            else:
                # A hidden record looks the same as a deleted one.
                findings.gaps.append("absence_unproven")
        elif live is None:
            findings.gaps.append("not_visible")
        if isinstance(item, ExpectedFingerprint) and definitions:
            payload = text(row.get("payload")) if row else None
            fields = compare_deployed(
                item.table,
                captured,
                live,
                item,
                definitions,
                carriage_returns="\r" in (payload or ""),
            )
            for code in fields:
                if code == "live_differs":
                    findings.mismatch.append(code)
                elif code == "fields_unverified":
                    findings.gaps.append(code)
                else:
                    differs.append(code)
            if fields:
                data["fields"] = fields
        return data | findings.public()

    def _missing(self, item: ExpectedObject, findings: _Findings) -> None:
        if self.captured.get(item.sys_id):
            # The set can name the record by its class, not by the expected table.
            findings.gaps.append("captured_under_other_table")
        elif all(entry.index and not entry.index.reasons for entry in self.sets):
            findings.mismatch.append("missing_from_sets")
        else:
            findings.gaps.append("not_observed_in_sets")

    def unexpected(self) -> list[dict[str, Any]]:
        """Return the last capture of every record that the caller did not list."""
        known = {item.sys_id for item in self.expected.values()}
        return [
            {
                "table": table,
                "sys_id": sys_id,
                _LINK: self.sets[final.position].sys_id,
                "captured": _CAPTURED[final.state],
                "status": "mismatch",
                "reasons": ["not_expected"],
            }
            for (table, sys_id), final in self.finals.items()
            if sys_id not in known
        ]

    def dependencies(self) -> dict[str, Any]:
        gaps = list(self.gaps)
        for entry in self.sets:
            reasons = {"updates_unreadable"} if not entry.index else entry.index.reasons
            gaps.extend({"code": code, _LINK: entry.sys_id} for code in sorted(reasons))
        if gaps or self.unresolved:
            self.read.warn(
                "dependencies: some direct relations could not be confirmed."
            )
        return {
            "status": _verdict(None, gaps or self.unresolved),
            "resolved": dict(self.resolved),
            "unresolved": _listed(
                self.read, "dependencies.unresolved", self.unresolved
            ),
            "gaps": _listed(self.read, "dependencies.gaps", gaps),
        }


def _captured(
    item: ExpectedObject, row: dict[str, Any] | None
) -> dict[str, str] | None:
    action, payload = (
        (text(row.get("action")), text(row.get("payload"))) if row else (None, None)
    )
    if not action or not payload:
        return None
    record = parse_record(payload, item.table, item.sys_id, action)
    return record.fields if record else None
