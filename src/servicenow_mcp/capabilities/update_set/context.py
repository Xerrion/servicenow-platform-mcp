"""Require authenticated session evidence before trusting an update set."""

import re
from typing import TYPE_CHECKING, Any

import httpx2

from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.errors import ServiceNowMCPError
from servicenow_mcp.policy import MASK_VALUE, check_table_access

if TYPE_CHECKING:
    from servicenow_mcp.platform.client import ServiceNowClient
    from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry


async def current_context(client: ServiceNowClient) -> dict[str, Any]:
    """Report unknown context without probing preferences or changing the session."""
    # No supported REST operation establishes the effective selection for this client.
    return {"scope": None, "update_set": None, "source": None, "verified": False}


def _unverified() -> CapabilityError:
    return CapabilityError(
        "Cannot verify the REST session scope and active update set.",
        "CONTEXT_UNVERIFIED",
    )


def _sys_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def _visible(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value != MASK_VALUE


async def _read_set(
    client: ServiceNowClient, dictionary: DictionaryRegistry, update_set: str
) -> dict[str, Any] | None:
    check_table_access("sys_update_set")
    fields = await dictionary.get_all_fields("sys_update_set")
    if not {"state", "application"}.issubset(field.name for field in fields):
        return None
    return await client.get_record(
        "sys_update_set", update_set, fields=["sys_id", "state", "application"]
    )


async def require_context(
    client: ServiceNowClient,
    dictionary: DictionaryRegistry,
    scope: str,
    update_set: str,
) -> None:
    """Check the session selection and local set at each strict write boundary."""
    try:
        evidence = await current_context(client)
    except ServiceNowMCPError, httpx2.HTTPError:
        raise _unverified() from None

    actual_scope = evidence.get("scope")
    actual_set = evidence.get("update_set")
    if (
        evidence.get("verified") is not True
        or evidence.get("source") != "session"
        or (actual_scope != "global" and not _sys_id(actual_scope))
        or not _sys_id(actual_set)
    ):
        raise _unverified()
    if actual_scope != scope or actual_set != update_set:
        raise CapabilityError(
            "The REST session scope or update set differs from the expected selection.",
            "CONTEXT_MISMATCH",
        )

    try:
        row = await _read_set(client, dictionary, update_set)
    except ServiceNowMCPError, httpx2.HTTPError:
        raise _unverified() from None

    if not isinstance(row, dict) or row.get("sys_id") != update_set:
        raise _unverified()
    state = row.get("state")
    application = row.get("application")
    if isinstance(application, dict):
        application = application.get("value")
    if not _visible(state) or (application != "global" and not _sys_id(application)):
        raise _unverified()
    if state != "in progress" or application != scope:
        raise CapabilityError(
            "The update set is not in progress or belongs to another application.",
            "CONTEXT_MISMATCH",
        )
