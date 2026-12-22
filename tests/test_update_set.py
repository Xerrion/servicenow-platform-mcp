"""Offline Table API scenarios for the registered update_set tool."""

import re
from typing import TYPE_CHECKING, Any, TypedDict
from unittest.mock import AsyncMock
from urllib.parse import quote

import httpx2
import pytest
from mcp.server import MCPServer

from servicenow_mcp.auth import OAuthPKCEProvider
from servicenow_mcp.capabilities._table_read import Reader, ref
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.records.comparison import compare_fields
from servicenow_mcp.capabilities.update_set import context, dependencies, deployment
from servicenow_mcp.capabilities.update_set.comparison import compare_saved
from servicenow_mcp.errors import ServerError
from servicenow_mcp.mcp.tools.update_set import register_tools
from servicenow_mcp.platform.client import ServiceNowClient
from servicenow_mcp.platform.metadata._dictionary import (
    DictionaryField,
    DictionaryRegistry,
)
from servicenow_mcp.platform.metadata._dictionary_models import TableInheritance
from tests._mock_transport import http_mock
from tests.helpers import decode_response, get_tool_functions

if TYPE_CHECKING:
    from servicenow_mcp.config import Settings
    from tests._mock_transport import Route


class _CaptureTarget(TypedDict):
    sys_id: str
    table: str
    record_id: str


API = "https://test.service-now.com/api/now/table"
LOCAL, OTHER, REMOTE = "a" * 32, "b" * 32, "c" * 32
WIDGET, FIRST, SECOND = "d" * 32, "1" * 32, "2" * 32
NAME = f"sp_widget_{WIDGET}"
TARGET: _CaptureTarget = {"sys_id": LOCAL, "table": "sp_widget", "record_id": WIDGET}
SOURCE = "synthetic-source <&>\n"
GONE = {"table": "sp_widget", "sys_id": WIDGET, "action": "DELETE"}
RELEASE = {"remote_ids": [REMOTE], "expected": [GONE]}
SET_ORDER = "ORDERBYDESCsys_updated_on^ORDERBYsys_id"
COLUMNS = {
    "sys_update_set": "sys_id name application state parent sys_updated_on",
    "sys_remote_update_set": "sys_id name state commit_date sys_created_on sys_updated_on",
    "sys_update_xml": (
        "sys_id name action target_name sys_updated_on "
        "update_set remote_update_set payload"
    ),
    "sys_update_preview_problem": "sys_id type status remote_update_set",
    "sp_widget": "sys_id client_script active owner password opaque",
    "sys_script_include": "sys_id name sys_scope script",
    "sys_script": "sys_id name script",
    "x_sample": "sys_id script parent_ref watchers token_ref",
}
REFERENCES = {
    "owner": "sys_user",
    "parent_ref": "sys_metadata",
    "watchers": "sys_user",
    "token_ref": "sys_user",
}
TYPES = {
    "sys_id": "GUID",
    "parent": "reference",
    "application": "reference",
    "update_set": "reference",
    "remote_update_set": "reference",
    "sys_created_on": "glide_date_time",
    "sys_updated_on": "glide_date_time",
    "payload": "xml",
    "client_script": "script_client",
    "script": "script",
    "active": "boolean",
    "owner": "reference",
    "opaque": "opaque_type",
    "parent_ref": "reference",
    "watchers": "glide_list",
    "token_ref": "reference",
}


def _dictionary(
    settings: Settings, auth: OAuthPKCEProvider, omit: tuple[str, str] | None = None
) -> DictionaryRegistry:
    def fields(table: str) -> list[DictionaryField]:
        return [
            DictionaryField(
                name=name,
                internal_type=TYPES.get(name, "string"),
                attributes="",
                inherited_from=None,
                metadata={"reference": {"value": REFERENCES.get(name, "")}},
            )
            for name in COLUMNS[table].split()
            if (table, name) != omit
        ]

    dictionary = DictionaryRegistry(settings, auth)
    dictionary.get_all_fields = AsyncMock(side_effect=fields)  # type: ignore[method-assign]
    return dictionary


async def _call(
    settings: Settings,
    action: str,
    *,
    omit: tuple[str, str] | None = None,
    **arguments: Any,
) -> dict[str, Any]:
    auth = OAuthPKCEProvider(settings)
    dictionary = _dictionary(settings, auth, omit)
    mcp = MCPServer("test")
    register_tools(mcp, settings, auth, dictionary=dictionary)
    raw = await get_tool_functions(mcp)["update_set"](action=action, **arguments)
    # Each registered endpoint represents exactly one expected GET, including failures.
    assert all(route.call_count == 1 for route in http_mock.routes)
    assert all(call.request.method == "GET" for call in http_mock.calls)
    wire = raw.model_dump_json()
    forbidden = ("<record_update", "synthetic-source", '"payload":', r"\"payload\":")
    assert not any(marker in wire for marker in forbidden)
    return decode_response(raw)


def _root(*, remote: bool = False) -> Route:
    table = "sys_remote_update_set" if remote else "sys_update_set"
    sys_id = REMOTE if remote else LOCAL
    row = {
        "sys_id": sys_id,
        "name": "Sample set",
        "state": "committed" if remote else "in progress",
        "sys_updated_on": "2026-01-02 00:00:00",
    }
    if remote:
        row["sys_created_on"] = "2026-01-01 00:00:00"
    else:
        row.update(application="global", parent="")
    return http_mock.get(f"{API}/{table}/{sys_id}").respond(json={"result": row})


def _page(
    table: str,
    *rows: dict[str, Any],
    total: int | None = None,
    query: str | None = None,
) -> Route:
    url = f"{API}/{table}"
    endpoint = (
        re.compile(rf"^{re.escape(url)}\?.*\bsysparm_query={quote(query)}(?:&|$)")
        if query
        else url
    )
    return http_mock.get(endpoint).respond(
        json={"result": rows},
        headers={"X-Total-Count": str(len(rows) if total is None else total)},
    )


def _query(route: Route, expected: str) -> set[str]:
    params = route.calls.last.request.url.params
    assert params["sysparm_query"] == expected
    assert params["sysparm_display_value"] == "false"
    return set(params["sysparm_fields"].split(","))


async def _verify(
    settings: Settings,
    *selected: dict[str, Any],
    history: list[dict[str, Any]] | None = None,
    history_total: int | None = None,
    selected_total: int | None = None,
    target: _CaptureTarget = TARGET,
    **arguments: Any,
) -> dict[str, Any]:
    _root()
    name = f"{target['table']}_{target['record_id']}"
    history_query = f"name={name}^ORDERBYsys_id"
    selected_query = f"name={name}^update_set={target['sys_id']}^ORDERBYsys_id"
    if history is None:
        history = [
            {key: value for key, value in row.items() if key != "payload"}
            for row in selected
        ]
    page = _page("sys_update_xml", *history, total=history_total, query=history_query)
    lookup = _page(
        "sys_update_xml", *selected, total=selected_total, query=selected_query
    )
    result = await _call(settings, "verify_capture", **target, **arguments)
    history_fields = _query(page, history_query)
    assert {"sys_id", "name", "update_set"} <= history_fields
    assert "payload" not in history_fields
    selected_fields = _query(lookup, selected_query)
    assert {"sys_id", "name", "update_set", "action", "payload"} <= selected_fields
    params = page.calls.last.request.url.params
    if "limit" in arguments:
        limit = min(arguments["limit"], settings.max_row_limit)
        assert params["sysparm_limit"] == str(limit)
    assert params.get("sysparm_offset", "0") == str(arguments.get("offset", 0))
    params = lookup.calls.last.request.url.params
    assert params["sysparm_limit"] == str(min(2, settings.max_row_limit))
    assert "sysparm_offset" not in params
    return result


def _update(sys_id: str = FIRST, **changes: Any) -> dict[str, Any]:
    return {
        "sys_id": sys_id,
        "name": NAME,
        "action": "INSERT_OR_UPDATE",
        "target_name": "Sample widget",
        "sys_updated_on": "2026-01-02 00:00:00",
        "update_set": {"value": LOCAL},
        **changes,
    }


def _xml(
    *, record_id: str = WIDGET, action: str = "INSERT_OR_UPDATE", repeat: int = 1
) -> str:
    values = (
        f"<client_script><![CDATA[{SOURCE}]]></client_script>"
        f"<active>1</active><owner>{OTHER}</owner>"
        "<password>synthetic-source</password><opaque>synthetic-source</opaque>"
    )
    row = (
        f'<sp_widget action="{action}"><sys_id>{record_id}</sys_id>'
        f"{'' if action == 'DELETE' else values}</sp_widget>"
    )
    return f'<record_update table="sp_widget">{row * repeat}</record_update>'


