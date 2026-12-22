"""Tests for the composed read-only analysis tool."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from mcp.server import MCPServer

from servicenow_mcp.auth import OAuthPKCEProvider
from servicenow_mcp.mcp.tools.analysis import register_tools
from servicenow_mcp.platform.metadata._dictionary import (
    DictionaryField,
    DictionaryRegistry,
)
from tests._mock_transport import http_mock
from tests.helpers import decode_response, get_tool_functions
from tests.test_workflow import FakeTable

if TYPE_CHECKING:
    from servicenow_mcp.config import Settings


BASE_URL = "https://test.service-now.com"
SYS_ID = "a" * 32


@pytest.fixture()
def auth_provider(settings: Settings) -> OAuthPKCEProvider:
    """Create a basic authentication provider for analysis tests."""
    return OAuthPKCEProvider(settings)


def _tools(settings: Settings, auth_provider: OAuthPKCEProvider) -> dict[str, Any]:
    mcp = MCPServer("test")
    register_tools(mcp, settings, auth_provider)
    return get_tool_functions(mcp)


@pytest.mark.asyncio()
async def test_describe_has_no_io(
    settings: Settings, auth_provider: OAuthPKCEProvider
) -> None:
    result = decode_response(
        await _tools(settings, auth_provider)["analysis"](action="describe")
    )
    assert set(result["data"]["actions"]) == {
        "ritm_variables",
        "journal_history",
        "request_trace",
        "describe",
    }
    assert set(result["data"]["actions"]["request_trace"]["params"]) >= {
        "number",
        "include",
    }
    assert not http_mock.calls


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    "label,value,masked",
    [pytest.param("API Key", "synthetic", True, id="API Key-synthetic-True")],
)
async def test_ritm_variables_returns_one_value_per_answer_and_paginates(
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
    label: str,
    value: str,
    masked: bool,
) -> None:
    option_id = "b" * 32
    definition_id = "c" * 32
    http_mock.get(f"{BASE_URL}/api/now/table/sc_req_item/{SYS_ID}").mock(
        return_value=httpx2.Response(200, json={"result": {"sys_id": SYS_ID}}),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_multi_row_question_answer").mock(
        return_value=httpx2.Response(200, json={"result": []}),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option_mtom").mock(
        return_value=httpx2.Response(
            200,
            json={"result": [{"sys_id": "d" * 32, "sc_item_option": option_id}]},
            headers={"X-Total-Count": "2"},
        ),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option").mock(
        return_value=httpx2.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": option_id,
                        "item_option_new": definition_id,
                        "value": value,
                    },
                ],
            },
        ),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/item_option_new").mock(
        return_value=httpx2.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": definition_id,
                        "name": "requested_value",
                        "question_text": label,
                        "type": "string",
                        "reference": "",
                        "variable_set": "",
                    },
                ],
            },
        ),
    )
    result = decode_response(
        await _tools(settings, auth_provider)["analysis"](
            action="ritm_variables", sys_id=SYS_ID, limit=1
        ),
    )
    entry = result["data"]["entries"][0]
    assert entry["raw_value"] == ("***MASKED***" if masked else value)
    assert entry["masked"] is masked
    assert "display_value" not in entry
    assert result["pagination"] == {"offset": 0, "limit": 1, "total": 2}
    assert result["data"]["unsupported_features"] == {
        "multi_row_variable_sets": {
            "present": False,
            "payload_fields_retrieved": False,
        },
    }


@pytest.mark.asyncio()
async def test_ritm_variables_empty_or_orphaned(
    settings: Settings, auth_provider: OAuthPKCEProvider
) -> None:
    http_mock.get(f"{BASE_URL}/api/now/table/sc_req_item/{SYS_ID}").mock(
        return_value=httpx2.Response(200, json={"result": {"sys_id": SYS_ID}}),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_multi_row_question_answer").mock(
        return_value=httpx2.Response(200, json={"result": []}),
    )
    links = http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option_mtom").mock(
        return_value=httpx2.Response(
            200, json={"result": []}, headers={"X-Total-Count": "0"}
        ),
    )
    tools = _tools(settings, auth_provider)
    empty = decode_response(
        await tools["analysis"](action="ritm_variables", sys_id=SYS_ID)
    )
    assert empty["data"]["entries"] == []

    links.return_value = httpx2.Response(
        200,
        json={"result": [{"sys_id": "d" * 32, "sc_item_option": "b" * 32}]},
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option").mock(
        return_value=httpx2.Response(200, json={"result": []}),
    )
    orphaned = decode_response(
        await tools["analysis"](action="ritm_variables", sys_id=SYS_ID)
    )
    assert orphaned["data"]["entries"][0]["status"] == "orphaned_option"


@pytest.mark.asyncio()
async def test_ritm_variables_missing_and_invalid(
    settings: Settings, auth_provider: OAuthPKCEProvider
) -> None:
    tools = _tools(settings, auth_provider)
    invalid = decode_response(
        await tools["analysis"](action="ritm_variables", sys_id="invalid")
    )
    assert invalid["status"] == "error"
    assert not http_mock.calls

    http_mock.get(f"{BASE_URL}/api/now/table/sc_req_item/{SYS_ID}").mock(
        return_value=httpx2.Response(404, json={"error": {"message": "not found"}}),
    )
    missing = decode_response(
        await tools["analysis"](action="ritm_variables", sys_id=SYS_ID)
    )
    assert missing["status"] == "error"


@pytest.mark.asyncio()
@pytest.mark.parametrize("variable_type", [pytest.param("21", id="raw-type")])
async def test_ritm_variables_handles_list_collector_and_duplicate_answers(
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
    variable_type: str,
) -> None:
    option_id = "b" * 32
    definition_id = "c" * 32
    raw_value = f"{'f' * 32},{'h' * 32}"
    http_mock.get(f"{BASE_URL}/api/now/table/sc_req_item/{SYS_ID}").mock(
        return_value=httpx2.Response(200, json={"result": {"sys_id": SYS_ID}}),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_multi_row_question_answer").mock(
        return_value=httpx2.Response(200, json={"result": []}),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option_mtom").mock(
        return_value=httpx2.Response(
            200,
            json={
                "result": [
                    {"sys_id": "d" * 32, "sc_item_option": option_id},
                    {"sys_id": "e" * 32, "sc_item_option": option_id},
                ],
            },
        ),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option").mock(
        return_value=httpx2.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": option_id,
                        "item_option_new": definition_id,
                        "value": raw_value,
                    },
                ],
            },
        ),
    )

    def definitions_handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.params["sysparm_display_value"] == "false"
        return httpx2.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": definition_id,
                        "name": "rows",
                        "question_text": "Rows",
                        "type": variable_type,
                        "reference": "sys_user",
                        "variable_set": "g" * 32,
                    },
                ],
            },
        )

    http_mock.get(f"{BASE_URL}/api/now/table/item_option_new").mock(
        side_effect=definitions_handler
    )
    result = decode_response(
        await _tools(settings, auth_provider)["analysis"](
            action="ritm_variables", sys_id=SYS_ID
        )
    )
    assert [entry["status"] for entry in result["data"]["entries"]] == [
        "resolved",
        "resolved",
    ]
    assert all(entry["multi_value"] is True for entry in result["data"]["entries"])
    assert all(entry["raw_value"] == raw_value for entry in result["data"]["entries"])
    assert all("display_value" not in entry for entry in result["data"]["entries"])
    assert sum("raw sys_ids" in warning for warning in result["warnings"]) == 1
    assert not any("not decoded" in warning for warning in result["warnings"])
    assert any("Duplicate" in warning for warning in result["warnings"])
    assert result["data"]["unsupported_features"] == {
        "multi_row_variable_sets": {
            "present": False,
            "payload_fields_retrieved": False,
        },
    }


@pytest.mark.asyncio()
async def test_ritm_variables_discloses_mrvs_presence_without_payload(
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
) -> None:
    http_mock.get(f"{BASE_URL}/api/now/table/sc_req_item/{SYS_ID}").mock(
        return_value=httpx2.Response(200, json={"result": {"sys_id": SYS_ID}}),
    )

    def mrvs_handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.params["sysparm_query"] == (
            f"parent_id={SYS_ID}^parent_table_name=sc_req_item^ORDERBYsys_id"
        )
        assert request.url.params["sysparm_fields"] == "sys_id"
        assert request.url.params["sysparm_limit"] == "1"
        return httpx2.Response(200, json={"result": [{"sys_id": "b" * 32}]})

    http_mock.get(f"{BASE_URL}/api/now/table/sc_multi_row_question_answer").mock(
        side_effect=mrvs_handler
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option_mtom").mock(
        return_value=httpx2.Response(
            200, json={"result": []}, headers={"X-Total-Count": "0"}
        ),
    )

    result = decode_response(
        await _tools(settings, auth_provider)["analysis"](
            action="ritm_variables", sys_id=SYS_ID, limit=2, offset=4
        ),
    )
    assert result["data"]["entries"] == []
    assert result["data"]["entry_count"] == 0
    assert result["data"]["unsupported_features"] == {
        "multi_row_variable_sets": {"present": True, "payload_fields_retrieved": False},
    }
    assert len(result["warnings"]) == 1
    assert "payload" in result["warnings"][0]
    assert result["pagination"] == {"offset": 4, "limit": 2, "total": 0}
    assert "selection" not in result


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    "offset,option_id", [pytest.param(1, "c" * 32, id="later-offset")]
)
async def test_ritm_variables_mrvs_metadata_does_not_distort_answer_pagination(
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
    offset: int,
    option_id: str,
) -> None:
    definition_id = "d" * 32
    http_mock.get(f"{BASE_URL}/api/now/table/sc_req_item/{SYS_ID}").mock(
        return_value=httpx2.Response(200, json={"result": {"sys_id": SYS_ID}}),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_multi_row_question_answer").mock(
        return_value=httpx2.Response(200, json={"result": [{"sys_id": "e" * 32}]}),
    )

    def links_handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.params["sysparm_limit"] == "1"
        assert request.url.params.get("sysparm_offset") == (
            str(offset) if offset else None
        )
        return httpx2.Response(
            200,
            json={"result": [{"sys_id": "f" * 32, "sc_item_option": option_id}]},
            headers={"X-Total-Count": "2"},
        )

    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option_mtom").mock(
        side_effect=links_handler
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option").mock(
        return_value=httpx2.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": option_id,
                        "item_option_new": definition_id,
                        "value": "synthetic",
                    },
                ],
            },
        ),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/item_option_new").mock(
        return_value=httpx2.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": definition_id,
                        "name": "requested_value",
                        "question_text": "Requested value",
                        "type": "string",
                        "reference": "",
                        "variable_set": "",
                    },
                ],
            },
        ),
    )

    result = decode_response(
        await _tools(settings, auth_provider)["analysis"](
            action="ritm_variables",
            sys_id=SYS_ID,
            limit=1,
            offset=offset,
        ),
    )
    assert len(result["data"]["entries"]) == 1
    assert result["data"]["entry_count"] == 1
    assert result["data"]["entries"][0]["answer_sys_id"] == option_id
    assert result["data"]["entries"][0]["status"] == "resolved"
    assert result["data"]["unsupported_features"] == {
        "multi_row_variable_sets": {"present": True, "payload_fields_retrieved": False},
    }
    assert result["pagination"] == {"offset": offset, "limit": 1, "total": 2}
    assert "selection" not in result
    assert len(result["warnings"]) == 1


@pytest.mark.asyncio()
async def test_ritm_variables_deduplicates_mrvs_warnings(
    settings: Settings, auth_provider: OAuthPKCEProvider
) -> None:
    option_id = "b" * 32
    definition_id = "c" * 32
    http_mock.get(f"{BASE_URL}/api/now/table/sc_req_item/{SYS_ID}").mock(
        return_value=httpx2.Response(200, json={"result": {"sys_id": SYS_ID}}),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_multi_row_question_answer").mock(
        return_value=httpx2.Response(200, json={"result": [{"sys_id": "d" * 32}]}),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option_mtom").mock(
        return_value=httpx2.Response(
            200,
            json={"result": [{"sys_id": "e" * 32, "sc_item_option": option_id}]},
        ),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option").mock(
        return_value=httpx2.Response(
            200,
            json={
                "result": [
                    {"sys_id": option_id, "item_option_new": definition_id, "value": ""}
                ]
            },
        ),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/item_option_new").mock(
        return_value=httpx2.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": definition_id,
                        "name": "rows",
                        "question_text": "Rows",
                        "type": "multi_row_variable_set",
                        "reference": "",
                        "variable_set": "f" * 32,
                    },
                ],
            },
        ),
    )

    result = decode_response(
        await _tools(settings, auth_provider)["analysis"](
            action="ritm_variables", sys_id=SYS_ID
        )
    )
    assert [entry["status"] for entry in result["data"]["entries"]] == [
        "unsupported_mrvs"
    ]
    assert result["data"]["unsupported_features"] == {
        "multi_row_variable_sets": {"present": True, "payload_fields_retrieved": False},
    }
    assert len(result["warnings"]) == 2
    assert len(set(result["warnings"])) == 2


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    "name,question_text", [pytest.param("credential", None, id="credential-None")]
)
async def test_ritm_variables_masks_incomplete_definition_metadata(
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
    name: str | None,
    question_text: str | None,
) -> None:
    option_id = "b" * 32
    definition_id = "c" * 32
    secret = "synthetic-secret"
    http_mock.get(f"{BASE_URL}/api/now/table/sc_req_item/{SYS_ID}").mock(
        return_value=httpx2.Response(200, json={"result": {"sys_id": SYS_ID}}),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_multi_row_question_answer").mock(
        return_value=httpx2.Response(200, json={"result": []}),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option_mtom").mock(
        return_value=httpx2.Response(
            200,
            json={"result": [{"sys_id": "d" * 32, "sc_item_option": option_id}]},
        ),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option").mock(
        return_value=httpx2.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": option_id,
                        "item_option_new": definition_id,
                        "value": secret,
                    },
                ],
            },
        ),
    )
    definition = {
        "sys_id": definition_id,
        "type": "string",
        "reference": "",
        "variable_set": "",
    }
    if name is not None:
        definition["name"] = name
    if question_text is not None:
        definition["question_text"] = question_text
    http_mock.get(f"{BASE_URL}/api/now/table/item_option_new").mock(
        return_value=httpx2.Response(200, json={"result": [definition]}),
    )

    result = decode_response(
        await _tools(settings, auth_provider)["analysis"](
            action="ritm_variables", sys_id=SYS_ID
        )
    )
    entry = result["data"]["entries"][0]
    assert entry["status"] == "inaccessible_definition_metadata"
    assert entry["raw_value"] == "***MASKED***"
    assert "display_value" not in entry
    assert entry["masked"] is True
    assert secret not in str(result)
    assert result["warnings"] == [
        "One or more variable definitions had incomplete metadata; affected answers were conservatively masked.",
    ]


@pytest.mark.asyncio()
async def test_ritm_variables_deduplicates_incomplete_metadata_warning(
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
) -> None:
    option_ids = ["b" * 32, "c" * 32]
    definition_ids = ["d" * 32, "e" * 32]
    http_mock.get(f"{BASE_URL}/api/now/table/sc_req_item/{SYS_ID}").mock(
        return_value=httpx2.Response(200, json={"result": {"sys_id": SYS_ID}}),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_multi_row_question_answer").mock(
        return_value=httpx2.Response(200, json={"result": []}),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option_mtom").mock(
        return_value=httpx2.Response(
            200,
            json={
                "result": [
                    {"sys_id": "f" * 32, "sc_item_option": option_ids[0]},
                    {"sys_id": "g" * 32, "sc_item_option": option_ids[1]},
                ],
            },
        ),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/sc_item_option").mock(
        return_value=httpx2.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": option_ids[0],
                        "item_option_new": definition_ids[0],
                        "value": "synthetic-one",
                    },
                    {
                        "sys_id": option_ids[1],
                        "item_option_new": definition_ids[1],
                        "value": "synthetic-two",
                    },
                ],
            },
        ),
    )
    http_mock.get(f"{BASE_URL}/api/now/table/item_option_new").mock(
        return_value=httpx2.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": definition_ids[0],
                        "name": "one",
                        "type": "string",
                        "reference": "",
                    },
                    {
                        "sys_id": definition_ids[1],
                        "question_text": "Two",
                        "type": "string",
                        "reference": "",
                    },
                ],
            },
        ),
    )

    result = decode_response(
        await _tools(settings, auth_provider)["analysis"](
            action="ritm_variables", sys_id=SYS_ID
        )
    )
    assert all(
        entry["status"] == "inaccessible_definition_metadata"
        for entry in result["data"]["entries"]
    )
    assert len(result["warnings"]) == 1


@pytest.mark.asyncio()
async def test_journal_history_is_bounded_and_deterministic(
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
) -> None:
    db_route = http_mock.get(f"{BASE_URL}/api/now/table/sys_db_object").mock(
        side_effect=[
            httpx2.Response(200, json={"result": [{"super_class.name": "task"}]}),
            httpx2.Response(200, json={"result": [{"super_class.name": ""}]}),
        ],
    )
    del db_route
    http_mock.get(f"{BASE_URL}/api/now/table/sys_dictionary").mock(
        side_effect=[
            httpx2.Response(200, json={"result": []}),
            httpx2.Response(
                200,
                json={
                    "result": [
                        {
                            "element": "comments",
                            "internal_type": "journal_input",
                            "attributes": "",
                        },
                        {
                            "element": "work_notes",
                            "internal_type": "journal_input",
                            "attributes": "",
                        },
                    ],
                },
            ),
        ],
    )
    http_mock.get(f"{BASE_URL}/api/now/table/incident").mock(
        return_value=httpx2.Response(200, json={"result": [{"sys_id": SYS_ID}]}),
    )

    def journal_handler(request: httpx2.Request) -> httpx2.Response:
        query = request.url.params["sysparm_query"]
        assert f"name=incident^element_id={SYS_ID}" in query
        assert "elementINcomments,work_notes" in query
        assert "sys_created_on>=2024-01-01" in query
        assert "ORDERBYsys_created_on^ORDERBYsys_id" in query
        return httpx2.Response(
            200,
            json={
                "result": [
                    {"sys_id": "b" * 32, "element": "comments", "value": "synthetic"}
                ]
            },
            headers={"X-Total-Count": "2"},
        )

    http_mock.get(f"{BASE_URL}/api/now/table/sys_journal_field").mock(
        side_effect=journal_handler
    )
    result = decode_response(
        await _tools(settings, auth_provider)["analysis"](
            action="journal_history",
            table="incident",
            sys_id=SYS_ID,
            since="2024-01-01",
            limit=1,
        ),
    )
    assert result["status"] == "success"
    assert result["pagination"] == {"offset": 0, "limit": 1, "total": 2}
    assert "ACLs" in result["warnings"][0]


@pytest.mark.asyncio()
async def test_journal_history_rejects_invalid_or_denied_input(
    settings: Settings,
    auth_provider: OAuthPKCEProvider,
) -> None:
    tools = _tools(settings, auth_provider)
    invalid = decode_response(
        await tools["analysis"](
            action="journal_history",
            table="incident",
            sys_id=SYS_ID,
            fields=["value^ORname=task"],
        ),
    )
    assert invalid["status"] == "error"
    denied = decode_response(
        await tools["analysis"](
            action="journal_history", table="sys_credentials", sys_id=SYS_ID
        )
    )
    assert denied["status"] == "error"


@pytest.mark.asyncio()
async def test_analysis_http_error_returns_envelope(
    settings: Settings, auth_provider: OAuthPKCEProvider
) -> None:
    http_mock.get(f"{BASE_URL}/api/now/table/sc_req_item/{SYS_ID}").mock(
        return_value=httpx2.Response(
            500, json={"error": {"message": "synthetic failure"}}
        ),
    )
    result = decode_response(
        await _tools(settings, auth_provider)["analysis"](
            action="ritm_variables", sys_id=SYS_ID
        )
    )
    assert result["status"] == "error"
    assert result["error"]["message"] == "synthetic failure"


# -- request_trace: REQ -> RITM -> SCTASK over an in-memory Table API ----------
#
# FakeTable (shared with the workflow tests) evaluates the encoded queries the
# tool sends; hidden rows count in X-Total-Count but are never returned.

TRACE_API = "https://test.service-now.com/api/now/table"


def _tid(tag: int) -> str:
    return f"{tag:032x}"


REQ, RITM_A, RITM_B = _tid(0x1001), _tid(0x2001), _tid(0x2002)
TASK_A1, TASK_A2, TASK_B1 = _tid(0x3001), _tid(0x3002), _tid(0x3003)
APPROVAL_A, APPROVER = _tid(0x4001), _tid(0x4002)
TRACE_CAT, TRACE_CTX, TRACE_VERSION = _tid(0x5001), _tid(0x5002), _tid(0x5003)
ATTACHMENT, ASSET = _tid(0x6001), _tid(0x6002)
OPT_PLAIN, OPT_SECRET = _tid(0x7001), _tid(0x7002)
DEF_PLAIN, DEF_SECRET = _tid(0x7101), _tid(0x7102)
REQ_NUM, RITM_A_NUM, RITM_B_NUM = "REQ0010001", "RITM0010001", "RITM0010002"
TASK_A1_NUM, TASK_A2_NUM, TASK_B1_NUM = (
    "SCTASK0010001",
    "SCTASK0010002",
    "SCTASK0010003",
)
APPROVAL_SET = "2026-02-01 09:00:00"
TRACE_SINCE = "2026-01-01"
ORDER_NOTE = "Synthetic order note: model confirmed"
OLD_NOTE = "synthetic-old-note"
TASK_NOTE = "Synthetic task note"
PLAIN_ANSWER = "synthetic-plain-answer"
SECRET_ANSWER = "synthetic-secret-answer"
APPROVER_NAME = "Synthetic Approver Person"
DEFAULT_SECTIONS = {"root", "selected", "items", "tasks", "approvals", "observations"}
OPTIONAL_TABLES = (
    "sys_journal_field",
    "sys_attachment",
    "wf_context",
    "alm_asset",
    "sc_item_option_mtom",
    "sc_item_option",
    "item_option_new",
)
_TASK_COLUMNS = {
    "sys_id": "GUID",
    "number": "string",
    "active": "boolean",
    "state": "integer",
    "approval_set": "glide_date_time",
    "sys_created_on": "glide_date_time",
    "sys_updated_on": "glide_date_time",
    "comments": "journal_input",
    "work_notes": "journal_input",
    "close_notes": "journal",
}
TRACE_COLUMNS: dict[str, dict[str, str]] = {
    "sc_request": dict(_TASK_COLUMNS),
    "sc_req_item": {
        **_TASK_COLUMNS,
        "request": "reference",
        "stage": "workflow",
        "cat_item": "reference",
    },
    "sc_task": {**_TASK_COLUMNS, "request_item": "reference", "request": "reference"},
    "sysapproval_approver": {
        "sys_id": "GUID",
        "sysapproval": "reference",
        "document_id": "document_id",
        "source_table": "table_name",
        "state": "string",
        "approver": "reference",
        "sys_created_on": "glide_date_time",
        "sys_updated_on": "glide_date_time",
    },
    "sys_journal_field": {
        "sys_id": "GUID",
        "name": "string",
        "element": "string",
        "element_id": "GUID",
        "value": "string",
        "sys_created_on": "glide_date_time",
        "sys_created_by": "string",
    },
    "sys_attachment": {
        "sys_id": "GUID",
        "table_name": "string",
        "table_sys_id": "string",
        "file_name": "string",
        "content_type": "string",
        "size_bytes": "string",
        "hash": "string",
        "sys_created_on": "glide_date_time",
    },
    "wf_context": {
        "sys_id": "GUID",
        "name": "string",
        "table": "table_name",
        "id": "document_id",
        "state": "string",
        "workflow_version": "reference",
        "sys_created_on": "glide_date_time",
    },
    "alm_asset": {
        "sys_id": "GUID",
        "request_line": "reference",
        "display_name": "string",
        "sys_created_on": "glide_date_time",
    },
    "sc_item_option_mtom": {
        "sys_id": "GUID",
        "request_item": "reference",
        "sc_item_option": "reference",
    },
    "sc_item_option": {
        "sys_id": "GUID",
        "item_option_new": "reference",
        "value": "string",
    },
    "item_option_new": {
        "sys_id": "GUID",
        "name": "string",
        "question_text": "string",
        "type": "string",
        "reference": "string",
        "variable_set": "reference",
    },
    "sc_multi_row_question_answer": {
        "sys_id": "GUID",
        "parent_id": "document_id",
        "parent_table_name": "table_name",
    },
    "sys_choice": {
        "sys_id": "GUID",
        "name": "string",
        "element": "string",
        "value": "string",
        "label": "string",
        "language": "string",
        "inactive": "boolean",
    },
}


def _row(fake: FakeTable, table: str, sys_id: str) -> dict[str, Any]:
    return next(row for row in fake.tables[table] if row["sys_id"] == sys_id)


def _task(
    fake: FakeTable,
    sys_id: str,
    number: str,
    item: str,
    *,
    active: bool,
    state: str,
    at: str = "2026-02-02 08:00:00",
) -> None:
    fake.add(
        "sc_task",
        sys_id=sys_id,
        number=number,
        request_item=item,
        request=REQ,
        active=active,
        state=state,
        approval_set="",
        sys_created_on=at,
        sys_updated_on=at,
    )


def _item(
    fake: FakeTable,
    sys_id: str,
    number: str,
    *,
    active: bool,
    state: str,
    at: str = "2026-02-01 08:00:00",
    updated: str = "2026-02-03 08:00:00",
    approval_set: str = "",
) -> None:
    fake.add(
        "sc_req_item",
        sys_id=sys_id,
        number=number,
        request=REQ,
        active=active,
        state=state,
        stage="request_approved",
        cat_item=TRACE_CAT,
        approval_set=approval_set,
        sys_created_on=at,
        sys_updated_on=updated,
    )


def _tree() -> FakeTable:
    """REQ with a closed RITM (skipped + open task) and an open RITM (open task)."""
    fake = FakeTable()
    fake.add(
        "sc_request",
        sys_id=REQ,
        number=REQ_NUM,
        active=True,
        state="2",
        approval_set="",
        sys_created_on="2026-01-31 08:00:00",
        sys_updated_on="2026-01-31 08:00:00",
    )
    _item(
        fake,
        RITM_A,
        RITM_A_NUM,
        active=False,
        state="3",
        approval_set=APPROVAL_SET,
    )
    _item(fake, RITM_B, RITM_B_NUM, active=True, state="2")
    _task(fake, TASK_A1, TASK_A1_NUM, RITM_A, active=False, state="7")
    _task(fake, TASK_A2, TASK_A2_NUM, RITM_A, active=True, state="1")
    _task(fake, TASK_B1, TASK_B1_NUM, RITM_B, active=True, state="1")
    fake.add(
        "sysapproval_approver",
        sys_id=APPROVAL_A,
        sysapproval=RITM_A,
        document_id=RITM_A,
        source_table="sc_req_item",
        state="approved",
        approver=APPROVER,
        sys_created_on="2026-02-01 08:30:00",
        sys_updated_on=APPROVAL_SET,
    )
    fake.add("sys_user", sys_id=APPROVER, name=APPROVER_NAME)
    for tag, value, label in (
        (0x8001, "3", "Closed Complete"),
        (0x8002, "7", "Closed Skipped"),
    ):
        fake.add(
            "sys_choice",
            sys_id=_tid(tag),
            name="sc_task",
            element="state",
            value=value,
            label=label,
            language="en",
            inactive=False,
        )
    for tag, table, document, element, value, at in (
        (0x9001, "sc_req_item", RITM_A, "comments", ORDER_NOTE, "2026-02-02 10:00:00"),
        (0x9002, "sc_req_item", RITM_A, "comments", OLD_NOTE, "2025-06-01 10:00:00"),
        (0x9003, "sc_task", TASK_A1, "work_notes", TASK_NOTE, "2026-02-02 11:00:00"),
    ):
        fake.add(
            "sys_journal_field",
            sys_id=_tid(tag),
            name=table,
            element=element,
            element_id=document,
            value=value,
            sys_created_on=at,
            sys_created_by="synthetic.agent",
        )
    for sys_id, document, table in (
        (ATTACHMENT, RITM_A, "sc_req_item"),
        (_tid(0x6003), _tid(0xFFFF), "incident"),
    ):
        fake.add(
            "sys_attachment",
            sys_id=sys_id,
            table_name=table,
            table_sys_id=document,
            file_name="synthetic-quote.pdf",
            content_type="application/pdf",
            size_bytes="1024",
            hash="synthetic-hash",
            sys_created_on="2026-02-01 08:05:00",
        )
    fake.add(
        "wf_context",
        sys_id=TRACE_CTX,
        name="Synthetic request flow",
        table="sc_req_item",
        id=RITM_A,
        state="finished",
        workflow_version=TRACE_VERSION,
        sys_created_on="2026-02-01 08:01:00",
    )
    fake.add(
        "alm_asset",
        sys_id=ASSET,
        request_line=RITM_A,
        display_name="Synthetic laptop asset",
        sys_created_on="2026-02-04 08:00:00",
    )
    for option, definition, name, label, value, tag in (
        (OPT_PLAIN, DEF_PLAIN, "requested_value", "Laptop model", PLAIN_ANSWER, 0x7201),
        (OPT_SECRET, DEF_SECRET, "api_key", "API Key", SECRET_ANSWER, 0x7202),
    ):
        fake.add(
            "sc_item_option_mtom",
            sys_id=_tid(tag),
            request_item=RITM_A,
            sc_item_option=option,
        )
        fake.add(
            "sc_item_option", sys_id=option, item_option_new=definition, value=value
        )
        fake.add(
            "item_option_new",
            sys_id=definition,
            name=name,
            question_text=label,
            type="string",
            reference="",
            variable_set="",
        )
    return fake


def _trace_dictionary(
    settings: Settings, auth: OAuthPKCEProvider, omit: set[tuple[str, str]]
) -> DictionaryRegistry:
    def fields(table: str) -> list[DictionaryField]:
        return [
            DictionaryField(
                name=name, internal_type=kind, attributes="", inherited_from=None
            )
            for name, kind in TRACE_COLUMNS.get(table, {}).items()
            if (table, name) not in omit
        ]

    async def named(table: str, names: list[str]) -> list[DictionaryField]:
        return [item for item in fields(table) if item.name in names]

    dictionary = DictionaryRegistry(settings, auth)
    dictionary.get_all_fields = AsyncMock(side_effect=fields)  # type: ignore[method-assign]
    dictionary.get_fields = AsyncMock(side_effect=named)  # type: ignore[method-assign]
    return dictionary


async def _trace(
    settings: Settings,
    fake: FakeTable | None = None,
    *,
    omit: set[tuple[str, str]] | None = None,
    **arguments: Any,
) -> dict[str, Any]:
    """Call the registered analysis tool with action=request_trace."""
    fake = fake if fake is not None else _tree()
    http_mock.get(re.compile(rf"^{re.escape(TRACE_API)}/")).mock(
        side_effect=fake.handle
    )
    auth = OAuthPKCEProvider(settings)
    mcp = MCPServer("test")
    register_tools(
        mcp, settings, auth, dictionary=_trace_dictionary(settings, auth, omit or set())
    )
    raw = await get_tool_functions(mcp)["analysis"](action="request_trace", **arguments)
    assert fake.errors == []
    assert all(call.request.method == "GET" for call in http_mock.calls)
    assert not any(
        "/api/now/attachment" in call.request.url.path for call in http_mock.calls
    )
    return decode_response(raw)


def _observed(result: dict[str, Any]) -> dict[str, list[str]]:
    observations = result["data"]["observations"]
    codes = [row["code"] for row in observations]
    assert len(codes) == len(set(codes))
    for row in observations:
        assert row["ids"] == sorted(row["ids"])
    return {row["code"]: row["ids"] for row in observations}


def _ids(rows: list[dict[str, Any]]) -> set[str]:
    return {row["sys_id"] for row in rows}


def _trace_warned(result: dict[str, Any], *words: str) -> bool:
    return any(
        all(word.lower() in warning.lower() for word in words)
        for warning in result.get("warnings") or []
    )


def _queries(fake: FakeTable, table: str) -> list[str]:
    return [
        request.url.params.get("sysparm_query", "") for request in fake.calls(table)
    ]


def _no_outcome_claims(result: dict[str, Any]) -> None:
    wire = json.dumps(result).lower()
    assert "deliver" not in wire
    assert "cancel" not in wire


# -- 1. Closed item, skipped task and journal ---------------------------------


async def test_trace_closed_item_with_skipped_task_and_journal(
    settings: Settings,
) -> None:
    result = await _trace(
        settings,
        number=RITM_A_NUM,
        include=["items", "tasks", "journals"],
        since=TRACE_SINCE,
    )
    assert result["status"] == "success"
    data = result["data"]
    assert set(data) == {
        "root",
        "selected",
        "items",
        "tasks",
        "journals",
        "observations",
    }
    items = {row["sys_id"]: row for row in data["items"]}
    assert items[RITM_A]["active"] is False
    assert items[RITM_A]["state"] == "3"
    tasks = {row["sys_id"]: row for row in data["tasks"]}
    assert tasks[TASK_A1] == {
        "sys_id": TASK_A1,
        "number": TASK_A1_NUM,
        "request_item": RITM_A,
        "active": False,
        "state": "7",
    }
    assert {
        "document": RITM_A,
        "table": "sc_req_item",
        "field": "comments",
        "at": "2026-02-02 10:00:00",
        "by": "synthetic.agent",
        "text": ORDER_NOTE,
    } in data["journals"]
    assert {row["text"] for row in data["journals"]} == {ORDER_NOTE, TASK_NOTE}
    assert OLD_NOTE not in json.dumps(result)
    assert _observed(result)["CLOSED_ITEM_SKIPPED_TASK"] == [TASK_A1]
    _no_outcome_claims(result)


@pytest.mark.parametrize("choice", ["Closed Incomplete", "missing", "hidden"])
async def test_trace_unconfirmed_skipped_state_is_never_observed(
    settings: Settings, choice: str
) -> None:
    fake = _tree()
    row = next(row for row in fake.tables["sys_choice"] if row["value"] == "7")
    if choice == "missing":
        fake.tables["sys_choice"].remove(row)
    elif choice == "hidden":
        row["_hidden"] = True
    else:
        row["label"] = choice
    result = await _trace(settings, fake, number=RITM_A_NUM)
    assert result["status"] == "success"
    observed = _observed(result)
    assert "CLOSED_ITEM_SKIPPED_TASK" not in observed
    assert observed["CLOSED_ITEM_OPEN_TASK"] == [TASK_A2]
    assert _trace_warned(result, "skip")


# -- 2. Observations from stored active/state values ---------------------------


async def test_trace_open_task_under_closed_item(settings: Settings) -> None:
    fake = _tree()
    task_a0 = _tid(0x3000)  # sorts before TASK_A2 but is stored after it
    _task(fake, task_a0, "SCTASK0010009", RITM_A, active=True, state="2")
    result = await _trace(settings, fake, number=REQ_NUM)
    assert result["status"] == "success"
    observed = _observed(result)
    assert observed == {
        "CLOSED_ITEM_OPEN_TASK": [task_a0, TASK_A2],
        "CLOSED_ITEM_SKIPPED_TASK": [TASK_A1],
    }
    # An open task under an open item is only listed.
    assert TASK_B1 in _ids(result["data"]["tasks"])
    assert TASK_B1 not in json.dumps(result["data"]["observations"])
    _no_outcome_claims(result)


@pytest.mark.parametrize("root_active", [True, False])
async def test_trace_active_request_without_open_items(
    settings: Settings, root_active: bool
) -> None:
    fake = _tree()
    _row(fake, "sc_req_item", RITM_B)["active"] = False
    _row(fake, "sc_request", REQ)["active"] = root_active
    result = await _trace(settings, fake, number=REQ_NUM)
    assert result["data"]["root"]["active"] is root_active
    observed = _observed(result)
    if root_active:
        assert observed["ACTIVE_REQUEST_NO_OPEN_ITEMS"] == [REQ]
    else:
        assert "ACTIVE_REQUEST_NO_OPEN_ITEMS" not in observed


def _quiet_after_approval(fake: FakeTable) -> None:
    """Every item and task timestamp is at or before the approval anchor."""
    for table in ("sc_req_item", "sc_task"):
        for row in fake.tables[table]:
            row["sys_created_on"] = "2026-01-31 09:00:00"
            row["sys_updated_on"] = "2026-01-31 10:00:00"
    _row(fake, "sc_req_item", RITM_A)["sys_updated_on"] = APPROVAL_SET


@pytest.mark.parametrize("later", [None, "sys_created_on", "sys_updated_on"])
async def test_trace_approved_without_later_activity(
    settings: Settings, later: str | None
) -> None:
    fake = _tree()
    _quiet_after_approval(fake)
    if later is not None:
        _row(fake, "sc_task", TASK_B1)[later] = "2026-02-01 09:00:01"
    result = await _trace(settings, fake, number=REQ_NUM)
    assert result["data"]["approvals"] == [
        {
            "sys_id": APPROVAL_A,
            "document": RITM_A,
            "table": "sc_req_item",
            "state": "approved",
            "approver": APPROVER,
            "at": "2026-02-01 08:30:00",
        }
    ]
    assert APPROVER_NAME not in json.dumps(result)
    observed = _observed(result)
    if later is None:
        assert observed["APPROVED_NO_ACTIVITY"] == [APPROVAL_A]
    else:
        assert "APPROVED_NO_ACTIVITY" not in observed
    _no_outcome_claims(result)


async def test_trace_unverified_approval_anchor_never_observes(
    settings: Settings,
) -> None:
    fake = _tree()
    _quiet_after_approval(fake)
    result = await _trace(
        settings,
        fake,
        omit={("sc_req_item", "approval_set"), ("sc_request", "approval_set")},
        number=REQ_NUM,
    )
    assert result["status"] == "success"
    assert "APPROVED_NO_ACTIVITY" not in _observed(result)
    assert result["data"]["approvals"]


# -- 3. Every entry form reaches the same root ---------------------------------

_ENTRIES = [
    pytest.param({"number": REQ_NUM}, ("sc_request", REQ, REQ_NUM), id="req-number"),
    pytest.param(
        {"number": RITM_A_NUM}, ("sc_req_item", RITM_A, RITM_A_NUM), id="ritm-number"
    ),
    pytest.param(
        {"number": TASK_B1_NUM}, ("sc_task", TASK_B1, TASK_B1_NUM), id="task-number"
    ),
    pytest.param(
        {"number": "sctask0010003"}, ("sc_task", TASK_B1, TASK_B1_NUM), id="lower"
    ),
    pytest.param(
        {"table": "sc_request", "sys_id": REQ},
        ("sc_request", REQ, REQ_NUM),
        id="req-id",
    ),
    pytest.param(
        {"table": "sc_req_item", "sys_id": RITM_B},
        ("sc_req_item", RITM_B, RITM_B_NUM),
        id="ritm-id",
    ),
    pytest.param(
        {"table": "sc_task", "sys_id": TASK_A1},
        ("sc_task", TASK_A1, TASK_A1_NUM),
        id="task-id",
    ),
]


@pytest.mark.parametrize("entry,selected", _ENTRIES)
async def test_trace_every_entry_resolves_the_same_tree(
    settings: Settings, entry: dict[str, Any], selected: tuple[str, str, str]
) -> None:
    fake = _tree()
    result = await _trace(settings, fake, **entry)
    assert result["status"] == "success"
    data = result["data"]
    assert set(data) == DEFAULT_SECTIONS
    assert data["root"] == {
        "table": "sc_request",
        "sys_id": REQ,
        "number": REQ_NUM,
        "active": True,
        "state": "2",
    }
    table, sys_id, number = selected
    assert data["selected"] == {"table": table, "sys_id": sys_id, "number": number}
    assert _ids(data["items"]) == {RITM_A, RITM_B}
    assert all(row["request"] == REQ for row in data["items"])
    assert _ids(data["tasks"]) == {TASK_A1, TASK_A2, TASK_B1}
    assert {row["sys_id"]: row["request_item"] for row in data["tasks"]} == {
        TASK_A1: RITM_A,
        TASK_A2: RITM_A,
        TASK_B1: RITM_B,
    }
    # Bounded: entry lookup, at most two parent hops, one read per section
    # and one choice lookup.
    assert len(http_mock.calls) <= 8
    for section_table in ("sc_req_item", "sc_task", "sysapproval_approver"):
        assert len(fake.calls(section_table)) <= 2


async def test_trace_request_count_does_not_grow_with_children(
    settings: Settings,
) -> None:
    small = await _trace(settings, number=REQ_NUM)
    small_calls = len(http_mock.calls)
    fake = _tree()
    for index in range(30):
        item = _tid(0x20000 + index)
        _item(fake, item, f"RITM002{index:04d}", active=True, state="2")
        _task(
            fake,
            _tid(0x30000 + index),
            f"SCTASK002{index:04d}",
            item,
            active=True,
            state="1",
        )
    large = await _trace(settings, fake, number=REQ_NUM)
    assert len(http_mock.calls) - small_calls == small_calls
    assert len(large["data"]["items"]) == 32
    assert len(large["data"]["tasks"]) == 33
    assert small["status"] == large["status"] == "success"


async def test_trace_child_reads_use_batches_of_at_most_50_ids(
    settings: Settings,
) -> None:
    fake = _tree()
    extra = [_tid(0x20000 + index) for index in range(60)]
    for index, item in enumerate(extra):
        _item(fake, item, f"RITM002{index:04d}", active=True, state="2")
        _task(
            fake,
            _tid(0x30000 + index),
            f"SCTASK002{index:04d}",
            item,
            active=True,
            state="1",
        )
    result = await _trace(settings, fake, number=REQ_NUM)
    assert result["status"] == "success"
    assert len(result["data"]["tasks"]) == 63
    assert "tasks" not in (result.get("truncation") or {})
    batched: set[str] = set()
    for query in _queries(fake, "sc_task"):
        match = re.search(r"request_itemIN([0-9a-f,]+)", query)
        if match is None:
            continue
        ids = match[1].split(",")
        assert len(ids) <= 50
        batched.update(ids)
    assert batched == {RITM_A, RITM_B, *extra}
    assert 2 <= len(fake.calls("sc_task")) <= 3


# -- 4. Hidden parents and hidden siblings -------------------------------------


@pytest.mark.parametrize(
    "hidden,number,selected",
    [
        (("sc_req_item", RITM_B), TASK_B1_NUM, TASK_B1),
        (("sc_request", REQ), RITM_B_NUM, RITM_B),
    ],
)
async def test_trace_hidden_parent_keeps_selected_without_siblings(
    settings: Settings, hidden: tuple[str, str], number: str, selected: str
) -> None:
    fake = _tree()
    _row(fake, *hidden)["_hidden"] = True
    result = await _trace(settings, fake, number=number)
    assert result["status"] == "success"
    data = result["data"]
    assert data["root"] is None
    assert data["selected"]["sys_id"] == selected
    assert _trace_warned(result, "parent not visible")
    assert _observed(result) == {"UNRESOLVED_RELATION": [selected]}
    siblings = json.dumps(data["items"]) + json.dumps(data["tasks"])
    for sibling in (RITM_A, TASK_A1, TASK_A2):
        assert sibling not in json.dumps(result)
        assert sibling not in siblings
    _no_outcome_claims(result)


async def test_trace_hidden_parent_from_unreadable_table(settings: Settings) -> None:
    fake = _tree()
    fake.fail["sc_request"] = 403
    result = await _trace(settings, fake, number=RITM_A_NUM)
    assert result["status"] == "success"
    assert result["data"]["root"] is None
    assert result["data"]["selected"]["sys_id"] == RITM_A
    assert _observed(result) == {"UNRESOLVED_RELATION": [RITM_A]}
    assert RITM_B not in json.dumps(result)


async def test_trace_hidden_sibling_skips_dependent_observations(
    settings: Settings,
) -> None:
    fake = _tree()
    _task(fake, _tid(0x3004), "SCTASK0010004", RITM_B, active=True, state="1")
    fake.tables["sc_task"][-1]["_hidden"] = True
    result = await _trace(settings, fake, number=REQ_NUM)
    assert result["status"] == "success"
    assert _ids(result["data"]["tasks"]) == {TASK_A1, TASK_A2, TASK_B1}
    assert "tasks" in result["truncation"]
    assert _trace_warned(result, "tasks")
    observed = _observed(result)
    assert "CLOSED_ITEM_OPEN_TASK" not in observed
    assert "CLOSED_ITEM_SKIPPED_TASK" not in observed
    assert _trace_warned(result, "CLOSED_ITEM_OPEN_TASK")


async def test_trace_hidden_item_blocks_item_based_observations(
    settings: Settings,
) -> None:
    fake = _tree()
    _row(fake, "sc_req_item", RITM_B)["active"] = False
    _item(fake, _tid(0x2003), "RITM0010003", active=True, state="2")
    fake.tables["sc_req_item"][-1]["_hidden"] = True
    result = await _trace(settings, fake, number=REQ_NUM)
    assert result["status"] == "success"
    assert "items" in result["truncation"]
    assert "ACTIVE_REQUEST_NO_OPEN_ITEMS" not in _observed(result)
    assert _trace_warned(result, "ACTIVE_REQUEST_NO_OPEN_ITEMS")


async def test_trace_sections_page_independently(settings: Settings) -> None:
    first = await _trace(settings, number=REQ_NUM, limit=1)
    second = await _trace(settings, number=REQ_NUM, limit=1, offset=1)
    assert len(first["data"]["items"]) == len(second["data"]["items"]) == 1
    assert _ids(first["data"]["items"]) | _ids(second["data"]["items"]) == {
        RITM_A,
        RITM_B,
    }
    assert first["truncation"]["items"]["next_offset"] == 1
    assert first["truncation"]["tasks"]["next_offset"] == 1
    assert len(first["data"]["tasks"]) == 1
    assert first["data"]["root"] == second["data"]["root"]


# -- 5. Default sections, optional sections and masking -----------------------


@pytest.mark.parametrize("explicit", [False, True])
async def test_trace_default_include_reads_only_the_tree(
    settings: Settings, explicit: bool
) -> None:
    fake = _tree()
    arguments: dict[str, Any] = (
        {"include": ["approvals", "items", "tasks", "items"]} if explicit else {}
    )
    result = await _trace(settings, fake, number=REQ_NUM, **arguments)
    assert set(result["data"]) == DEFAULT_SECTIONS
    wire = json.dumps(result)
    for marker in (
        ORDER_NOTE,
        TASK_NOTE,
        PLAIN_ANSWER,
        "synthetic-quote.pdf",
        TRACE_CTX,
        ASSET,
    ):
        assert marker not in wire
    for table in OPTIONAL_TABLES:
        assert not fake.calls(table), table


async def test_trace_all_sections(settings: Settings) -> None:
    fake = _tree()
    result = await _trace(
        settings,
        fake,
        number=RITM_A_NUM,
        include=[
            "items",
            "tasks",
            "approvals",
            "variables",
            "journals",
            "attachments",
            "workflow",
            "assets",
        ],
        since=TRACE_SINCE,
    )
    assert result["status"] == "success"
    data = result["data"]
    assert set(data) == DEFAULT_SECTIONS | {
        "variables",
        "journals",
        "attachments",
        "workflow",
        "assets",
    }
    assert data["attachments"] == [
        {
            "sys_id": ATTACHMENT,
            "table_name": "sc_req_item",
            "table_sys_id": RITM_A,
            "file_name": "synthetic-quote.pdf",
            "content_type": "application/pdf",
            "size_bytes": data["attachments"][0]["size_bytes"],
            "at": "2026-02-01 08:05:00",
        }
    ]
    assert str(data["attachments"][0]["size_bytes"]) == "1024"
    assert "synthetic-hash" not in json.dumps(result)
    metadata = {
        "sys_id",
        "table_name",
        "table_sys_id",
        "file_name",
        "content_type",
        "size_bytes",
        "sys_created_on",
    }
    for request in fake.calls("sys_attachment"):
        assert set(request.url.params["sysparm_fields"].split(",")) <= metadata
    assert data["workflow"] == [
        {
            "request_item": RITM_A,
            "contexts": [
                {
                    "sys_id": TRACE_CTX,
                    "state": "finished",
                    "workflow_version": TRACE_VERSION,
                }
            ],
        }
    ]
    assert _trace_warned(result, "workflow")
    assert [
        {key: row[key] for key in ("sys_id", "request_line")} for row in data["assets"]
    ] == [{"sys_id": ASSET, "request_line": RITM_A}]
    (variables,) = [row for row in data["variables"] if row["request_item"] == RITM_A]
    answers = variables["answers"]
    entries = answers["entries"] if isinstance(answers, dict) else answers
    values = {entry["name"]: entry for entry in entries}
    assert values["requested_value"]["raw_value"] == PLAIN_ANSWER
    assert values["requested_value"]["masked"] is False
    assert values["api_key"]["raw_value"] == "***MASKED***"
    assert values["api_key"]["masked"] is True
    assert SECRET_ANSWER not in json.dumps(result)
    assert len(fake.calls("sc_item_option_mtom")) == 1
    assert {row["text"] for row in data["journals"]} == {ORDER_NOTE, TASK_NOTE}
    _no_outcome_claims(result)


async def test_trace_journals_default_to_a_90_day_window(settings: Settings) -> None:
    fake = _tree()
    result = await _trace(settings, fake, number=RITM_A_NUM, include=["journals"])
    assert result["status"] == "success"
    assert set(result["data"]) == {"root", "selected", "journals", "observations"}
    (query,) = _queries(fake, "sys_journal_field")
    assert "sys_created_on>=" in query
    assert OLD_NOTE not in json.dumps(result)


# -- 6. Errors, arguments, schema and determinism -----------------------------


@pytest.mark.parametrize("number", ["RITM0019999", "ritm0019999"])
async def test_trace_unknown_number_is_not_found(
    settings: Settings, number: str
) -> None:
    result = await _trace(settings, number=number)
    assert result["status"] == "error"
    assert result["error"]["code"] == "NOT_FOUND"
    assert result["error"]["message"] == "No visible record matches."
    assert result["data"] is None


async def test_trace_hidden_number_match_is_not_found(settings: Settings) -> None:
    fake = _tree()
    _row(fake, "sc_req_item", RITM_A)["_hidden"] = True
    result = await _trace(settings, fake, number=RITM_A_NUM)
    assert result["error"]["code"] == "NOT_FOUND"


async def test_trace_duplicate_number_is_ambiguous(settings: Settings) -> None:
    fake = _tree()
    twin = _tid(0x2FFF)
    _item(fake, twin, RITM_A_NUM, active=True, state="1")
    result = await _trace(settings, fake, number=RITM_A_NUM)
    assert result["error"]["code"] == "AMBIGUOUS_MATCH"
    candidates = sorted(
        result["error"]["outcome"]["candidates"], key=lambda row: row["sys_id"]
    )
    assert candidates == [
        {"table": "sc_req_item", "sys_id": RITM_A, "number": RITM_A_NUM},
        {"table": "sc_req_item", "sys_id": twin, "number": RITM_A_NUM},
    ]
    assert not fake.calls("sc_task")


async def test_trace_ambiguous_candidates_are_bounded(settings: Settings) -> None:
    fake = _tree()
    for index in range(25):
        _item(fake, _tid(0x40000 + index), RITM_A_NUM, active=True, state="1")
    result = await _trace(settings, fake, number=RITM_A_NUM)
    candidates = result["error"]["outcome"]["candidates"]
    assert result["error"]["code"] == "AMBIGUOUS_MATCH"
    assert 2 <= len(candidates) <= 20
    assert len({row["sys_id"] for row in candidates}) == len(candidates)


@pytest.mark.parametrize(
    "arguments,missing",
    [
        ({}, {"number", "table", "sys_id"}),
        ({"number": REQ_NUM, "table": "sc_request", "sys_id": REQ}, None),
        ({"number": REQ_NUM, "sys_id": REQ}, None),
        ({"number": REQ_NUM, "table": "sc_request"}, None),
        ({"table": "sc_request"}, {"sys_id"}),
        ({"sys_id": REQ}, {"table"}),
        ({"number": "INC0010001"}, None),
        ({"number": "RITM"}, None),
        ({"number": "RITM0010001^ORactive=true"}, None),
        ({"table": "incident", "sys_id": REQ}, None),
        ({"table": "sc_req_item", "sys_id": "not-a-sys-id"}, None),
        ({"number": REQ_NUM, "include": ["comments"]}, None),
        ({"number": REQ_NUM, "include": ["items", "content"]}, None),
        ({"number": REQ_NUM, "limit": 101}, None),
        ({"number": REQ_NUM, "offset": -1}, None),
        (
            {
                "number": REQ_NUM,
                "include": ["journals"],
                "since": "2026-01-01 00:00:00",
            },
            None,
        ),
    ],
)
async def test_trace_invalid_arguments_make_no_request(
    settings: Settings, arguments: dict[str, Any], missing: set[str] | None
) -> None:
    assert settings.max_row_limit == 100
    result = await _trace(settings, **arguments)
    assert result["status"] == "error"
    assert result["error"]["code"] == "INVALID_REQUEST"
    if missing is not None:
        reported = set(result["error"]["missing_arguments"])
        assert reported and reported <= missing
    assert not http_mock.calls


@pytest.mark.parametrize(
    "policy,include",
    [
        ("sys_journal_field", ["journals"]),
        ("sc_task", None),
        ("sysapproval_approver", ["approvals"]),
    ],
)
async def test_trace_date_policy_table_requires_since(
    settings: Settings, policy: str, include: list[str] | None
) -> None:
    settings.date_filter_required_tables = policy
    result = await _trace(settings, number=REQ_NUM, include=include)
    assert result["error"]["code"] == "INVALID_REQUEST"
    assert policy in result["error"]["message"]
    assert "since" in result["error"]["message"]
    assert not http_mock.calls


async def test_trace_date_policy_ignores_tables_not_queried(settings: Settings) -> None:
    settings.date_filter_required_tables = "sys_journal_field,sys_attachment"
    result = await _trace(settings, number=REQ_NUM)
    assert result["status"] == "success"


async def test_trace_since_bounds_only_policy_tables(settings: Settings) -> None:
    settings.date_filter_required_tables = "sc_task"
    fake = _tree()
    result = await _trace(settings, fake, number=REQ_NUM, since=TRACE_SINCE)
    assert result["status"] == "success"
    assert _ids(result["data"]["tasks"]) == {TASK_A1, TASK_A2, TASK_B1}
    assert all(
        f"sys_created_on>={TRACE_SINCE}" in query for query in _queries(fake, "sc_task")
    )
    for table in ("sc_request", "sc_req_item", "sysapproval_approver"):
        assert all(
            "sys_created_on>=" not in query for query in _queries(fake, table)
        ), table


@pytest.mark.parametrize(
    "missing", [("sc_req_item", "request"), ("sc_task", "request_item")]
)
async def test_trace_unverified_core_column_stops(
    settings: Settings, missing: tuple[str, str]
) -> None:
    fake = _tree()
    result = await _trace(settings, fake, omit={missing}, number=REQ_NUM)
    assert result["error"]["code"] == "SCHEMA_UNVERIFIED"
    assert ".".join(missing) in result["error"]["message"]
    assert not fake.calls(missing[0])


@pytest.mark.parametrize(
    "missing,section",
    [
        (("sysapproval_approver", "sysapproval"), "approvals"),
        (("sys_attachment", "table_sys_id"), "attachments"),
        (("alm_asset", "request_line"), "assets"),
        (("wf_context", "id"), "workflow"),
    ],
)
async def test_trace_unverified_optional_section_is_omitted(
    settings: Settings, missing: tuple[str, str], section: str
) -> None:
    fake = _tree()
    result = await _trace(
        settings, fake, omit={missing}, number=REQ_NUM, include=["items", section]
    )
    assert result["status"] == "success"
    assert section not in result["data"]
    assert _ids(result["data"]["items"]) == {RITM_A, RITM_B}
    assert _trace_warned(result, section)
    assert not fake.calls(missing[0])


async def test_trace_unverified_stage_is_left_out(settings: Settings) -> None:
    with_stage = await _trace(settings, number=REQ_NUM)
    without = await _trace(settings, omit={("sc_req_item", "stage")}, number=REQ_NUM)
    assert without["status"] == "success"
    assert all("stage" not in row for row in without["data"]["items"])
    assert all(
        row.get("stage") in {None, "request_approved"}
        for row in with_stage["data"]["items"]
    )


async def test_trace_explicit_nulls_equal_defaults(settings: Settings) -> None:
    default = await _trace(settings, number=REQ_NUM)
    nulls = await _trace(
        settings,
        number=REQ_NUM,
        table=None,
        sys_id=None,
        fields=None,
        since=None,
        window_days=None,
        limit=None,
        offset=None,
        include=None,
    )
    assert default["status"] == "success"
    assert nulls == default


async def test_trace_output_is_deterministic(settings: Settings) -> None:
    first = await _trace(settings, number=TASK_A2_NUM)
    reordered = _tree()
    for rows in reordered.tables.values():
        rows.reverse()
    second = await _trace(settings, reordered, number=TASK_A2_NUM)
    assert first["status"] == "success"
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    for section in ("items", "tasks"):
        assert [row["sys_id"] for row in first["data"][section]] == [
            row["sys_id"] for row in second["data"][section]
        ]
