"""Validate and dispatch read-only Automated Test Framework requests."""

from typing import TYPE_CHECKING, Final

from servicenow_mcp.capabilities._table_read import SYS_ID, Reader
from servicenow_mcp.capabilities.atf.definitions import inspect_test, list_tests
from servicenow_mcp.capabilities.atf.results import get_result, get_step_results
from servicenow_mcp.capabilities.contracts import (
    CapabilityError,
    CapabilityResult,
    result,
)
from servicenow_mcp.platform.client import ServiceNowClient, ServiceNowClientProvider
from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry

if TYPE_CHECKING:
    from servicenow_mcp.auth import OAuthPKCEProvider
    from servicenow_mcp.config import Settings

_DEFAULT_LIMIT: Final[int] = 20
_BY_ID: Final = {
    "inspect_test": inspect_test,
    "get_result": get_result,
    "get_step_results": get_step_results,
}


def _require_id(action: str, sys_id: str | None) -> str:
    kind = "sys_atf_test" if action == "inspect_test" else "sys_atf_test_result"
    message = f"Pass sys_id as a 32-character lowercase hex {kind} id."
    if not sys_id:
        raise CapabilityError(message, missing_arguments=["sys_id"])
    if not SYS_ID.fullmatch(sys_id):
        raise CapabilityError(message)
    return sys_id


class AtfCapability:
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

    async def atf(
        self,
        action: str,
        sys_id: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> CapabilityResult:
        limit = _DEFAULT_LIMIT if limit is None else limit
        offset = 0 if offset is None else offset
        if action == "list_tests":
            if sys_id is not None:
                raise CapabilityError("Remove sys_id; list_tests does not accept it.")
        elif action in _BY_ID:
            sys_id = _require_id(action, sys_id)
        else:
            raise CapabilityError(f"Pass action=list_tests, {', '.join(_BY_ID)}.")
        paged = action != "get_result"
        if not paged and (limit != _DEFAULT_LIMIT or offset):
            raise CapabilityError(
                "Remove limit and offset; get_result does not accept them."
            )
        if paged and not 1 <= limit <= self.settings.max_row_limit:
            raise CapabilityError(
                f"Pass limit from 1 to {self.settings.max_row_limit}."
            )
        if offset < 0:
            raise CapabilityError("Pass offset of 0 or more.")

        async with self.clients() as client:
            read = Reader(client, self.dictionary, self.settings, limit, offset)
            data = (
                await list_tests(read)
                if sys_id is None
                else await _BY_ID[action](read, sys_id)
            )
        return result(
            data,
            pagination={"limit": limit, "offset": offset} if paged else None,
            warnings=read.warnings or None,
            truncation=read.truncation or None,
        )