def _widget(**fields: Any) -> Route:
    record = {"sys_id": WIDGET, "client_script": SOURCE, **fields}
    return http_mock.get(f"{API}/sp_widget/{WIDGET}").respond(json={"result": record})


@pytest.mark.parametrize(
    "action,arguments,missing",
    [
        ("unknown", {}, []),
        ("current", {"sys_id": LOCAL}, []),
        ("current", {"table": "sp_widget"}, []),
        ("current", {"record_id": WIDGET}, []),
        ("current", {"fields": ["name"]}, []),
        ("current", {"limit": 5}, []),
        ("current", {"offset": 1}, []),
        ("list", {"sys_id": LOCAL}, []),
        ("inspect", {}, ["sys_id"]),
        ("dependencies", {}, ["sys_id"]),
        ("dependencies", {"sys_id": LOCAL, "fields": ["name"]}, []),
        ("verify_capture", {"sys_id": LOCAL}, ["table", "record_id"]),
        ("verify_capture", {**TARGET, "record_id": "invalid"}, []),
        ("compare", TARGET, []),
        ("transport_status", {"sys_id": REMOTE, "fields": ["name"]}, []),
        ("compare", {"sys_id": LOCAL, "fields": []}, []),
        ("compare", {"sys_id": LOCAL, "fields": ["name", "name"]}, []),
        ("compare", {"sys_id": LOCAL, "fields": ["owner.name"]}, []),
        ("verify_capture", {**TARGET, "fields": ["*"]}, []),
        ("list", {"limit": 0}, []),
        ("list", {"offset": -1}, []),
        ("list", {"remote_ids": [REMOTE]}, []),
        ("job_status", {}, ["sys_id"]),
        ("job_status", {"sys_id": LOCAL, "fields": ["name"]}, []),
        ("job_status", {"sys_id": LOCAL, "limit": 5}, []),
        ("verify_deployment", {}, ["remote_ids", "expected"]),
        ("verify_deployment", {"remote_ids": [REMOTE]}, ["expected"]),
        ("verify_deployment", {**RELEASE, "sys_id": REMOTE}, []),
        ("verify_deployment", {**RELEASE, "limit": 5}, []),
        ("verify_deployment", {**RELEASE, "remote_ids": [REMOTE, REMOTE]}, []),
        ("verify_deployment", {**RELEASE, "remote_ids": [REMOTE, "invalid"]}, []),
        ("verify_deployment", {**RELEASE, "expected": [GONE, GONE]}, []),
        (
            "verify_deployment",
            {
                **RELEASE,
                "expected": [{"table": "sp_widget", "sys_id": WIDGET, "fields": {}}],
            },
            [],
        ),
    ],
)
async def test_invalid_requests_stop_before_rest(
    settings: Settings, action: str, arguments: dict[str, Any], missing: list[str]
) -> None:
    result = await _call(settings, action, **arguments)
    assert result["error"]["code"] == "INVALID_REQUEST"
    if missing:
        assert set(result["error"]["missing_arguments"]) == set(missing)
    assert not http_mock.calls


async def _require(
    settings: Settings, scope: str = "global", omit: tuple[str, str] | None = None
) -> None:
    auth = OAuthPKCEProvider(settings)
    async with ServiceNowClient(settings, auth) as client:
        await context.require_context(
            client, _dictionary(settings, auth, omit), scope, LOCAL
        )


async def test_current_reports_unknown_without_rest(settings: Settings) -> None:
    assert await _call(settings, "current") == {
        "status": "success",
        "data": {"scope": None, "update_set": None, "source": None, "verified": False},
    }
    with pytest.raises(CapabilityError) as error:
        await _require(settings)
    assert error.value.code == "CONTEXT_UNVERIFIED"
    assert not http_mock.calls


def _session(monkeypatch: pytest.MonkeyPatch, **changes: Any) -> None:
    evidence = {
        "scope": "global",
        "update_set": LOCAL,
        "source": "session",
        "verified": True,
        **changes,
    }
    monkeypatch.setattr(context, "current_context", AsyncMock(return_value=evidence))


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"source": "preference", "verified": False}, "CONTEXT_UNVERIFIED"),
        ({"source": "sys_user_preference", "verified": True}, "CONTEXT_UNVERIFIED"),
        ({"verified": "true"}, "CONTEXT_UNVERIFIED"),
        ({"source": None}, "CONTEXT_UNVERIFIED"),
        ({"scope": None}, "CONTEXT_UNVERIFIED"),
        ({"scope": OTHER.upper()}, "CONTEXT_UNVERIFIED"),
        ({"update_set": None}, "CONTEXT_UNVERIFIED"),
        ({"scope": OTHER}, "CONTEXT_MISMATCH"),
        ({"update_set": OTHER}, "CONTEXT_MISMATCH"),
    ],
)
async def test_context_requires_matching_session_before_lookup(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, Any],
    code: str,
) -> None:
    _session(monkeypatch, **changes)
    with pytest.raises(CapabilityError) as error:
        await _require(settings)
    assert error.value.code == code
    assert not http_mock.calls


@pytest.mark.parametrize("missing", ["session", "state", "application", "access"])
async def test_context_cannot_use_unavailable_evidence(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    if missing == "session":
        monkeypatch.setattr(
            context, "current_context", AsyncMock(side_effect=ServerError(SOURCE))
        )
    else:
        _session(monkeypatch)
    if missing == "access":
        http_mock.get(f"{API}/sys_update_set/{LOCAL}").respond(
            403, json={"error": {"message": SOURCE}}
        )
    with pytest.raises(CapabilityError) as error:
        await _require(settings, omit=("sys_update_set", missing))
    assert error.value.code == "CONTEXT_UNVERIFIED"
    assert "synthetic-source" not in str(error.value)
    assert len(http_mock.calls) == (1 if missing == "access" else 0)


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"sys_id": OTHER}, "CONTEXT_UNVERIFIED"),
        ({"state": ""}, "CONTEXT_UNVERIFIED"),
        ({"state": "complete"}, "CONTEXT_MISMATCH"),
        ({"application": {"display_value": "global"}}, "CONTEXT_UNVERIFIED"),
        ({"application": OTHER.upper()}, "CONTEXT_UNVERIFIED"),
        ({"application": {"value": OTHER}}, "CONTEXT_MISMATCH"),
    ],
)
async def test_context_requires_active_set_for_the_selected_application(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, Any],
    code: str,
) -> None:
    _session(monkeypatch)
    row = {"sys_id": LOCAL, "state": "in progress", "application": "global", **changes}
    http_mock.get(f"{API}/sys_update_set/{LOCAL}").respond(json={"result": row})
    with pytest.raises(CapabilityError) as error:
        await _require(settings)
    assert error.value.code == code


@pytest.mark.parametrize(
    "scope,application", [("global", "global"), (OTHER, {"value": OTHER})]
)
async def test_context_reads_exact_set_and_raw_application(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, scope: str, application: Any
) -> None:
    _session(monkeypatch, scope=scope)
    row = {"sys_id": LOCAL, "state": "in progress", "application": application}
    route = http_mock.get(f"{API}/sys_update_set/{LOCAL}").respond(json={"result": row})
    await _require(settings, scope)
    assert route.call_count == 1
    params = route.calls.last.request.url.params
    assert params["sysparm_display_value"] == "false"
    assert set(params["sysparm_fields"].split(",")) == {
        "sys_id",
        "state",
        "application",
    }


async def test_list_orders_and_bounds_the_page(settings: Settings) -> None:
    settings.max_row_limit = 1
    route = _page("sys_update_set", {"sys_id": LOCAL, "name": "Sample"}, total=5)
    result = await _call(settings, "list", limit=10, offset=2)
    assert result["data"]["sets"][0]["sys_id"] == LOCAL
    assert result["truncation"]["sets"]
    assert _query(route, SET_ORDER) == set(COLUMNS["sys_update_set"].split())
    params = route.calls.last.request.url.params
    assert (params["sysparm_limit"], params["sysparm_offset"]) == ("1", "2")


