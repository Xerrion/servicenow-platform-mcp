"""Tests for the ``record_read`` tool group."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx2
import pytest

from servicenow_mcp.auth import OAuthPKCEProvider
from servicenow_mcp.platform.metadata._dictionary import (
    DictionaryField,
    DictionaryRegistry,
    ScriptField,
)
from tests._mock_transport import http_mock
from tests.helpers import decode_response, get_tool_functions

if TYPE_CHECKING:
    from servicenow_mcp.config import Settings


BASE_URL = "https://test.service-now.com"
SYS_ID_BR = "a" * 32
SYS_DICT_URL = f"{BASE_URL}/api/now/table/sys_dictionary"
SYS_DB_OBJECT_URL = f"{BASE_URL}/api/now/table/sys_db_object"


@pytest.fixture()
def auth_provider(settings: Settings) -> OAuthPKCEProvider:
    """OAuthPKCEProvider for the unified record_read test scope."""
    return OAuthPKCEProvider(settings)


def _register_and_get_tools(
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
    dictionary: DictionaryRegistry | None = None,
) -> dict[str, Any]:
    """Register the unified ``record_read`` tool on a fresh MCP and return callables."""
    from mcp.server import MCPServer

    from servicenow_mcp.mcp.tools.record_read import register_tools

    mcp = MCPServer("test")
    register_tools(mcp, settings, auth_provider, dictionary=dictionary)
    return get_tool_functions(mcp)


def _stub_dictionary(
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
    field_names: list[str],
    script_names: list[str] | None = None,
) -> DictionaryRegistry:
    """Return a dictionary registry with deterministic field discovery."""
    dictionary = DictionaryRegistry(settings, auth_provider)
    all_fields = [
        DictionaryField(
            name=name, internal_type="string", attributes="", inherited_from=None
        )
        for name in field_names
    ]
    scripts = [
        ScriptField(
            name=name, internal_type="script", inherited_from=None, via_heuristic=False
        )
        for name in (script_names or [])
    ]
    dictionary.get_all_fields = AsyncMock(return_value=all_fields)  # type: ignore[method-assign]
    dictionary.get_script_fields = AsyncMock(return_value=scripts)  # type: ignore[method-assign]
    return dictionary


class TestArgumentValidation:
    """Cross-argument validation runs before any HTTP call."""

    @pytest.mark.asyncio()
    async def test_missing_table_returns_error(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_read"](table="", sys_id=SYS_ID_BR)
        result = decode_response(raw)
        assert result["status"] == "error"
        assert "table is required" in result["error"]["message"]

    @pytest.mark.asyncio()
    async def test_both_sys_id_and_name_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_read"](
            table="sys_script", sys_id=SYS_ID_BR, name="BR1"
        )
        result = decode_response(raw)
        assert result["status"] == "error"
        assert "exactly one of sys_id or name" in result["error"]["message"]

    @pytest.mark.asyncio()
    async def test_neither_sys_id_nor_name_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_read"](table="sys_script")
        result = decode_response(raw)
        assert result["status"] == "error"
        assert "exactly one of sys_id or name" in result["error"]["message"]


class TestSysIdLookup:
    """Happy/error paths when ``sys_id`` is supplied."""

    @pytest.mark.parametrize("fields", [pytest.param(["correlation_id"], id="fields1")])
    async def test_envelope_omits_selection_metadata(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        fields: str,
    ) -> None:
        dictionary = _stub_dictionary(
            settings, auth_provider, ["sys_id", "name", "correlation_id"]
        )
        record = {"sys_id": SYS_ID_BR, "correlation_id": "external-record-id"}
        http_mock.get(f"{BASE_URL}/api/now/table/incident/{SYS_ID_BR}").respond(
            200, json={"result": record}
        )
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        result = decode_response(
            await tools["record_read"](
                table="incident", sys_id=SYS_ID_BR, fields=fields
            )
        )
        assert result["status"] == "success"
        assert "selection" not in result
        assert result["data"]["record"]["correlation_id"] == "external-record-id"

    @pytest.mark.asyncio()
    async def test_sys_id_happy_path(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        dictionary = _stub_dictionary(
            settings,
            auth_provider,
            ["sys_id", "name", "sys_updated_on", "script"],
            ["script"],
        )
        route = http_mock.get(f"{BASE_URL}/api/now/table/sys_script/{SYS_ID_BR}").mock(
            return_value=httpx2.Response(
                200,
                json={
                    "result": {
                        "sys_id": SYS_ID_BR,
                        "name": "BR1",
                        "script": "gs.info('hi');",
                    },
                },
            ),
        )

        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        raw = await tools["record_read"](table="sys_script", sys_id=SYS_ID_BR)
        result = decode_response(raw)
        assert result["status"] == "success"

        data = result["data"]
        assert data["table"] == "sys_script"
        assert data["sys_id"] == SYS_ID_BR
        assert data["record"]["name"] == "BR1"
        names = [f["name"] for f in data["script_fields"]]
        assert names == ["script"]
        assert data["script_fields"][0]["internal_type"] == "script"
        assert data["script_fields"][0]["via_heuristic"] is False
        assert (
            route.calls.last.request.url.params["sysparm_fields"]
            == "sys_id,name,sys_updated_on,script"
        )
        assert data["record"] == {
            "sys_id": SYS_ID_BR,
            "name": "BR1",
            "script": "gs.info('hi');",
        }
        assert "selection" not in result

    @pytest.mark.asyncio()
    async def test_sensitive_field_masked(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        dictionary = _stub_dictionary(
            settings,
            auth_provider,
            ["sys_id", "password", "script"],
            ["script"],
        )
        http_mock.get(f"{BASE_URL}/api/now/table/sys_script/{SYS_ID_BR}").mock(
            return_value=httpx2.Response(
                200,
                json={
                    "result": {
                        "sys_id": SYS_ID_BR,
                        "name": "BR1",
                        "password": "s3cret",  # NOSONAR - test-only dummy
                    },
                },
            ),
        )

        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        raw = await tools["record_read"](
            table="sys_script", sys_id=SYS_ID_BR, fields=["password"]
        )
        result = decode_response(raw)
        assert result["status"] == "success"
        assert result["data"]["record"]["password"] == "***MASKED***"  # NOSONAR
        assert "selection" not in result

    @pytest.mark.asyncio()
    async def test_star_returns_full_masked_record(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        dictionary = _stub_dictionary(
            settings, auth_provider, ["sys_id", "name", "password"]
        )
        route = http_mock.get(f"{BASE_URL}/api/now/table/sys_script/{SYS_ID_BR}").mock(
            return_value=httpx2.Response(
                200,
                json={
                    "result": {"sys_id": SYS_ID_BR, "name": "BR1", "password": "secret"}
                },
            ),
        )
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        result = decode_response(
            await tools["record_read"](table="sys_script", sys_id=SYS_ID_BR, fields="*")
        )

        assert result["status"] == "success"
        assert result["data"]["record"]["password"] == "***MASKED***"
        assert "sysparm_fields" not in route.calls.last.request.url.params
        assert "selection" not in result

    @pytest.mark.asyncio()
    async def test_unknown_field_returns_error_before_record_io(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        dictionary = _stub_dictionary(settings, auth_provider, ["sys_id", "name"])
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        result = decode_response(
            await tools["record_read"](
                table="sys_script", sys_id=SYS_ID_BR, fields=["missing"]
            )
        )

        assert result["status"] == "error"
        assert "Unknown field" in result["error"]["message"]
        assert not http_mock.calls

    @pytest.mark.asyncio()
    async def test_invalid_field_returns_error_before_dictionary_io(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["record_read"](
                table="sys_script", sys_id=SYS_ID_BR, fields=["bad-field"]
            )
        )

        assert result["status"] == "error"
        assert "Invalid field projection" in result["error"]["message"]
        assert not http_mock.calls

    @pytest.mark.asyncio()
    async def test_invalid_sys_id_format_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_read"](table="sys_script", sys_id="not-a-real-id")
        result = decode_response(raw)
        assert result["status"] == "error"
        assert "sys_id" in result["error"]["message"].lower()


class TestNameLookup:
    """Happy/error paths when ``name`` is supplied."""

    @pytest.mark.asyncio()
    async def test_name_happy_path(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        dictionary = _stub_dictionary(
            settings,
            auth_provider,
            ["sys_id", "name", "sys_updated_on", "script"],
            ["script"],
        )
        # name=BR1 query returns exactly one record
        http_mock.get(f"{BASE_URL}/api/now/table/sys_script").mock(
            return_value=httpx2.Response(
                200,
                json={"result": [{"sys_id": SYS_ID_BR, "name": "BR1"}]},
                headers={"X-Total-Count": "1"},
            ),
        )
        http_mock.get(f"{BASE_URL}/api/now/table/sys_script/{SYS_ID_BR}").mock(
            return_value=httpx2.Response(
                200,
                json={"result": {"sys_id": SYS_ID_BR, "name": "BR1", "script": "// x"}},
            ),
        )

        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        raw = await tools["record_read"](table="sys_script", name="BR1")
        result = decode_response(raw)
        assert result["status"] == "success"
        assert result["data"]["sys_id"] == SYS_ID_BR
        assert result["data"]["record"]["name"] == "BR1"
        list_call = next(
            call
            for call in http_mock.calls
            if call.request.url.path.endswith("/sys_script")
        )
        assert list_call.request.url.params["sysparm_fields"] == "sys_id"

    @pytest.mark.asyncio()
    async def test_name_no_match_returns_error(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        dictionary = _stub_dictionary(settings, auth_provider, ["sys_id", "name"])
        http_mock.get(f"{BASE_URL}/api/now/table/sys_script").mock(
            return_value=httpx2.Response(
                200, json={"result": []}, headers={"X-Total-Count": "0"}
            ),
        )
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        raw = await tools["record_read"](table="sys_script", name="missing")
        result = decode_response(raw)
        assert result["status"] == "error"
        assert "No record found" in result["error"]["message"]

    @pytest.mark.parametrize(
        "record",
        [pytest.param({}, id="record0"), pytest.param({"sys_id": ""}, id="record4")],
    )
    async def test_name_lookup_rejects_missing_or_invalid_sys_id(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        record: dict[str, Any],
    ) -> None:
        dictionary = _stub_dictionary(settings, auth_provider, ["sys_id", "name"])
        http_mock.get(f"{BASE_URL}/api/now/table/sys_script").respond(
            200,
            json={"result": [record]},
            headers={"X-Total-Count": "1"},
        )
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)

        result = decode_response(
            await tools["record_read"](table="sys_script", name="BR1")
        )

        assert result["status"] == "error"
        assert "sys_id" in result["error"]["message"]
        assert len(http_mock.calls) == 1
        assert http_mock.calls.last.request.url.path.endswith("/sys_script")

    @pytest.mark.asyncio()
    async def test_name_ambiguous_returns_error(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        dictionary = _stub_dictionary(settings, auth_provider, ["sys_id", "name"])
        http_mock.get(f"{BASE_URL}/api/now/table/sys_script").mock(
            return_value=httpx2.Response(
                200,
                json={
                    "result": [
                        {"sys_id": "a" * 32, "name": "Dup"},
                        {"sys_id": "b" * 32, "name": "Dup"},
                    ],
                },
                headers={"X-Total-Count": "2"},
            ),
        )
        tools = _register_and_get_tools(settings, auth_provider, dictionary=dictionary)
        raw = await tools["record_read"](table="sys_script", name="Dup")
        result = decode_response(raw)
        assert result["status"] == "error"
        assert "Ambiguous" in result["error"]["message"]


def _typed_dictionary(
    settings: Settings, auth_provider: OAuthPKCEProvider, **types: str
) -> DictionaryRegistry:
    """Return a dictionary registry whose fields carry the given internal types."""
    dictionary = _stub_dictionary(settings, auth_provider, [])
    dictionary.get_all_fields = AsyncMock(  # type: ignore[method-assign]
        return_value=[
            DictionaryField(
                name=name, internal_type=kind, attributes="", inherited_from=None
            )
            for name, kind in types.items()
        ]
    )
    return dictionary


class TestPresentation:
    """reference_format and include_url shape only the masked output."""

    record_url = f"{BASE_URL}/api/now/table/sys_script/{SYS_ID_BR}"
    user_id = "b" * 32
    raw_record: dict[str, Any] = {  # noqa: RUF012
        "sys_id": SYS_ID_BR,
        "name": "BR1",
        "assigned_to": {
            "value": "b" * 32,
            "link": f"{BASE_URL}/api/now/table/sys_user/{'b' * 32}",
        },
        "caller_id": "",
        "password": {"value": "c" * 32, "link": "https://elsewhere.example/x"},
        "location": {"value": "d" * 32, "link": "https://elsewhere.example/y"},
    }

    def _dictionary(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> DictionaryRegistry:
        return _typed_dictionary(
            settings,
            auth_provider,
            name="string",
            assigned_to="reference",
            caller_id="reference",
            password="reference",
        )

    @pytest.mark.asyncio()
    async def test_value_flattens_confirmed_references_only(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        http_mock.get(self.record_url).respond(json={"result": self.raw_record})
        tools = _register_and_get_tools(
            settings,
            auth_provider,
            dictionary=self._dictionary(settings, auth_provider),
        )
        result = decode_response(
            await tools["record_read"](
                table="sys_script",
                sys_id=SYS_ID_BR,
                fields="*",
                reference_format="value",
            )
        )

        assert result["status"] == "success"
        assert result["data"]["record"] == {
            "sys_id": SYS_ID_BR,
            "name": "BR1",
            "assigned_to": self.user_id,
            "caller_id": "",
            "password": "***MASKED***",
            "location": self.raw_record["location"],
        }
        assert result["warnings"] == [
            (
                "reference_format='value' left unchanged because the type is not "
                "confirmed for: location."
            )
        ]
        assert "record_url" not in result["data"]
        assert len(http_mock.calls) == 1

    @pytest.mark.asyncio()
    async def test_defaults_keep_reference_objects(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        http_mock.get(self.record_url).respond(json={"result": self.raw_record})
        tools = _register_and_get_tools(
            settings,
            auth_provider,
            dictionary=self._dictionary(settings, auth_provider),
        )
        default = decode_response(
            await tools["record_read"](table="sys_script", sys_id=SYS_ID_BR, fields="*")
        )
        explicit_null = decode_response(
            await tools["record_read"](
                table="sys_script",
                sys_id=SYS_ID_BR,
                fields="*",
                reference_format=None,
                include_url=None,
            )
        )

        assert default == explicit_null
        assert list(default["data"]) == ["table", "sys_id", "record", "script_fields"]
        assert (
            default["data"]["record"]["assigned_to"] == self.raw_record["assigned_to"]
        )
        assert default["data"]["record"]["password"] == "***MASKED***"
        assert "warnings" not in default

    @pytest.mark.asyncio()
    async def test_include_url_by_sys_id_uses_instance_host(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        route = http_mock.get(self.record_url).respond(
            json={"result": {"sys_id": SYS_ID_BR, "name": "BR1"}}
        )
        tools = _register_and_get_tools(
            settings,
            auth_provider,
            dictionary=self._dictionary(settings, auth_provider),
        )
        result = decode_response(
            await tools["record_read"](
                table="sys_script", sys_id=SYS_ID_BR, fields=["name"], include_url=True
            )
        )

        assert result["data"]["record_url"] == (
            f"{BASE_URL}/sys_script.do?sys_id={SYS_ID_BR}"
        )
        assert result["data"]["record"] == {"sys_id": SYS_ID_BR, "name": "BR1"}
        assert route.calls.last.request.url.params["sysparm_fields"] == "sys_id,name"
        assert len(http_mock.calls) == 1

    @pytest.mark.asyncio()
    async def test_include_url_by_name_uses_resolved_sys_id(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        http_mock.get(f"{BASE_URL}/api/now/table/sys_script").respond(
            json={"result": [{"sys_id": SYS_ID_BR}]},
            headers={"X-Total-Count": "1"},
        )
        # A hidden sys_id in the record does not affect the link.
        http_mock.get(self.record_url).respond(
            json={"result": {"name": "BR1"}},
        )
        tools = _register_and_get_tools(
            settings,
            auth_provider,
            dictionary=self._dictionary(settings, auth_provider),
        )
        result = decode_response(
            await tools["record_read"](
                table="sys_script", name="BR1", fields=["name"], include_url=True
            )
        )

        assert result["data"]["sys_id"] == SYS_ID_BR
        assert result["data"]["record_url"] == (
            f"{BASE_URL}/sys_script.do?sys_id={SYS_ID_BR}"
        )
        assert "record_url" not in result["data"]["record"]
        assert len(http_mock.calls) == 2


def _mock_field_types(**types: str) -> None:
    http_mock.get(SYS_DB_OBJECT_URL).respond(json={"result": [{"super_class": ""}]})
    rows = [{"element": k, "internal_type": v} for k, v in types.items()]
    http_mock.get(SYS_DICT_URL).respond(json={"result": rows})


def _digest(raw: bytes, kind: str = "text") -> dict[str, str | int]:
    return {"sha256": sha256(raw).hexdigest(), "length": len(raw), "type": kind}


class TestRecordFingerprint:
    record_url = f"{BASE_URL}/api/now/table/sys_script/{SYS_ID_BR}"

    async def test_hashes_complete_utf8_without_returning_source(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        _mock_field_types(script="script", name="string")
        script = "  synthetic-source\r\n" + "x" * 32768 + "ø\ne\u0301 \r\n"
        record = {"sys_id": SYS_ID_BR, "script": script, "name": "not-selected"}
        route = http_mock.get(self.record_url).respond(json={"result": record})
        tools = _register_and_get_tools(settings, auth_provider)

        raw = await tools["record_fingerprint"](
            table="sys_script", sys_id=SYS_ID_BR, fields=["script"]
        )

        assert len(http_mock.calls) == 3  # Hierarchy, dictionary, one record GET.
        assert route.call_count == 1
        params = route.calls.last.request.url.params
        assert sorted(params["sysparm_fields"].split(",")) == ["script", "sys_id"]
        assert params["sysparm_display_value"] == "false"
        assert decode_response(raw)["data"] == {
            "table": "sys_script",
            "sys_id": SYS_ID_BR,
            "fields": {"script": _digest(script.encode("utf-8"))},
            "unverified": [],
            "changed": [],
        }
        response = raw.model_dump_json()
        assert "synthetic-source" not in response
        assert "not-selected" not in response

    async def test_compares_type_and_hash_after_storage_normalization(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        _mock_field_types(
            active="boolean", hidden="boolean", owner="reference", note="string"
        )
        owner = "b" * 32
        record = {
            "sys_id": SYS_ID_BR,
            "active": "1",
            "hidden": 0,
            "owner": {"value": owner, "link": "synthetic-link"},
            "note": None,
        }
        route = http_mock.get(self.record_url).respond(json={"result": record})
        tools = _register_and_get_tools(settings, auth_provider)
        expected = {
            "active": _digest(b"true", "bool"),
            "hidden": _digest(b"false"),
            "owner": {**_digest(owner.encode()), "length": 1},
            "note": _digest(b"null"),
        }
        identity = {"table": "sys_script", "sys_id": SYS_ID_BR}
        raw = await tools["record_fingerprint"](
            **identity, fields=list(expected), expected={**identity, "fields": expected}
        )

        data = decode_response(raw)["data"]
        assert data["fields"] == {
            "active": _digest(b"true", "bool"),
            "hidden": _digest(b"false", "bool"),
            "owner": _digest(owner.encode()),
            "note": _digest(b"null", "null"),
        }
        assert sorted(data["changed"]) == ["hidden", "note"]
        assert data["unverified"] == []
        assert route.call_count == 1

    async def test_uncertain_values_and_missing_sides_are_not_changes(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        _mock_field_types(
            password="string",
            masked="string",
            hidden="string",
            script="script",
            owner="reference",
            partial="reference",
            untyped="",
            name="string",
        )
        record = {
            "sys_id": SYS_ID_BR,
            "password": "synthetic-private",
            "masked": "***MASKED***",
            "script": {"value": "synthetic-private"},
            "owner": {"display_value": "synthetic-private"},
            "partial": {"value": "synthetic-private", "truncated": True},
            "untyped": "synthetic-private",
            "name": "current-only",
        }
        route = http_mock.get(self.record_url).respond(json={"result": record})
        tools = _register_and_get_tools(settings, auth_provider)
        uncertain = [
            "password",
            "masked",
            "hidden",
            "script",
            "owner",
            "partial",
            "untyped",
        ]
        expected = {k: _digest(b"prior") for k in [*uncertain, "description"]}
        identity = {"table": "sys_script", "sys_id": SYS_ID_BR}
        raw = await tools["record_fingerprint"](
            **identity,
            fields=[*uncertain, "name"],
            expected={**identity, "fields": expected},
        )

        data = decode_response(raw)["data"]
        unverified = [*uncertain, "name", "description"]
        assert sorted(data["unverified"]) == sorted(unverified)
        assert data["changed"] == []
        assert data["fields"].keys() <= {"name"}
        assert "synthetic-private" not in raw.model_dump_json()
        assert route.call_count == 1
        params = route.calls.last.request.url.params
        assert "description" not in params["sysparm_fields"].split(",")

    @pytest.mark.parametrize(
        "overrides",
        [
            {"fields": []},
            {"fields": ["name", "name"]},
            {"fields": ["*"]},
            {"fields": ["owner.name"]},
            {"fields": ["bad-field"]},
            {"table": "sys_script_include"},
            {"sys_id": "b" * 32},
        ],
    )
    async def test_rejects_bad_projection_or_identity_before_io(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        overrides: dict[str, Any],
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        identity = {"table": "sys_script", "sys_id": SYS_ID_BR}
        request = {**identity, "fields": ["name"], **overrides}
        raw = await tools["record_fingerprint"](
            **request, expected={**identity, "fields": {"name": _digest(b"prior")}}
        )
        assert decode_response(raw)["error"]["code"] == "INVALID_REQUEST"
        assert not http_mock.calls

    @pytest.mark.parametrize(
        "table,sys_id,code",
        [
            ("sys_certificate", SYS_ID_BR, "POLICYERROR"),
            ("sys_script", "invalid", "INVALID_REQUEST"),
        ],
    )
    async def test_rejected_target_stops_before_metadata(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        table: str,
        sys_id: str,
        code: str,
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_fingerprint"](
            table=table, sys_id=sys_id, fields=["name"]
        )
        assert decode_response(raw)["error"]["code"] == code
        assert not http_mock.calls

    async def test_unknown_field_stops_before_record_get(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        _mock_field_types(name="string")
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_fingerprint"](
            table="sys_script", sys_id=SYS_ID_BR, fields=["name", "unknown"]
        )
        error = decode_response(raw)["error"]
        assert error["code"] == "INVALID_REQUEST"
        assert "unknown" in error["message"]
        assert len(http_mock.calls) == 2

    @pytest.mark.parametrize(
        "status,code", [(403, "ACL_DENIED"), (404, "NOTFOUNDERROR")]
    )
    async def test_failed_record_get_is_not_a_comparison(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        status: int,
        code: str,
    ) -> None:
        dictionary = _stub_dictionary(settings, auth_provider, ["script"])
        tools = _register_and_get_tools(settings, auth_provider, dictionary)
        http_mock.get(self.record_url).respond(
            status, json={"error": {"message": "ACL restricted: synthetic-source"}}
        )
        raw = await tools["record_fingerprint"](
            table="sys_script", sys_id=SYS_ID_BR, fields=["script"]
        )
        result = decode_response(raw)
        assert result["error"]["code"] == code
        assert result["data"] is None
        assert len(http_mock.calls) == 1
        assert "synthetic-source" not in raw.model_dump_json()

    async def test_hidden_identity_prevents_hashing_returned_fields(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        _mock_field_types(script="script")
        route = http_mock.get(self.record_url).respond(
            json={"result": {"script": "synthetic-source"}}
        )
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_fingerprint"](
            table="sys_script", sys_id=SYS_ID_BR, fields=["script"]
        )
        data = decode_response(raw)["data"]
        assert data["fields"] == {}
        assert data["unverified"] == ["script"]
        assert data["changed"] == []
        assert route.call_count == 1
        assert "synthetic-source" not in raw.model_dump_json()

    @pytest.mark.parametrize("fieldname", [None, "password", "***MASKED***"])
    async def test_audit_values_need_visible_nonsensitive_field_name(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        fieldname: str | None,
    ) -> None:
        _mock_field_types(fieldname="string", oldvalue="string", newvalue="string")
        row = {"sys_id": SYS_ID_BR, "oldvalue": "before", "newvalue": "after"}
        if fieldname is not None:
            row["fieldname"] = fieldname
        route = http_mock.get(
            f"{BASE_URL}/api/now/table/sys_audit/{SYS_ID_BR}"
        ).respond(json={"result": row})
        tools = _register_and_get_tools(settings, auth_provider)
        raw = await tools["record_fingerprint"](
            table="sys_audit", sys_id=SYS_ID_BR, fields=["oldvalue", "newvalue"]
        )
        data = decode_response(raw)["data"]
        assert data["fields"] == {}
        assert data["unverified"] == ["oldvalue", "newvalue"]
        assert route.call_count == 1
        assert "fieldname" in route.calls.last.request.url.params["sysparm_fields"]
