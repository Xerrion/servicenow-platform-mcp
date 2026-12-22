"""Exercise native contracts through the actual MCP protocol dispatcher."""

import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest
from jsonschema import Draft202012Validator
from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from servicenow_mcp.bootstrap.stdio import create_mcp_server
from tests._mock_transport import http_mock
from tests.generate_tool_schemas import generate
from tests.helpers import decode_response

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from servicenow_mcp.config import Settings


@asynccontextmanager
async def _native_session(settings: Settings) -> AsyncGenerator[ClientSession]:
    server = create_mcp_server(settings)
    async with (
        create_client_server_memory_streams() as (client_streams, server_streams),
        anyio.create_task_group() as tasks,
    ):
        tasks.start_soon(
            server._lowlevel_server.run,
            *server_streams,
            server._lowlevel_server.create_initialization_options(),
        )
        async with ClientSession(*client_streams) as session:
            await session.initialize()
            yield session
        tasks.cancel_scope.cancel()


async def test_native_wire_validation_and_results(settings: Settings) -> None:
    settings.mcp_tool_package = "flow"
    server = create_mcp_server(settings)
    async with (
        create_client_server_memory_streams() as (client_streams, server_streams),
        anyio.create_task_group() as tasks,
    ):
        tasks.start_soon(
            server._lowlevel_server.run,
            *server_streams,
            server._lowlevel_server.create_initialization_options(),
        )
        async with ClientSession(*client_streams) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            tool = next(tool for tool in tools if tool.name == "flow")
            assert isinstance(tool.output_schema, dict)
            success = await session.call_tool("flow", {"action": "describe"})
            assert not success.is_error
            assert isinstance(success.structured_content, dict)
            Draft202012Validator(tool.output_schema).validate(
                success.structured_content
            )
            assert "actions" in success.structured_content["data"]
            for arguments in [
                {"action": "inspect", "sys_id": "a" * 32, "sections": '["inputs"]'},
                {"action": "private-sensitive-value"},
                {"action": "describe", "unknown": "private-sensitive-value"},
                {"action": "describe", "limit": "private-sensitive-value"},
            ]:
                failure = await session.call_tool("flow", arguments)
                assert failure.is_error
                assert isinstance(failure.structured_content, dict)
                Draft202012Validator(tool.output_schema).validate(
                    failure.structured_content
                )
                await session.validate_tool_result("flow", failure)
                assert failure.structured_content["status"] == "error"
                assert "private-sensitive-value" not in str(failure)
            assert not http_mock.calls
        tasks.cancel_scope.cancel()


async def test_removed_flow_preview_is_not_exposed_or_dispatched(
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="servicenow_mcp.telemetry")
    settings.mcp_tool_package = "full"
    server = create_mcp_server(settings)
    private = "private-sensitive-marker"
    async with (
        create_client_server_memory_streams() as (client_streams, server_streams),
        anyio.create_task_group() as tasks,
    ):
        tasks.start_soon(
            server._lowlevel_server.run,
            *server_streams,
            server._lowlevel_server.create_initialization_options(),
        )
        async with ClientSession(*client_streams) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert "flow" in names and "flow_preview" not in names
            failure = await session.call_tool(
                "flow_preview",
                {"action": "create", "name": private, "scope": "global"},
            )
            assert failure.is_error
            assert private not in str(failure)
            assert not http_mock.calls
            boundaries = [
                json.loads(record.getMessage().removeprefix("Flow preview boundary "))
                for record in caplog.records
                if record.getMessage().startswith("Flow preview boundary ")
            ]
            assert boundaries == []
            assert private not in str(boundaries)
        tasks.cancel_scope.cancel()


async def test_native_schema_snapshot(settings: Settings) -> None:
    server = create_mcp_server(settings)
    async with server._lowlevel_server.lifespan(server._lowlevel_server):
        tools = await server.list_tools()
    snapshot = {
        tool.name: {
            "input": tool.input_schema,
            "output": tool.output_schema,
            "annotations": tool.annotations.model_dump(),
        }
        for tool in tools
    }
    path = Path(__file__).parent / "fixtures/native_tool_schemas.json"
    if os.environ.get("UPDATE_TOOL_SCHEMAS") == "1":
        await generate()
    expected = json.loads(path.read_text())
    assert snapshot == expected


async def test_native_objects_and_nested_errors_are_safe_on_wire(
    settings: Settings,
) -> None:
    server = create_mcp_server(settings)
    async with (
        create_client_server_memory_streams() as (client_streams, server_streams),
        anyio.create_task_group() as tasks,
    ):
        tasks.start_soon(
            server._lowlevel_server.run,
            *server_streams,
            server._lowlevel_server.create_initialization_options(),
        )
        async with ClientSession(*client_streams) as session:
            await session.initialize()
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            for tool, args in [
                (
                    "record_preview",
                    {
                        "action": "create",
                        "table": "incident",
                        "data": '{"secret":"private-sensitive-value"}',
                    },
                ),
                (
                    "investigate",
                    {
                        "action": "run",
                        "name": "error_analysis",
                        "params": '{"hours":24}',
                    },
                ),
                (
                    "service_catalog_preview",
                    {
                        "action": "order_now",
                        "item_sys_id": "a" * 32,
                        "variables": '{"secret":"private-sensitive-value"}',
                    },
                ),
                (
                    "query",
                    {
                        "table": "incident",
                        "aggregate": [
                            {"operation": "avg", "field": "private-sensitive-value!"}
                        ],
                    },
                ),
                (
                    "query",
                    {"table": "incident", "fields": ["private-sensitive-value!"]},
                ),
                (
                    "query",
                    {
                        "table": "incident",
                        "aggregate": [
                            {"operation": "count", "unknown": "private-sensitive-value"}
                        ],
                    },
                ),
            ]:
                failure = await session.call_tool(tool, args)
                assert failure.is_error
                assert isinstance(failure.structured_content, dict)
                schema = tools[tool].output_schema
                assert isinstance(schema, dict)
                Draft202012Validator(schema).validate(failure.structured_content)
                await session.validate_tool_result(tool, failure)
                assert "private-sensitive-value" not in str(failure)
            assert not http_mock.calls
        tasks.cancel_scope.cancel()


