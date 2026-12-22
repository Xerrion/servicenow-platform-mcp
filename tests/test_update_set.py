"""Offline Table API scenarios for the registered update_set tool."""

import re
from typing import TYPE_CHECKING, Any, TypedDict
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
from mcp.server import MCPServer

from servicenow_mcp.auth import OAuthPKCEProvider
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.update_set import context
from servicenow_mcp.errors import ServerError
from servicenow_mcp.mcp.tools.update_set import register_tools
from servicenow_mcp.platform.client import ServiceNowClient
from servicenow_mcp.platform.metadata._dictionary import (
    DictionaryField,
    DictionaryRegistry,
)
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
SET_ORDER = "ORDERBYDESCsys_updated_on^ORDERBYsys_id"
COLUMNS = {
    "sys_update_set": "sys_id name application state parent sys_updated_on",
    "sys_remote_update_set": "sys_id name state sys_created_on sys_updated_on",
    "sys_update_xml": (
        "sys_id name action target_name sys_updated_on "
        "update_set remote_update_set payload"
    ),
    "sys_update_preview_problem": "sys_id type status remote_update_set",
    "sp_widget": "sys_id client_script active owner password opaque",
    "sys_script_include": "sys_id script",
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
    )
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
    assert data["related_records_excluded"] == 1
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
