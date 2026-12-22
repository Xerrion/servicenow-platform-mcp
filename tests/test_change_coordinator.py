"""Preview effects, apply preconditions, and one-shot failure semantics."""

import asyncio
import base64
import re
import time
from contextvars import Context
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server import MCPServer
from pydantic import SecretStr

from servicenow_mcp.auth import AccessToken, OAuthPKCEProvider, _RefreshRejected
from servicenow_mcp.capabilities.changes.models import RecordCommand, UpdateSetCommand
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.errors import AuthError
from servicenow_mcp.platform.metadata._dictionary import (
    DictionaryField,
    DictionaryRegistry,
)
from servicenow_mcp.policy import DENIED_TABLES, MASK_VALUE
from tests._mock_transport import http_mock
from tests.helpers import decode_response, get_tool_functions, register_changes

if TYPE_CHECKING:
    from servicenow_mcp.config import Settings


BASE = "https://test.service-now.com"
SYS_ID = "a" * 32
ITEM = "b" * 32
RECORD = f"{BASE}/api/now/table/incident/{SYS_ID}"
ATTACHMENT = f"{BASE}/api/now/attachment/{SYS_ID}"
SC = f"{BASE}/api/sn_sc/servicecatalog"


def tools_for(settings: Settings):
    auth = OAuthPKCEProvider(settings)
    dictionary = AsyncMock(spec=DictionaryRegistry)
    dictionary.get_fields.return_value = []
    dictionary.get_chain.return_value = []
    server = MCPServer("change-test")
    coordinator = register_changes(
        server,
        settings,
        auth,
        frozenset({"records", "attachments", "catalog"}),
        dictionary=dictionary,
    )
    return auth, coordinator, get_tool_functions(server)


def fixture_routes():
    state = {
        "record": {"sys_id": SYS_ID, "state": "1", "password": "private-password"},
        "attachment": {
            "sys_id": SYS_ID,
            "table_name": "incident",
            "table_sys_id": SYS_ID,
            "file_name": "fixture.txt",
        },
        "cart": {"items": [{"sys_id": ITEM, "quantity": "1"}]},
        "item": {"sys_id": ITEM, "name": "Fixture item"},
    }
    for url, key in [
        (RECORD, "record"),
        (ATTACHMENT, "attachment"),
        (f"{SC}/cart", "cart"),
        (f"{SC}/items/{ITEM}", "item"),
    ]:
        http_mock.get(url).mock(
            side_effect=lambda request, key=key: httpx2.Response(
                200, json={"result": state[key]}
            )
        )
    http_mock.get(f"{SC}/items/{ITEM}/variables").respond(200, json={"result": []})
    return state


@pytest.mark.parametrize(
    ("families", "command"),
    [
        (
            set(),
            RecordCommand(action="create", table="incident", data={"active": False}),
        ),
        (
            {"records", "attachments", "catalog"},
            UpdateSetCommand(action="commit", sys_id=SYS_ID),
        ),
    ],
    ids=["records", "update-set"],
)
async def test_disabled_change_family_rejects_before_network(
    settings: Settings, families, command
):
    settings.update_set_allowed_sources = {BASE: [ITEM]}
    _, coordinator, _ = tools_for(settings)
    coordinator.families = frozenset(families)

    with pytest.raises(CapabilityError) as failure:
        await coordinator.preview(command)

    assert failure.value.code == "CHANGE_DISABLED"
    assert not http_mock.calls