async def test_native_argument_diagnostics_are_actionable_and_safe(
    settings: Settings,
) -> None:
    server = create_mcp_server(settings)
    secret = "private-sensitive-value"
    async with (
        create_client_server_memory_streams() as (client_streams, server_streams),
        anyio.create_task_group() as tasks,
    ):
        tasks.start_soon(
            server._lowlevel_server.run,
            *server_streams,
            server._lowlevel_server.create_initialization_options(),
        )
        async with ClientSession(*client_streams) as session:
            await session.initialize()
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            cases = [
                ("query", {"fields": ["number"]}, ["table"], None),
                (
                    "query",
                    {"table": "incident", "fields": f'["number","{secret}"]'},
                    None,
                    [{"field": "fields", "expected": 'array of string | "*" | null'}],
                ),
                ("query", {"table": "incident", "fields": secret}, None, None),
                ("query", {"table": "incident"}, ["fields"], None),
                ("query", {"table": "incident", "fields": None}, ["fields"], None),
                ("query", {"table": "incident", "fields": []}, ["fields"], None),
                (
                    "query",
                    {"fields": f'["{secret}"]'},
                    ["table"],
                    [{"field": "fields", "expected": 'array of string | "*" | null'}],
                ),
                (
                    "query",
                    {"table": 7, "limit": secret, "display_values": "yes"},
                    None,
                    [
                        {"field": "table", "expected": "string"},
                        {"field": "limit", "expected": "integer | null"},
                        {"field": "display_values", "expected": "boolean | null"},
                    ],
                ),
                (
                    "query",
                    {"table": "incident", "aggregate": [{"operation": secret}]},
                    None,
                    None,
                ),
                (
                    "query",
                    {"table": "incident", f"{secret}_api_key": secret},
                    None,
                    None,
                ),
                ("query", {f"{secret}<script>": 1}, ["table"], None),
                ("flow", {"action": secret}, None, None),
            ]
            for tool, args, missing, invalid in cases:
                failure = await session.call_tool(tool, args)
                assert failure.is_error
                content = failure.structured_content
                assert isinstance(content, dict)
                schema = tools[tool].output_schema
                assert isinstance(schema, dict)
                Draft202012Validator(schema).validate(content)
                await session.validate_tool_result(tool, failure)
                assert content["status"] == "error"
                assert content["data"] is None
                error = content["error"]
                assert error["code"] == "INVALID_REQUEST"
                assert error.get("missing_arguments") == missing
                assert "missing_fields" not in error
                if invalid is not None:
                    assert error["invalid_fields"] == invalid
                assert secret not in str(failure)
                assert "script" not in str(failure)
                assert "api_key" not in str(failure)
                assert len(error["message"]) < 400
            json_string = await session.call_tool(
                "query", {"table": "incident", "fields": '["number"]'}
            )
            assert isinstance(json_string.structured_content, dict)
            assert (
                "not JSON-encoded strings"
                in json_string.structured_content["error"]["message"]
            )
            literal = await session.call_tool("flow", {"action": secret})
            assert isinstance(literal.structured_content, dict)
            assert (
                literal.structured_content["error"]["invalid_fields"][0]["field"]
                == "action"
            )
            assert literal.structured_content["error"]["invalid_fields"][0][
                "expected"
            ].startswith("one of ")
            assert not http_mock.calls
        tasks.cancel_scope.cancel()


