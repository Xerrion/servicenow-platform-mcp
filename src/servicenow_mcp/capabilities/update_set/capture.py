"""Check newly observed local Customer Updates without repeating a record change."""

import re
from heapq import nlargest
from typing import TYPE_CHECKING, Any

import httpx2

from servicenow_mcp.capabilities.changes.models import CaptureRevision, RecordCommand
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.update_set.comparison import compare_saved
from servicenow_mcp.capabilities.update_set.update_set import _identifier, _Read
from servicenow_mcp.capabilities.update_set.xml import parse_update, payload_digest
from servicenow_mcp.errors import ServiceNowMCPError
from servicenow_mcp.query_builder import ServiceNowQuery

if TYPE_CHECKING:
    from servicenow_mcp.config import Settings
    from servicenow_mcp.platform.client import ServiceNowClient
    from servicenow_mcp.platform.metadata._dictionary import (
        DictionaryField,
        DictionaryRegistry,
    )

_TABLE = "sys_update_xml"
_REVISION_FIELDS = ("sys_id", "name", "sys_mod_count", "update_set", "sys_updated_on")
_PAYLOAD_FIELDS = (*_REVISION_FIELDS, "action", "payload")
# Bound work on records with long histories. Unread revisions cannot verify reuse.
_MAX_BASELINE_READS = 8


def _revision(row: dict[str, Any], name: str) -> CaptureRevision | None:
    update_id = _identifier(row.get("sys_id"))
    set_id = _identifier(row.get("update_set"))
    count = str(row.get("sys_mod_count"))
    updated = row.get("sys_updated_on")
    if (
        row.get("name") != name
        or not update_id
        or not set_id
        or not re.fullmatch(r"[0-9]{1,20}", count)
        or not isinstance(updated, str)
        or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}", updated
        )
    ):
        return None
    return CaptureRevision(
        sys_id=update_id, update_set=set_id, sys_mod_count=count, sys_updated_on=updated
    )


async def _revisions(read: _Read, name: str) -> tuple[CaptureRevision, ...] | None:
    query = ServiceNowQuery().equals("name", name).is_not_empty("update_set")
    rows, count = await read._query(_TABLE, _REVISION_FIELDS, query, read.limit, 0)
    if count != len(rows) or len(rows) > read.limit:
        return None
    observed = {}
    for row in rows:
        revision = _revision(row, name)
        if revision is None or revision.sys_id in observed:
            return None
        observed[revision.sys_id] = revision
    return tuple(observed.values())


async def snapshot(
    command: RecordCommand,
    client: ServiceNowClient,
    dictionary: DictionaryRegistry,
    settings: Settings,
) -> tuple[CaptureRevision, ...] | None:
    """An incomplete baseline is not an empty baseline."""
    if command.action == "create":
        return ()
    read = _Read(client, dictionary, settings, settings.max_row_limit, 0)
    try:
        return await _revisions(read, f"{command.table}_{command.sys_id}")
    except CapabilityError:
        raise
    except ServiceNowMCPError, httpx2.HTTPError, TimeoutError:
        return None


async def _payload(
    client: ServiceNowClient, revision: CaptureRevision, name: str
) -> tuple[str, str] | None:
    row = await client.get_record(_TABLE, revision.sys_id, fields=list(_PAYLOAD_FIELDS))
    if not isinstance(row, dict) or _revision(row, name) != revision:
        return None
    action, payload = row.get("action"), row.get("payload")
    if not isinstance(action, str) or not isinstance(payload, str):
        return None
    return action, payload


async def baseline_digests(
    command: RecordCommand,
    before: tuple[CaptureRevision, ...],
    client: ServiceNowClient,
    dictionary: DictionaryRegistry,
    settings: Settings,
) -> dict[str, bytes]:
    """Bind reusable IDs to their actual content before the one write."""
    assert command.sys_id is not None
    name = f"{command.table}_{command.sys_id}"
    read = _Read(client, dictionary, settings, settings.max_row_limit, 0)
    digests = {}
    try:
        await read.schema(_TABLE, _PAYLOAD_FIELDS)
        # Prefer the requested set, then recent revisions. Read one payload at a
        # time and keep only its digest during this apply, never in the token.
        candidates = nlargest(
            _MAX_BASELINE_READS,
            before,
            key=lambda rev: (
                rev.update_set == command.expected_update_set,
                rev.sys_updated_on,
            ),
        )
        for revision in candidates:
            evidence = await _payload(client, revision, name)
            if evidence is None:
                continue
            action, payload = evidence
            if parse_update(payload, command.table, command.sys_id, action) is None:
                continue
            digest = payload_digest(payload)
            if digest is not None:
                digests[revision.sys_id] = digest
    except ServiceNowMCPError, httpx2.HTTPError, TimeoutError, ValueError:
        # No positive claim for an ID without a reliable pre-write payload.
        return digests
    return digests


async def verify(
    command: RecordCommand,
    record_id: str,
    before: tuple[CaptureRevision, ...] | None,
    digests: dict[str, bytes],
    saved: dict[str, Any] | None,
    fields: list[str],
    metadata: list[DictionaryField],
    client: ServiceNowClient,
    dictionary: DictionaryRegistry,
    settings: Settings,
) -> dict[str, Any]:
    """Use the write's single readback; never read or write the target again."""
    outcome: dict[str, Any] = {
        "capture_status": "unverified",
        "table": command.table,
        "record_id": record_id,
        "expected_update_set": command.expected_update_set,
    }
    if (
        before is None
        or not isinstance(record_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", record_id)
    ):
        return outcome
    read = _Read(client, dictionary, settings, settings.max_row_limit, 0)
    name = f"{command.table}_{record_id}"
    try:
        after = await _revisions(read, name)
        if after is None:
            return outcome
        prior = {revision.sys_id: revision for revision in before}
        candidates = []
        for revision in after:
            old = prior.get(revision.sys_id)
            if old == revision:
                continue
            if old and (
                old.update_set != revision.update_set
                or int(revision.sys_mod_count) < int(old.sys_mod_count)
                or revision.sys_updated_on < old.sys_updated_on
            ):
                return outcome
            candidates.append(revision)
        if not candidates:
            outcome["capture_status"] = "not_observed"
            return outcome
        if len(candidates) > 1:
            outcome["capture_status"] = "ambiguous"
            return outcome
        selected = candidates[0]
        outcome.update(
            customer_update_id=selected.sys_id, actual_update_set=selected.update_set
        )
        reused = selected.sys_id in prior
        if reused and selected.sys_id not in digests:
            return outcome
        wrong_set = (
            command.expected_update_set
            and selected.update_set != command.expected_update_set
        )
        if wrong_set and not reused:
            outcome["capture_status"] = "different_set"
            return outcome
        await read.schema(_TABLE, _PAYLOAD_FIELDS)
        evidence = await _payload(client, selected, name)
        if evidence is None:
            return outcome
        action, payload = evidence
        if reused:
            digest = payload_digest(payload)
            if digest is None:
                return outcome
            if digest == digests[selected.sys_id]:
                outcome["capture_status"] = "not_observed"
                return outcome
            if wrong_set:
                outcome["capture_status"] = "different_set"
                return outcome
        outcome.update(
            compare_saved(
                table=command.table,
                record_id=record_id,
                action=action,
                payload=payload,
                fields=fields,
                saved=saved,
                metadata=metadata,
                deleted=command.action == "delete",
            )
        )
    except ServiceNowMCPError, httpx2.HTTPError, TimeoutError, ValueError:
        # The mutation is confirmed. A failed evidence lookup cannot undo it.
        return outcome
    return outcome