async def test_inspect_shows_children_and_duplicate_ids_without_xml(
    settings: Settings,
) -> None:
    _root()
    children = _page("sys_update_set", {"sys_id": OTHER, "parent": {"value": LOCAL}})
    updates = _page("sys_update_xml", _update(payload=_xml()), _update(SECOND))
    data = (await _call(settings, "inspect", sys_id=LOCAL))["data"]
    assert data["update_set"]["sys_id"] == LOCAL
    assert [child["sys_id"] for child in data["children"]] == [OTHER]
    assert {row["sys_id"] for row in data["updates"]} == {FIRST, SECOND}
    assert data["duplicates"] == {NAME: [FIRST, SECOND]}
    assert "parent" in _query(children, f"parent={LOCAL}^{SET_ORDER}")
    assert _query(updates, f"update_set={LOCAL}^ORDERBYsys_id") == {
        "sys_id",
        "name",
        "action",
        "target_name",
        "sys_updated_on",
        "update_set",
    }


async def test_committed_is_transport_state_not_verification(
    settings: Settings,
) -> None:
    root = _root(remote=True)
    row = _update(remote_update_set={"value": REMOTE})
    del row["update_set"]
    route = _page("sys_update_xml", row)
    data = (await _call(settings, "transport_status", sys_id=REMOTE))["data"]
    assert data["update_set"]["state"] == "committed"
    assert data["updates"][0]["sys_id"] == FIRST
    assert "verified" not in str(data) and "capture_status" not in str(data)
    assert set(root.calls.last.request.url.params["sysparm_fields"].split(",")) == set(
        COLUMNS["sys_remote_update_set"].split()
    ) - {"commit_date"}
    fields = _query(route, f"remote_update_set={REMOTE}^ORDERBYsys_id")
    assert "remote_update_set" in fields and "payload" not in fields


async def test_preview_problems_preserve_unknown_status(settings: Settings) -> None:
    _root(remote=True)
    problem = {"sys_id": FIRST, "type": "warning", "status": "custom_state"}
    route = _page(
        "sys_update_preview_problem", {**problem, "remote_update_set": REMOTE}
    )
    data = (await _call(settings, "preview_problems", sys_id=REMOTE))["data"]
    assert problem.items() <= data["problems"][0].items()
    assert _query(route, f"remote_update_set={REMOTE}^ORDERBYsys_id") == set(
        COLUMNS["sys_update_preview_problem"].split()
    )


async def test_optional_relation_acl_and_date_filter_do_not_bypass_policy(
    settings: Settings,
) -> None:
    settings.date_filter_required_tables = "sys_update_xml"
    _root()
    http_mock.get(f"{API}/sys_update_set").respond(403)
    result = await _call(settings, "inspect", sys_id=LOCAL)
    assert result["status"] == "success"
    assert set(result["data"]) == {"update_set"}
    assert any("children" in warning for warning in result["warnings"])
    assert any("updates" in warning for warning in result["warnings"])


@pytest.mark.parametrize("offset", [0, 2])
async def test_capture_verifies_selected_update_outside_history_page(
    settings: Settings, offset: int, caplog: pytest.LogCaptureFixture
) -> None:
    remote = _update(remote_update_set={"value": REMOTE})
    del remote["update_set"]
    selected = _update("3" * 32, payload=_xml())
    _widget()
    result = await _verify(
        settings,
        selected,
        history=[remote, _update(SECOND, update_set=OTHER)],
        history_total=offset + 3,
        limit=2,
        offset=offset,
    )
    data = result["data"]
    assert [row["sys_id"] for row in data["matches"]] == [FIRST, SECOND]
    assert data["customer_update_id"] == selected["sys_id"]
    assert data["actual_update_set"] == data["expected_update_set"] == LOCAL
    assert data["capture_status"] == "verified"
    assert data["changed"] == data["unverified"] == []
    assert "related_records_excluded" not in data
    assert result["truncation"]["matches"]["next_offset"] == offset + 2
    assert "synthetic-source" not in caplog.text and "<record_update" not in caplog.text


async def test_duplicate_selected_updates_are_ambiguous_off_page(
    settings: Settings,
) -> None:
    result = await _verify(
        settings,
        _update(SECOND, payload=_xml()),
        _update("3" * 32, payload=_xml()),
        history=[_update(update_set=OTHER)],
        history_total=3,
        limit=1,
    )
    assert result["data"]["capture_status"] == "ambiguous"
    assert result["truncation"]["matches"]["next_offset"] == 1


@pytest.mark.parametrize("row_limit", [1, 2])
async def test_incomplete_selected_count_cannot_establish_uniqueness(
    settings: Settings, row_limit: int
) -> None:
    settings.max_row_limit = row_limit
    result = await _verify(
        settings, _update(payload=_xml()), history_total=2, selected_total=2
    )
    assert result["data"]["capture_status"] == "unverified"
    assert result["warnings"]


async def test_singleton_selected_count_at_server_limit(settings: Settings) -> None:
    settings.max_row_limit = 1
    _widget()
    result = await _verify(settings, _update(payload=_xml()))
    assert result["data"]["capture_status"] == "verified"


async def test_compare_rejects_unsupported_names_and_duplicate_targets(
    settings: Settings,
) -> None:
    _root()
    _page(
        "sys_update_xml",
        _update(name="other-object-format", payload=_xml()),
        _update(SECOND, payload=_xml()),
        _update("3" * 32, payload=_xml()),
    )
    result = await _call(settings, "compare", sys_id=LOCAL)
    assert [row["capture_status"] for row in result["data"]["updates"]] == [
        "unverified",
        "ambiguous",
        "ambiguous",
    ]


async def test_missing_root_sort_field_stops_query(settings: Settings) -> None:
    result = await _call(settings, "list", omit=("sys_update_set", "sys_updated_on"))
    assert result["error"]["code"] == "SCHEMA_UNVERIFIED"
    assert not http_mock.calls


async def test_unconfirmed_relation_never_sends_a_filter(settings: Settings) -> None:
    _root(remote=True)
    result = await _call(
        settings,
        "transport_status",
        sys_id=REMOTE,
        omit=("sys_update_xml", "remote_update_set"),
    )
    assert result["data"]["update_set"]["sys_id"] == REMOTE
    assert "updates" not in result["data"]
    assert result["warnings"]


async def test_root_acl_is_an_error_not_an_empty_set(settings: Settings) -> None:
    http_mock.get(f"{API}/sys_update_set/{LOCAL}").respond(
        403, json={"error": {"message": "ACL denied"}}
    )
    result = await _call(settings, "inspect", sys_id=LOCAL)
    assert result["error"]["code"] == "ACL_DENIED"
    assert result["data"] is None


@pytest.mark.parametrize("status", [403, 404])
async def test_unreadable_current_record_cannot_verify_capture(
    settings: Settings, status: int
) -> None:
    http_mock.get(f"{API}/sp_widget/{WIDGET}").respond(
        status, json={"error": {"message": "ACL restricted: synthetic-source"}}
    )
    result = await _verify(settings, _update(payload=_xml()))
    assert result["data"]["capture_status"] == "unverified"
    assert result["data"]["changed"] == []
    assert result["warnings"]


async def test_hidden_set_reference_cannot_prove_capture(settings: Settings) -> None:
    update = _update()
    del update["update_set"]
    result = await _verify(settings, history=[update])
    assert result["data"]["capture_status"] == "unverified"
    assert result["warnings"]


@pytest.mark.parametrize(
    "key,value",
    [
        ("sys_id", None),
        ("sys_id", "invalid"),
        ("name", None),
        ("name", f"sp_widget_{OTHER}"),
        ("update_set", None),
        ("update_set", ""),
        ("update_set", OTHER),
    ],
)
async def test_history_cannot_substitute_for_invalid_selected_identity(
    settings: Settings, key: str, value: str | None
) -> None:
    selected = _update(payload=_xml())
    if value is None:
        del selected[key]
    else:
        selected[key] = value
    result = await _verify(settings, selected, history=[_update()])
    assert result["data"]["capture_status"] == "unverified"


@pytest.mark.parametrize("missing", [True, False])
async def test_conflicting_selected_and_history_evidence_cannot_verify(
    settings: Settings, missing: bool
) -> None:
    selected = [] if missing else [_update(SECOND, payload=_xml())]
    result = await _verify(settings, *selected, history=[_update()])
    assert result["data"]["capture_status"] in {"unverified", "ambiguous"}