async def test_native_record_fingerprint_across_instances(
    settings: Settings, prod_settings: Settings
) -> None:
    settings.mcp_tool_package = "record_read"
    prod_settings.mcp_tool_package = "readonly"
    sys_id = "a" * 32
    fields = ["script", "client_script"]
    arguments = {"table": "sp_widget", "sys_id": sys_id, "fields": fields}
    async with (
        _native_session(settings) as source,
        _native_session(prod_settings) as target,
    ):
        for session in (source, target):
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            annotations = tools["record_fingerprint"].annotations
            assert annotations is not None
            assert annotations.read_only_hint is True
            assert annotations.destructive_hint is False
            assert annotations.idempotent_hint is True
            assert annotations.open_world_hint is True
        assert not http_mock.calls

        dictionary = [
            {"element": name, "internal_type.name": "script"} for name in fields
        ]
        for instance in (settings, prod_settings):
            tables = f"{instance.servicenow_instance_url}/api/now/table"
            http_mock.get(f"{tables}/sys_db_object").respond(
                json={"result": [{"super_class": ""}]}
            )
            http_mock.get(f"{tables}/sys_dictionary").respond(
                json={"result": dictionary}
            )
        path = f"/api/now/table/sp_widget/{sys_id}"
        source_get = http_mock.get(f"{settings.servicenow_instance_url}{path}")
        target_get = http_mock.get(f"{prod_settings.servicenow_instance_url}{path}")
        widget = {
            "sys_id": sys_id,
            "script": "private-source-server",
            "client_script": "private-source-A",
            "sys_updated_on": "2026-01-01 00:00:00",
        }
        source_get.respond(json={"result": widget})
        baseline = await source.call_tool("record_fingerprint", arguments)
        assert not baseline.is_error
        await source.validate_tool_result("record_fingerprint", baseline)
        assert "private-source" not in str(baseline)
        data = decode_response(baseline)["data"]
        assert data["changed"] == data["unverified"] == []
        assert set(data["fields"]) == set(fields)
        expected = {key: data[key] for key in ("table", "sys_id", "fields")}

        later = {**widget, "sys_updated_on": "2026-02-01 00:00:00"}
        missing = {key: value for key, value in later.items() if key != "client_script"}
        cases = [
            (later, [], []),
            ({**later, "client_script": "private-source-B"}, ["client_script"], []),
            (missing, [], ["client_script"]),
        ]
        for index, (record, changed, unverified) in enumerate(cases, 1):
            target_get.respond(json={"result": record})
            result = await target.call_tool(
                "record_fingerprint", {**arguments, "expected": expected}
            )
            assert not result.is_error
            assert target_get.call_count == index
            await target.validate_tool_result("record_fingerprint", result)
            assert "private-source" not in str(result)
            comparison = decode_response(result)["data"]
            assert comparison["changed"] == changed
            assert comparison["unverified"] == unverified
            assert set(comparison["fields"]) == set(fields) - set(unverified)
            assert comparison["fields"]["script"] == expected["fields"]["script"]

        assert source_get.call_count == 1
        for call in http_mock.calls:
            assert call.request.method == "GET"
            if call.request.url.path == path:
                params = call.request.url.params
                assert set(params["sysparm_fields"].split(",")) == {"sys_id", *fields}
                assert params["sysparm_display_value"] == "false"


async def test_native_record_fingerprint_rejects_invalid_inputs_offline(
    settings: Settings,
) -> None:
    identity = {"table": "sp_widget", "sys_id": "a" * 32}
    arguments = {**identity, "fields": ["client_script"]}
    digest = {"sha256": "a" * 64, "length": 7, "type": "text"}
    expected = {**identity, "fields": {"client_script": digest}}
    marker = "private-sensitive-value"
    cases: list[dict[str, object]] = [
        {"unknown": marker},
        {"instance_url": f"https://{marker}.invalid"},
        {"fields": "*"},
        {"fields": ["*"]},
        {"fields": []},
        {"fields": ["client_script", "client_script"]},
        {"fields": ["scope.name"]},
        {"expected": json.dumps(expected)},
        {"expected": identity},
        {"expected": {**expected, "changed": []}},
        {"expected": {**expected, "sys_id": "b" * 32}},
        {"expected": {**expected, "table": "sys_script"}},
    ]
    for invalid in (
        {"sha256": marker},
        {"sha256": "A" * 64},
        {"length": -1},
        {"length": True},
        {"type": "script"},
        {"value": marker},
    ):
        fields = {"client_script": {**digest, **invalid}}
        cases.append({"expected": {**identity, "fields": fields}})

    async with _native_session(settings) as session:
        missing = await session.call_tool("record_fingerprint", {})
        assert missing.is_error
        error = decode_response(missing)["error"]
        assert error["code"] == "INVALID_REQUEST"
        assert set(error["missing_arguments"]) == set(arguments)
        for options in cases:
            failure = await session.call_tool(
                "record_fingerprint", {**arguments, **options}
            )
            assert failure.is_error
            await session.validate_tool_result("record_fingerprint", failure)
            assert decode_response(failure)["error"]["code"] == "INVALID_REQUEST"
            assert marker not in str(failure)
        assert not http_mock.calls


@pytest.mark.parametrize("package", ["none", "core_readonly"])
async def test_native_record_fingerprint_requires_record_read_group(
    settings: Settings, package: str
) -> None:
    settings.mcp_tool_package = package
    async with _native_session(settings) as session:
        names = {tool.name for tool in (await session.list_tools()).tools}
        assert "record_fingerprint" not in names
        failure = await session.call_tool(
            "record_fingerprint",
            {"table": "sp_widget", "sys_id": "a" * 32, "fields": ["script"]},
        )
        assert failure.is_error
        assert decode_response(failure)["error"]["code"] == "UNKNOWN_TOOL"
        assert not http_mock.calls


