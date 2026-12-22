"""Tests for the unified ``query`` tool (Phase 3a)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import AsyncMock

import httpx2
import pytest

from servicenow_mcp.auth import OAuthPKCEProvider
from servicenow_mcp.platform.metadata.choices import ChoiceRegistry
from servicenow_mcp.policy import DENIED_TABLES
from tests._mock_transport import http_mock
from tests.helpers import decode_response, get_registered_tools, get_tool_functions

if TYPE_CHECKING:
    from servicenow_mcp.config import Settings


BASE_URL = "https://test.service-now.com"


@pytest.fixture()
def auth_provider(settings: Settings) -> OAuthPKCEProvider:
    """OAuthPKCEProvider for the unified-tool test scope."""
    return OAuthPKCEProvider(settings)


def _register_and_get_tools(
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
    choices: ChoiceRegistry | None = None,
    dictionary: Any = None,
) -> dict[str, Any]:
    """Register the unified ``query`` tool on a fresh MCP and return callables."""
    from mcp.server import MCPServer

    from servicenow_mcp.mcp.tools.query import register_tools

    mcp = MCPServer("test")
    register_tools(mcp, settings, auth_provider, choices=choices, dictionary=dictionary)
    return get_tool_functions(mcp)


# ---------------------------------------------------------------------------
# query mode (default)
# ---------------------------------------------------------------------------


class TestQueryMode:
    """Default mode: paginated record query."""

    async def test_large_table_contract_matches_date_constraint_policy(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        from mcp.server import MCPServer

        from servicenow_mcp.mcp.tools.query import register_tools

        mcp = MCPServer("test")
        register_tools(mcp, settings, auth_provider)

        description = (await get_registered_tools(mcp))["query"].description or ""
        assert "Large tables require a recognized date constraint." in description
        assert "narrow date bound" not in description

    @pytest.mark.parametrize("total", [pytest.param(3, id="3")])
    async def test_capped_limit_uses_pagination_not_warning(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        total: int,
    ) -> None:
        settings.max_row_limit = 5
        route = http_mock.get(f"{BASE_URL}/api/now/table/incident").mock(
            return_value=httpx2.Response(
                200,
                json={
                    "result": [
                        {
                            "sys_id": "1",
                            "number": "INC0001",
                            "description": "unrequested",
                        },
                    ],
                },
                headers={"X-Total-Count": str(total)},
            ),
        )
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["query"](
                table="incident", fields=["number"], limit=100, offset=2
            )
        )

        assert result["status"] == "success"
        assert "correlation_id" not in result
        assert "warnings" not in result
        assert result["pagination"] == {"offset": 2, "limit": 5, "total": total}
        assert "selection" not in result
        assert result["data"] == [{"sys_id": "1", "number": "INC0001"}]
        assert route.calls.last.request.url.params["sysparm_limit"] == "5"

    @pytest.mark.asyncio()
    async def test_query_mode_returns_records(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """Returns matching records with pagination, sensitive fields masked."""
        route = http_mock.get(
            f"{BASE_URL}/api/now/table/incident"
        ).mock(
            return_value=httpx2.Response(
                200,
                json={
                    "result": [
                        {
                            "sys_id": "1",
                            "number": "INC0001",
                            "password": "leak",  # NOSONAR(S2068) test fixture, masked at line 74
                        },
                        {"sys_id": "2", "number": "INC0002"},
                    ],
                },
                headers={"X-Total-Count": "2"},
            ),
        )

        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["query"](
            table="incident", encoded_query="active=true", fields=["number", "password"]
        )
        result = decode_response(raw)

        assert result["status"] == "success"
        assert len(result["data"]) == 2
        assert result["data"][0]["password"] == "***MASKED***"
        assert (
            route.calls.last.request.url.params["sysparm_fields"]
            == "sys_id,number,password"
        )
        assert result["pagination"] == {"offset": 0, "limit": 20, "total": 2}
        assert "selection" not in result

    @pytest.mark.parametrize("offset", [pytest.param(None, id="None")])
    async def test_first_page_avoids_upstream_pagination_rejection(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        offset: int | None,
    ) -> None:
        record = {"sys_id": "a" * 32, "asset_tag": "TEST001"}

        def handler(request: httpx2.Request) -> httpx2.Response:
            params = request.url.params
            if (
                "sysparm_offset" in params
                or params.get("sysparm_suppress_pagination_header") != "true"
            ):
                return httpx2.Response(
                    400, json={"error": {"message": "Pagination not supported"}}
                )
            return httpx2.Response(
                200, json={"result": [record]}, headers={"X-Total-Count": "1"}
            )

        route = http_mock.get(f"{BASE_URL}/api/now/table/alm_asset").mock(
            side_effect=handler
        )
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["query"](
                table="alm_asset",
                encoded_query="active=true",
                fields=["asset_tag"],
                limit=100,
                offset=offset,
            ),
        )

        assert result["status"] == "success"
        assert result["data"] == [record]
        assert result["pagination"] == {"offset": 0, "limit": 100, "total": 1}
        assert route.call_count == 1
        assert route.calls.last.request.url.params["sysparm_query"] == "active=true"

    async def test_unsupported_offset_pagination_is_not_replayed(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        route = http_mock.get(f"{BASE_URL}/api/now/table/alm_asset").respond(
            400,
            json={"error": {"message": "Pagination not supported"}},
        )
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["query"](
                table="alm_asset", fields=["asset_tag"], limit=100, offset=100
            )
        )

        assert result["status"] == "error"
        assert result["data"] is None
        assert result["error"]["message"] == "Pagination not supported"
        assert route.call_count == 1
        assert route.calls.last.request.url.params["sysparm_offset"] == "100"

    @pytest.mark.asyncio()
    async def test_empty_page_with_nonzero_total_warns(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        http_mock.get(f"{BASE_URL}/api/now/table/syslog_transaction").mock(
            return_value=httpx2.Response(
                200, json={"result": []}, headers={"X-Total-Count": "12"}
            ),
        )
        tools = _register_and_get_tools(settings, auth_provider)

        result = decode_response(
            await tools["query"](
                table="syslog_transaction",
                encoded_query="sys_created_on>=2026-09-15",
                fields=["url"],
            ),
        )

        assert result["pagination"] == {"offset": 0, "limit": 20, "total": 12}
        assert any(
            "empty page" in warning and "ACL" in warning
            for warning in result["warnings"]
        )

    @pytest.mark.asyncio()
    async def test_omitted_fields_returns_error_without_io(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["query"](table="incident", encoded_query="active=true")
        )

        assert result["status"] == "error"
        assert "fields is required" in result["error"]["message"]
        assert not http_mock.calls

    @pytest.mark.asyncio()
    async def test_invalid_order_by_returns_error_without_io(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["query"](
                table="incident", fields=["number"], order_by="bad-field"
            )
        )

        assert result["status"] == "error"
        assert "Invalid identifier" in result["error"]["message"]
        assert not http_mock.calls

    @pytest.mark.asyncio()
    async def test_star_requests_all_masked_fields(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        route = http_mock.get(f"{BASE_URL}/api/now/table/incident").mock(
            return_value=httpx2.Response(
                200,
                json={"result": [{"sys_id": "1", "password": "secret"}]},
                headers={"X-Total-Count": "1"},
            ),
        )
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(await tools["query"](table="incident", fields="*"))

        assert result["status"] == "success"
        assert result["data"][0]["password"] == "***MASKED***"
        assert "sysparm_fields" not in route.calls.last.request.url.params
        assert "selection" not in result

    @pytest.mark.parametrize("fields", [pytest.param("*", id="*")])
    async def test_explicit_fields_preserve_empty_and_system_values(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        fields: str,
    ) -> None:
        record = {
            "sys_id": "1",
            "description": "",
            "active": False,
            "sys_mod_count": 0,
            "sys_tags": None,
        }
        http_mock.get(f"{BASE_URL}/api/now/table/incident").mock(
            return_value=httpx2.Response(
                200, json={"result": [record]}, headers={"X-Total-Count": "1"}
            ),
        )
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(await tools["query"](table="incident", fields=fields))

        assert result["status"] == "success"
        assert result["data"] == [record]
        assert "selection" not in result

    @pytest.mark.asyncio()
    async def test_denied_table_returns_error(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """Denied table is rejected with a policy error envelope."""
        denied = next(iter(DENIED_TABLES))
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["query"](table=denied)
        result = decode_response(raw)

        assert result["status"] == "error"
        assert "denied" in result["error"]["message"].lower()

    @pytest.mark.asyncio()
    async def test_configured_table_without_date_filter_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """Configured tables require date filters before query metadata is loaded."""
        settings.date_filter_required_tables = "incident"
        dictionary = AsyncMock()
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        raw = await tools["query"](
            table="incident", encoded_query="priority=1", fields=["short_description"]
        )
        result = decode_response(raw)

        assert result["status"] == "error"
        assert "date" in result["error"]["message"].lower()
        dictionary.get_fields.assert_not_awaited()
        dictionary.get_all_fields.assert_not_awaited()

    @pytest.mark.asyncio()
    async def test_transaction_log_requires_date_filter_by_default(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)

        result = decode_response(
            await tools["query"](table="syslog_transaction", fields=["url"])
        )

        assert result["status"] == "error"
        assert "date" in result["error"]["message"].lower()
        assert not http_mock.calls

    @pytest.mark.asyncio()
    async def test_sys_audit_query_masks_audit_values(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """sys_audit rows have oldvalue/newvalue masked when fieldname is sensitive."""
        http_mock.get(f"{BASE_URL}/api/now/table/sys_audit").mock(
            return_value=httpx2.Response(
                200,
                json={
                    "result": [
                        {
                            "sys_id": "abc",
                            "tablename": "sys_user",
                            "fieldname": "password",
                            "oldvalue": "old_pass",
                            "newvalue": "new_pass",
                        },
                    ],
                },
                headers={"X-Total-Count": "1"},
            ),
        )

        tools = _register_and_get_tools(settings, auth_provider)
        # sys_audit requires a date-bounded filter by default.
        raw = await tools["query"](
            table="sys_audit",
            encoded_query="sys_created_on>=javascript:gs.daysAgoStart(7)",
            fields=["tablename", "fieldname", "oldvalue", "newvalue"],
        )
        result = decode_response(raw)

        assert result["status"] == "success"
        row = result["data"][0]
        assert row["oldvalue"] == "***MASKED***"
        assert row["newvalue"] == "***MASKED***"
        # The meta-field itself stays visible; only the value triple is masked.
        assert row["fieldname"] == "password"


# ---------------------------------------------------------------------------
# sys_id mode
# ---------------------------------------------------------------------------


class TestSysIdMode:
    """Single-record fetch mode."""

    @pytest.mark.asyncio()
    async def test_sys_id_mode_returns_single_record(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """sys_id branch returns one record and no pagination key."""
        sys_id = "a" * 32
        http_mock.get(f"{BASE_URL}/api/now/table/incident/{sys_id}").mock(
            return_value=httpx2.Response(
                200,
                json={
                    "result": {"sys_id": sys_id, "number": "INC0001", "secret": "shh"}
                },
            ),
        )

        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["query"](
            table="incident", sys_id=sys_id, fields=["number", "secret"]
        )
        result = decode_response(raw)

        assert result["status"] == "success"
        assert result["data"]["number"] == "INC0001"
        assert result["data"]["secret"] == "***MASKED***"
        assert "pagination" not in result
        assert "selection" not in result

    @pytest.mark.asyncio()
    async def test_sys_id_omitted_fields_uses_compact_projection(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        sys_id = "a" * 32
        route = http_mock.get(f"{BASE_URL}/api/now/table/incident/{sys_id}").mock(
            return_value=httpx2.Response(
                200,
                json={
                    "result": {
                        "sys_id": sys_id,
                        "sys_updated_on": "now",
                        "description": "unrequested",
                    },
                },
            ),
        )
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(await tools["query"](table="incident", sys_id=sys_id))

        assert result["status"] == "success"
        assert (
            route.calls.last.request.url.params["sysparm_fields"]
            == "sys_id,sys_updated_on"
        )
        assert "selection" not in result
        assert result["data"] == {"sys_id": sys_id, "sys_updated_on": "now"}

    @pytest.mark.asyncio()
    async def test_invalid_projection_returns_error_without_io(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["query"](table="incident", fields=["number", "bad-field"])
        )

        assert result["status"] == "error"
        assert "Invalid identifier" in result["error"]["message"]

    @pytest.mark.asyncio()
    async def test_sys_id_mode_with_invalid_sys_id_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """Non-32-char-hex sys_id is rejected before any HTTP call."""
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["query"](table="incident", sys_id="not-a-real-id")
        result = decode_response(raw)

        assert result["status"] == "error"
        assert "sys_id" in result["error"]["message"].lower()


# ---------------------------------------------------------------------------
# aggregate mode
# ---------------------------------------------------------------------------


class TestAggregateMode:
    """Stats API mode."""

    @pytest.mark.parametrize(
        "group_by", [pytest.param(["state", "active"], id="group_by0")]
    )
    async def test_multiple_group_fields(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        group_by: str,
    ) -> None:
        """Validate each grouping field and preserve the Stats API CSV contract."""
        route = http_mock.get(f"{BASE_URL}/api/now/stats/sc_task").mock(
            return_value=httpx2.Response(200, json={"result": []}),
        )
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["query"](
                table="sc_task", aggregate=[{"operation": "count"}], group_by=group_by
            ),
        )
        assert result["status"] == "success"
        assert route.calls.last.request.url.params["sysparm_group_by"] == ",".join(
            group_by
        )

    @pytest.mark.parametrize(
        "group_by", [pytest.param(["state", "active^ORstate=3"], id="group_by0")]
    )
    async def test_invalid_group_fields_fail_before_io(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        group_by: str,
    ) -> None:
        """Malformed grouping fields must not reach the platform."""
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["query"](
                table="sc_task", aggregate=[{"operation": "count"}], group_by=group_by
            ),
        )
        assert result["status"] == "error"
        assert not http_mock.calls

    @pytest.mark.asyncio()
    async def test_aggregate_mode_count(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """`aggregate='count'` calls the Stats endpoint and returns the result dict."""
        route = http_mock.get(f"{BASE_URL}/api/now/stats/incident").mock(
            return_value=httpx2.Response(
                200,
                json={"result": {"stats": {"count": "42"}}},
            ),
        )

        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["query"](table="incident", aggregate=[{"operation": "count"}])
        result = decode_response(raw)

        assert result["status"] == "success"
        assert result["data"]["stats"]["count"] == "42"
        assert "pagination" not in result
        assert route.called

    @pytest.mark.asyncio()
    async def test_aggregate_mode_avg_with_group_by(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """`aggregate='avg:priority'` + `group_by='state'` is forwarded to Stats."""
        route = http_mock.get(f"{BASE_URL}/api/now/stats/incident").mock(
            return_value=httpx2.Response(
                200,
                json={
                    "result": [{"groupby_fields": [{"field": "state", "value": "1"}]}]
                },
            ),
        )

        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["query"](
            table="incident",
            aggregate=[{"operation": "avg", "field": "priority"}],
            group_by=["state"],
        )
        result = decode_response(raw)

        assert result["status"] == "success"
        assert route.called
        request_url = str(route.calls.last.request.url)
        assert "sysparm_group_by=state" in request_url
        assert "sysparm_avg_fields=priority" in request_url

    @pytest.mark.asyncio()
    async def test_aggregate_mode_unknown_op_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """`aggregate='median:foo'` rejects with valid-op list."""
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["query"](
            table="incident", aggregate=[{"operation": "median", "field": "foo"}]
        )
        result = decode_response(raw)

        assert result["status"] == "error"
        message = result["error"]["message"].lower()
        assert result["error"]["code"] == "INVALID_REQUEST"
        assert "schema" in message

    @pytest.mark.asyncio()
    async def test_group_by_without_aggregate_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """`group_by` set without `aggregate` is rejected upfront."""
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["query"](table="incident", group_by=["state"])
        result = decode_response(raw)

        assert result["status"] == "error"
        assert "group_by" in result["error"]["message"]


# ---------------------------------------------------------------------------
# resolve_labels
# ---------------------------------------------------------------------------


class TestResolveLabels:
    """ChoiceRegistry-backed label resolution against `encoded_query`."""

    @pytest.mark.asyncio()
    async def test_resolve_labels_appends_resolved_value(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """Each resolved label is ANDed into encoded_query as `field=value`."""
        route = http_mock.get(f"{BASE_URL}/api/now/table/incident").mock(
            return_value=httpx2.Response(
                200, json={"result": []}, headers={"X-Total-Count": "0"}
            ),
        )

        choices = ChoiceRegistry(settings, auth_provider)
        choices.resolve = AsyncMock(
            side_effect=lambda _t, _f, label: {"open": "1", "high": "2"}[label]
        )  # type: ignore[method-assign]

        tools = _register_and_get_tools(settings, auth_provider, choices=choices)
        raw = await tools["query"](
            table="incident",
            encoded_query="active=true",
            fields=["number"],
            resolve_labels=[
                {"field": "state", "label": "open"},
                {"field": "priority", "label": "high"},
            ],
        )
        result = decode_response(raw)

        assert result["status"] == "success"
        request_url = str(route.calls.last.request.url)
        assert "active%3Dtrue%5Estate%3D1%5Epriority%3D2" in request_url

    @pytest.mark.asyncio()
    async def test_resolve_labels_passthrough_emits_warning(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """A non-numeric label that resolves to itself triggers a warning."""
        http_mock.get(f"{BASE_URL}/api/now/table/incident").mock(
            return_value=httpx2.Response(
                200, json={"result": []}, headers={"X-Total-Count": "0"}
            ),
        )

        choices = ChoiceRegistry(settings, auth_provider)
        choices.resolve = AsyncMock(side_effect=lambda _t, _f, label: label)  # type: ignore[method-assign]

        tools = _register_and_get_tools(settings, auth_provider, choices=choices)
        raw = await tools["query"](
            table="incident",
            fields=["number"],
            resolve_labels=[{"field": "state", "label": "mystery"}],
        )
        result = decode_response(raw)

        assert result["status"] == "success"
        warnings = result.get("warnings", [])
        assert any("mystery" in w and "resolve_labels" in w for w in warnings)


# ---------------------------------------------------------------------------
# Mode conflicts
# ---------------------------------------------------------------------------


class TestModeConflicts:
    """Mutually exclusive mode arguments."""

    @pytest.mark.asyncio()
    async def test_conflicting_sys_id_and_aggregate_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """sys_id + aggregate together is a usage error."""
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["query"](
            table="incident", sys_id="a" * 32, aggregate=[{"operation": "count"}]
        )
        result = decode_response(raw)

        assert result["status"] == "error"
        message = result["error"]["message"].lower()
        assert "sys_id" in message
        assert "aggregate" in message


# ---------------------------------------------------------------------------
# Encoded-query field extraction (pure)
# ---------------------------------------------------------------------------


class TestExtractQueryFields:
    """Best-effort parse of field references out of an encoded query."""

    def test_extracts_field_paths(self) -> None:
        """Complete paths are deduplicated and order-preserved."""
        for encoded_query, expected in [
            ("", []),
            ("name=Vinklubben", ["name"]),
            ("state=1^priority=2", ["state", "priority"]),
            ("active=true^ORstate=2", ["active", "state"]),
            ("short_descriptionLIKEfoo", ["short_description"]),
            ("descriptionISEMPTY", ["description"]),
            ("assigned_to.name=Bob", ["assigned_to.name"]),
            (
                "assigned_to.email=one^caller_id.email=two",
                ["assigned_to.email", "caller_id.email"],
            ),
            (
                "assigned_to.email=one^assigned_to.name=two",
                ["assigned_to.email", "assigned_to.name"],
            ),
            ("ORDERBYDESCassigned_to.email", ["assigned_to.email"]),
            ("state=1^ORDERBYDESCsys_created_on", ["state", "sys_created_on"]),
            ("priority=1^NQstate=2", ["priority", "state"]),
            ("state=1^priority=2^state=3", ["state", "priority"]),
        ]:
            from servicenow_mcp.capabilities.records._query_parsing import (
                extract_query_fields,
            )

            assert extract_query_fields(encoded_query) == expected


# ---------------------------------------------------------------------------
# Advisory field validation through the query tool
# ---------------------------------------------------------------------------


class TestFieldValidation:
    """Unresolved fields produce factual warnings without claiming invalidity."""

    def _stub_dictionary(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        field_names: list[str],
    ) -> Any:
        from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry
        from servicenow_mcp.platform.metadata._dictionary_models import (
            FieldPathResolution,
        )

        dictionary = DictionaryRegistry(settings, auth_provider)
        dictionary.get_query_field_paths = AsyncMock(  # type: ignore[method-assign]
            side_effect=lambda _table, names: [
                FieldPathResolution(
                    path=name,
                    status="valid" if name in field_names else "unverified",
                    reason=None
                    if name in field_names
                    else "field was not visible in dictionary metadata",
                )
                for name in names
            ],
        )
        dictionary.get_all_fields = AsyncMock(
            side_effect=AssertionError("broad metadata lookup")
        )  # type: ignore[method-assign]
        return dictionary

    @pytest.mark.asyncio()
    async def test_missing_field_is_unverified(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """A missing dictionary row does not prove that the filter was dropped."""
        http_mock.get(f"{BASE_URL}/api/now/table/u_custom").mock(
            return_value=httpx2.Response(
                200, json={"result": []}, headers={"X-Total-Count": "0"}
            ),
        )
        dictionary = self._stub_dictionary(
            settings, auth_provider, ["u_samaccountname", "u_member"]
        )

        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        raw = await tools["query"](
            table="u_custom",
            encoded_query="name=Vinklubben",
            fields=["u_member"],
            limit=settings.max_row_limit + 1,
        )
        result = decode_response(raw)

        assert result["status"] == "success"
        warnings = result.get("warnings", [])
        assert any("name" in w and "unverified" in w for w in warnings)
        assert "does not prove a field is invalid" in warnings[0]
        assert "NOT filtered" not in warnings[0]
        assert len(warnings) == 1

    @pytest.mark.asyncio()
    async def test_known_field_no_warning(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """A filter on a real column produces no field-validation warning."""
        http_mock.get(f"{BASE_URL}/api/now/table/u_custom").mock(
            return_value=httpx2.Response(
                200, json={"result": []}, headers={"X-Total-Count": "0"}
            ),
        )
        dictionary = self._stub_dictionary(
            settings, auth_provider, ["u_samaccountname", "u_member"]
        )

        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        raw = await tools["query"](
            table="u_custom",
            encoded_query="u_samaccountname=ACL_X",
            fields=["u_member"],
        )
        result = decode_response(raw)

        assert result["status"] == "success"
        assert "warnings" not in result

    @pytest.mark.asyncio()
    async def test_lookup_failure_skips_validation(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """A dictionary lookup error is swallowed; the query still succeeds."""
        http_mock.get(f"{BASE_URL}/api/now/table/u_custom").mock(
            return_value=httpx2.Response(
                200, json={"result": []}, headers={"X-Total-Count": "0"}
            ),
        )
        from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry

        dictionary = DictionaryRegistry(settings, auth_provider)
        dictionary.get_query_field_paths = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        raw = await tools["query"](
            table="u_custom", encoded_query="name=Vinklubben", fields=["u_member"]
        )
        result = decode_response(raw)

        assert result["status"] == "success"
        assert any("Could not validate" in warning for warning in result["warnings"])


# ---------------------------------------------------------------------------
# Record presentation: reference_format and include_url
# ---------------------------------------------------------------------------


_ID = "a" * 32
_USER_ID = "b" * 32
_USER_REF = {
    "value": _USER_ID,
    "link": f"{BASE_URL}/api/now/table/sys_user/{_USER_ID}",
}
_TYPES = {
    "caller_id": "reference",
    "assigned_to": "reference",
    "secret_ref": "reference",
    "short_description": "string",
}


def _typed_dictionary(types: dict[str, str]) -> Any:
    from servicenow_mcp.platform.metadata._dictionary_models import DictionaryField

    dictionary = AsyncMock()
    dictionary.get_all_fields.return_value = [
        DictionaryField(
            name=name, internal_type=kind, attributes="", inherited_from=None
        )
        for name, kind in types.items()
    ]
    return dictionary


class TestRecordPresentation:
    """Flat reference ids and record links are opt-in and add no requests."""

    def _row(self) -> dict[str, Any]:
        return {
            "sys_id": _ID,
            "caller_id": _USER_REF,
            "assigned_to": "",
            "secret_ref": _USER_REF,
            "u_mystery": _USER_REF,
            "short_description": "text",
        }

    async def test_list_value_flattens_only_confirmed_references(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        route = http_mock.get(f"{BASE_URL}/api/now/table/incident").respond(
            200, json={"result": [self._row()]}, headers={"X-Total-Count": "1"}
        )
        dictionary = _typed_dictionary(_TYPES)
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        result = decode_response(
            await tools["query"](
                table="incident",
                fields=[
                    "caller_id",
                    "assigned_to",
                    "secret_ref",
                    "u_mystery",
                    "short_description",
                ],
                reference_format="value",
            )
        )

        assert result["status"] == "success"
        assert result["data"] == [
            {
                "sys_id": _ID,
                "caller_id": _USER_ID,
                "assigned_to": "",
                "secret_ref": "***MASKED***",
                "u_mystery": _USER_REF,
                "short_description": "text",
            }
        ]
        assert len(result["warnings"]) == 1
        assert "u_mystery" in result["warnings"][0]
        assert route.call_count == 1

    async def test_default_keeps_reference_objects_without_dictionary(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        http_mock.get(f"{BASE_URL}/api/now/table/incident").respond(
            200, json={"result": [self._row()]}, headers={"X-Total-Count": "1"}
        )
        dictionary = _typed_dictionary(_TYPES)
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        result = decode_response(
            await tools["query"](
                table="incident",
                fields=["caller_id"],
                reference_format=None,
                include_url=None,
            )
        )

        assert result["data"] == [{"sys_id": _ID, "caller_id": _USER_REF}]
        assert "warnings" not in result
        dictionary.get_all_fields.assert_not_awaited()

    async def test_single_record_value_flattens_and_links(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        http_mock.get(f"{BASE_URL}/api/now/table/incident/{_ID}").respond(
            200, json={"result": self._row()}
        )
        tools = _register_and_get_tools(
            settings, auth_provider, dictionary=_typed_dictionary(_TYPES)
        )
        result = decode_response(
            await tools["query"](
                table="incident",
                sys_id=_ID,
                fields=["caller_id", "assigned_to", "secret_ref", "u_mystery"],
                reference_format="value",
                include_url=True,
            )
        )

        assert result["data"] == {
            "sys_id": _ID,
            "caller_id": _USER_ID,
            "assigned_to": "",
            "secret_ref": "***MASKED***",
            "u_mystery": _USER_REF,
            "record_url": f"{BASE_URL}/incident.do?sys_id={_ID}",
        }
        assert len(result["warnings"]) == 1
        assert "u_mystery" in result["warnings"][0]

    @pytest.mark.parametrize("sys_id", [pytest.param(None, id="list"), _ID])
    async def test_value_with_display_values_rejected_without_io(
        self, settings: Settings, auth_provider: OAuthPKCEProvider, sys_id: str | None
    ) -> None:
        dictionary = _typed_dictionary(_TYPES)
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        result = decode_response(
            await tools["query"](
                table="incident",
                sys_id=sys_id,
                fields=["caller_id"],
                display_values=True,
                reference_format="value",
            )
        )

        assert result["status"] == "error"
        assert "display_values" in result["error"]["message"]
        assert not http_mock.calls
        dictionary.get_all_fields.assert_not_awaited()

    async def test_include_url_uses_configured_host_and_row_sys_id(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        other = "c" * 32
        route = http_mock.get(f"{BASE_URL}/api/now/table/incident").respond(
            200,
            json={
                "result": [
                    {"sys_id": _ID, "number": "INC1"},
                    {"number": "INC2"},
                    {"sys_id": other, "number": "INC3", "record_url": "kept"},
                ]
            },
            headers={"X-Total-Count": "3"},
        )
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["query"](table="incident", fields=["number"], include_url=True)
        )

        assert result["status"] == "success"
        assert result["data"] == [
            {
                "sys_id": _ID,
                "number": "INC1",
                "record_url": f"{settings.servicenow_instance_url}/incident.do?sys_id={_ID}",
            },
            {"number": "INC2"},
            {
                "sys_id": other,
                "number": "INC3",
                "record_url": f"{settings.servicenow_instance_url}/incident.do?sys_id={other}",
            },
        ]
        assert route.call_count == 1
        assert len(http_mock.calls) == 1
        assert route.calls.last.request.url.params["sysparm_fields"] == "sys_id,number"

    async def test_include_url_keeps_existing_record_url_field(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        http_mock.get(f"{BASE_URL}/api/now/table/u_links").respond(
            200,
            json={"result": [{"sys_id": _ID, "record_url": "kept"}]},
            headers={"X-Total-Count": "1"},
        )
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["query"](table="u_links", fields="*", include_url=True)
        )

        assert result["data"] == [{"sys_id": _ID, "record_url": "kept"}]

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param({"reference_format": "value"}, id="value"),
            pytest.param({"include_url": True}, id="url"),
        ],
    )
    async def test_aggregate_rejects_presentation_options_without_io(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        options: dict[str, Any],
    ) -> None:
        dictionary = _typed_dictionary(_TYPES)
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        result = decode_response(
            await tools["query"](
                table="incident", aggregate=[{"operation": "count"}], **options
            )
        )

        assert result["status"] == "error"
        assert "aggregate" in result["error"]["message"]
        assert not http_mock.calls
        dictionary.get_all_fields.assert_not_awaited()


# ---------------------------------------------------------------------------
# Opt-in automatic pagination (list mode only)
# ---------------------------------------------------------------------------


def _page_row(index: int, pad: int = 0) -> dict[str, Any]:
    row: dict[str, Any] = {"sys_id": f"{index:032x}", "number": f"INC{index:07d}"}
    if pad:
        row["description"] = "x" * pad
    return row


def _page(rows: list[dict[str, Any]], total: int | None) -> httpx2.Response:
    headers = {} if total is None else {"X-Total-Count": str(total)}
    return httpx2.Response(200, json={"result": rows}, headers=headers)


def _paged_route(
    rows: int,
    *,
    total: int | None | Literal["rows"] = "rows",
    overrides: dict[int, httpx2.Response] | None = None,
    table: str = "incident",
    pad: int = 0,
) -> Any:
    """Serve ``rows`` generated records by requested offset and limit."""
    header = rows if total == "rows" else total

    def handler(request: httpx2.Request) -> httpx2.Response:
        params = request.url.params
        offset = int(params.get("sysparm_offset", "0"))
        if overrides and offset in overrides:
            return overrides[offset]
        stop = min(rows, offset + int(params["sysparm_limit"]))
        return _page([_page_row(i, pad) for i in range(offset, stop)], header)

    return http_mock.get(f"{BASE_URL}/api/now/table/{table}").mock(side_effect=handler)


def _sent(route: Any, name: str, default: str | None = None) -> list[str | None]:
    return [call.request.url.params.get(name, default) for call in route.calls]


def _auto(page_size: Any, max_records: Any) -> dict[str, Any]:
    return {"mode": "auto", "page_size": page_size, "max_records": max_records}


def _has_snapshot_warning(result: dict[str, Any]) -> bool:
    return sum("snapshot" in warning for warning in result.get("warnings", [])) == 1


class TestAutoPagination:
    """``pagination={"mode": "auto"}`` reads whole pages with explicit completeness."""

    async def _query(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        pagination: dict[str, Any] | None,
        dictionary: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        kwargs.setdefault("table", "incident")
        kwargs.setdefault("encoded_query", "active=true")
        kwargs.setdefault("fields", ["number"])
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        return decode_response(await tools["query"](pagination=pagination, **kwargs))

    async def test_reads_every_page_and_reports_complete(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        route = _paged_route(1250)
        result = await self._query(
            settings, auth_provider, _auto(100, 2000), order_by="number"
        )

        assert result["status"] == "success"
        assert result["data"] == [_page_row(i) for i in range(1250)]
        assert result["pagination"] == {
            "offset": 0,
            "limit": 100,
            "total": 1250,
            "pages_read": 13,
            "returned": 1250,
            "complete": True,
        }
        assert "truncation" not in result
        assert _has_snapshot_warning(result)
        assert route.call_count == 13
        assert _sent(route, "sysparm_offset", "0") == [
            str(o) for o in range(0, 1250, 100)
        ]
        assert _sent(route, "sysparm_limit") == ["100"] * 13
        assert set(_sent(route, "sysparm_query")) == {
            "active=true^ORDERBYnumber^ORDERBYsys_id"
        }

    async def test_empty_middle_page_with_total_continues_but_is_incomplete(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        route = _paged_route(300, overrides={100: _page([], 300)})
        result = await self._query(settings, auth_provider, _auto(100, 1000))

        assert _sent(route, "sysparm_offset", "0") == ["0", "100", "200"]
        assert result["data"] == [_page_row(i) for i in [*range(100), *range(200, 300)]]
        assert result["pagination"]["complete"] is False
        assert result["pagination"]["pages_read"] == 3
        assert result["pagination"]["returned"] == 200
        assert result["truncation"] == {
            "reason": "incomplete_pages",
            "next_offset": 300,
        }
        assert _has_snapshot_warning(result)

    @pytest.mark.parametrize(
        ("rows", "offsets"),
        [
            pytest.param(250, ["0", "100", "200"], id="short-page"),
            pytest.param(200, ["0", "100", "200"], id="empty-page"),
        ],
    )
    async def test_without_total_stops_at_first_short_page(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        rows: int,
        offsets: list[str],
    ) -> None:
        route = _paged_route(rows, total=None)
        result = await self._query(settings, auth_provider, _auto(100, 1000))

        assert _sent(route, "sysparm_offset", "0") == offsets
        assert result["data"] == [_page_row(i) for i in range(rows)]
        assert "total" not in result["pagination"]
        assert result["pagination"]["complete"] is False
        assert result["pagination"]["returned"] == rows
        assert result["pagination"]["next_offset"] == 300
        assert result["truncation"] == {
            "reason": "coverage_unknown",
            "next_offset": 300,
        }

    @pytest.mark.parametrize("total", [pytest.param(None, id="no-total"), 1000])
    async def test_max_records_stops_with_continuation(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        total: int | None,
    ) -> None:
        route = _paged_route(1000, total=total)
        result = await self._query(settings, auth_provider, _auto(100, 250))

        assert _sent(route, "sysparm_offset", "0") == ["0", "100", "200"]
        assert _sent(route, "sysparm_limit") == ["100", "100", "50"]
        assert result["data"] == [_page_row(i) for i in range(250)]
        assert result["pagination"]["complete"] is False
        assert result["pagination"]["returned"] == 250
        assert result["pagination"]["next_offset"] == 250
        assert result["truncation"] == {"reason": "max_records", "next_offset": 250}

    async def test_page_cap_stops_after_one_hundred_pages(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        route = _paged_route(500)
        result = await self._query(settings, auth_provider, _auto(1, 10000))

        assert route.call_count == 100
        assert len(result["data"]) == 100
        assert result["pagination"]["pages_read"] == 100
        assert result["pagination"]["complete"] is False
        assert result["truncation"] == {"reason": "max_pages", "next_offset": 100}

    async def test_duplicate_sys_id_across_pages_is_dropped(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        shifted = _page([_page_row(i) for i in range(99, 199)], 200)
        route = _paged_route(200, overrides={100: shifted})
        result = await self._query(settings, auth_provider, _auto(100, 1000))

        assert route.call_count == 2
        assert result["data"] == [_page_row(i) for i in range(199)]
        assert result["pagination"]["returned"] == 199
        assert result["pagination"]["complete"] is False
        assert result["truncation"]["reason"] == "incomplete_pages"
        assert any("duplicate" in warning.lower() for warning in result["warnings"])

    async def test_changed_total_between_pages_is_incomplete(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        shrunk = _page([_page_row(i) for i in range(100, 150)], 150)
        route = _paged_route(200, overrides={100: shrunk})
        result = await self._query(settings, auth_provider, _auto(100, 1000))

        assert route.call_count == 2
        assert result["data"] == [_page_row(i) for i in range(150)]
        assert result["pagination"]["complete"] is False

    @pytest.mark.parametrize("status", [400, 500])
    async def test_page_error_returns_only_offset_without_rows_or_replay(
        self, settings: Settings, auth_provider: OAuthPKCEProvider, status: int
    ) -> None:
        failure = httpx2.Response(
            status, json={"error": {"message": "internal detail 7f3a"}}
        )
        route = _paged_route(300, overrides={100: failure})
        result = await self._query(settings, auth_provider, _auto(100, 1000))

        assert result["status"] == "error"
        assert result["data"] is None
        assert (
            result["error"]["message"]
            == "Page at offset 100 could not be read; no rows were returned."
        )
        assert "7f3a" not in str(result)
        assert _sent(route, "sysparm_offset", "0") == ["0", "100"]

    async def test_size_limit_keeps_whole_pages_and_continues_at_omitted_page(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        route = _paged_route(1000, pad=6000)
        result = await self._query(
            settings,
            auth_provider,
            _auto(100, 1000),
            fields=["number", "description"],
        )

        assert route.call_count == 4
        assert result["data"] == [_page_row(i, 6000) for i in range(300)]
        assert result["pagination"]["returned"] == 300
        assert result["pagination"]["complete"] is False
        assert result["truncation"] == {"reason": "size_limit", "next_offset": 300}

    async def test_oversized_first_page_is_rejected(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        route = _paged_route(1000, pad=25000)
        result = await self._query(
            settings,
            auth_provider,
            _auto(100, 1000),
            fields=["number", "description"],
        )

        assert result["status"] == "error"
        assert result["error"]["code"] == "PAGE_TOO_LARGE"
        assert result["data"] is None
        assert route.call_count == 1

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param({"sys_id": _ID}, id="sys_id"),
            pytest.param({"aggregate": [{"operation": "count"}]}, id="aggregate"),
            pytest.param(
                {"aggregate": [{"operation": "count"}], "group_by": ["state"]},
                id="group_by",
            ),
            pytest.param({"group_by": ["state"]}, id="group_by-only"),
            pytest.param({"limit": 50}, id="limit"),
            pytest.param({"offset": -1}, id="negative-offset"),
            pytest.param({"pagination": _auto(101, 1000)}, id="page-size-over-max"),
            pytest.param({"pagination": _auto(0, 10)}, id="page-size-zero"),
            pytest.param({"pagination": _auto(10, 10001)}, id="max-records-cap"),
            pytest.param({"pagination": _auto(True, 10)}, id="bool-page-size"),  # type: ignore[arg-type]
            pytest.param({"pagination": _auto(1.5, 10)}, id="float-page-size"),
            pytest.param({"pagination": _auto("10", 10)}, id="str-page-size"),
            pytest.param(
                {"pagination": {"mode": "auto", "page_size": 10}}, id="no-max-records"
            ),
            pytest.param({"pagination": {**_auto(10, 10), "extra": 1}}, id="extra-key"),
            pytest.param(
                {"pagination": {**_auto(10, 10), "mode": "manual"}}, id="bad-mode"
            ),
        ],
    )
    async def test_invalid_requests_rejected_without_io(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        options: dict[str, Any],
    ) -> None:
        pagination = options.pop("pagination", _auto(10, 100))
        result = await self._query(settings, auth_provider, pagination, **options)

        assert result["status"] == "error"
        assert not http_mock.calls

    async def test_positive_start_offset_is_never_complete(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        route = _paged_route(300)
        result = await self._query(
            settings, auth_provider, _auto(100, 1000), limit=20, offset=100
        )

        assert _sent(route, "sysparm_offset", "0") == ["100", "200"]
        assert result["data"] == [_page_row(i) for i in range(100, 300)]
        assert result["pagination"]["offset"] == 100
        assert result["pagination"]["complete"] is False

    async def test_default_mode_output_is_unchanged(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        route = _paged_route(2)
        result = await self._query(settings, auth_provider, None, order_by="number")

        assert result == {
            "status": "success",
            "data": [_page_row(0), _page_row(1)],
            "pagination": {"offset": 0, "limit": 20, "total": 2},
        }
        assert route.call_count == 1
        assert route.calls.last.request.url.params["sysparm_query"] == (
            "active=true^ORDERBYnumber"
        )

    @pytest.mark.parametrize(
        ("encoded_query", "order_by", "expected"),
        [
            pytest.param(
                "active=true",
                "-sys_created_on",
                "active=true^ORDERBYDESCsys_created_on^ORDERBYsys_id",
                id="desc",
            ),
            pytest.param(
                "active=true", "sys_id", "active=true^ORDERBYsys_id", id="sys_id"
            ),
            pytest.param(
                "active=true", None, "active=true^ORDERBYsys_id", id="no-order"
            ),
            pytest.param(
                "active=true^ORDERBYDESCsys_id",
                None,
                "active=true^ORDERBYDESCsys_id",
                id="query-orders-sys_id",
            ),
        ],
    )
    async def test_secondary_sys_id_sort(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        encoded_query: str,
        order_by: str | None,
        expected: str,
    ) -> None:
        route = _paged_route(5)
        result = await self._query(
            settings,
            auth_provider,
            _auto(10, 10),
            encoded_query=encoded_query,
            order_by=order_by,
        )

        assert result["pagination"]["complete"] is True
        assert route.calls.last.request.url.params["sysparm_query"] == expected

    @pytest.mark.parametrize(
        ("encoded_query", "calls"),
        [
            pytest.param("sys_created_on>=2026-09-15", 3, id="dated"),
            pytest.param("url=x", 0, id="undated"),
        ],
    )
    async def test_query_safety_is_prepared_once(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        monkeypatch: pytest.MonkeyPatch,
        encoded_query: str,
        calls: int,
    ) -> None:
        from servicenow_mcp.capabilities.records import _query_preparation

        original = _query_preparation.enforce_query_safety
        prepared: list[str] = []

        def counted(table: str, *args: Any, **kwargs: Any) -> Any:
            prepared.append(table)
            return original(table, *args, **kwargs)

        monkeypatch.setattr(_query_preparation, "enforce_query_safety", counted)
        route = _paged_route(250, table="syslog_transaction")
        result = await self._query(
            settings,
            auth_provider,
            _auto(100, 1000),
            table="syslog_transaction",
            encoded_query=encoded_query,
        )

        assert prepared == ["syslog_transaction"]
        assert route.call_count == calls
        if calls:
            assert result["pagination"]["complete"] is True
        else:
            assert result["status"] == "error"
            assert "date" in result["error"]["message"].lower()

    async def test_presentation_options_apply_to_every_page(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        other = "c" * 32
        http_mock.get(f"{BASE_URL}/api/now/table/incident").mock(
            side_effect=[
                _page([{"sys_id": _ID, "caller_id": _USER_REF}], 2),
                _page([{"sys_id": other, "caller_id": _USER_REF}], 2),
            ]
        )
        dictionary = _typed_dictionary(_TYPES)
        result = await self._query(
            settings,
            auth_provider,
            _auto(1, 10),
            dictionary=dictionary,
            fields=["caller_id"],
            reference_format="value",
            include_url=True,
        )

        base = settings.servicenow_instance_url
        assert result["data"] == [
            {
                "sys_id": sys_id,
                "caller_id": _USER_ID,
                "record_url": f"{base}/incident.do?sys_id={sys_id}",
            }
            for sys_id in (_ID, other)
        ]
        assert result["pagination"]["complete"] is True
        assert dictionary.get_all_fields.await_count == 1


# ---------------------------------------------------------------------------
# query_by_ids: bounded sys_idIN batches
# ---------------------------------------------------------------------------


_SINCE = "2026-01-01 00:00:00"


def _rid(index: int) -> str:
    return f"{index:032x}"


def _id_row(sys_id: str, pad: int = 0) -> dict[str, Any]:
    row: dict[str, Any] = {"sys_id": sys_id, "number": f"INC{sys_id[-7:]}"}
    if pad:
        row["description"] = "x" * pad
    return row


def _batch_ids(request: httpx2.Request) -> list[str]:
    first = request.url.params["sysparm_query"].split("^")[0]
    return first.removeprefix("sys_idIN").split(",")


def _ids_route(
    *,
    table: str = "incident",
    hidden: frozenset[str] = frozenset(),
    extra: tuple[dict[str, Any], ...] = (),
    reverse: bool = False,
    fail_on: int | None = None,
    failure: httpx2.Response | None = None,
    pad: int = 0,
) -> Any:
    """Serve one row per requested, non-hidden id; optionally fail call ``fail_on``."""
    calls: list[int] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if fail_on is not None and len(calls) == fail_on:
            assert failure is not None
            return failure
        rows = [_id_row(i, pad) for i in _batch_ids(request) if i not in hidden]
        if reverse:
            rows.reverse()
        return _page([*rows, *extra], None)

    return http_mock.get(f"{BASE_URL}/api/now/table/{table}").mock(side_effect=handler)


class TestQueryByIds:
    """``query_by_ids`` reads known sys_ids in bounded, sequential batches."""

    async def _call(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        sys_ids: list[str],
        dictionary: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        kwargs.setdefault("table", "incident")
        kwargs.setdefault("fields", ["number"])
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        return decode_response(await tools["query_by_ids"](sys_ids=sys_ids, **kwargs))

    async def test_dedupes_and_batches_at_fifty(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        ids = [_rid(i) for i in range(101)]
        route = _ids_route()
        result = await self._call(settings, auth_provider, [*ids, ids[7]])

        assert result["status"] == "success"
        assert route.call_count == 3
        batches = [_batch_ids(call.request) for call in route.calls]
        assert [len(batch) for batch in batches] == [50, 50, 1]
        assert [i for batch in batches for i in batch] == ids
        assert _sent(route, "sysparm_limit") == ["50", "50", "1"]
        assert _sent(route, "sysparm_offset") == [None, None, None]
        assert all(str(q).startswith("sys_idIN") for q in _sent(route, "sysparm_query"))
        assert result["data"]["records"] == [
            {"number": _id_row(i)["number"]} for i in ids
        ]
        assert result["data"]["unresolved_ids"] == []
        assert result["data"]["batches_read"] == 3

    async def test_batch_size_follows_smaller_row_limit(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        settings.max_row_limit = 20
        route = _ids_route()
        result = await self._call(settings, auth_provider, [_rid(i) for i in range(45)])

        assert _sent(route, "sysparm_limit") == ["20", "20", "5"]
        assert result["data"]["batches_read"] == 3

    async def test_input_order_unresolved_ids_and_result_shape(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        ids = [_rid(i) for i in (3, 0, 4, 2, 1)]
        stray = _id_row(_rid(99))
        duplicate = {**_id_row(ids[0]), "number": "INCLATER"}
        _ids_route(
            hidden=frozenset({ids[2], ids[3]}),
            extra=(stray, duplicate),
            reverse=True,
        )
        result = await self._call(
            settings, auth_provider, ids, fields=["sys_id", "number"]
        )

        assert result["status"] == "success"
        assert set(result["data"]) == {"records", "unresolved_ids", "batches_read"}
        assert result["data"]["records"] == [_id_row(ids[i]) for i in (0, 1, 4)]
        assert result["data"]["unresolved_ids"] == [ids[2], ids[3]]
        assert result["data"]["batches_read"] == 1
        assert len(result["warnings"]) == 1
        assert "visible" in result["warnings"][0].lower()

    async def test_masked_sys_id_still_matches_requested_id(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import re

        from servicenow_mcp import policy

        monkeypatch.setattr(
            policy,
            "_SENSITIVE_PATTERNS",
            [*policy._SENSITIVE_PATTERNS, re.compile(r"^sys_id$")],
        )
        ids = [_rid(2), _rid(1)]
        _ids_route(reverse=True)
        result = await self._call(
            settings,
            auth_provider,
            ids,
            fields=["sys_id", "number"],
            include_url=True,
        )

        base = settings.servicenow_instance_url
        assert result["data"]["records"] == [
            {
                "sys_id": policy.MASK_VALUE,
                "number": _id_row(i)["number"],
                "record_url": f"{base}/incident.do?sys_id={i}",
            }
            for i in ids
        ]
        assert result["data"]["unresolved_ids"] == []

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param({"sys_ids": [_rid(1), _rid(2), "XYZ"]}, id="bad-last-id"),
            pytest.param({"sys_ids": [_rid(1), "A" * 32]}, id="uppercase-id"),
            pytest.param({"sys_ids": []}, id="no-ids"),
            pytest.param({"sys_ids": [_rid(i) for i in range(1001)]}, id="1001-ids"),
            pytest.param({"fields": ["*"]}, id="star-field"),
            pytest.param({"fields": []}, id="empty-fields"),
            pytest.param({"fields": ["number", "bad field"]}, id="bad-field"),
            pytest.param({"table": "bad table"}, id="bad-table"),
            pytest.param({"table": min(DENIED_TABLES)}, id="denied-table"),
            pytest.param({"since": "2026-01-01"}, id="date-only"),
            pytest.param({"since": "2026-13-01 00:00:00"}, id="bad-month"),
            pytest.param({"since": "2026-02-30 00:00:00"}, id="bad-day"),
            pytest.param({"since": "2026-01-01 00:00:00Z"}, id="trailing-zone"),
            pytest.param({"since": f"{_SINCE}^ORactive=true"}, id="trailing-query"),
            pytest.param({"since": "2026-01-01T00:00:00"}, id="iso-separator"),
            pytest.param({"since": ""}, id="empty-since"),
        ],
    )
    async def test_invalid_requests_rejected_without_io(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        options: dict[str, Any],
    ) -> None:
        sys_ids = options.pop("sys_ids", [_rid(1)])
        result = await self._call(settings, auth_provider, sys_ids, **options)

        assert result["status"] == "error"
        assert not http_mock.calls

    async def test_since_bounds_every_batch(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        settings.max_row_limit = 2
        route = _ids_route()
        result = await self._call(
            settings, auth_provider, [_rid(i) for i in range(3)], since=_SINCE
        )

        assert result["status"] == "success"
        assert route.call_count == 2
        assert all(
            str(q).endswith(f"^sys_created_on>={_SINCE}")
            for q in _sent(route, "sysparm_query")
        )

    @pytest.mark.parametrize(
        ("since", "calls"),
        [pytest.param(None, 0, id="no-since"), pytest.param(_SINCE, 1, id="since")],
    )
    async def test_date_required_table_needs_since(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        since: str | None,
        calls: int,
    ) -> None:
        table = "syslog_transaction"
        assert table in settings.date_filter_required_table_set
        route = _ids_route(table=table)
        result = await self._call(
            settings, auth_provider, [_rid(1)], table=table, since=since
        )

        assert route.call_count == calls
        if calls:
            assert result["status"] == "success"
            assert result["data"]["records"] == [{"number": _id_row(_rid(1))["number"]}]
        else:
            assert result["status"] == "error"
            assert "date" in result["error"]["message"].lower()

    @pytest.mark.parametrize("status", [400, 500])
    async def test_batch_failure_returns_no_records_and_stops(
        self, settings: Settings, auth_provider: OAuthPKCEProvider, status: int
    ) -> None:
        failure = httpx2.Response(
            status, json={"error": {"message": "internal detail 7f3a"}}
        )
        route = _ids_route(fail_on=2, failure=failure)
        result = await self._call(
            settings, auth_provider, [_rid(i) for i in range(101)]
        )

        assert result["status"] == "error"
        assert result["data"] is None
        assert (
            result["error"]["message"]
            == "Batch 2 of 3 could not be read; no records were returned."
        )
        assert "7f3a" not in str(result)
        assert route.call_count == 2

    async def test_oversized_records_rejected_without_partial_result(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        _ids_route(pad=25000)
        result = await self._call(
            settings,
            auth_provider,
            [_rid(i) for i in range(100)],
            fields=["number", "description"],
        )

        assert result["status"] == "error"
        assert result["error"]["code"] == "PAGE_TOO_LARGE"
        assert result["data"] is None

    async def test_presentation_flattens_references_and_links_every_batch(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        settings.max_row_limit = 1
        ids = [_ID, "c" * 32]
        route = http_mock.get(f"{BASE_URL}/api/now/table/incident").mock(
            side_effect=lambda request: _page(
                [
                    {"sys_id": i, "caller_id": _USER_REF, "number": "unrequested"}
                    for i in _batch_ids(request)
                ],
                None,
            )
        )
        dictionary = _typed_dictionary(_TYPES)
        result = await self._call(
            settings,
            auth_provider,
            ids,
            dictionary=dictionary,
            fields=["caller_id"],
            reference_format="value",
            include_url=True,
        )

        base = settings.servicenow_instance_url
        assert result["data"]["records"] == [
            {"caller_id": _USER_ID, "record_url": f"{base}/incident.do?sys_id={i}"}
            for i in ids
        ]
        assert "warnings" not in result
        assert route.call_count == 2
        assert _sent(route, "sysparm_fields") == ["caller_id,sys_id"] * 2
        assert dictionary.get_all_fields.await_count == 1