CASES = [
    (
        "record_preview",
        {"action": "create", "table": "incident", "data": {"active": False}},
        "POST",
        f"{BASE}/api/now/table/incident",
    ),
    (
        "record_preview",
        {
            "action": "update",
            "table": "incident",
            "sys_id": SYS_ID,
            "data": {"state": "2"},
        },
        "PATCH",
        RECORD,
    ),
    (
        "record_preview",
        {"action": "delete", "table": "incident", "sys_id": SYS_ID},
        "DELETE",
        RECORD,
    ),
    (
        "attachment_preview",
        {
            "action": "upload",
            "table": "incident",
            "table_sys_id": SYS_ID,
            "file_name": "fixture.txt",
            "content_base64": base64.b64encode(b"fixture").decode(),
        },
        "POST",
        f"{BASE}/api/now/attachment/file",
    ),
    (
        "attachment_preview",
        {"action": "delete", "sys_id": SYS_ID},
        "DELETE",
        ATTACHMENT,
    ),
    (
        "service_catalog_preview",
        {"action": "order_now", "item_sys_id": ITEM, "variables": {"active": False}},
        "POST",
        f"{SC}/items/{ITEM}/order_now",
    ),
    (
        "service_catalog_preview",
        {"action": "add_to_cart", "item_sys_id": ITEM},
        "POST",
        f"{SC}/items/{ITEM}/add_to_cart",
    ),
    (
        "service_catalog_preview",
        {"action": "cart_submit"},
        "POST",
        f"{SC}/cart/submit_order",
    ),
    (
        "service_catalog_preview",
        {"action": "cart_checkout"},
        "POST",
        f"{SC}/cart/checkout",
    ),
]


@pytest.mark.parametrize(("tool", "arguments", "method", "url"), CASES)
async def test_each_preview_is_observational_and_apply_is_one_shot(
    settings: Settings,
    tool,
    arguments,
    method,
    url,
) -> None:
    fixture_routes()
    change = http_mock.route(method=method, url=url).respond(
        204 if method == "DELETE" else 200,
        json=None if method == "DELETE" else {"result": {"sys_id": SYS_ID}},
    )
    _, coordinator, tools = tools_for(settings)
    preview = decode_response(await tools[tool](**arguments))
    assert preview["status"] == "success"
    assert not change.called
    assert all(call.request.method == "GET" for call in http_mock.calls)
    assert "private-password" not in str(preview)
    token = preview["data"]["preview_token"]
    assert (
        decode_response(await tools["apply_change"](preview_token=token))["status"]
        == "success"
    )
    assert change.call_count == 1
    assert (
        decode_response(await tools["apply_change"](preview_token=token))["status"]
        == "error"
    )
    assert change.call_count == 1
    if tool == "record_preview":
        expected = (
            ["POST", "GET"] if method == "POST" else ["GET", "GET", method, "GET"]
        )
        assert [call.request.method for call in http_mock.calls] == expected
    assert coordinator.store.retained_payload_bytes == 0


@pytest.mark.parametrize(
    ("tool", "arguments", "method", "url", "key"),
    [
        (*CASES[1], "record"),
        (*CASES[2], "record"),
        (*CASES[4], "attachment"),
        (*CASES[5], "item"),
        (*CASES[7], "cart"),
        (*CASES[8], "cart"),
    ],
)
async def test_detectable_drift_consumes_token_without_mutating(
    settings: Settings,
    tool,
    arguments,
    method,
    url,
    key,
) -> None:
    state = fixture_routes()
    change = http_mock.route(method=method, url=url).respond(
        200, json={"result": {"sys_id": SYS_ID}}
    )
    _, _, tools = tools_for(settings)
    preview = decode_response(await tools[tool](**arguments))
    state[key]["changed"] = True
    failure = await tools["apply_change"](
        preview_token=preview["data"]["preview_token"]
    )
    assert failure.is_error
    assert failure.structured_content["error"]["code"] == "STALE_PREVIEW"
    assert not change.called
    assert (
        await tools["apply_change"](preview_token=preview["data"]["preview_token"])
    ).is_error
    if tool == "record_preview":
        assert [call.request.method for call in http_mock.calls] == ["GET", "GET"]