@pytest.mark.parametrize("package", ["readonly", "update_set"])
async def test_native_update_set_list(settings: Settings, package: str) -> None:
    settings.mcp_tool_package = package
    async with _native_session(settings) as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        if package == "update_set":
            assert set(tools) == {"list_tool_packages", "update_set"}
        annotations = tools["update_set"].annotations
        assert annotations is not None
        assert annotations.read_only_hint is True
        assert annotations.destructive_hint is False
        assert annotations.idempotent_hint is True
        assert annotations.open_world_hint is True
        assert not http_mock.calls

        tables = f"{settings.servicenow_instance_url}/api/now/table"
        row = {
            "sys_id": "a" * 32,
            "name": "Sample configuration",
            "application": "global",
            "state": "in progress",
            "parent": "",
            "sys_updated_on": "2026-01-01 00:00:00",
        }
        dictionary = [{"element": key, "internal_type.name": "string"} for key in row]
        http_mock.get(f"{tables}/sys_db_object").respond(
            json={"result": [{"super_class": ""}]}
        )
        http_mock.get(f"{tables}/sys_dictionary").respond(json={"result": dictionary})
        sets = http_mock.get(f"{tables}/sys_update_set").respond(json={"result": [row]})
        arguments: dict[str, object] = {"action": "list"}
        if package == "update_set":
            arguments.update(
                sys_id=None,
                table=None,
                record_id=None,
                fields=None,
                limit=None,
                offset=None,
            )
        result = await session.call_tool("update_set", arguments)
        assert not result.is_error
        await session.validate_tool_result("update_set", result)
        assert decode_response(result)["data"] == {"sets": [row]}
        assert sets.call_count == 1
        assert all(call.request.method == "GET" for call in http_mock.calls)
        params = sets.calls.last.request.url.params
        assert params["sysparm_limit"] == "20"
        assert "sysparm_offset" not in params
        assert params["sysparm_query"] == "ORDERBYDESCsys_updated_on^ORDERBYsys_id"
        assert set(params["sysparm_fields"].split(",")) == set(row)


async def test_native_update_set_current_is_unverified_in_readonly(
    prod_settings: Settings,
) -> None:
    prod_settings.mcp_tool_package = "readonly"
    async with _native_session(prod_settings) as session:
        result = await session.call_tool("update_set", {"action": "current"})
        assert not result.is_error
        await session.validate_tool_result("update_set", result)
        assert decode_response(result)["data"] == {
            "scope": None,
            "update_set": None,
            "source": None,
            "verified": False,
        }
        assert not http_mock.calls


async def test_native_update_set_rejects_invalid_inputs_offline(
    settings: Settings,
) -> None:
    marker = "private-sensitive-value"
    verify = {"action": "verify_capture", "sys_id": "a" * 32}
    cases: list[tuple[dict[str, object], set[str]]] = [
        ({}, {"action"}),
        ({"action": marker}, set()),
        ({"action": "list", "unknown": marker}, set()),
        ({"action": "list", "limit": 0}, set()),
        ({"action": "list", "offset": -1}, set()),
        ({"action": "inspect"}, {"sys_id"}),
        ({**verify, "record_id": "b" * 32}, {"table"}),
        ({**verify, "table": "sp_widget"}, {"record_id"}),
    ]
    async with _native_session(settings) as session:
        for arguments, missing in cases:
            failure = await session.call_tool("update_set", arguments)
            assert failure.is_error
            await session.validate_tool_result("update_set", failure)
            error = decode_response(failure)["error"]
            assert error["code"] == "INVALID_REQUEST"
            assert set(error.get("missing_arguments", [])) == missing
            assert marker not in str(failure)
        assert not http_mock.calls


@pytest.mark.parametrize("package", ["none", "core_readonly"])
async def test_native_update_set_requires_group(
    settings: Settings, package: str
) -> None:
    settings.mcp_tool_package = package
    async with _native_session(settings) as session:
        names = {tool.name for tool in (await session.list_tools()).tools}
        assert "update_set" not in names
        failure = await session.call_tool("update_set", {"action": "list"})
        assert failure.is_error
        assert decode_response(failure)["error"]["code"] == "UNKNOWN_TOOL"
        assert not http_mock.calls


@pytest.mark.parametrize("package", ["readonly", "record_version"])
async def test_native_record_version_history(settings: Settings, package: str) -> None:
    settings.mcp_tool_package = package
    async with _native_session(settings) as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        if package == "record_version":
            assert set(tools) == {"list_tool_packages", "record_version"}
        annotations = tools["record_version"].annotations
        assert annotations is not None
        assert annotations.read_only_hint is True
        assert annotations.destructive_hint is False
        assert annotations.idempotent_hint is True
        assert annotations.open_world_hint is True
        assert not http_mock.calls

        tables = f"{settings.servicenow_instance_url}/api/now/table"
        row = {
            "sys_id": "b" * 32,
            "name": f"sp_widget_{'a' * 32}",
            "state": "current",
            "source": "",
            "source_table": "",
            "sys_recorded_at": "2026-02-01 00:00:00",
            "sys_created_on": "2026-02-01 00:00:00",
        }
        payload = (
            '<record_update table="sp_widget"><sp_widget action="INSERT_OR_UPDATE">'
            f"<sys_id>{'a' * 32}</sys_id><script>private-source</script>"
            "<sys_updated_on>2026-01-01 00:00:00</sys_updated_on>"
            "</sp_widget></record_update>"
        )
        dictionary = [
            {"element": key, "internal_type.name": "string"}
            for key in (*row, "payload")
        ]
        http_mock.get(f"{tables}/sys_db_object").respond(
            json={"result": [{"super_class": ""}]}
        )
        http_mock.get(f"{tables}/sys_dictionary").respond(json={"result": dictionary})
        versions = http_mock.get(f"{tables}/sys_update_version").respond(
            json={"result": [{**row, "payload": payload}]}
        )
        arguments: dict[str, object] = {
            "action": "history",
            "table": "sp_widget",
            "sys_id": "a" * 32,
        }
        if package == "record_version":
            arguments.update(
                dict.fromkeys(
                    ("field", "version_a", "version_b", "limit", "offset", "since")
                )
            )
        result = await session.call_tool("record_version", arguments)
        assert not result.is_error
        await session.validate_tool_result("record_version", result)
        assert "private-source" not in str(result)
        (version,) = decode_response(result)["data"]["versions"]
        assert version["sys_id"] == "b" * 32
        assert version["object_updated_on"] == "2026-01-01 00:00:00"
        assert versions.call_count == 1
        assert versions.calls.last.request.url.params["sysparm_limit"] == "10"
        assert all(call.request.method == "GET" for call in http_mock.calls)


