"""Tests for the unified ``record_write`` and ``record_apply`` tools."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import httpx2
import pytest

from servicenow_mcp.auth import OAuthPKCEProvider
from servicenow_mcp.capabilities.changes.models import StagedChange
from servicenow_mcp.capabilities.changes.store import PreviewTokenStore
from servicenow_mcp.capabilities.contracts import MAX_JSON_PAYLOAD_BYTES
from servicenow_mcp.capabilities.records._artifact import validate_ui_macro_xml
from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry
from servicenow_mcp.policy import DENIED_TABLES
from tests._mock_transport import http_mock
from tests.helpers import decode_response, get_tool_functions, preview_and_apply

if TYPE_CHECKING:
    from servicenow_mcp.capabilities.changes.models import StagedChange
    from servicenow_mcp.config import Settings


BASE_URL = "https://test.service-now.com"
METADATA_URL = f"{BASE_URL}/api/now/table/sys_dictionary"
TARGETED_FIELDS = "element,internal_type.name,max_length"
NO_MANDATORY_RESPONSE = httpx2.Response(200, json={"result": []})

SYS_ID_INC001 = "a" * 32
INCIDENT_URL = f"{BASE_URL}/api/now/table/incident"
RECORD_URL = f"{INCIDENT_URL}/{SYS_ID_INC001}"


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def auth_provider(settings: Settings) -> OAuthPKCEProvider:
    """OAuthPKCEProvider for the unified record_write test scope."""
    return OAuthPKCEProvider(settings)


def _register_and_get_tools(
    settings: Settings, auth_provider: OAuthPKCEProvider
) -> dict[str, Any]:
    """Register the unified record_write tools on a fresh MCP and return callables."""
    from mcp.server import MCPServer

    from tests.helpers import register_changes

    mcp = MCPServer("test")
    dictionary = AsyncMock(spec=DictionaryRegistry)
    dictionary.get_fields.return_value = []
    dictionary.get_chain.side_effect = lambda table: [table]
    register_changes(
        mcp, settings, auth_provider, frozenset({"records"}), dictionary=dictionary
    )
    return get_tool_functions(mcp)


def _incident_methods() -> list[str]:
    return [
        call.request.method
        for call in http_mock.calls
        if call.request.url.path.startswith("/api/now/table/incident")
    ]


# ---------------------------------------------------------------------------
# Action dispatch
# ---------------------------------------------------------------------------


class TestActionDispatch:
    """Cross-argument validation that runs before any HTTP call."""

    @pytest.mark.asyncio()
    async def test_unknown_action_returns_error(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_preview"](action="frobnicate", table="incident")
        result = decode_response(raw)
        assert result["status"] == "error"
        assert result["error"]["code"] == "INVALID_REQUEST"

    @pytest.mark.asyncio()
    async def test_create_action_requires_data(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_preview"](action="create", table="incident")
        result = decode_response(raw)
        assert result["status"] == "error"
        assert "data" in result["error"]["message"]

    @pytest.mark.asyncio()
    async def test_create_with_sys_id_returns_error(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_preview"](
            action="create",
            table="incident",
            sys_id=SYS_ID_INC001,
            data={"short_description": "x"},
        )
        result = decode_response(raw)
        assert result["status"] == "error"
        assert "sys_id" in result["error"]["message"]

    @pytest.mark.asyncio()
    async def test_update_requires_sys_id_and_data(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)

        raw = await tools["record_preview"](
            action="update", table="incident", data={"state": "2"}
        )
        assert decode_response(raw)["error"]["message"].find("sys_id") >= 0

        raw = await tools["record_preview"](
            action="update", table="incident", sys_id=SYS_ID_INC001
        )
        assert decode_response(raw)["error"]["message"].find("data") >= 0

    @pytest.mark.asyncio()
    async def test_delete_with_data_returns_error(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_preview"](
            action="delete", table="incident", sys_id=SYS_ID_INC001, data={"x": 1}
        )
        result = decode_response(raw)
        assert result["status"] == "error"
        assert "data" in result["error"]["message"]

    @pytest.mark.asyncio()
    async def test_missing_table_returns_error(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_preview"](action="create", data={"x": 1})
        result = decode_response(raw)
        assert result["status"] == "error"
        assert result["error"]["code"] == "INVALID_REQUEST"

    @pytest.mark.asyncio()
    async def test_oversized_data_payload_rejected_before_token_creation(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """Oversized JSON returns an error without allocating a preview token."""
        from servicenow_mcp.capabilities.changes import store as record_write_module

        # Patch PreviewTokenStore.create to detect any token-allocation attempt.
        # If the cap fires correctly, this never runs.
        created_tokens: list[StagedChange] = []

        original_create = record_write_module.PreviewTokenStore.create

        async def _spy_create(self: PreviewTokenStore, payload: StagedChange) -> str:
            created_tokens.append(payload)
            return await original_create(self, payload)

        with patch.object(record_write_module.PreviewTokenStore, "create", _spy_create):
            tools = _register_and_get_tools(settings, auth_provider)
            oversized_value = "x" * (MAX_JSON_PAYLOAD_BYTES + 1)
            payload = {"short_description": oversized_value}
            assert len(json.dumps(payload).encode("utf-8")) > MAX_JSON_PAYLOAD_BYTES
            raw = await tools["record_preview"](
                action="create", table="incident", data=payload
            )

        result = decode_response(raw)
        assert result["status"] == "error"
        assert str(MAX_JSON_PAYLOAD_BYTES) in result["error"]["message"]
        assert created_tokens == [], (
            "no preview token should be allocated for oversized payload"
        )


# ---------------------------------------------------------------------------
# Standard record write
# ---------------------------------------------------------------------------


class TestStandardRecordWrite:
    """Plain record writes against non-script-bearing table."""

    @pytest.mark.asyncio()
    async def test_create_preview_non_json_metadata_returns_context(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        metadata = http_mock.get(METADATA_URL).respond(
            200, content=b"", headers={"Content-Type": "text/html"}
        )
        tools = _register_and_get_tools(settings, auth_provider)
        with patch.object(
            PreviewTokenStore, "create", new_callable=AsyncMock
        ) as create_token:
            raw = await tools["record_preview"](
                action="create",
                table="clone_profile_preservers",
                data={
                    "profile": "daf3eaf4c3a707105cf89fcd2b01311c",
                    "preserver": "bdbe6ad30f0133002a56657eef767e07",
                    "source_table": "clone_profile",
                },
            )

        result = decode_response(raw)
        assert result["status"] == "error"
        assert result["error"]["message"].startswith(
            "Invalid JSON response from GET /api/now/table/sys_dictionary"
        )
        assert "HTTP 200" in result["error"]["message"]
        assert "Remote outcome unknown" not in result["error"]["message"]
        create_token.assert_not_awaited()
        assert metadata.called
        assert all(call.request.method == "GET" for call in http_mock.calls)

    @pytest.mark.asyncio()
    @pytest.mark.parametrize("body", [pytest.param(b"", id="empty")])
    async def test_create_apply_non_json_response_returns_context(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        body: bytes,
    ) -> None:
        http_mock.get(METADATA_URL).mock(return_value=NO_MANDATORY_RESPONSE)
        change = http_mock.post(f"{BASE_URL}/api/now/table/incident").respond(
            201,
            content=body,
            headers={"Content-Type": "text/html"},
        )
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await preview_and_apply(
            tools,
            "record_preview",
            action="create",
            table="incident",
            data={"short_description": "Test"},
        )

        result = decode_response(raw)
        assert result["status"] == "error"
        assert result["error"]["message"].startswith(
            "Invalid JSON response from POST /api/now/table/incident"
        )
        assert "HTTP 201" in result["error"]["message"]
        assert "Remote outcome unknown" in result["error"]["message"]
        assert "Verify remote outcome before retrying" in result["error"]["message"]
        assert "request was not replayed" in result["error"]["message"]
        assert "private response" not in result["error"]["message"]
        assert change.call_count == 1

    @pytest.mark.asyncio()
    async def test_update_apply_empty_response_warns_before_retry(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        http_mock.get(f"{BASE_URL}/api/now/table/incident/{SYS_ID_INC001}").respond(
            200,
            json={"result": {"sys_id": SYS_ID_INC001, "state": "1"}},
        )
        http_mock.get(METADATA_URL).mock(return_value=NO_MANDATORY_RESPONSE)
        change = http_mock.patch(
            f"{BASE_URL}/api/now/table/incident/{SYS_ID_INC001}"
        ).respond(200, content=b"")
        tools = _register_and_get_tools(settings, auth_provider)

        result = decode_response(
            await preview_and_apply(
                tools,
                "record_preview",
                action="update",
                table="incident",
                sys_id=SYS_ID_INC001,
                data={"state": "2"},
            ),
        )

        assert result["status"] == "error"
        assert (
            "Invalid JSON response from PATCH /api/now/table/incident/"
            in result["error"]["message"]
        )
        assert "Remote outcome unknown" in result["error"]["message"]
        assert "Verify remote outcome before retrying" in result["error"]["message"]
        assert change.call_count == 1
        assert _incident_methods() == ["GET", "GET", "PATCH"]

    @pytest.mark.asyncio()
    @pytest.mark.parametrize("status_code", [pytest.param(200, id="200")])
    async def test_create_apply_non_object_json_response_warns_before_retry(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        status_code: int,
    ) -> None:
        http_mock.get(METADATA_URL).mock(return_value=NO_MANDATORY_RESPONSE)
        change = http_mock.post(f"{BASE_URL}/api/now/table/incident").respond(
            status_code, json=[]
        )
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await preview_and_apply(
            tools,
            "record_preview",
            action="create",
            table="incident",
            data={"short_description": "Test"},
        )

        result = decode_response(raw)
        assert result["status"] == "error"
        assert result["error"]["message"].startswith(
            "Unexpected JSON response from POST /api/now/table/incident"
        )
        assert f"HTTP {status_code}" in result["error"]["message"]
        assert "Remote outcome unknown" in result["error"]["message"]
        assert "Verify remote outcome before retrying" in result["error"]["message"]
        assert change.call_count == 1

    @pytest.mark.asyncio()
    async def test_update_apply_non_object_json_response_warns_before_retry(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        http_mock.get(f"{BASE_URL}/api/now/table/incident/{SYS_ID_INC001}").respond(
            200,
            json={"result": {"sys_id": SYS_ID_INC001, "state": "1"}},
        )
        http_mock.get(METADATA_URL).mock(return_value=NO_MANDATORY_RESPONSE)
        change = http_mock.patch(
            f"{BASE_URL}/api/now/table/incident/{SYS_ID_INC001}"
        ).respond(200, json=[])
        tools = _register_and_get_tools(settings, auth_provider)

        result = decode_response(
            await preview_and_apply(
                tools,
                "record_preview",
                action="update",
                table="incident",
                sys_id=SYS_ID_INC001,
                data={"state": "2"},
            ),
        )

        assert result["status"] == "error"
        assert result["error"]["message"].startswith(
            "Unexpected JSON response from PATCH /api/now/table/incident/"
        )
        assert "Remote outcome unknown" in result["error"]["message"]
        assert "Verify remote outcome before retrying" in result["error"]["message"]
        assert change.call_count == 1
        assert _incident_methods() == ["GET", "GET", "PATCH"]

    @pytest.mark.asyncio()
    async def test_create_preview_returns_token(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        http_mock.get(METADATA_URL).mock(return_value=NO_MANDATORY_RESPONSE)
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_preview"](
            action="create",
            table="incident",
            data={"short_description": "Test", "state": "1"},
        )
        result = decode_response(raw)
        assert result["status"] == "success"
        assert result["data"]["action"] == "create"
        assert result["data"]["summary"]["table"] == "incident"
        assert "preview_token" in result["data"]
        assert result["data"]["summary"]["data"]["short_description"] == "Test"

    @pytest.mark.asyncio()
    async def test_create_apply_commits_once_and_reports_truncation(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        http_mock.get(METADATA_URL).mock(return_value=NO_MANDATORY_RESPONSE)
        payload = {"name": "Telefonabonnement"}
        created = {"sys_id": SYS_ID_INC001, **payload}
        change = http_mock.post(INCIDENT_URL).respond(201, json={"result": created})
        http_mock.get(RECORD_URL).respond(
            200, json={"result": {"sys_id": SYS_ID_INC001, "name": "Telefon"}}
        )
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await preview_and_apply(
            tools, "record_preview", action="create", table="incident", data=payload
        )
        result = decode_response(raw)
        assert result["status"] == "success"
        assert result["data"] == {
            "action": "create",
            "table": "incident",
            "sys_id": SYS_ID_INC001,
            "record": created,
            "verification": {
                "status": "mismatch",
                "fields": {
                    "name": {"status": "mismatch", "reason": "possible_truncation"}
                },
            },
        }
        assert _incident_methods() == ["POST", "GET"]
        assert json.loads(change.calls[0].request.content) == payload

    @pytest.mark.asyncio()
    async def test_create_preserves_malformed_response_id_without_following_it(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        http_mock.get(METADATA_URL).mock(return_value=NO_MANDATORY_RESPONSE)
        created = {"sys_id": "not/a/record/id", "short_description": "Test"}
        http_mock.post(INCIDENT_URL).respond(201, json={"result": created})
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await preview_and_apply(
                tools,
                "record_preview",
                action="create",
                table="incident",
                data={"short_description": "Test"},
            )
        )
        assert result["status"] == "success"
        assert result["data"] == {
            "action": "create",
            "table": "incident",
            "sys_id": created["sys_id"],
            "record": created,
            "verification": {"status": "unverified", "fields": {}},
        }
        assert _incident_methods() == ["POST"]

    @pytest.mark.asyncio()
    async def test_update_preview_includes_diff(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        current = {"sys_id": SYS_ID_INC001, "state": "1", "script": "one\ntwo\n"}
        http_mock.get(RECORD_URL).respond(200, json={"result": current})
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_preview"](
            action="update",
            table="incident",
            sys_id=SYS_ID_INC001,
            data={"state": "2", "script": "one\nthree"},
        )
        result = decode_response(raw)
        assert result["status"] == "success"
        assert result["data"]["summary"]["diff"] == {
            "state": {"old": "1", "new": "2"},
            "script": {"old": "one\ntwo\n", "new": "one\nthree"},
        }
        assert "preview_token" in result["data"]
        assert _incident_methods() == ["GET"]

    @pytest.mark.asyncio()
    async def test_delete_preview_stores_snapshot(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        http_mock.get(f"{BASE_URL}/api/now/table/incident/{SYS_ID_INC001}").mock(
            return_value=httpx2.Response(
                200,
                json={
                    "result": {
                        "sys_id": SYS_ID_INC001,
                        "short_description": "doomed",
                        "password": "s3cret",  # NOSONAR
                    },
                },
            ),
        )
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_preview"](
            action="delete", table="incident", sys_id=SYS_ID_INC001
        )
        result = decode_response(raw)
        assert result["status"] == "success"
        snap = result["data"]["summary"]["record_snapshot"]
        assert snap["short_description"] == "doomed"
        assert snap["password"] == "***MASKED***"  # NOSONAR

    @pytest.mark.asyncio()
    async def test_record_apply_consumes_token(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        # Phase 1: preview create
        http_mock.get(METADATA_URL).mock(return_value=NO_MANDATORY_RESPONSE)
        tools = _register_and_get_tools(settings, auth_provider)
        preview_raw = await tools["record_preview"](
            action="create",
            table="incident",
            data={"short_description": "Apply me"},
        )
        token = decode_response(preview_raw)["data"]["preview_token"]

        # Phase 2: apply
        created = {"sys_id": SYS_ID_INC001, "short_description": "Apply me"}
        http_mock.post(INCIDENT_URL).respond(201, json={"result": created})
        http_mock.get(RECORD_URL).respond(200, json={"result": created})
        raw = await tools["apply_change"](preview_token=token)
        result = decode_response(raw)
        assert result["status"] == "success"
        assert result["data"]["sys_id"] == SYS_ID_INC001
        assert result["data"]["verification"] == {"status": "verified", "fields": {}}

        # Token is single-use - second call must fail.
        raw2 = await tools["apply_change"](preview_token=token)
        assert decode_response(raw2)["status"] == "error"
        assert _incident_methods() == ["POST", "GET"]

    @pytest.mark.asyncio()
    async def test_record_apply_invalid_response_does_not_replay_write(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        http_mock.get(METADATA_URL).mock(return_value=NO_MANDATORY_RESPONSE)
        change = http_mock.post(f"{BASE_URL}/api/now/table/incident").respond(
            201, content=b""
        )
        tools = _register_and_get_tools(settings, auth_provider)
        preview = decode_response(
            await tools["record_preview"](
                action="create", table="incident", data={"short_description": "Test"}
            ),
        )
        token = preview["data"]["preview_token"]

        result = decode_response(await tools["apply_change"](preview_token=token))
        assert result["status"] == "error"
        assert "Remote outcome unknown" in result["error"]["message"]
        assert "Verify remote outcome before retrying" in result["error"]["message"]
        assert change.call_count == 1

        second = decode_response(await tools["apply_change"](preview_token=token))
        assert second["status"] == "error"
        assert "Invalid or expired preview token" in second["error"]["message"]
        assert change.call_count == 1

    @pytest.mark.asyncio()
    async def test_record_apply_unknown_token_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["apply_change"](preview_token="not-a-real-token")
        result = decode_response(raw)
        assert result["status"] == "error"
        assert "Invalid or expired" in result["error"]["message"]


class TestUnifiedDiffPreview:
    """Compact presentation must not change the staged write or stale checks."""

    @pytest.fixture()
    def tools(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> dict[str, Any]:
        return _register_and_get_tools(settings, auth_provider)

    async def _preview(
        self,
        tools: dict[str, Any],
        current: dict[str, Any],
        data: dict[str, Any],
        **options: int,
    ) -> dict[str, Any]:
        http_mock.get(RECORD_URL).respond(
            200, json={"result": {"sys_id": SYS_ID_INC001, **current}}
        )
        result = decode_response(
            await tools["record_preview"](
                action="update",
                table="incident",
                sys_id=SYS_ID_INC001,
                data=data,
                preview_format="unified_diff",
                **options,
            )
        )
        assert result["status"] == "success"
        assert _incident_methods() == ["GET"]
        return result["data"]

    async def test_one_line_preview_applies_entire_script(
        self, tools: dict[str, Any]
    ) -> None:
        original = "".join(f"line({i});\n" for i in range(1, 1001))
        data = {"script": original.replace("line(500);", "edit(500);")}
        preview = await self._preview(
            tools, {"script": original}, data, context_lines=1
        )
        assert preview["summary"] == {
            "table": "incident",
            "sys_id": SYS_ID_INC001,
            "diff": {
                "script": {
                    "format": "unified_diff",
                    "diff": (
                        "--- a/script\n+++ b/script\n@@ -499,3 +499,3 @@\n"
                        " line(499);\n-line(500);\n+edit(500);\n line(501);\n"
                    ),
                    "truncated": False,
                }
            },
        }

        before = {"sys_id": SYS_ID_INC001, "script": original}
        after = {"sys_id": SYS_ID_INC001, **data}
        http_mock.get(RECORD_URL).mock(
            side_effect=[
                httpx2.Response(200, json={"result": before}),
                httpx2.Response(200, json={"result": after}),
            ]
        )
        change = http_mock.patch(RECORD_URL).respond(
            200, json={"result": {"sys_id": SYS_ID_INC001}}
        )
        result = decode_response(
            await tools["apply_change"](preview_token=preview["preview_token"])
        )
        assert result["status"] == "success"
        assert result["data"]["verification"] == {"status": "verified", "fields": {}}
        assert _incident_methods() == ["GET", "GET", "PATCH", "GET"]
        assert json.loads(change.calls.last.request.content) == data

    async def test_unrelated_change_invalidates_preview(
        self, tools: dict[str, Any]
    ) -> None:
        current = {"script": "before\n", "state": "1"}
        preview = await self._preview(tools, current, {"script": "after\n"})
        http_mock.get(RECORD_URL).respond(
            200, json={"result": {"sys_id": SYS_ID_INC001, **current, "state": "2"}}
        )
        result = decode_response(
            await tools["apply_change"](preview_token=preview["preview_token"])
        )
        assert result["error"]["code"] == "STALE_PREVIEW"
        assert _incident_methods() == ["GET", "GET"]

    @pytest.mark.parametrize(
        "options,hunk",
        [
            ({"context_lines": 0}, "@@ -12 +12 @@\n-12\n+edited\n"),
            ({}, "@@ -9,7 +9,7 @@\n 9\n 10\n 11\n-12\n+edited\n 13\n 14\n 15\n"),
            (
                {"context_lines": 10},
                (
                    "@@ -2,21 +2,21 @@\n 2\n 3\n 4\n 5\n 6\n 7\n 8\n 9\n 10\n 11\n"
                    "-12\n+edited\n 13\n 14\n 15\n 16\n 17\n 18\n 19\n 20\n 21\n 22\n"
                ),
            ),
        ],
        ids=["zero", "default-three", "ten"],
    )
    async def test_context_window(
        self, tools: dict[str, Any], options: dict[str, int], hunk: str
    ) -> None:
        original = "".join(f"{i}\n" for i in range(1, 24))
        preview = await self._preview(
            tools,
            {"description": original},
            {"description": original.replace("12\n", "edited\n")},
            **options,
        )
        assert preview["summary"]["diff"]["description"] == {
            "format": "unified_diff",
            "diff": "--- a/description\n+++ b/description\n" + hunk,
            "truncated": False,
        }

    @pytest.mark.parametrize(
        "old,new,hunk",
        [
            ("", "", ""),
            ("same\n", "same\n", ""),
            ("", "added\n", "@@ -0,0 +1 @@\n+added\n"),
            ("gone\n", "", "@@ -1 +0,0 @@\n-gone\n"),
            ("x", "x\n", "@@ -1 +1 @@\n-x\n\\ No newline at end of file\n+x\n"),
            ("x\n", "x", "@@ -1 +1 @@\n-x\n+x\n\\ No newline at end of file\n"),
            (
                "x",
                "y",
                (
                    "@@ -1 +1 @@\n-x\n\\ No newline at end of file\n"
                    "+y\n\\ No newline at end of file\n"
                ),
            ),
        ],
    )
    async def test_empty_and_unterminated_text(
        self, tools: dict[str, Any], old: str, new: str, hunk: str
    ) -> None:
        preview = await self._preview(tools, {"script": old}, {"script": new})
        assert preview["summary"]["diff"]["script"] == {
            "format": "unified_diff",
            "diff": "--- a/script\n+++ b/script\n" + hunk if hunk else "",
            "truncated": False,
        }

    async def test_utf8_limit_keeps_complete_lines_per_field(
        self, tools: dict[str, Any]
    ) -> None:
        # With either field's header and the first addition, four bytes remain.
        first = "ø" * 16_360 + "\n"
        preview = await self._preview(
            tools,
            {"script": "", "markup": ""},
            {"script": first + "øø\n", "markup": first + "ø\n"},
        )
        diff = preview["summary"]["diff"]
        assert diff["script"] == {
            "format": "unified_diff",
            "diff": f"--- a/script\n+++ b/script\n@@ -0,0 +1,2 @@\n+{first}",
            "truncated": True,
        }
        assert diff["markup"] == {
            "format": "unified_diff",
            "diff": f"--- a/markup\n+++ b/markup\n@@ -0,0 +1,2 @@\n+{first}+ø\n",
            "truncated": False,
        }
        assert len(diff["markup"]["diff"].encode("utf-8")) == 32 * 1024

    async def test_masked_missing_and_non_text_values_keep_pairs(
        self, tools: dict[str, Any]
    ) -> None:
        masked = "***MASKED***"
        preview = await self._preview(
            tools,
            {
                "u_secret": "hidden before",
                "description": masked,
                "name": "visible before",
                "active": False,
                "order": 1,
                "state": "2",
                "u_payload": {"token": "before", "label": "a"},
            },
            {
                "u_secret": "hidden after",
                "description": "visible after",
                "name": masked,
                "u_missing": "new text",
                "active": True,
                "order": "2",
                "state": None,
                "u_payload": {"token": "after", "label": "b"},
            },
        )
        hidden = {"old": masked, "new": masked}
        assert preview["summary"]["diff"] == {
            "u_secret": hidden,
            "description": hidden,
            "name": hidden,
            "u_missing": {"old": "", "new": "new text"},
            "active": {"old": False, "new": True},
            "order": {"old": 1, "new": "2"},
            "state": {"old": "2", "new": None},
            "u_payload": {
                "old": {"token": masked, "label": "a"},
                "new": {"token": masked, "label": "b"},
            },
        }


class TestRecordVerification:
    """Compare submitted fields with storage after a confirmed mutation."""

    async def _apply_update(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        submitted: dict[str, Any],
        stored: dict[str, Any],
    ) -> dict[str, Any]:
        from mcp.server import MCPServer

        from tests.helpers import register_changes

        types = {
            "active": "boolean",
            "caller_id": "reference",
            "order": "integer",
            "u_amount": "decimal",
            "u_ratio": "float",
        }
        http_mock.get(f"{BASE_URL}/api/now/table/sys_db_object").respond(
            200, json={"result": [{"super_class.name": ""}]}
        )
        http_mock.get(METADATA_URL).respond(
            200,
            json={
                "result": [
                    {"element": name, "internal_type.name": types.get(name, "string")}
                    for name in submitted
                ]
            },
        )
        before = httpx2.Response(200, json={"result": {"sys_id": SYS_ID_INC001}})
        after = httpx2.Response(
            200, json={"result": {"sys_id": SYS_ID_INC001, **stored}}
        )
        reads = http_mock.get(RECORD_URL).mock(side_effect=[before, before, after])
        http_mock.patch(RECORD_URL).respond(
            200, json={"result": {"sys_id": SYS_ID_INC001, "sys_mod_count": "1"}}
        )
        mcp = MCPServer("test")
        register_changes(mcp, settings, auth_provider, frozenset({"records"}))
        result = decode_response(
            await preview_and_apply(
                get_tool_functions(mcp),
                "record_preview",
                action="update",
                table="incident",
                sys_id=SYS_ID_INC001,
                data=submitted,
            )
        )
        assert result["status"] == "success"
        assert _incident_methods() == ["GET", "GET", "PATCH", "GET"]
        assert reads.calls.last.request.url.params["sysparm_display_value"] == "false"
        assert result["data"]["record"] == {
            "sys_id": SYS_ID_INC001,
            "sys_mod_count": "1",
        }
        return result["data"]["verification"]

    @pytest.mark.parametrize(
        "submitted,stored",
        [
            (True, "1"),
            (1, "true"),
            ("1", True),
            ("true", 1),
            (False, "0"),
            (0, "false"),
            ("0", False),
            ("false", 0),
        ],
    )
    async def test_verifies_dictionary_booleans_and_reference_values(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        submitted: bool | int | str,
        stored: bool | int | str,
    ) -> None:
        caller = "b" * 32
        verification = await self._apply_update(
            settings,
            auth_provider,
            {"active": submitted, "caller_id": caller},
            {
                "active": stored,
                "caller_id": {"value": caller, "display_value": "Label"},
                "sys_mod_count": "2",
            },
        )
        assert verification == {"status": "verified", "fields": {}}

    @pytest.mark.parametrize(
        "submitted,stored",
        [
            ({"order": 100}, {"order": "100"}),
            ({"order": "007"}, {"order": "7"}),
            ({"u_amount": 1.5}, {"u_amount": "1.50"}),
            ({"u_amount": "2.00"}, {"u_amount": "2"}),
            ({"u_ratio": 1e-7}, {"u_ratio": "0.0000001"}),
        ],
    )
    async def test_verifies_dictionary_number_encodings(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        submitted: dict[str, Any],
        stored: dict[str, Any],
    ) -> None:
        verification = await self._apply_update(
            settings, auth_provider, submitted, stored
        )
        assert verification == {"status": "verified", "fields": {}}

    async def test_changed_numbers_and_numeric_text_stay_mismatched(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        verification = await self._apply_update(
            settings,
            auth_provider,
            {"order": 100, "u_amount": "1.5", "name": "1.50"},
            {"order": "10", "u_amount": "", "name": "1.5"},
        )
        changed = {"status": "mismatch", "reason": "value_changed"}
        truncated = {"status": "mismatch", "reason": "possible_truncation"}
        assert verification["fields"] == {
            "order": changed,
            "u_amount": changed,
            "name": truncated,
        }

    async def test_non_reference_objects_with_matching_value_remain_unverified(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        verification = await self._apply_update(
            settings,
            auth_provider,
            {"u_payload": {"value": "x", "other": "before"}},
            {"u_payload": {"value": "x", "other": "after"}},
        )
        assert verification == {
            "status": "unverified",
            "fields": {"u_payload": {"status": "unverified", "reason": "not_visible"}},
        }

    async def test_mismatch_wins_and_only_submitted_deviations_are_reported(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        caller = "b" * 32
        verification = await self._apply_update(
            settings,
            auth_provider,
            {
                "active": True,
                "caller_id": caller,
                "name": "true",
                "description": "one\r\ntwo",
                "short_description": " leading",
                "u_trailing": "trailing ",
                "u_cleared": "text",
                "u_matching": " unchanged\n",
                "u_missing": "not returned",
            },
            {
                "active": "0",
                "caller_id": {"value": "c" * 32, "display_value": caller},
                "name": "1",
                "description": "one\ntwo",
                "short_description": "leading",
                "u_trailing": "trailing",
                "u_cleared": "",
                "u_matching": " unchanged\n",
                "sys_mod_count": "2",
            },
        )
        changed = {"status": "mismatch", "reason": "value_changed"}
        assert verification == {
            "status": "mismatch",
            "fields": {
                "active": changed,
                "caller_id": changed,
                "name": changed,
                "description": changed,
                "short_description": changed,
                "u_trailing": {"status": "mismatch", "reason": "possible_truncation"},
                "u_cleared": changed,
                "u_missing": {"status": "unverified", "reason": "not_visible"},
            },
        }

    async def test_masked_and_missing_fields_cannot_be_verified(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        verification = await self._apply_update(
            settings,
            auth_provider,
            {
                "u_secret": "example",
                "description": "sample",
                "name": None,
                "state": "2",
            },
            {"u_secret": "example", "description": "***MASKED***", "state": "2"},
        )
        hidden = {"status": "unverified", "reason": "not_visible"}
        assert verification == {
            "status": "unverified",
            "fields": {"u_secret": hidden, "description": hidden, "name": hidden},
        }

    @pytest.mark.parametrize(
        "readback,status",
        [
            pytest.param(
                httpx2.Response(200, json={"result": {"sys_id": SYS_ID_INC001}}),
                "mismatch",
                id="still-visible",
            ),
            pytest.param(httpx2.Response(404), "not_visible", id="not-visible"),
            pytest.param(httpx2.Response(403), "unverified", id="forbidden"),
            pytest.param(httpx2.ReadTimeout("timeout"), "unverified", id="timeout"),
        ],
    )
    async def test_delete_reports_visibility_after_one_write(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        readback: httpx2.Response | httpx2.ReadTimeout,
        status: str,
    ) -> None:
        before = httpx2.Response(200, json={"result": {"sys_id": SYS_ID_INC001}})
        http_mock.get(RECORD_URL).mock(side_effect=[before, before, readback])
        http_mock.delete(RECORD_URL).respond(204)
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await preview_and_apply(
                tools,
                "record_preview",
                action="delete",
                table="incident",
                sys_id=SYS_ID_INC001,
            )
        )
        assert result["status"] == "success"
        assert result["data"] == {
            "action": "delete",
            "table": "incident",
            "sys_id": SYS_ID_INC001,
            "deleted": True,
            "verification": {"status": status, "fields": {}},
        }
        assert _incident_methods() == ["GET", "GET", "DELETE", "GET"]


class TestRecordFieldLengths:
    """Use the real dictionary cache and declare fields only on the parent table."""

    @pytest.fixture()
    def field_row(self) -> dict[str, Any]:
        return {"element": "name", "internal_type.name": "string", "max_length": "40"}

    @pytest.fixture()
    def tools(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        field_row: dict[str, Any],
    ) -> dict[str, Any]:
        from mcp.server import MCPServer

        from tests.helpers import register_changes

        def objects(request: httpx2.Request) -> httpx2.Response:
            query = request.url.params["sysparm_query"]
            parent = "task" if query == "name=incident" else ""
            row = {"super_class": parent, "super_class.name": parent}
            return httpx2.Response(200, json={"result": [row]})

        def fields(request: httpx2.Request) -> httpx2.Response:
            params = request.url.params
            inherited = params["sysparm_query"].startswith("name=task^")
            targeted = params["sysparm_fields"] == TARGETED_FIELDS
            rows = [field_row] if inherited and targeted else []
            return httpx2.Response(200, json={"result": rows})

        http_mock.get(f"{BASE_URL}/api/now/table/sys_db_object").mock(
            side_effect=objects
        )
        http_mock.get(METADATA_URL).mock(side_effect=fields)
        mcp = MCPServer("test")
        register_changes(mcp, settings, auth_provider, frozenset({"records"}))
        return get_tool_functions(mcp)

    async def _create(
        self, tools: dict[str, Any], field: str, value: int | str, stored: object
    ) -> dict[str, Any]:
        payload = {field: value}
        change = http_mock.post(INCIDENT_URL).respond(
            201, json={"result": {"sys_id": SYS_ID_INC001}}
        )
        http_mock.get(RECORD_URL).respond(
            200, json={"result": {"sys_id": SYS_ID_INC001, field: stored}}
        )
        result = decode_response(
            await preview_and_apply(
                tools, "record_preview", action="create", table="incident", data=payload
            )
        )
        assert result["status"] == "success"
        assert _incident_methods() == ["POST", "GET"]
        assert json.loads(change.calls.last.request.content) == payload
        return result["data"]["verification"]

    @pytest.mark.parametrize(
        "field,internal_type,limit,value",
        [
            ("name", "string", "40", "a" * 39 + "ø"),
            ("name", "string", 1, 123),
            ("script", "script", 1, "run();"),
            ("xml", "xml", 1, "<root/>"),
            ("caller_id", "reference", 1, "b" * 32),
        ],
    )
    async def test_create_sends_allowed_values_unchanged(
        self,
        tools: dict[str, Any],
        field_row: dict[str, Any],
        field: str,
        internal_type: str,
        limit: int | str,
        value: int | str,
    ) -> None:
        field_row.update(
            {"element": field, "internal_type.name": internal_type, "max_length": limit}
        )
        stored = {"value": value} if internal_type == "reference" else value
        verification = await self._create(tools, field, value, stored)
        assert verification == {"status": "verified", "fields": {}}

    @pytest.mark.parametrize(
        "action,sys_id", [("create", None), ("update", SYS_ID_INC001)]
    )
    async def test_preview_rejects_overlong_name_before_staging(
        self, tools: dict[str, Any], action: str, sys_id: str | None
    ) -> None:
        name = "a" * 39 + "ø "
        with patch.object(
            PreviewTokenStore, "create", new_callable=AsyncMock
        ) as create_token:
            result = decode_response(
                await tools["record_preview"](
                    action=action, table="incident", sys_id=sys_id, data={"name": name}
                )
            )
        assert result["status"] == "error"
        assert result["error"]["code"] == "FIELD_LENGTH_EXCEEDED"
        assert result["error"]["outcome"] == {
            "field": "name",
            "max_length": 40,
            "provided_length": 41,
        }
        assert name not in json.dumps(result, ensure_ascii=False)
        create_token.assert_not_awaited()
        assert all(call.request.method == "GET" for call in http_mock.calls)

    async def test_apply_rechecks_reduced_limit_and_consumes_token(
        self, tools: dict[str, Any], field_row: dict[str, Any]
    ) -> None:
        http_mock.get(RECORD_URL).respond(
            200, json={"result": {"sys_id": SYS_ID_INC001}}
        )
        name = "x" * 35
        preview = decode_response(
            await tools["record_preview"](
                action="update",
                table="incident",
                sys_id=SYS_ID_INC001,
                data={"name": name},
            )
        )
        token = preview["data"]["preview_token"]
        field_row["max_length"] = 30
        result = decode_response(await tools["apply_change"](preview_token=token))
        assert result["status"] == "error"
        assert result["error"]["code"] == "FIELD_LENGTH_EXCEEDED"
        assert result["error"]["outcome"] == {
            "field": "name",
            "max_length": 30,
            "provided_length": 35,
        }
        assert name not in json.dumps(result)
        replay = decode_response(await tools["apply_change"](preview_token=token))
        assert replay["error"]["code"] == "PREVIEW_EXPIRED"
        assert all(call.request.method == "GET" for call in http_mock.calls)

    @pytest.mark.parametrize(
        "limit", [pytest.param(None, id="missing"), "bad", "0", -1, True, 1.5, "1.5"]
    )
    async def test_unusable_limit_preserves_truncation_detection(
        self, tools: dict[str, Any], field_row: dict[str, Any], limit: object
    ) -> None:
        if limit is None:
            del field_row["max_length"]
        else:
            field_row["max_length"] = limit
        verification = await self._create(tools, "name", "Telefonabonnement", "Telefon")
        assert verification == {
            "status": "mismatch",
            "fields": {"name": {"status": "mismatch", "reason": "possible_truncation"}},
        }


class TestMandatoryFieldValues:
    """Mandatory checks distinguish missing values from supplied false and zero."""

    @pytest.mark.parametrize("preview", [pytest.param(True, id="True")])
    async def test_false_and_zero_are_supplied(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        preview: bool,
    ) -> None:
        payload = {"active": False, "order": 0}
        http_mock.get(METADATA_URL).respond(
            200,
            json={
                "result": [{"element": name, "mandatory": "true"} for name in payload]
            },
        )
        created = {"sys_id": SYS_ID_INC001, **payload}
        change = http_mock.post(INCIDENT_URL).respond(201, json={"result": created})
        http_mock.get(RECORD_URL).respond(200, json={"result": created})
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await (
                tools["record_preview"](action="create", table="incident", data=payload)
                if preview
                else preview_and_apply(
                    tools,
                    "record_preview",
                    action="create",
                    table="incident",
                    data=payload,
                )
            ),
        )
        assert result["status"] == "success"
        if preview:
            assert result["data"]["summary"]["data"]["active"] is False
            assert result["data"]["summary"]["data"]["order"] == 0
            assert not change.called
            raw = await tools["apply_change"](
                preview_token=result["data"]["preview_token"]
            )
            result = decode_response(raw)
            assert result["status"] == "success"
        assert result["data"]["verification"] == {"status": "verified", "fields": {}}
        assert _incident_methods() == ["POST", "GET"]
        submitted = json.loads(change.calls[0].request.content)
        assert submitted["active"] is False
        assert submitted["order"] == 0
        assert type(submitted["order"]) is int

    @pytest.mark.parametrize(
        "preview,payload", [pytest.param(True, {"name": None}, id="null-True")]
    )
    async def test_missing_values_block_create(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        preview: bool,
        payload: dict[str, Any],
    ) -> None:
        http_mock.get(METADATA_URL).respond(
            200, json={"result": [{"element": "name", "mandatory": "true"}]}
        )
        tools = _register_and_get_tools(settings, auth_provider)
        with patch.object(
            PreviewTokenStore, "create", new_callable=AsyncMock
        ) as create_token:
            result = decode_response(
                await tools["record_preview"](
                    action="create", table="incident", data=payload
                )
            )
        assert result["status"] == "error"
        assert result["error"]["missing_fields"] == ["name"]
        create_token.assert_not_awaited()
        assert all(call.request.method == "GET" for call in http_mock.calls)


class TestInheritedMandatoryFields:
    """Create checks resolve mandatory fields child-first before any write."""

    @pytest.mark.parametrize(
        "preview,child_mandatory", [pytest.param(True, "false", id="false-True")]
    )
    async def test_inherited_mandatory_and_child_overrides(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        preview: bool,
        child_mandatory: str | None,
    ) -> None:
        from mcp.server import MCPServer

        from tests.helpers import register_changes

        def objects(request: httpx2.Request) -> httpx2.Response:
            parent = (
                "u_parent"
                if request.url.params["sysparm_query"] == "name=u_child"
                else ""
            )
            return httpx2.Response(200, json={"result": [{"super_class.name": parent}]})

        def fields(request: httpx2.Request) -> httpx2.Response:
            if request.url.params.get("sysparm_fields") == TARGETED_FIELDS:
                return httpx2.Response(
                    200,
                    json={
                        "result": [
                            {"element": "script", "internal_type.name": "script"}
                        ]
                    },
                )
            is_child = request.url.params["sysparm_query"].startswith("name=u_child^")
            rows = (
                []
                if is_child and child_mandatory is None
                else [
                    {
                        "element": "name",
                        "mandatory": child_mandatory if is_child else "true",
                    },
                ]
            )
            return httpx2.Response(200, json={"result": rows})

        http_mock.get(f"{BASE_URL}/api/now/table/sys_db_object").mock(
            side_effect=objects
        )
        http_mock.get(METADATA_URL).mock(side_effect=fields)
        change = http_mock.post(f"{BASE_URL}/api/now/table/u_child").respond(
            201,
            json={"result": {"sys_id": SYS_ID_INC001}},
        )
        mcp = MCPServer("test")
        register_changes(mcp, settings, auth_provider, frozenset({"records"}))
        with patch.object(
            PreviewTokenStore, "create", new_callable=AsyncMock, return_value="preview"
        ) as create_token:
            result = decode_response(
                await get_tool_functions(mcp)["record_preview"](
                    action="create",
                    table="u_child",
                    data={"script": "run();"},
                ),
            )
        if child_mandatory == "false":
            assert result["status"] == "success"
            assert create_token.await_count == 1
            assert change.call_count == 0
        else:
            assert result["status"] == "error"
            assert result["error"]["missing_fields"] == ["name"]
            create_token.assert_not_awaited()
            assert not change.called

    @pytest.mark.parametrize(
        "preview,status_code", [pytest.param(True, 401, id="401-True")]
    )
    async def test_parent_metadata_error_blocks_create(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        preview: bool,
        status_code: int,
    ) -> None:
        from mcp.server import MCPServer

        from tests.helpers import register_changes

        def objects(request: httpx2.Request) -> httpx2.Response:
            parent = (
                "u_parent"
                if request.url.params["sysparm_query"] == "name=u_child"
                else ""
            )
            return httpx2.Response(200, json={"result": [{"super_class.name": parent}]})

        def fields(request: httpx2.Request) -> httpx2.Response:
            if request.url.params["sysparm_query"].startswith("name=u_parent^"):
                return httpx2.Response(
                    status_code, json={"error": {"message": "Unavailable"}}
                )
            return httpx2.Response(
                200,
                json={
                    "result": [{"element": "script", "internal_type.name": "script"}]
                },
            )

        http_mock.get(f"{BASE_URL}/api/now/table/sys_db_object").mock(
            side_effect=objects
        )
        http_mock.get(METADATA_URL).mock(side_effect=fields)
        mcp = MCPServer("test")
        register_changes(mcp, settings, auth_provider, frozenset({"records"}))
        with patch.object(
            PreviewTokenStore, "create", new_callable=AsyncMock
        ) as create_token:
            result = decode_response(
                await get_tool_functions(mcp)["record_preview"](
                    action="create",
                    table="u_child",
                    data={"script": "run();"},
                ),
            )
        assert result["status"] == "error"
        create_token.assert_not_awaited()
        assert all(call.request.method == "GET" for call in http_mock.calls)

    async def test_apply_rechecks_inherited_mandatory_fields(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        from mcp.server import MCPServer

        from tests.helpers import register_changes

        def objects(request: httpx2.Request) -> httpx2.Response:
            parent = (
                "u_parent"
                if request.url.params["sysparm_query"] == "name=u_child"
                else ""
            )
            return httpx2.Response(200, json={"result": [{"super_class.name": parent}]})

        http_mock.get(f"{BASE_URL}/api/now/table/sys_db_object").mock(
            side_effect=objects
        )
        metadata = http_mock.get(METADATA_URL).respond(200, json={"result": []})
        mcp = MCPServer("test")
        register_changes(mcp, settings, auth_provider, frozenset({"records"}))
        tools = get_tool_functions(mcp)
        preview = decode_response(
            await tools["record_preview"](action="create", table="u_child", data={})
        )

        def fields(request: httpx2.Request) -> httpx2.Response:
            rows = (
                [{"element": "name", "mandatory": "true"}]
                if request.url.params["sysparm_query"].startswith("name=u_parent^")
                else []
            )
            return httpx2.Response(200, json={"result": rows})

        metadata.mock(side_effect=fields)
        result = decode_response(
            await tools["apply_change"](preview_token=preview["data"]["preview_token"])
        )
        assert result["status"] == "error"
        assert result["error"]["missing_fields"] == ["name"]
        assert all(call.request.method == "GET" for call in http_mock.calls)


# ---------------------------------------------------------------------------
# Policy gates
# ---------------------------------------------------------------------------


class TestPolicyGates:
    """Defense-in-depth checks: denied tables, prod env, sys_id format."""

    @pytest.mark.asyncio()
    async def test_denied_table_returns_error(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        denied = next(iter(DENIED_TABLES))
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_preview"](
            action="create", table=denied, data={"x": 1}
        )
        result = decode_response(raw)
        assert result["status"] == "error"

    @pytest.mark.asyncio()
    async def test_production_blocks_writes_with_proper_settings(
        self,
        prod_settings: Settings,
        prod_auth_provider: OAuthPKCEProvider,
    ) -> None:
        tools = _register_and_get_tools(prod_settings, prod_auth_provider)
        raw = await tools["record_preview"](
            action="create", table="incident", data={"short_description": "x"}
        )
        result = decode_response(raw)
        assert result["status"] == "error"
        assert "production" in result["error"]["message"].lower()

    @pytest.mark.asyncio()
    async def test_invalid_sys_id_format_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_preview"](
            action="update",
            table="incident",
            sys_id="not-a-real-sys-id",
            data={"state": "2"},
        )
        result = decode_response(raw)
        assert result["status"] == "error"
        assert "sys_id" in result["error"]["message"].lower()


# ---------------------------------------------------------------------------
# ui_macro / XML validation
# ---------------------------------------------------------------------------


class TestUIMacroXMLValidation:
    """XML validation fires when the detected field has ``internal_type == 'xml'``."""

    def test_validate_ui_macro_xml_accepts_jelly_root(self) -> None:
        jelly = '<j:jelly xmlns:j="jelly:core" xmlns:g="glide" xmlns:g2="null"><g:evaluate>1</g:evaluate></j:jelly>'
        assert validate_ui_macro_xml(jelly) is None

    def test_validate_ui_macro_xml_rejects_malformed(self) -> None:
        bad = "<unclosed>"
        error = validate_ui_macro_xml(bad)
        assert error is not None
        assert "XML content is not well-formed" in error