@pytest.mark.parametrize(
    "change", ["production", "instance", "family", "table_policy", "authorization"]
)
async def test_apply_rechecks_scope_and_policy(settings: Settings, change: str) -> None:
    fixture_routes()
    auth, coordinator, tools = tools_for(settings)
    preview = decode_response(
        await tools["record_preview"](
            action="update", table="incident", sys_id=SYS_ID, data={"state": "2"}
        ),
    )
    if change == "production":
        settings.servicenow_env = "prod"
    elif change == "instance":
        settings.servicenow_instance_url = "https://other.service-now.com"
    elif change == "family":
        coordinator.families = frozenset()
    elif change == "authorization":
        auth._token = None
        await auth.get_headers()
    else:
        DENIED_TABLES.add("incident")
    try:
        assert (
            await tools["apply_change"](preview_token=preview["data"]["preview_token"])
        ).is_error
        assert all(call.request.method == "GET" for call in http_mock.calls)
        assert len(coordinator.store) == 0
    finally:
        if change == "table_policy":
            DENIED_TABLES.remove("incident")


async def test_reauthorization_during_precondition_read_prevents_dispatch(
    settings: Settings,
) -> None:
    fixture_routes()
    auth, _, tools = tools_for(settings)
    preview = decode_response(
        await tools["record_preview"](
            action="update", table="incident", sys_id=SYS_ID, data={"state": "2"}
        ),
    )

    async def change_grant(request):
        auth._token = None
        await Context().run(asyncio.create_task, auth.get_headers())
        return httpx2.Response(
            200,
            json={
                "result": {
                    "sys_id": SYS_ID,
                    "state": "1",
                    "password": "private-password",
                },
            },
        )

    http_mock.get(RECORD).mock(side_effect=change_grant)
    change = http_mock.patch(RECORD).respond(200, json={"result": {"sys_id": SYS_ID}})
    assert (
        await tools["apply_change"](preview_token=preview["data"]["preview_token"])
    ).is_error
    assert not change.called


async def test_create_readback_timeout_preserves_success_and_consumes_token(
    settings: Settings,
) -> None:
    _, _, tools = tools_for(settings)
    record = {"sys_id": SYS_ID, "state": "1"}
    http_mock.post(f"{BASE}/api/now/table/incident").respond(
        201, json={"result": record}
    )
    http_mock.get(RECORD).mock(side_effect=httpx2.ReadTimeout("private marker"))
    preview = decode_response(
        await tools["record_preview"](
            action="create", table="incident", data={"state": "1"}
        )
    )
    token = preview["data"]["preview_token"]
    applied = decode_response(await tools["apply_change"](preview_token=token))
    assert applied["status"] == "success"
    assert applied["data"]["record"] == record
    assert applied["data"]["verification"] == {"status": "unverified", "fields": {}}
    assert "private marker" not in str(applied)
    replay = await tools["apply_change"](preview_token=token)
    assert replay.is_error
    assert replay.structured_content["error"]["code"] == "PREVIEW_EXPIRED"
    assert [call.request.method for call in http_mock.calls] == ["POST", "GET"]


async def test_update_with_different_response_id_verifies_only_original_target(
    settings: Settings,
) -> None:
    _, _, tools = tools_for(settings)
    before = httpx2.Response(200, json={"result": {"sys_id": SYS_ID, "state": "1"}})
    stored = httpx2.Response(200, json={"result": {"sys_id": SYS_ID, "state": "2"}})
    reads = http_mock.get(RECORD).mock(side_effect=[before, before, stored])
    returned = {"sys_id": "c" * 32, "state": "2"}
    http_mock.patch(RECORD).respond(200, json={"result": returned})
    preview = decode_response(
        await tools["record_preview"](
            action="update", table="incident", sys_id=SYS_ID, data={"state": "2"}
        )
    )
    applied = decode_response(
        await tools["apply_change"](preview_token=preview["data"]["preview_token"])
    )
    assert applied["status"] == "success"
    assert applied["data"]["sys_id"] == returned["sys_id"]
    assert applied["data"]["record"] == returned
    assert applied["data"]["verification"] == {"status": "mismatch", "fields": {}}
    assert reads.call_count == 3
    assert [call.request.method for call in http_mock.calls] == [
        "GET",
        "GET",
        "PATCH",
        "GET",
    ]