async def test_native_record_version_rejects_invalid_inputs_offline(
    settings: Settings,
) -> None:
    marker = "private-sensitive-value"
    target: dict[str, object] = {"table": "sp_widget", "sys_id": "a" * 32}
    cases: list[tuple[dict[str, object], set[str]]] = [
        ({}, {"action", "table", "sys_id"}),
        ({**target, "action": marker}, set()),
        ({**target, "action": "history", "unknown": marker}, set()),
        ({**target, "action": "history", "limit": 0}, set()),
        ({**target, "action": "history", "offset": -1}, set()),
        ({**target, "action": "diff", "version_a": marker}, {"version_b"}),
    ]
    async with _native_session(settings) as session:
        for arguments, missing in cases:
            failure = await session.call_tool("record_version", arguments)
            assert failure.is_error
            await session.validate_tool_result("record_version", failure)
            error = decode_response(failure)["error"]
            assert error["code"] == "INVALID_REQUEST"
            assert set(error.get("missing_arguments", [])) == missing
            assert marker not in str(failure)
        assert not http_mock.calls


@pytest.mark.parametrize("package", ["none", "core_readonly"])
async def test_native_record_version_requires_group(
    settings: Settings, package: str
) -> None:
    settings.mcp_tool_package = package
    async with _native_session(settings) as session:
        names = {tool.name for tool in (await session.list_tools()).tools}
        assert "record_version" not in names
        failure = await session.call_tool(
            "record_version",
            {"action": "history", "table": "sp_widget", "sys_id": "a" * 32},
        )
        assert failure.is_error
        assert decode_response(failure)["error"]["code"] == "UNKNOWN_TOOL"
        assert not http_mock.calls


@pytest.mark.parametrize("package", ["readonly", "atf"])
async def test_native_atf_list_tests(settings: Settings, package: str) -> None:
    settings.mcp_tool_package = package
    async with _native_session(settings) as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        if package == "atf":
            assert set(tools) == {"list_tool_packages", "atf"}
        annotations = tools["atf"].annotations
        assert annotations is not None
        assert annotations.read_only_hint is True
        assert annotations.destructive_hint is False
        assert not http_mock.calls

        tables = f"{settings.servicenow_instance_url}/api/now/table"
        http_mock.get(f"{tables}/sys_db_object").respond(
            json={"result": [{"super_class": ""}]}
        )
        http_mock.get(f"{tables}/sys_dictionary").respond(
            json={
                "result": [
                    {"element": key, "internal_type.name": "string"}
                    for key in ("sys_id", "name", "active")
                ]
            }
        )
        route = http_mock.get(f"{tables}/sys_atf_test").respond(
            json={
                "result": [
                    {"sys_id": "a" * 32, "name": "Synthetic test", "active": "true"}
                ]
            }
        )
        arguments: dict[str, object] = {"action": "list_tests"}
        if package == "atf":
            arguments.update(dict.fromkeys(("sys_id", "limit", "offset")))
        result = await session.call_tool("atf", arguments)
        assert not result.is_error
        await session.validate_tool_result("atf", result)
        assert decode_response(result)["data"] == {
            "tests": [{"test": "a" * 32, "name": "Synthetic test", "active": True}]
        }
        assert route.call_count == 1
        assert route.calls.last.request.url.params["sysparm_limit"] == "20"
        assert all(call.request.method == "GET" for call in http_mock.calls)


async def test_native_atf_rejects_invalid_inputs_offline(settings: Settings) -> None:
    marker = "private-sensitive-value"
    cases: list[tuple[dict[str, object], set[str]]] = [
        ({}, {"action"}),
        ({"action": marker}, set()),
        ({"action": "list_tests", "unknown": marker}, set()),
        ({"action": "list_tests", "limit": 0}, set()),
        ({"action": "get_result"}, {"sys_id"}),
        ({"action": "get_result", "sys_id": marker}, set()),
    ]
    async with _native_session(settings) as session:
        for arguments, missing in cases:
            failure = await session.call_tool("atf", arguments)
            assert failure.is_error
            await session.validate_tool_result("atf", failure)
            error = decode_response(failure)["error"]
            assert error["code"] == "INVALID_REQUEST"
            assert set(error.get("missing_arguments", [])) == missing
            assert marker not in str(failure)
        assert not http_mock.calls