async def test_capture_lists_both_sets_but_compares_only_selected(
    settings: Settings,
) -> None:
    previous = _update(update_set=OTHER, payload=_xml().replace(SOURCE, "older"))
    current = _widget(active="true", owner={"value": OTHER, "display_value": "Sample"})
    fields = ["client_script", "active", "owner"]
    result = await _verify(
        settings,
        _update(SECOND, payload=_xml()),
        history=[previous, _update(SECOND)],
        fields=fields,
    )
    data = result["data"]
    assert data["expected_update_set"] == LOCAL
    assert data["name"] == NAME
    assert {(m["sys_id"], m["actual_update_set"]) for m in data["matches"]} == {
        (FIRST, OTHER),
        (SECOND, LOCAL),
    }
    assert data["capture_status"] == "verified"
    assert data["changed"] == data["unverified"] == []
    assert data["customer_update_id"] == SECOND
    assert data["actual_update_set"] == LOCAL
    assert set(current.calls.last.request.url.params["sysparm_fields"].split(",")) == {
        "sys_id",
        *fields,
    }


@pytest.mark.parametrize(
    "sets,status",
    [([], "not_observed"), ([OTHER], "different_set"), ([LOCAL, LOCAL], "ambiguous")],
)
async def test_no_unique_selected_capture_never_reads_current_record(
    settings: Settings, sets: list[str], status: str
) -> None:
    rows = [
        _update(key, update_set=value)
        for key, value in zip((FIRST, SECOND), sets, strict=False)
    ]
    selected = [dict(row, payload=_xml()) for row in rows if row["update_set"] == LOCAL]
    data = (await _verify(settings, *selected, history=rows))["data"]
    assert data["capture_status"] == status
    assert [row["actual_update_set"] for row in data["matches"]] == sets


@pytest.mark.parametrize(
    "limit,offset,update_id",
    [
        pytest.param(1, 0, FIRST, id="first-of-two"),
        pytest.param(1, 1, SECOND, id="last-of-two"),
        pytest.param(3, 0, FIRST, id="acl-short-page"),
    ],
)
async def test_compare_cannot_verify_same_name_updates_on_incomplete_pages(
    settings: Settings, limit: int, offset: int, update_id: str
) -> None:
    _root()
    route = _page("sys_update_xml", _update(update_id, payload=_xml()), total=2)
    _widget()
    result = await _call(settings, "compare", sys_id=LOCAL, limit=limit, offset=offset)
    (row,) = result["data"]["updates"]
    assert (row["sys_id"], row["name"], row["actual_update_set"]) == (
        update_id,
        NAME,
        LOCAL,
    )
    assert row["capture_status"] == "unverified"
    assert row["changed"] == []
    assert any("updates" in w and "unique" in w for w in result["warnings"])
    assert "payload" in _query(route, f"update_set={LOCAL}^ORDERBYsys_id")
    params = route.calls.last.request.url.params
    assert params["sysparm_limit"] == str(limit)
    assert params.get("sysparm_offset", "0") == str(offset)


async def test_compare_verifies_matching_singleton_at_page_limit(
    settings: Settings,
) -> None:
    _root()
    _page("sys_update_xml", _update(payload=_xml()), total=1)
    _widget()
    result = await _call(settings, "compare", sys_id=LOCAL, limit=1)
    (row,) = result["data"]["updates"]
    assert row["capture_status"] == "verified"
    assert row["changed"] == row["unverified"] == []


async def test_compare_uses_current_page_and_detects_changed_script(
    settings: Settings,
) -> None:
    _root()
    route = _page("sys_update_xml", _update(payload=_xml()), total=3)
    _widget(client_script=SOURCE.rstrip("\n"))
    result = await _call(settings, "compare", sys_id=LOCAL, limit=1, offset=1)
    (row,) = result["data"]["updates"]
    assert row["sys_id"] == FIRST
    assert row["actual_update_set"] == row["expected_update_set"] == LOCAL
    assert row["capture_status"] == "mismatch"
    assert row["changed"] == ["client_script"] and row["unverified"] == []
    assert result["truncation"]["updates"]
    assert "payload" in _query(route, f"update_set={LOCAL}^ORDERBYsys_id")
    params = route.calls.last.request.url.params
    assert (params["sysparm_limit"], params["sysparm_offset"]) == ("1", "1")


@pytest.mark.parametrize(
    "position,status",
    [
        ("before", "verified"),
        ("after", "mismatch"),
        ("both", "verified"),
        ("duplicate", "unverified"),
    ],
)
async def test_capture_compares_only_the_primary_script_include(
    settings: Settings, position: str, status: str, caplog: pytest.LogCaptureFixture
) -> None:
    record_id = "e" * 32
    name = f"sys_script_include_{record_id}"
    primary = (
        '<sys_script_include action="INSERT_OR_UPDATE">'
        f"<sys_id>{record_id}</sys_id><script><![CDATA[{SOURCE}]]></script>"
        "</sys_script_include>"
    )
    related = (
        '<sys_es_latest_script action="INSERT_OR_UPDATE">'
        f"<sys_id>{OTHER}</sys_id><script>synthetic-source-related</script>"
        "</sys_es_latest_script>"
    )
    match position:
        case "before":
            rows = related + primary
        case "after":
            rows = primary + related
        case "both":
            rows = related + primary + related.replace(OTHER, REMOTE)
        case "duplicate":
            rows = primary + related + primary
        case _:
            raise AssertionError(position)
    payload = f'<record_update table="sys_script_include">{rows}</record_update>'
    if position != "duplicate":
        current = "synthetic-source-related" if status == "mismatch" else SOURCE
        http_mock.get(f"{API}/sys_script_include/{record_id}").respond(
            json={"result": {"sys_id": record_id, "script": current}}
        )
    result = await _verify(
        settings,
        _update(name=name, payload=payload),
        target={"sys_id": LOCAL, "table": "sys_script_include", "record_id": record_id},
    )
    data = result["data"]
    assert data["capture_status"] == status
    assert data["changed"] == (["script"] if status == "mismatch" else [])
    if position != "duplicate":
        assert data["unverified"] == []
        assert data["related_records_excluded"] == (2 if position == "both" else 1)
        assert any("related" in warning.lower() for warning in result["warnings"])
    assert "synthetic-source" not in caplog.text and "<record_update" not in caplog.text


@pytest.mark.parametrize(
    "current,status,changed",
    [
        ("line 1\r\nline 2", "verified", []),
        ("line 1\r\nother", "mismatch", ["script"]),
    ],
)
async def test_capture_does_not_report_serialized_crlf_as_changed(
    settings: Settings, current: str, status: str, changed: list[str]
) -> None:
    record_id = "e" * 32
    payload = (
        '<record_update table="sys_script_include">'
        '<sys_script_include action="INSERT_OR_UPDATE">'
        f"<sys_id>{record_id}</sys_id>"
        "<script><![CDATA[line 1\r\nline 2]]></script>"
        "</sys_script_include></record_update>"
    )
    http_mock.get(f"{API}/sys_script_include/{record_id}").respond(
        json={"result": {"sys_id": record_id, "script": current}}
    )
    result = await _verify(
        settings,
        _update(name=f"sys_script_include_{record_id}", payload=payload),
        target={"sys_id": LOCAL, "table": "sys_script_include", "record_id": record_id},
    )
    assert result["data"]["capture_status"] == status
    assert result["data"]["changed"] == changed
    saved = compare_saved(
        "sys_script_include",
        record_id,
        "INSERT_OR_UPDATE",
        payload,
        ["script"],
        {"sys_id": record_id, "script": current},
        [
            DictionaryField(
                name="script",
                internal_type="script",
                attributes="",
                inherited_from=None,
            )
        ],
        deleted=False,
    )
    assert (saved["capture_status"], saved["changed"]) == (status, changed)