_TABLE_API = f"{BASE}/api/now/table"
_SCRIPTS = f"{_TABLE_API}/sys_script_include"
_SCRIPT = f"{_SCRIPTS}/{SYS_ID}"
_XML = f"{_TABLE_API}/sys_update_xml"
_SET, _OTHER, _UPDATE = "c" * 32, "d" * 32, "e" * 32
_STRICT = {"expected_scope": "global", "expected_update_set": _SET}
_REVISION = {
    "sys_id": _UPDATE,
    "name": f"sys_script_include_{SYS_ID}",
    "sys_mod_count": "2",
    "sys_updated_on": "2026-01-02 00:00:00",
    "update_set": _SET,
}
_PRIOR = {**_REVISION, "sys_mod_count": "1"}
_EARLIER = {**_REVISION, "sys_updated_on": "2026-01-01 23:59:59"}


@pytest.fixture()
def capture_tools(settings: Settings):
    _, coordinator, tools = tools_for(settings)
    dictionary = cast("AsyncMock", coordinator.dictionary)

    def field(name: str, kind: str = "string") -> DictionaryField:
        return DictionaryField(
            name=name, internal_type=kind, attributes="", inherited_from=None
        )

    columns = {
        "sys_update_xml": [
            field("sys_id", "GUID"),
            field("name"),
            field("sys_mod_count", "integer"),
            field("sys_updated_on", "glide_date_time"),
            field("update_set", "reference"),
            field("action"),
            field("payload", "xml"),
        ],
        "sys_update_set": [
            field("sys_id"),
            field("state"),
            field("application", "reference"),
        ],
    }
    dictionary.get_all_fields.side_effect = columns.__getitem__
    dictionary.get_fields.return_value = [field("script", "script")]
    return tools


@pytest.fixture()
def strict_context():
    active = {"sys_id": _SET, "state": "in progress", "application": "global"}
    http_mock.get(f"{_TABLE_API}/sys_update_set/{_SET}").respond(
        json={"result": active}
    )
    with patch(
        "servicenow_mcp.capabilities.update_set.context.current_context",
        new_callable=AsyncMock,
        return_value={
            "scope": "global",
            "update_set": _SET,
            "source": "session",
            "verified": True,
        },
    ) as current:
        yield current


def _page(*rows: dict[str, str]) -> httpx2.Response:
    return httpx2.Response(
        200, json={"result": rows}, headers={"X-Total-Count": str(len(rows))}
    )


def _payload(revision, script="saved", action="INSERT_OR_UPDATE", **overrides):
    content = f"<script>{script}</script>" if action != "DELETE" else ""
    xml = (
        '<record_update table="sys_script_include">'
        f'<sys_script_include action="{action}"><sys_id>{SYS_ID}</sys_id>{content}'
        "<name>xml-only-marker</name></sys_script_include></record_update>"
    )
    row = {**revision, "payload": xml, "action": action, **overrides}
    return httpx2.Response(200, json={"result": row})