@pytest.mark.parametrize("package", ["none", "core_readonly"])
async def test_native_atf_requires_group(settings: Settings, package: str) -> None:
    settings.mcp_tool_package = package
    async with _native_session(settings) as session:
        assert "atf" not in {tool.name for tool in (await session.list_tools()).tools}
        failure = await session.call_tool("atf", {"action": "list_tests"})
        assert decode_response(failure)["error"]["code"] == "UNKNOWN_TOOL"
        assert not http_mock.calls


async def test_native_update_set_preview_is_opt_in_and_rejects_offline(
    settings: Settings,
) -> None:
    marker = "private-sensitive-value"
    target: dict[str, object] = {"action": "commit", "sys_id": "a" * 32}
    for package in ("full", "readonly", "none"):
        settings.mcp_tool_package = package
        async with _native_session(settings) as session:
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert "update_set_preview" not in names
            failure = await session.call_tool("update_set_preview", target)
            assert decode_response(failure)["error"]["code"] == "UNKNOWN_TOOL"
    settings.mcp_tool_package = "update_set_write"
    cases: list[tuple[dict[str, object], str, set[str]]] = [
        ({}, "INVALID_REQUEST", {"action", "sys_id"}),
        ({**target, "action": "retrieve"}, "INVALID_REQUEST", {"source_id"}),
        ({**target, "action": "export"}, "INVALID_REQUEST", set()),
        ({**target, "force_commit": marker}, "INVALID_REQUEST", set()),
        ({**target, "sys_id": marker}, "INVALID_REQUEST", set()),
        ({**target, "source_id": None}, "TARGET_NOT_ALLOWED", set()),
    ]
    async with _native_session(settings) as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert set(tools) == {
            "list_tool_packages",
            "update_set_preview",
            "apply_change",
        }
        annotations = tools["update_set_preview"].annotations
        assert annotations is not None
        assert annotations.read_only_hint is False
        assert annotations.destructive_hint is False
        for arguments, code, missing in cases:
            failure = await session.call_tool("update_set_preview", arguments)
            assert failure.is_error
            await session.validate_tool_result("update_set_preview", failure)
            error = decode_response(failure)["error"]
            assert error["code"] == code
            assert set(error.get("missing_arguments", [])) == missing
            assert marker not in str(failure)
    assert not http_mock.calls


async def test_native_record_preview_formats_and_masking(settings: Settings) -> None:
    settings.mcp_tool_package = "record_write"
    async with _native_session(settings) as session:
        names = {tool.name for tool in (await session.list_tools()).tools}
        assert {"record_preview", "apply_change"} <= names
        assert not http_mock.calls

        tables = f"{settings.servicenow_instance_url}/api/now/table"
        sys_id = "a" * 32
        old = "".join(f"line {n}\n" for n in range(1, 1001))
        new = old.replace("line 500\n", "changed\n")
        current = {"sys_id": sys_id, "script": old, "u_secret": "private-before"}
        fields = [
            {"element": "script", "internal_type.name": "script"},
            {"element": "u_secret", "internal_type.name": "string"},
        ]
        http_mock.get(f"{tables}/sys_db_object").respond(
            200, json={"result": [{"super_class": ""}]}
        )
        http_mock.get(f"{tables}/sys_dictionary").respond(200, json={"result": fields})
        record = http_mock.get(f"{tables}/sys_script_include/{sys_id}").respond(
            200, json={"result": current}
        )
        arguments = {
            "action": "update",
            "table": "sys_script_include",
            "sys_id": sys_id,
            "data": {"script": new, "u_secret": "private-after"},
        }
        full = {"old": old, "new": new}
        compact = {
            "format": "unified_diff",
            "diff": (
                "--- a/script\n+++ b/script\n@@ -499,3 +499,3 @@\n"
                " line 499\n-line 500\n+changed\n line 501\n"
            ),
            "truncated": False,
        }
        cases = [
            ({}, full),
            (
                {
                    "preview_format": None,
                    "context_lines": None,
                    "expected_scope": None,
                    "expected_update_set": None,
                    "verify_capture": None,
                },
                full,
            ),
            ({"preview_format": "unified_diff", "context_lines": 1}, compact),
        ]
        for options, expected in cases:
            preview = await session.call_tool(
                "record_preview", {**arguments, **options}
            )
            assert not preview.is_error
            content = decode_response(preview)
            assert content["data"]["preview_token"]
            assert "capture" not in content["data"]["summary"]
            assert content["data"]["summary"]["diff"] == {
                "script": expected,
                "u_secret": {"old": "***MASKED***", "new": "***MASKED***"},
            }
            assert "private-" not in str(preview)
        assert record.call_count == len(cases)
        assert all(call.request.method == "GET" for call in http_mock.calls)