@pytest.mark.parametrize(
    "fields,status,unverified",
    [
        (["client_script"], "verified", []),
        (["client_script", "owner"], "unverified", ["owner"]),
    ],
)
async def test_capture_skips_only_the_structured_field(
    settings: Settings,
    fields: list[str],
    status: str,
    unverified: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = (
        _xml()
        .replace(
            f"<owner>{OTHER}</owner>",
            "<owner><value>synthetic-source-value</value>"
            "<name>synthetic-source-name</name>"
            "<type>synthetic-source-type</type></owner>",
        )
        .replace(
            "</record_update>",
            '<sys_translated_text action="delete_multiple"/></record_update>',
        )
    )
    _widget(owner="")
    result = await _verify(settings, _update(payload=payload), fields=fields)
    data = result["data"]
    assert data["capture_status"] == status
    assert data["changed"] == []
    assert data["unverified"] == unverified
    # An empty cleanup instruction is not an excluded record.
    assert "related_records_excluded" not in data
    assert "synthetic-source" not in caplog.text


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "malformed",
        "oversize",
        "dtd",
        "entity",
        "multiple",
        "nested",
        "wrong_id",
    ],
)
async def test_invalid_payload_cannot_verify_capture(
    settings: Settings, case: str, caplog: pytest.LogCaptureFixture
) -> None:
    payload = _xml()
    match case:
        case "missing":
            payload = None
        case "malformed":
            payload = payload[:-1]
        case "oversize":
            # Below 2 Mi characters, above 2 MiB of UTF-8, otherwise valid.
            payload = "<!--" + "ø" * (1024 * 1024) + "-->" + payload
        case "dtd":
            payload = "<!DOCTYPE record_update>" + payload
        case "entity":
            payload = '<!DOCTYPE record_update [<!ENTITY sample "value">]>' + payload
        case "multiple":
            payload = _xml(repeat=2)
        case "nested":
            payload = payload.replace(
                "</sp_widget>",
                f"<wrapper><sp_widget><sys_id>{WIDGET}</sys_id></sp_widget></wrapper>"
                "</sp_widget>",
            )
        case "wrong_id":
            payload = _xml(record_id=OTHER)
    data = (await _verify(settings, _update(payload=payload)))["data"]
    assert data["capture_status"] == "unverified"
    assert "synthetic-source" not in caplog.text and "<record_update" not in caplog.text


async def test_exact_xml_byte_limit_still_compares(settings: Settings) -> None:
    payload = _xml()
    payload += " " * (2 * 1024 * 1024 - len(payload.encode("utf-8")))
    _widget()
    result = await _verify(settings, _update(payload=payload))
    assert result["data"]["capture_status"] == "verified"


async def test_masked_and_unknown_fields_cannot_verify_capture(
    settings: Settings,
) -> None:
    _root()
    _page("sys_update_xml", _update(payload=_xml()))
    _widget(
        client_script="***MASKED***",
        password="synthetic-source",
        opaque="synthetic-source",
    )
    fields = ["client_script", "password", "opaque"]
    result = await _call(settings, "compare", sys_id=LOCAL, fields=fields)
    (row,) = result["data"]["updates"]
    assert row["capture_status"] == "unverified"
    assert set(row["unverified"]) == set(fields)
    assert row["changed"] == []


async def test_empty_script_projection_is_not_equality(settings: Settings) -> None:
    _root()
    _page("sys_update_xml", _update(payload=_xml()))
    result = await _call(
        settings, "compare", sys_id=LOCAL, omit=("sp_widget", "client_script")
    )
    assert result["data"]["updates"][0]["capture_status"] == "unverified"


@pytest.mark.parametrize(
    "action,record_id,status",
    [
        ("DELETE", WIDGET, "verified"),
        ("DELETE", OTHER, "unverified"),
        ("INSERT_OR_UPDATE", WIDGET, "unverified"),
    ],
)
async def test_delete_requires_a_matching_delete_record_without_a_live_get(
    settings: Settings, action: str, record_id: str, status: str
) -> None:
    xml = _xml(action=action, record_id=record_id)
    result = await _verify(settings, _update(action="DELETE", payload=xml))
    assert result["data"]["capture_status"] == status


USER, HELPER, EXTRA = "4" * 32, "5" * 32, "6" * 32
_INCLUDE = "sys_script_include"


def _captured(
    update_id: str,
    table: str,
    record_id: str,
    action: str = "INSERT_OR_UPDATE",
    **fields: str,
) -> dict[str, Any]:
    values = "".join(f"<{k}><![CDATA[{v}]]></{k}>" for k, v in fields.items())
    return _update(
        update_id,
        name=f"{table}_{record_id}",
        action=action,
        payload=(
            f'<record_update table="{table}"><{table} action="{action}">'
            f"<sys_id>{record_id}</sys_id>{values}</{table}></record_update>"
        ),
    )


def _widget_update(script: str, **fields: str) -> dict[str, Any]:
    values = {"owner": "", "sys_scope": "global", **fields}
    return _captured(FIRST, "sp_widget", WIDGET, client_script=script, **values)


def _include(sys_id: str, name: str, scope: str = "global") -> dict[str, Any]:
    return {"sys_id": sys_id, "name": name, "sys_scope": {"value": scope}}


class _Source:
    """Answer encoded Table API queries from synthetic rows, as one source instance."""

    def __init__(self, *updates: dict[str, Any], **tables: list[dict[str, Any]]):
        _root()
        self.queries: list[tuple[str, str]] = []
        self.failing: dict[str, int] = {}
        self.total: int | None = None
        for table, rows in {"sys_update_xml": list(updates), **tables}.items():
            route = http_mock.get(f"{API}/{table}")
            route.mock(side_effect=self._answer(table, rows))

    def _answer(self, table: str, rows: list[dict[str, Any]]) -> Any:
        def respond(request: httpx2.Request) -> httpx2.Response:
            params = request.url.params
            query = params["sysparm_query"]
            self.queries.append((table, query))
            if table in self.failing:
                return httpx2.Response(
                    self.failing[table], json={"error": {"message": SOURCE}}
                )
            found = rows
            if match := re.match(r"(\w+)IN([^^]*)", query):
                wanted = match[2].split(",")
                found = [row for row in rows if row.get(match[1]) in wanted]
            elif match := re.match(r"(\w+)=([^^]*)", query):
                found = [row for row in rows if ref(row.get(match[1])) == match[2]]
            fields = params["sysparm_fields"].split(",")
            start = int(params.get("sysparm_offset", 0))
            page = found[start : start + int(params["sysparm_limit"])]
            total = len(found)
            if self.total is not None and table == "sys_update_xml":
                total = self.total
            return httpx2.Response(
                200,
                json={"result": [{k: r[k] for k in fields if k in r} for r in page]},
                headers={"X-Total-Count": str(total)},
            )

        return respond


async def _dependencies(settings: Settings, **arguments: Any) -> dict[str, Any]:
    auth = OAuthPKCEProvider(settings)
    mcp = MCPServer("test")
    register_tools(mcp, settings, auth, dictionary=_dictionary(settings, auth))
    tool = get_tool_functions(mcp)["update_set"]
    raw = await tool(action="dependencies", sys_id=LOCAL, **arguments)
    assert all(call.request.method == "GET" for call in http_mock.calls)
    wire = raw.model_dump_json()
    assert "<record_update" not in wire and "synthetic-source" not in wire
    return decode_response(raw)