async def _apply_capture(
    tools,
    before,
    after,
    *,
    action="update",
    prior_payload=None,
    current_payload=None,
    **options,
):
    pages = http_mock.get(_XML).mock(
        side_effect=[after] if action == "create" else [before, after]
    )
    responses = [p for p in (prior_payload, current_payload) if p is not None]
    payloads = http_mock.get(f"{_XML}/{_UPDATE}").mock(side_effect=responses)
    old = httpx2.Response(200, json={"result": {"sys_id": SYS_ID, "script": "old"}})
    saved = httpx2.Response(200, json={"result": {"sys_id": SYS_ID, "script": "saved"}})
    reads = http_mock.get(_SCRIPT)
    arguments = {"action": action, "table": "sys_script_include", **options}
    if action != "create":
        arguments["sys_id"] = SYS_ID
    if action == "delete":
        reads.mock(side_effect=[old, old, httpx2.Response(404)])
        write = http_mock.delete(_SCRIPT).respond(204)
    else:
        arguments["data"] = {"script": "submitted"}
        reads.mock(side_effect=[saved] if action == "create" else [old, old, saved])
        write = (
            http_mock.post(_SCRIPTS) if action == "create" else http_mock.patch(_SCRIPT)
        )
        write.respond(json={"result": {"sys_id": SYS_ID, "script": "submitted"}})

    preview = decode_response(await tools["record_preview"](**arguments))
    assert preview["status"] == "success"
    assert preview["data"]["summary"]["capture"]["verify_capture"] is True
    assert pages.call_count == int(action != "create")
    assert not write.called and not payloads.called
    raw = await tools["apply_change"](preview_token=preview["data"]["preview_token"])
    wire = raw.model_dump_json()
    assert not re.search(r"<record_update|xml-only-marker|[0-9a-f]{64}", wire)
    applied = decode_response(raw)
    assert applied["status"] == "success"
    writes = [c for c in http_mock.calls if c.request.method != "GET"]
    assert writes == [write.calls.last]
    index = http_mock.calls.index(write.calls.last)
    if "expected_scope" in options:
        last_read = http_mock.calls[index - 1].request
        assert last_read.url.path.endswith(f"/sys_update_set/{_SET}")
    assert http_mock.calls[index + 1] == reads.calls.last
    assert reads.call_count == (1 if action == "create" else 3)
    assert pages.call_count == (1 if action == "create" else 2)
    after_index = http_mock.calls.index(pages.calls.last)
    assert after_index > index
    assert payloads.call_count == len(responses)
    if prior_payload is not None:
        stale_check = http_mock.calls.index(reads.calls[1])
        assert http_mock.calls.index(payloads.calls[0]) < stale_check < index
    if current_payload is not None:
        assert http_mock.calls.index(payloads.calls.last) > after_index
    for call in payloads.calls:
        projection = call.request.url.params["sysparm_fields"]
        assert set(projection.split(",")) == {*_REVISION, "payload", "action"}
    for call in pages.calls:
        params = call.request.url.params
        assert params["sysparm_query"] == (
            f"name=sys_script_include_{SYS_ID}^update_setISNOTEMPTY^ORDERBYsys_id"
        )
        assert set(params["sysparm_fields"].split(",")) == set(_REVISION)
    verification = applied["data"]["verification"]
    expected_status = "not_visible" if action == "delete" else "mismatch"
    assert verification["status"] == expected_status
    capture = verification["capture"]
    assert capture["table"] == "sys_script_include" and capture["record_id"] == SYS_ID
    assert capture["expected_update_set"] == options.get("expected_update_set")
    return capture


@pytest.mark.parametrize("key", ["scope", "update_set"])
async def test_context_drift_consumes_token_before_write(
    capture_tools, strict_context, key
):
    reads = http_mock.get(_SCRIPT).respond(json={"result": {"sys_id": SYS_ID}})
    http_mock.get(_XML).mock(return_value=_page())
    preview = decode_response(
        await capture_tools["record_preview"](
            action="update",
            table="sys_script_include",
            sys_id=SYS_ID,
            data={"script": "submitted"},
            **_STRICT,
        )
    )
    assert strict_context.await_count == 1
    strict_context.return_value = {**strict_context.return_value, key: _OTHER}
    token = preview["data"]["preview_token"]
    for code in ("CONTEXT_MISMATCH", "PREVIEW_EXPIRED"):
        result = decode_response(
            await capture_tools["apply_change"](preview_token=token)
        )
        assert result["error"]["code"] == code
    assert strict_context.await_count == reads.call_count == 2
    assert all(call.request.method == "GET" for call in http_mock.calls)


@pytest.mark.parametrize("old", [_PRIOR, _EARLIER], ids=["count", "timestamp"])
@pytest.mark.parametrize(
    "script,status,changed",
    [("saved", "verified", []), ("submitted", "mismatch", ["script"])],
)
async def test_revised_capture_compares_stored_not_submitted_script(
    capture_tools, strict_context, old, script, status, changed
):
    capture = await _apply_capture(
        capture_tools,
        _page(old),
        _page(_REVISION),
        prior_payload=_payload(old, "old"),
        current_payload=_payload(_REVISION, script),
        **_STRICT,
    )
    assert strict_context.await_count == 2
    assert capture["customer_update_id"] == _UPDATE
    assert capture["actual_update_set"] == _SET
    assert capture["capture_status"] == status
    assert capture["changed"] == changed and capture["unverified"] == []