async def test_native_record_preview_rejects_invalid_capture_inputs_offline(
    settings: Settings,
) -> None:
    settings.mcp_tool_package = "record_write"
    marker = "private-sensitive-value"
    arguments = {"action": "create", "table": "sp_widget", "data": {"name": marker}}
    pair = {"expected_scope": "global", "expected_update_set": "b" * 32}
    cases: list[tuple[dict[str, object], list[str] | None]] = [
        ({"expected_scope": "global"}, ["expected_update_set"]),
        ({**pair, "expected_scope": None}, ["expected_scope"]),
        ({**pair, "expected_scope": marker}, None),
        ({**pair, "expected_scope": "a" * 32 + "\n"}, None),
        ({**pair, "expected_update_set": marker}, None),
        ({**pair, "expected_update_set": "global"}, None),
        ({"verify_capture": "true"}, None),
        ({"verify_capture": 0}, None),
        ({"capture_before": []}, None),
    ]
    async with _native_session(settings) as session:
        for options, missing in cases:
            failure = await session.call_tool(
                "record_preview", {**arguments, **options}
            )
            assert failure.is_error
            await session.validate_tool_result("record_preview", failure)
            error = decode_response(failure)["error"]
            assert error["code"] == "INVALID_REQUEST"
            assert error.get("missing_arguments") == missing
            assert "missing_fields" not in error
            assert marker not in str(failure)
        assert not http_mock.calls


async def test_native_record_preview_requires_verified_context_for_expectations(
    settings: Settings,
) -> None:
    settings.mcp_tool_package = "record_write"
    arguments = {
        "action": "update",
        "table": "sp_widget",
        "sys_id": "a" * 32,
        "data": {"name": "private-sensitive-value"},
        "expected_update_set": "b" * 32,
    }
    async with _native_session(settings) as session:
        for options in (
            {"expected_scope": "global"},
            {"expected_scope": "c" * 32, "verify_capture": False},
        ):
            failure = await session.call_tool(
                "record_preview", {**arguments, **options}
            )
            assert failure.is_error
            await session.validate_tool_result("record_preview", failure)
            assert decode_response(failure)["error"]["code"] == "CONTEXT_UNVERIFIED"
            assert "preview_token" not in str(failure)
            assert "private-sensitive-value" not in str(failure)
        assert not http_mock.calls


async def test_native_record_create_can_request_capture_without_binding_context(
    settings: Settings,
) -> None:
    settings.mcp_tool_package = "record_write"
    tables = f"{settings.servicenow_instance_url}/api/now/table"
    http_mock.get(f"{tables}/sys_db_object").respond(
        json={"result": [{"super_class": ""}]}
    )
    field = {"element": "name", "internal_type.name": "string"}
    http_mock.get(f"{tables}/sys_dictionary").respond(json={"result": [field]})
    async with _native_session(settings) as session:
        preview = await session.call_tool(
            "record_preview",
            {
                "action": "create",
                "table": "sp_widget",
                "data": {"name": "Sample widget"},
                "verify_capture": True,
            },
        )
        assert not preview.is_error
        await session.validate_tool_result("record_preview", preview)
        data = decode_response(preview)["data"]
        assert data["preview_token"]
        assert data["summary"]["capture"] == {
            "verify_capture": True,
            "expected_scope": None,
            "expected_update_set": None,
        }
        assert all(call.request.method == "GET" for call in http_mock.calls)


async def test_native_record_preview_rejects_invalid_options_offline(
    settings: Settings,
) -> None:
    settings.mcp_tool_package = "record_write"
    sys_id = "a" * 32
    data = {"script": "private-sensitive-value"}
    update = {"action": "update", "sys_id": sys_id, "data": data}
    compact = {**update, "preview_format": "unified_diff"}
    cases: list[dict[str, object]] = [
        {"action": "create", "data": data, "preview_format": "unified_diff"},
        {"action": "delete", "sys_id": sys_id, "preview_format": "unified_diff"},
        {**update, "context_lines": 1},
        {**update, "preview_format": "full", "context_lines": 0},
        {**update, "preview_format": "unknown"},
        {**update, "preview_format": ["unified_diff"]},
        {**compact, "unknown": "private-sensitive-value"},
    ]
    cases.extend({**compact, "context_lines": n} for n in (-1, 11, True, "1", 1.5))
    async with _native_session(settings) as session:
        for arguments in cases:
            failure = await session.call_tool(
                "record_preview", {"table": "sys_script_include", **arguments}
            )
            assert failure.is_error
            await session.validate_tool_result("record_preview", failure)
            content = decode_response(failure)
            assert content["status"] == "error"
            assert content["data"] is None
            assert content["error"]["code"] == "INVALID_REQUEST"
            assert "private-sensitive-value" not in str(failure)
        assert not http_mock.calls


@pytest.mark.parametrize("package", ["readonly", "none"])
async def test_native_record_preview_is_unavailable_without_write_access(
    settings: Settings, package: str
) -> None:
    settings.mcp_tool_package = package
    async with _native_session(settings) as session:
        names = {tool.name for tool in (await session.list_tools()).tools}
        assert names.isdisjoint({"record_preview", "apply_change"})
        failure = await session.call_tool(
            "record_preview",
            {
                "action": "update",
                "table": "sys_script_include",
                "sys_id": "a" * 32,
                "data": {"script": "changed"},
                "preview_format": "unified_diff",
            },
        )
        assert failure.is_error
        assert not http_mock.calls