def _edges(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Index edges by the referenced id or class name."""
    edges = result["data"]["edges"]
    found = {edge["to"].get("name") or edge["to"]["sys_id"]: edge for edge in edges}
    assert len(found) == len(edges)
    return found


async def test_dependencies_separate_members_from_records_only_on_source(
    settings: Settings,
) -> None:
    source = _Source(
        _widget_update("var a = new Helper();", owner=USER),
        _captured(
            SECOND, _INCLUDE, HELPER, name="Helper", sys_scope="global", script=""
        ),
        sys_script_include=[_include(HELPER, "Helper")],
        sys_user=[{"sys_id": USER}],
    )
    result = await _dependencies(settings)
    data = result["data"]
    origin = {"table": "sp_widget", "sys_id": WIDGET}
    assert data["edges"] == [
        {
            "from": origin,
            "to": {"table": "sys_user", "sys_id": USER},
            "field": "owner",
            "kind": "reference",
            "resolution": "visible_on_source",
        },
        {
            "from": origin,
            "to": {
                "table": _INCLUDE,
                "name": "Helper",
                "scope": "global",
                "sys_id": HELPER,
            },
            "field": "client_script",
            "kind": "script_candidate",
            "resolution": "in_set",
        },
    ]
    assert data["evidence"]["instance"] == "source"
    assert data["evidence"]["target_checked"] is False
    assert data["set_index"] == {"complete": True}
    assert data["updates"] == {"analyzed": 2, "deleted": 0, "unreadable": 0}
    assert data["gaps"] == []
    assert data["complete"] is True
    assert "warnings" not in result and "truncation" not in result
    assert ("sys_user", f"sys_idIN{USER}^ORDERBYsys_id") in source.queries


async def test_dependencies_report_ambiguous_deleted_and_dynamic_separately(
    settings: Settings,
) -> None:
    script = "new Twin(); new global.Gone(); new Missing(); new GlideAjax(kind); new GlideRecord('x');"
    _Source(
        _widget_update(script, owner=USER),
        _captured(SECOND, _INCLUDE, HELPER, "DELETE", name="Gone", sys_scope="global"),
        _captured("3" * 32, "sys_user", USER, "DELETE"),
        sys_script_include=[
            _include(EXTRA, "Twin"),
            _include(OTHER, "Twin"),
            _include(REMOTE, "Missing", OTHER),
        ],
    )
    data = (await _dependencies(settings))["data"]
    edges = _edges({"data": data})
    assert {key: edge["resolution"] for key, edge in edges.items()} == {
        USER: "deleted_in_set",
        "Twin": "ambiguous",
        "Gone": "deleted_in_set",
        "Missing": "unresolved",
    }
    assert edges["Twin"]["to"]["candidates"] == [EXTRA, OTHER]
    assert "sys_id" not in edges["Twin"]["to"]
    # A namesake in another scope is not a match.
    assert edges["Missing"]["reason"] == "not_visible"
    assert data["gaps"] == [
        {
            "code": "dynamic_reference",
            "from": {"table": "sp_widget", "sys_id": WIDGET},
            "fields": ["client_script"],
        }
    ]
    assert data["updates"] == {"analyzed": 1, "deleted": 2, "unreadable": 0}
    assert data["complete"] is False


async def test_dependencies_use_the_whole_set_for_membership_beyond_the_page(
    settings: Settings,
) -> None:
    settings.max_row_limit = 1
    source = _Source(
        _widget_update("new Helper();", owner=USER),
        _captured(
            SECOND, _INCLUDE, HELPER, name="Helper", sys_scope="global", script=""
        ),
        _captured("3" * 32, "sys_user", USER, name="synthetic-source"),
        sys_script_include=[],
    )
    result = await _dependencies(settings)
    edges = _edges(result)
    assert edges[USER]["resolution"] == edges["Helper"]["resolution"] == "in_set"
    assert result["truncation"]["updates"]["next_offset"] == 1
    assert result["data"]["set_index"] == {"complete": True}
    assert result["data"]["complete"] is False
    assert "sys_user" not in {table for table, _ in source.queries}


async def test_dependencies_with_hidden_updates_do_not_claim_a_complete_index(
    settings: Settings,
) -> None:
    source = _Source(
        _widget_update("", owner=USER),
        _update(SECOND, name="sys_dictionary_x_sample_note", payload="<x/>"),
        sys_user=[{"sys_id": USER}],
    )
    source.total = 5
    result = await _dependencies(settings)
    data = result["data"]
    assert _edges(result)[USER]["resolution"] == "visible_on_source"
    assert data["set_index"] == {
        "complete": False,
        "reasons": ["incomplete_pages", "unmapped_update_name"],
        "unmapped_updates": 1,
    }
    assert data["gaps"] == [
        {"code": "unmapped_update_name", "from": {"customer_update": SECOND}}
    ]
    assert data["complete"] is False
    assert any("set_index" in warning for warning in result["warnings"])


@pytest.mark.parametrize(
    "table,status,reason",
    [
        ("sys_user", 403, "lookup_failed"),
        ("sys_user", None, "policy_blocked"),
        ("sys_script_include", 500, "lookup_failed"),
    ],
)
async def test_dependencies_failed_lookup_is_inconclusive(
    settings: Settings, table: str, status: int | None, reason: str
) -> None:
    source = _Source(
        _widget_update("new Helper();", owner=USER),
        _captured(
            SECOND, _INCLUDE, HELPER, name="Helper", sys_scope="global", script=""
        ),
        sys_script_include=[_include(HELPER, "Helper")],
        sys_user=[{"sys_id": USER}],
    )
    if status:
        source.failing[table] = status
    else:
        settings.date_filter_required_tables = table
    result = await _dependencies(settings)
    edge = _edges(result)[USER if table == "sys_user" else "Helper"]
    assert (edge["resolution"], edge["reason"]) == ("unresolved", reason)
    assert result["data"]["complete"] is False
    assert any("inconclusive" in warning for warning in result["warnings"])


async def test_dependencies_name_unusable_fields_without_their_values(
    settings: Settings,
) -> None:
    sample = _captured(
        FIRST,
        "x_sample",
        WIDGET,
        parent_ref="synthetic-source",
        watchers=f"{USER},{EXTRA}",
        token_ref=OTHER,
        note="synthetic-source",
    )
    broken = _update(SECOND, name=f"x_sample_{HELPER}", payload="<broken")
    _Source(sample, broken, sys_user=[{"sys_id": USER}])
    result = await _dependencies(settings)
    edges = _edges(result)
    assert edges[USER]["resolution"] == "visible_on_source"
    assert (edges[EXTRA]["resolution"], edges[EXTRA]["reason"]) == (
        "unresolved",
        "not_visible",
    )
    # A masked reference must not leak its id.
    assert OTHER not in str(result)
    gaps = {gap["code"]: gap for gap in result["data"]["gaps"]}
    assert gaps["unreadable_fields"]["fields"] == ["script", "token_ref"]
    assert gaps["non_sys_id_reference"]["fields"] == ["parent_ref"]
    assert gaps["unknown_fields"]["fields"] == ["note"]
    assert gaps["unreadable_payload"]["from"]["sys_id"] == HELPER
    assert result["data"]["updates"] == {"analyzed": 1, "deleted": 0, "unreadable": 1}


async def test_dependencies_match_a_subclass_update_through_a_base_reference(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain = TableInheritance(
        tables=["sys_script_include", "sys_metadata"], complete=True
    )
    monkeypatch.setattr(
        DictionaryRegistry, "get_inheritance", AsyncMock(return_value=chain)
    )
    fields = {"script": "", "watchers": "", "token_ref": ""}
    _Source(
        _captured(FIRST, "x_sample", WIDGET, parent_ref=HELPER, **fields),
        _captured(
            SECOND, _INCLUDE, HELPER, name="Helper", sys_scope="global", script=""
        ),
    )
    edge = _edges(await _dependencies(settings))[HELPER]
    assert edge["to"] == {"table": _INCLUDE, "sys_id": HELPER}
    assert edge["resolution"] == "in_set"


async def test_dependencies_match_only_the_source_scope_or_explicit_global(
    settings: Settings,
) -> None:
    script = (
        "// uses class Commented to load data\n"
        "class Local { }\n"
        "new Local(); new Commented(); new Shared(); new global.Shared(); new x_app.Shared();"
    )
    _Source(
        _widget_update(script, sys_scope=OTHER),
        sys_script_include=[
            _include(HELPER, "Shared"),
            _include(EXTRA, "Shared", OTHER),
        ],
    )
    data = (await _dependencies(settings))["data"]
    found = [
        (e["to"].get("scope"), e["to"].get("sys_id"), e.get("reason"))
        for e in data["edges"]
    ]
    assert found == [
        (OTHER, None, "not_visible"),
        (OTHER, EXTRA, None),
        ("global", HELPER, None),
        (None, None, "unsupported_qualifier"),
    ]


async def test_dependencies_size_limit_keeps_whole_records(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dependencies, "MAX_AUTO_BYTES", 600)
    fields = {"script": "", "parent_ref": "", "token_ref": ""}
    _Source(
        _captured(FIRST, "x_sample", WIDGET, watchers=USER, **fields),
        _captured(SECOND, "x_sample", HELPER, watchers=f"{USER},{EXTRA}", **fields),
        sys_user=[{"sys_id": USER}, {"sys_id": EXTRA}],
    )
    result = await _dependencies(settings)
    assert len(result["data"]["edges"]) == 1
    assert result["truncation"]["updates"] == {"reason": "size_limit", "next_offset": 1}
    assert result["data"]["complete"] is False
    second = await _dependencies(settings, offset=1, limit=1)
    assert len(second["data"]["edges"]) == 2
    assert second["data"]["complete"] is False


async def test_dependencies_listing_failure_is_an_error(settings: Settings) -> None:
    source = _Source(_widget_update(""))
    source.failing["sys_update_xml"] = 403
    result = await _dependencies(settings)
    assert result["status"] == "error"
    assert result["data"] is None


SET_ONE, SET_TWO, SET_THREE = "7" * 32, "8" * 32, "9" * 32
RULE = "0" * 32
_FIELD_TYPES = {"client_script": "script_client", "script": "script", "name": "string"}


def _expected(table: str, sys_id: str, **fields: str) -> dict[str, Any]:
    """Fingerprint source values as record_fingerprint does."""
    types = {name: _FIELD_TYPES[name] for name in fields}
    digests = compare_fields(fields, types, None)["fields"]
    return {"table": table, "sys_id": sys_id, "fields": digests}


class _Target:
    """A synthetic target after three commits that all change one Script Include."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.sets = [
            {
                "sys_id": sys_id,
                "name": f"Release {day}",
                "state": "committed",
                "commit_date": f"2026-01-0{day} 10:00:00",
                # Later changes to the set record are not commit evidence.
                "sys_updated_on": f"2026-02-0{9 - day} 10:00:00",
            }
            for day, sys_id in enumerate((SET_ONE, SET_TWO, SET_THREE), start=1)
        ]
        self.updates = [
            self.include(SET_ONE, "a1", "old 1"),
            self.captured(
                SET_ONE, "a2", "sp_widget", WIDGET, client_script="w", owner=USER
            ),
            self.include(SET_TWO, "b1", "old 2"),
            self.captured(
                SET_TWO,
                "b2",
                "sys_script",
                RULE,
                name="Rule",
                sys_scope="global",
                script="new Helper();",
            ),
            self.include(SET_THREE, "c1", "final"),
        ]
        self.problems: list[dict[str, Any]] = []
        self.live: dict[str, list[dict[str, Any]]] = {
            "sys_script_include": [
                {**_include(HELPER, "Helper"), "script": "final"},
            ],
            "sp_widget": [{"sys_id": WIDGET, "client_script": "w", "owner": USER}],
            "sys_script": [{"sys_id": RULE, "name": "Rule", "script": "new Helper();"}],
            "sys_user": [{"sys_id": USER}],
        }
        self.expected = [
            _expected(_INCLUDE, HELPER, script="final"),
            _expected("sp_widget", WIDGET, client_script="w"),
            _expected("sys_script", RULE, script="new Helper();"),
        ]
        self.remote_ids = [SET_ONE, SET_TWO, SET_THREE]
        self.failing: dict[str, int] = {}
        self.problem_count = "0"
        self.source: _Source | None = None

    @staticmethod
    def captured(
        owner_set: str,
        prefix: str,
        table: str,
        record_id: str,
        action: str = "INSERT_OR_UPDATE",
        **fields: str,
    ) -> dict[str, Any]:
        row = _captured(prefix * 16, table, record_id, action, **fields)
        del row["update_set"]
        return {**row, "remote_update_set": {"value": owner_set}}

    def include(self, owner_set: str, prefix: str, script: str) -> dict[str, Any]:
        return self.captured(
            owner_set,
            prefix,
            _INCLUDE,
            HELPER,
            name="Helper",
            sys_scope="global",
            script=script,
        )

    async def verify(self) -> dict[str, Any]:
        self.source = _Source(
            *self.updates,
            sys_remote_update_set=self.sets,
            sys_update_preview_problem=self.problems,
            **self.live,
        )
        self.source.failing = self.failing
        http_mock.get(
            re.compile(r".*/api/now/stats/sys_update_preview_problem\?.*")
        ).respond(json={"result": {"stats": {"count": self.problem_count}}})
        auth = OAuthPKCEProvider(self.settings)
        mcp = MCPServer("test")
        dictionary = _dictionary(self.settings, auth)
        register_tools(mcp, self.settings, auth, dictionary=dictionary)
        raw = await get_tool_functions(mcp)["update_set"](
            action="verify_deployment",
            remote_ids=self.remote_ids,
            expected=self.expected,
        )
        assert all(call.request.method == "GET" for call in http_mock.calls)
        wire = raw.model_dump_json()
        assert "<record_update" not in wire and "new Helper" not in wire
        return decode_response(raw)