@pytest.mark.parametrize("old", [_PRIOR, _EARLIER], ids=["count", "timestamp"])
@pytest.mark.parametrize(
    "options", [_STRICT, {"verify_capture": True}], ids=["strict", "opt-in"]
)
async def test_metadata_bump_with_unchanged_matching_xml_is_not_capture(
    capture_tools, strict_context, old, options
):
    capture = await _apply_capture(
        capture_tools,
        _page(old),
        _page(_REVISION),
        prior_payload=_payload(old, "saved"),
        current_payload=_payload(_REVISION, "saved"),
        **options,
    )
    assert strict_context.await_count == (2 if "expected_scope" in options else 0)
    assert capture["capture_status"] == "not_observed"


@pytest.mark.parametrize(
    "failure", ["hidden", "missing", "masked", "broken", "oversize-utf8", "stale"]
)
async def test_reused_update_without_reliable_prior_xml_is_unverified(
    capture_tools, failure
):
    if failure == "hidden":
        prior = httpx2.Response(403, text="xml-only-marker")
    elif failure == "missing":
        prior = httpx2.Response(200, json={"result": {**_PRIOR, "action": "UPDATE"}})
    elif failure == "masked":
        prior = _payload(_PRIOR, payload=MASK_VALUE)
    elif failure == "broken":
        prior = _payload(_PRIOR, payload="<record_update>")
    elif failure == "oversize-utf8":
        prior = _payload(_PRIOR, "é" * (1024 * 1024))
    else:
        prior = _payload(_REVISION, "old")
    capture = await _apply_capture(
        capture_tools,
        _page(_PRIOR),
        _page(_REVISION),
        prior_payload=prior,
        verify_capture=True,
    )
    assert capture["capture_status"] == "unverified"


async def test_revised_update_outside_eight_recent_payloads_is_unverified(
    capture_tools,
):
    # The first two rows tie for oldest. Stable ordering keeps the first one.
    tied = {**_REVISION, "sys_id": "1" * 32}
    newer = [
        {
            **_REVISION,
            "sys_id": f"f{i:031x}",
            "sys_updated_on": f"2026-01-02 00:00:0{i}",
        }
        for i in range(1, 8)
    ]
    routes = [
        http_mock.get(f"{_XML}/{row['sys_id']}").mock(
            side_effect=[_payload(row, "old")]
        )
        for row in [tied, *newer]
    ]
    capture = await _apply_capture(
        capture_tools,
        _page(tied, _PRIOR, *newer),
        _page(tied, _REVISION, *newer),
        verify_capture=True,
    )
    assert capture["capture_status"] == "unverified"
    preview, stale_check, _ = http_mock.get(_SCRIPT).calls
    start = http_mock.calls.index(preview)
    end = http_mock.calls.index(stale_check)
    for route in routes:
        assert route.call_count == 1
        assert start < http_mock.calls.index(route.calls.last) < end


async def test_capture_identifies_different_set(capture_tools, strict_context):
    wrong = {**_REVISION, "update_set": _OTHER}
    capture = await _apply_capture(capture_tools, _page(), _page(wrong), **_STRICT)
    assert capture["capture_status"] == "different_set"
    assert capture["actual_update_set"] == _OTHER


@pytest.mark.parametrize(
    "before,after,status",
    [
        ([_REVISION], [_REVISION], "not_observed"),
        ([], [], "not_observed"),
        ([], [_REVISION, {**_REVISION, "sys_id": "f" * 32}], "ambiguous"),
    ],
    ids=["unchanged", "delayed", "two-new-updates"],
)
async def test_no_unique_new_revision_skips_post_write_payload(
    capture_tools, before, after, status
):
    capture = await _apply_capture(
        capture_tools,
        _page(*before),
        _page(*after),
        prior_payload=_payload(before[0]) if before else None,
        verify_capture=True,
    )
    assert capture["capture_status"] == status