async def test_native_record_apply_reports_truncation_from_readback(
    settings: Settings,
) -> None:
    server = create_mcp_server(settings)
    tables = f"{settings.servicenow_instance_url}/api/now/table"
    http_mock.get(f"{tables}/sys_db_object").respond(
        200, json={"result": [{"super_class": ""}]}
    )
    field = {"element": "name", "internal_type.name": "string", "mandatory": "true"}
    http_mock.get(f"{tables}/sys_dictionary").respond(200, json={"result": [field]})
    sys_id = "a" * 32
    data = {"name": "Telefonabonnement"}
    created = {"sys_id": sys_id, **data}
    post = http_mock.post(f"{tables}/sc_cat_item").respond(
        201, json={"result": created}
    )
    readback = http_mock.get(f"{tables}/sc_cat_item/{sys_id}").respond(
        200, json={"result": {"sys_id": sys_id, "name": "Telefon", "active": "true"}}
    )
    async with (
        create_client_server_memory_streams() as (client_streams, server_streams),
        anyio.create_task_group() as tasks,
    ):
        tasks.start_soon(
            server._lowlevel_server.run,
            *server_streams,
            server._lowlevel_server.create_initialization_options(),
        )
        async with ClientSession(*client_streams) as session:
            await session.initialize()
            preview = await session.call_tool(
                "record_preview",
                {"action": "create", "table": "sc_cat_item", "data": data},
            )
            assert not preview.is_error
            await session.validate_tool_result("record_preview", preview)
            assert isinstance(preview.structured_content, dict)
            assert not post.called and not readback.called

            token = preview.structured_content["data"]["preview_token"]
            applied = await session.call_tool("apply_change", {"preview_token": token})
            assert not applied.is_error
            await session.validate_tool_result("apply_change", applied)
            assert applied.structured_content == {
                "status": "success",
                "data": {
                    "action": "create",
                    "table": "sc_cat_item",
                    "sys_id": sys_id,
                    "record": created,
                    "verification": {
                        "status": "mismatch",
                        "fields": {
                            "name": {
                                "status": "mismatch",
                                "reason": "possible_truncation",
                            }
                        },
                    },
                },
            }
            assert post.call_count == readback.call_count == 1
            assert http_mock.calls[-2:] == [post.calls.last, readback.calls.last]
            assert json.loads(post.calls.last.request.content) == data
        tasks.cancel_scope.cancel()


async def test_native_record_fields_and_projection_arguments_remain_distinct(
    settings: Settings,
) -> None:
    server = create_mcp_server(settings)
    base_url = settings.servicenow_instance_url
    http_mock.get(f"{base_url}/api/now/table/sys_db_object").respond(
        200, json={"result": [{"super_class": ""}]}
    )
    field = {
        "element": "name",
        "internal_type.name": "string",
        "max_length": "40",
        "mandatory": "true",
    }
    http_mock.get(f"{base_url}/api/now/table/sys_dictionary").respond(
        200, json={"result": [field]}
    )
    records = [{"sys_id": "a" * 32, "number": "INC0001"}]
    projected = http_mock.get(f"{base_url}/api/now/table/incident").respond(
        200, json={"result": records}
    )
    async with (
        create_client_server_memory_streams() as (client_streams, server_streams),
        anyio.create_task_group() as tasks,
    ):
        tasks.start_soon(
            server._lowlevel_server.run,
            *server_streams,
            server._lowlevel_server.create_initialization_options(),
        )
        async with ClientSession(*client_streams) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            preview = next(tool for tool in tools if tool.name == "record_preview")
            marker = "private-sensitive-value"
            oversized = await session.call_tool(
                "record_preview",
                {
                    "action": "create",
                    "table": "incident",
                    "data": {"name": marker.ljust(41, "ø")},
                },
            )
            assert oversized.is_error
            content = oversized.structured_content
            assert isinstance(content, dict)
            assert isinstance(preview.output_schema, dict)
            Draft202012Validator(preview.output_schema).validate(content)
            await session.validate_tool_result("record_preview", oversized)
            assert content["status"] == "error"
            assert content["data"] is None
            assert content["error"]["code"] == "FIELD_LENGTH_EXCEEDED"
            assert content["error"]["outcome"] == {
                "field": "name",
                "max_length": 40,
                "provided_length": 41,
            }
            wire = str(oversized)
            assert marker not in wire
            assert "preview_token" not in wire
            requests = [
                (call.request.method, call.request.url.path) for call in http_mock.calls
            ]
            assert requests == [
                ("GET", "/api/now/table/sys_db_object"),
                ("GET", "/api/now/table/sys_dictionary"),
            ]

            failure = await session.call_tool(
                "record_preview", {"action": "create", "table": "incident", "data": {}}
            )
            assert failure.is_error
            await session.validate_tool_result("record_preview", failure)
            assert failure.structured_content == {
                "status": "error",
                "data": None,
                "error": {
                    "code": "MISSING_MANDATORY_FIELDS",
                    "message": "Missing mandatory fields for table 'incident': name",
                    "missing_fields": ["name"],
                },
            }
            success = await session.call_tool(
                "query", {"table": "incident", "fields": ["number"]}
            )
            assert not success.is_error
            await session.validate_tool_result("query", success)
            assert isinstance(success.structured_content, dict)
            assert success.structured_content["status"] == "success"
            assert success.structured_content["data"] == records
            assert (
                projected.calls.last.request.url.params["sysparm_fields"]
                == "sys_id,number"
            )
            assert all(call.request.method == "GET" for call in http_mock.calls)
        tasks.cancel_scope.cancel()