@pytest.fixture()
def target(settings: Settings) -> _Target:
    return _Target(settings)


def _objects(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    objects = {item["sys_id"]: item for item in result["data"]["objects"]}
    assert len(objects) == len(result["data"]["objects"])
    return objects


def _statuses(result: dict[str, Any]) -> list[str]:
    return [item["status"] for item in result["data"]["sets"]]


async def test_deployment_verifies_each_object_against_its_last_set(
    target: _Target,
) -> None:
    result = await target.verify()
    data = result["data"]
    assert data["verdict"] == data["order_status"] == "verified"
    assert data["objects"] == [
        {
            "table": table,
            "sys_id": sys_id,
            "remote_update_set": set_id,
            "status": "verified",
        }
        for table, sys_id, set_id in (
            (_INCLUDE, HELPER, SET_THREE),
            ("sp_widget", WIDGET, SET_ONE),
            ("sys_script", RULE, SET_TWO),
        )
    ]
    assert data["sets"][0] == {
        "sys_id": SET_ONE,
        "name": "Release 1",
        "state": "committed",
        "commit_date": "2026-01-01 10:00:00",
        "updates": {"complete": True, "mapped": 2, "unmapped": 0},
        "problems": {"complete": True, "statuses": {}},
        "status": "verified",
    }
    # The business rule calls the class from another set of the same release.
    assert data["dependencies"] == {
        "status": "verified",
        "resolved": {"visible_on_target": 1, "in_release": 1},
        "unresolved": [],
        "gaps": [],
    }
    assert "warnings" not in result and "truncation" not in result
    assert target.source is not None
    payload_reads = "".join(q for t, q in target.source.queries if "sys_idIN" in q)
    assert "a1" * 16 not in payload_reads and "b1" * 16 not in payload_reads


async def test_old_code_after_three_commits_is_a_mismatch(target: _Target) -> None:
    target.live[_INCLUDE][0]["script"] = "old 2"
    result = await target.verify()
    assert _statuses(result) == ["verified"] * 3
    item = _objects(result)[HELPER]
    assert item["status"] == result["data"]["verdict"] == "mismatch"
    assert item["reasons"] == ["live_differs"]
    assert item["fields"] == {"live_differs": ["script"]}


@pytest.mark.parametrize(
    "problem,reason",
    [
        ({}, "problem_status_unknown"),
        ({"status": "custom_state"}, "problem_status_unknown"),
        ({"status": ""}, "unresolved_problems"),
        ({"status": "skipped"}, "skipped_updates"),
        ({"status": "ignored"}, None),
    ],
)
async def test_problem_status_limits_the_verdict_despite_identical_code(
    target: _Target, problem: dict[str, str], reason: str | None
) -> None:
    target.problems = [{"sys_id": EXTRA, "remote_update_set": SET_TWO, **problem}]
    result = await target.verify()
    assert {item["status"] for item in _objects(result).values()} == {"verified"}
    entry = result["data"]["sets"][1]
    assert entry.get("reasons", []) == ([reason] if reason else [])
    assert result["data"]["verdict"] == ("unverified" if reason else "verified")


@pytest.mark.parametrize("case", ["denied", "counted", "uncounted"])
async def test_empty_problem_list_needs_an_explicit_zero(
    target: _Target, case: str
) -> None:
    if case == "denied":
        target.failing["sys_update_preview_problem"] = 403
    else:
        target.problem_count = "1" if case == "counted" else ""
    result = await target.verify()
    assert result["data"]["verdict"] == "unverified"
    for entry in result["data"]["sets"]:
        assert entry["problems"] == {"complete": False, "statuses": {}}
        assert entry["reasons"] == ["problems_incomplete"]
    assert any("sys_update_preview_problem" in w for w in result["warnings"])


@pytest.mark.parametrize(
    "dates,status",
    [
        (("03", "02", "01"), "mismatch"),
        (("01", "01", "02"), "unverified"),
        (("01", None, "02"), "unverified"),
        (("02", None, "01"), "mismatch"),
    ],
)
async def test_only_increasing_commit_dates_prove_the_order(
    target: _Target, dates: tuple[str | None, ...], status: str
) -> None:
    for row, day in zip(target.sets, dates, strict=True):
        row["commit_date"] = f"2026-01-{day} 10:00:00" if day else ""
    result = await target.verify()
    assert result["data"]["order_status"] == result["data"]["verdict"] == status
    assert {item["status"] for item in _objects(result).values()} == {"verified"}


@pytest.mark.parametrize(
    "state,status",
    [
        ("previewed", "mismatch"),
        ("partial", "mismatch"),
        ("in_hierarchy", "unverified"),
    ],
)
async def test_every_set_must_be_committed(
    target: _Target, state: str, status: str
) -> None:
    target.sets[2]["state"] = state
    result = await target.verify()
    assert _statuses(result) == ["verified", "verified", status]
    assert result["data"]["verdict"] == status


async def test_extra_delete_in_a_set_is_a_mismatch(target: _Target) -> None:
    target.updates.append(target.captured(SET_THREE, "c2", "sys_user", USER, "DELETE"))
    result = await target.verify()
    assert _objects(result)[USER] == {
        "table": "sys_user",
        "sys_id": USER,
        "remote_update_set": SET_THREE,
        "captured": "delete",
        "status": "mismatch",
        "reasons": ["not_expected"],
    }
    # The widget still points to the record that a later set deletes.
    (edge,) = result["data"]["dependencies"]["unresolved"]
    assert (edge["to"]["sys_id"], edge["resolution"]) == (USER, "deleted_in_release")
    assert result["data"]["verdict"] == "mismatch"


@pytest.mark.parametrize(
    "captured,live,status,reason",
    [
        ("DELETE", False, "unverified", "absence_unproven"),
        ("DELETE", True, "mismatch", "still_visible"),
        ("INSERT_OR_UPDATE", True, "mismatch", "action_differs"),
        (None, False, "mismatch", "missing_from_sets"),
    ],
)
async def test_expected_delete_needs_a_captured_delete_and_never_proves_absence(
    target: _Target, captured: str | None, live: bool, status: str, reason: str
) -> None:
    target.expected.append({"table": "x_sample", "sys_id": EXTRA, "action": "DELETE"})
    if captured:
        target.updates.append(
            target.captured(SET_THREE, "c2", "x_sample", EXTRA, captured)
        )
    target.live["x_sample"] = [{"sys_id": EXTRA}] if live else []
    result = await target.verify()
    item = _objects(result)[EXTRA]
    assert item["status"] == result["data"]["verdict"] == status
    assert reason in item["reasons"]


@pytest.mark.parametrize("unmapped", [False, True])
async def test_missing_object_is_established_only_by_complete_sets(
    target: _Target, unmapped: bool
) -> None:
    target.updates = [row for row in target.updates if WIDGET not in row["name"]]
    if unmapped:
        target.updates.append(
            {
                **target.include(SET_ONE, "a3", ""),
                "name": "sys_dictionary_x_sample_note",
            }
        )
    result = await target.verify()
    item = _objects(result)[WIDGET]
    assert item["reasons"] == [
        "not_observed_in_sets" if unmapped else "missing_from_sets"
    ]
    assert item["status"] == ("unverified" if unmapped else "mismatch")
    assert "remote_update_set" not in item


@pytest.mark.parametrize("hidden", [False, True])
async def test_last_capture_must_hold_the_expected_version(
    target: _Target, hidden: bool
) -> None:
    target.updates[-1] = target.include(SET_THREE, "c1", "other")
    if hidden:
        target.updates.append({"remote_update_set": {"value": SET_THREE}})
    result = await target.verify()
    item = _objects(result)[HELPER]
    assert item["fields"] == {"captured_differs": ["script"]}
    if hidden:
        # A capture that is not visible can still hold the expected version.
        assert item["reasons"] == ["last_capture_uncertain", "captured_differs"]
        assert item["status"] == result["data"]["verdict"] == "unverified"
    else:
        assert item["status"] == result["data"]["verdict"] == "mismatch"


async def test_unselected_script_is_still_compared_with_the_capture(
    target: _Target,
) -> None:
    target.expected[2] = _expected("sys_script", RULE, name="Rule")
    target.live["sys_script"][0]["script"] = "old"
    result = await target.verify()
    item = _objects(result)[RULE]
    assert item["fields"] == {"live_drifted": ["script"]}
    assert item["status"] == "mismatch"


async def test_serialized_crlf_is_not_reported_as_changed_code(
    target: _Target,
) -> None:
    script = "line 1\r\nline 2"
    target.updates[-1] = target.include(SET_THREE, "c1", script)
    target.live[_INCLUDE][0]["script"] = script
    target.expected[0] = _expected(_INCLUDE, HELPER, script=script)
    assert (await target.verify())["data"]["verdict"] == "verified"


@pytest.mark.parametrize("case", ["hidden", "denied", "payload", "duplicate"])
async def test_unreadable_object_evidence_is_unverified(
    target: _Target, case: str
) -> None:
    match case:
        case "hidden":
            target.live["sp_widget"] = []
        case "denied":
            target.failing["sp_widget"] = 403
        case "payload":
            target.updates[1]["payload"] = "<broken"
        case _:
            target.updates.append({**target.updates[1], "sys_id": "a4" * 16})
    result = await target.verify()
    item = _objects(result)[WIDGET]
    assert item["status"] == result["data"]["verdict"] == "unverified"
    reason = {
        "hidden": "not_visible",
        "denied": "lookup_failed",
        "payload": "unreadable_payload",
        "duplicate": "ambiguous_updates",
    }[case]
    assert item["reasons"] == [reason]


async def test_class_renamed_by_a_later_set_does_not_resolve_by_its_old_name(
    target: _Target,
) -> None:
    target.live[_INCLUDE][0]["name"] = "Renamed"
    data = (await target.verify())["data"]
    (edge,) = data["dependencies"]["unresolved"]
    assert edge["to"] == {"table": _INCLUDE, "name": "Helper", "scope": "global"}
    assert data["verdict"] == "unverified"


async def test_unconfirmed_dependency_limits_the_verdict(target: _Target) -> None:
    target.live["sys_user"] = []
    data = (await target.verify())["data"]
    assert {item["status"] for item in data["objects"]} == {"verified"}
    (edge,) = data["dependencies"]["unresolved"]
    assert (edge["to"]["sys_id"], edge["resolution"], edge["reason"]) == (
        USER,
        "unresolved",
        "not_visible",
    )
    assert data["dependencies"]["status"] == data["verdict"] == "unverified"


async def test_update_list_failure_keeps_live_evidence(target: _Target) -> None:
    target.failing["sys_update_xml"] = 403
    target.live["sp_widget"][0]["client_script"] = "old"
    result = await target.verify()
    objects = _objects(result)
    assert objects[WIDGET]["status"] == "mismatch"
    assert objects[HELPER]["status"] == "unverified"
    assert all("updates_unreadable" in s["reasons"] for s in result["data"]["sets"])
    assert result["data"]["dependencies"]["status"] == "unverified"


async def test_hidden_set_stops_the_release_check(target: _Target) -> None:
    del target.sets[1]
    error = (await target.verify())["error"]
    assert error["code"] == "NOT_FOUND"
    assert error["outcome"] == {"remote_ids": [SET_TWO]}
    assert len(http_mock.calls) == 1


async def test_deployment_covers_sets_larger_than_one_page(target: _Target) -> None:
    target.settings.max_row_limit = 1
    data = (await target.verify())["data"]
    assert data["verdict"] == "verified"
    assert len(data["objects"]) == 3


async def test_list_cap_does_not_change_the_verdict(
    target: _Target, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deployment, "_MAX_LISTED", 1)
    for prefix, record_id in (("c2", EXTRA), ("c3", OTHER)):
        target.updates.append(
            target.captured(SET_THREE, prefix, "x_sample", record_id, "DELETE")
        )
    result = await target.verify()
    assert result["data"]["verdict"] == "mismatch"
    # Expected objects are always listed; only unexpected ones are capped.
    assert [*_objects(result)] == [HELPER, WIDGET, RULE, EXTRA]
    assert result["truncation"]["objects"] == {"reason": "item_limit", "omitted": 1}


async def test_direct_edges_of_an_imported_set_use_its_own_membership(
    settings: Settings,
) -> None:
    target = _Target(settings)
    other = target.captured(SET_TWO, "b3", "sys_user", USER, "DELETE")
    _Source(*target.updates, other, **target.live)
    auth = OAuthPKCEProvider(settings)

    def clients() -> ServiceNowClient:
        return ServiceNowClient(settings, auth)

    async with clients() as client:
        read = Reader(client, _dictionary(settings, auth), settings, 20, 0)
        found = await dependencies.direct_edges(
            read, clients, SET_ONE, relation="remote_update_set"
        )
    # The deletion belongs to another imported set.
    (edge,) = found["edges"]
    assert (edge["to"]["sys_id"], edge["resolution"]) == (USER, "visible_on_source")
    assert found["complete"] is True
    assert found["updates"] == {"analyzed": 2, "deleted": 0, "unreadable": 0}