@pytest.mark.parametrize("failure", ["hidden", "partial", "older", "moved"])
async def test_unreliable_capture_revisions_cannot_verify(capture_tools, failure):
    after = _page(_REVISION)
    if failure == "hidden":
        after = _page({**_REVISION, "update_set": ""})
    elif failure == "partial":
        after = httpx2.Response(
            200, json={"result": [_REVISION]}, headers={"X-Total-Count": "2"}
        )
    elif failure == "older":
        after = _page({**_REVISION, "sys_mod_count": "1"})
    else:
        after = _page({**_REVISION, "update_set": _OTHER})
    capture = await _apply_capture(
        capture_tools,
        _page(_REVISION),
        after,
        prior_payload=_payload(_REVISION, "old"),
        verify_capture=True,
    )
    assert capture["capture_status"] == "unverified"


@pytest.mark.parametrize("failure", ["list", "payload", "changed-again"])
async def test_uncertain_xml_preserves_success(capture_tools, failure):
    after = _page(_REVISION)
    current = None
    if failure == "list":
        after = httpx2.Response(403, text="xml-only-marker")
    elif failure == "payload":
        current = httpx2.Response(403, text="xml-only-marker")
    else:
        current = _payload({**_REVISION, "sys_mod_count": "3"})
    capture = await _apply_capture(
        capture_tools, _page(), after, current_payload=current, verify_capture=True
    )
    assert capture["capture_status"] == "unverified"


async def test_create_capture_uses_returned_id(capture_tools):
    capture = await _apply_capture(
        capture_tools,
        None,
        _page(_REVISION),
        action="create",
        current_payload=_payload(_REVISION),
        verify_capture=True,
    )
    assert capture["capture_status"] == "verified"


@pytest.mark.parametrize("action", ["DELETE", "INSERT_OR_UPDATE"])
async def test_delete_capture_requires_explicit_delete(capture_tools, action):
    capture = await _apply_capture(
        capture_tools,
        _page(),
        _page(_REVISION),
        action="delete",
        current_payload=_payload(_REVISION, action=action),
        verify_capture=True,
    )
    if action == "DELETE":
        assert capture["capture_status"] == "verified"
    else:
        assert capture["capture_status"] != "verified"


@pytest.mark.parametrize(
    "failure", ["timeout", "invalid_json", "missing_result", "cancel"]
)
async def test_uncertain_outcome_never_replays(
    settings: Settings, failure: str
) -> None:
    fixture_routes()
    _, coordinator, tools = tools_for(settings)
    url = f"{BASE}/api/now/table/incident"

    async def respond(request):
        if failure == "timeout":
            raise httpx2.ReadTimeout("private marker", request=request)
        if failure == "cancel":
            raise asyncio.CancelledError
        return httpx2.Response(
            200, content=b"private marker" if failure == "invalid_json" else b"{}"
        )

    change = http_mock.post(url).mock(side_effect=respond)
    preview = decode_response(
        await tools["record_preview"](action="create", table="incident", data={})
    )
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await tools["apply_change"](preview_token=preview["data"]["preview_token"])
    else:
        result = await tools["apply_change"](
            preview_token=preview["data"]["preview_token"]
        )
        assert result.is_error
        assert "unknown" in str(result).lower()
        assert "private marker" not in str(result)
    assert change.call_count == 1
    assert len(coordinator.store) == 0
    assert (
        await tools["apply_change"](preview_token=preview["data"]["preview_token"])
    ).is_error
    assert [call.request.method for call in http_mock.calls] == ["POST"]


async def test_invalidated_grant_cannot_open_browser_during_apply(
    settings: Settings,
) -> None:
    _, coordinator, _ = tools_for(settings)
    preview = await coordinator.preview(
        RecordCommand(action="create", table="incident", data={})
    )
    coordinator.auth._token = None
    with pytest.raises(AuthError, match="Authorization changed"):
        await coordinator.apply(preview.data["preview_token"])
    assert len(coordinator.store) == 0


@pytest.mark.parametrize("rejected", [False, True])
async def test_refresh_does_not_change_preview_grant_or_authorize_again(
    settings: Settings, rejected: bool
) -> None:
    auth, coordinator, tools = tools_for(settings)
    change = http_mock.post(f"{BASE}/api/now/table/incident").respond(
        200, json={"result": {"sys_id": SYS_ID}}
    )
    readback = http_mock.get(RECORD).respond(200, json={"result": {"sys_id": SYS_ID}})
    preview = decode_response(
        await tools["record_preview"](action="create", table="incident", data={})
    )
    generation = auth.authorization_generation
    auth._token = AccessToken(
        value=SecretStr("fixture-expired"),
        expires_at=0,
        refresh_token=SecretStr("fixture-refresh"),
    )
    fresh = AccessToken(
        value=SecretStr("fixture-fresh"), expires_at=time.monotonic() + 3600
    )
    with (
        patch.object(auth, "_authorize", new_callable=AsyncMock) as browser,
        patch.object(
            auth, "_refresh", new_callable=AsyncMock, return_value=fresh
        ) as refresh,
    ):
        if rejected:
            refresh.side_effect = _RefreshRejected("Refresh rejected")
        applied = await tools["apply_change"](
            preview_token=preview["data"]["preview_token"]
        )
    assert applied.is_error is rejected
    assert change.call_count == readback.call_count == int(not rejected)
    assert auth.authorization_generation == generation
    assert len(coordinator.store) == 0
    browser.assert_not_awaited()


async def test_policy_change_during_precondition_read_prevents_dispatch(
    settings: Settings,
) -> None:
    state = fixture_routes()
    _, _, tools = tools_for(settings)
    preview = decode_response(
        await tools["record_preview"](
            action="update", table="incident", sys_id=SYS_ID, data={"state": "2"}
        ),
    )

    def change_policy(request):
        settings.servicenow_env = "prod"
        return httpx2.Response(200, json={"result": state["record"]})

    http_mock.get(RECORD).mock(side_effect=change_policy)
    change = http_mock.patch(RECORD).respond(200, json={"result": {"sys_id": SYS_ID}})
    assert (
        await tools["apply_change"](preview_token=preview["data"]["preview_token"])
    ).is_error
    assert not change.called


async def test_concurrent_applications_make_one_change_request(
    settings: Settings,
) -> None:
    _, _, tools = tools_for(settings)
    http_mock.post(f"{BASE}/api/now/table/incident").respond(
        200, json={"result": {"sys_id": SYS_ID}}
    )
    http_mock.get(RECORD).respond(200, json={"result": {"sys_id": SYS_ID}})
    preview = decode_response(
        await tools["record_preview"](action="create", table="incident", data={})
    )
    results = await asyncio.gather(
        *(
            tools["apply_change"](preview_token=preview["data"]["preview_token"])
            for _ in range(10)
        ),
    )
    assert sum(not value.is_error for value in results) == 1
    assert [call.request.method for call in http_mock.calls] == ["POST", "GET"]


@pytest.mark.parametrize(
    ("case", "response"), [(0, {}), (1, {}), (3, {}), (3, []), (5, {}), (7, [])]
)
async def test_incomplete_change_response_reports_unknown_outcome(
    settings: Settings, case: int, response
) -> None:
    fixture_routes()
    _, _, tools = tools_for(settings)
    tool, arguments, method, url = CASES[case]
    change = http_mock.route(method=method, url=url).respond(
        200, json={"result": response}
    )
    preview = decode_response(await tools[tool](**arguments))
    result = await tools["apply_change"](preview_token=preview["data"]["preview_token"])
    assert result.is_error
    assert result.structured_content["error"]["code"] == "UNKNOWN_OUTCOME"
    assert change.call_count == 1
    assert (
        await tools["apply_change"](preview_token=preview["data"]["preview_token"])
    ).is_error
    assert change.call_count == 1
    if tool == "record_preview":
        assert http_mock.calls.last.request.method == method
