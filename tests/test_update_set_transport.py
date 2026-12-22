"""Transport one named update set with one token and one request per step."""

from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from mcp.server import MCPServer
from pydantic import ValidationError

from servicenow_mcp.auth import OAuthPKCEProvider
from servicenow_mcp.capabilities.contracts import CapabilityError
from servicenow_mcp.capabilities.update_set_transport.job import job_status
from servicenow_mcp.config import Settings
from servicenow_mcp.platform.client import ServiceNowClient
from tests._mock_transport import http_mock
from tests.helpers import decode_response, get_tool_functions, register_changes

if TYPE_CHECKING:
    from collections.abc import Callable

BASE = "https://test.service-now.com"
TABLES = f"{BASE}/api/now/table"
CICD = f"{BASE}/api/sn_cicd"
SOURCE_SET, SOURCE, IMPORTED, JOB = "a" * 32, "b" * 32, "c" * 32, "d" * 32
UPDATE, DELETED, OBJECT, PROBLEM = "e" * 32, "f" * 32, "1" * 32, "2" * 32
RETRIEVE = {"action": "retrieve", "sys_id": SOURCE_SET, "source_id": SOURCE}
PREVIEW = {"action": "preview_import", "sys_id": IMPORTED}
COMMIT = {"action": "commit", "sys_id": IMPORTED}
JOB_RESPONSE = {
    "links": {"progress": {"id": JOB, "url": f"{CICD}/progress/{JOB}"}},
    "status": "0",
    "status_label": "Pending",
    "status_message": "",
    "status_detail": "",
    "error": "",
    "percent_complete": 0,
}
COLUMNS = {
    "sys_update_set_source": "instance_id instance_name url type active",
    "sys_remote_update_set": (
        "name state update_source remote_sys_id parent remote_parent_id sys_mod_count "
        "sys_updated_on"
    ),
    "sys_update_xml": (
        "name action target_name remote_update_set sys_mod_count sys_updated_on "
        "payload_hash payload"
    ),
    "sys_update_preview_problem": "remote_update_set type status sys_mod_count",
    "sys_script_include": "name sys_scope",
}


class Platform:
    """Synthetic target instance whose state the tests change between calls."""

    def __init__(self) -> None:
        self.columns = {table: names.split() for table, names in COLUMNS.items()}
        self.source: dict[str, Any] = {
            "sys_id": SOURCE,
            "instance_id": "synthetic",
            "instance_name": "source",
            "url": "https://source.service-now.com",
            "type": "dev",
            "active": "true",
            "password": "private-password",
        }
        self.imported: dict[str, Any] = {
            "sys_id": IMPORTED,
            "name": "Synthetic release",
            "state": "previewed",
            "update_source": {"value": SOURCE, "link": "private-link"},
            "remote_sys_id": SOURCE_SET,
            "parent": "",
            "remote_parent_id": "",
            "sys_mod_count": "4",
            "sys_updated_on": "2026-01-02 00:00:00",
        }
        payload = (
            '<record_update table="sys_script_include">'
            '<sys_script_include action="INSERT_OR_UPDATE">'
            f"<sys_id>{OBJECT}</sys_id><name>Synthetic</name>"
            "<sys_scope>global</sys_scope></sys_script_include></record_update>"
        )
        self.updates: list[dict[str, Any]] = [
            self.update(UPDATE, f"sys_script_include_{OBJECT}", payload=payload),
            self.update(DELETED, f"sp_widget_{OBJECT}", action="DELETE", payload=""),
        ]
        self.problems: list[dict[str, Any]] = []
        self.imports: list[dict[str, Any]] = []
        self.children: list[dict[str, Any]] = []
        self.count: str | None = None

    @staticmethod
    def update(sys_id: str, name: str, **values: str) -> dict[str, Any]:
        return {
            "sys_id": sys_id,
            "name": name,
            "action": "INSERT_OR_UPDATE",
            "target_name": "Synthetic",
            "remote_update_set": {"value": IMPORTED},
            "sys_mod_count": "1",
            "sys_updated_on": "2026-01-01 00:00:00",
            "payload_hash": "11",
            **values,
        }

    @staticmethod
    def problem(status: str | None, **values: str) -> dict[str, Any]:
        row = {
            "sys_id": PROBLEM,
            "remote_update_set": {"value": IMPORTED},
            "type": "error",
            "status": status,
            "sys_mod_count": "0",
            **values,
        }
        return {key: value for key, value in row.items() if value is not None}

    def _dictionary(self, request: httpx2.Request) -> httpx2.Response:
        table = request.url.params["sysparm_query"].split("^")[0].removeprefix("name=")
        rows = [
            {
                "element": name,
                "internal_type.name": "script" if name == "script" else "string",
            }
            for name in self.columns.get(table, [])
        ]
        return httpx2.Response(200, json={"result": rows})

    @staticmethod
    def _page(rows: list[dict[str, Any]]) -> httpx2.Response:
        return httpx2.Response(
            200, json={"result": rows}, headers={"X-Total-Count": str(len(rows))}
        )

    def _sets(self, request: httpx2.Request) -> httpx2.Response:
        query = request.url.params["sysparm_query"]
        if query.startswith("parent="):
            assert query == (
                f"parent={IMPORTED}^ORremote_parent_id={SOURCE_SET}^ORDERBYsys_id"
            )
            return self._page(self.children)
        assert query == (
            f"remote_sys_id={SOURCE_SET}^update_source={SOURCE}^ORDERBYsys_id"
        )
        return self._page(self.imports)

    def _stats(self, _request: httpx2.Request) -> httpx2.Response:
        count = str(len(self.problems)) if self.count is None else self.count
        return httpx2.Response(200, json={"result": {"stats": {"count": count}}})

    def install(self) -> None:
        def answer(url: str, respond: Callable[[httpx2.Request], httpx2.Response]):
            http_mock.get(url).mock(side_effect=respond)

        def record(name: str) -> Callable[[httpx2.Request], httpx2.Response]:
            return lambda _: httpx2.Response(200, json={"result": getattr(self, name)})

        http_mock.get(f"{TABLES}/sys_db_object").respond(
            json={"result": [{"super_class": ""}]}
        )
        answer(f"{TABLES}/sys_dictionary", self._dictionary)
        answer(f"{TABLES}/sys_update_set_source/{SOURCE}", record("source"))
        answer(f"{TABLES}/sys_remote_update_set/{IMPORTED}", record("imported"))
        answer(f"{TABLES}/sys_remote_update_set", self._sets)
        answer(f"{TABLES}/sys_update_xml", lambda _: self._page(self.updates))
        answer(
            f"{TABLES}/sys_update_preview_problem",
            lambda _: self._page(self.problems),
        )
        answer(f"{BASE}/api/now/stats/sys_update_preview_problem", self._stats)


@pytest.fixture()
def platform() -> Platform:
    target = Platform()
    target.install()
    return target


@pytest.fixture()
def coordinator(settings: Settings):
    settings.update_set_allowed_sources = {BASE: [SOURCE]}
    server = MCPServer("transport-test")
    value = register_changes(
        server, settings, OAuthPKCEProvider(settings), frozenset({"update_set"})
    )
    return value, get_tool_functions(server)


@pytest.fixture()
def tools(coordinator):
    return coordinator[1]


async def _token(tools, arguments: dict[str, str]) -> str:
    preview = decode_response(await tools["update_set_preview"](**arguments))
    assert preview["status"] == "success", preview
    token = preview["data"]["preview_token"]
    assert isinstance(token, str)
    return token


async def _error(result) -> dict[str, Any]:
    assert result.is_error
    assert "private-" not in str(result)
    return decode_response(result)["error"]


def _writes() -> list[httpx2.Request]:
    return [c.request for c in http_mock.calls if c.request.method != "GET"]


def _start(step: str) -> Any:
    return http_mock.post(f"{CICD}/update_set/{step}")


async def test_sequence_uses_one_token_and_one_request_per_step(
    tools, platform: Platform
) -> None:
    for path in ("retrieve", f"preview/{IMPORTED}", f"commit/{IMPORTED}"):
        _start(path).respond(json={"result": JOB_RESPONSE})

    old = {**platform.imported, "sys_id": "9" * 32, "state": "committed"}
    platform.imports = [old]
    preview = decode_response(await tools["update_set_preview"](**RETRIEVE))["data"]
    assert not _writes()
    assert preview["summary"]["source"]["url"] == "https://source.service-now.com"
    assert "private-" not in str(preview)
    assert any("glide.update_set.auto_preview" in x for x in preview["limitations"])
    applied = decode_response(
        await tools["apply_change"](preview_token=preview["preview_token"])
    )["data"]
    (request,) = _writes()
    assert dict(request.url.params) == {
        "update_set_id": SOURCE_SET,
        "update_source_id": SOURCE,
        "auto_preview": "false",
    }
    assert applied["job"] == {
        "id": JOB,
        "state": "pending",
        "terminal": False,
        "percent_complete": 0,
    }
    lookup = applied["imported_set_check"]
    assert lookup["existing_ids"] == ["9" * 32]
    assert lookup["existing_ids_complete"] is True
    assert lookup["arguments"]["encoded_query"].startswith(
        f"remote_sys_id={SOURCE_SET}^update_source={SOURCE}"
    )
    assert any("glide.update_set.auto_preview" in x for x in applied["limitations"])

    platform.imported["state"] = "loaded"
    token = await _token(tools, PREVIEW)
    assert len(_writes()) == 1
    checked = decode_response(await tools["apply_change"](preview_token=token))["data"]
    assert _writes()[1].url.path.endswith(f"/update_set/preview/{IMPORTED}")

    platform.imported.update(state="previewed", sys_mod_count="5")
    platform.problems = [platform.problem("ignored", type="warning")]
    preview = decode_response(await tools["update_set_preview"](**COMMIT))["data"]
    summary = preview["summary"]
    assert len(_writes()) == 2
    assert summary["revision"] == checked["revision"]
    assert summary["actions"] == {"INSERT_OR_UPDATE": 1, "DELETE": 1}
    assert summary["deletions"]["items"][0]["name"] == f"sp_widget_{OBJECT}"
    assert summary["dependencies"]["status"] == "complete"
    assert summary["problems"] == {
        "total": 1,
        "unresolved": 0,
        "resolutions": {"ignored": 1},
    }
    token = preview["preview_token"]
    committed = decode_response(await tools["apply_change"](preview_token=token))
    assert committed["data"]["state_check"]["arguments"] == {
        "action": "transport_status",
        "sys_id": IMPORTED,
    }
    commit = _writes()[2]
    assert commit.url.path.endswith(f"/update_set/commit/{IMPORTED}")
    assert not commit.url.params and not commit.content

    replay = await _error(await tools["apply_change"](preview_token=token))
    assert replay["code"] == "PREVIEW_EXPIRED"
    assert len(_writes()) == 3


async def test_problem_found_after_preview_stops_commit(
    tools, platform: Platform
) -> None:
    token = await _token(tools, COMMIT)
    platform.problems = [platform.problem("")]
    error = await _error(await tools["apply_change"](preview_token=token))
    assert error["code"] == "PREVIEW_PROBLEMS_UNRESOLVED"
    assert error["outcome"] == {
        "unresolved_total": 1,
        "unresolved": [{"sys_id": PROBLEM, "type": "error"}],
    }
    assert not _writes()


@pytest.mark.parametrize("step", [PREVIEW, COMMIT], ids=["preview", "commit"])
@pytest.mark.parametrize("key", ["sys_mod_count", "payload_hash", "removed"])
async def test_changed_xml_makes_token_stale(
    tools, platform: Platform, step: dict[str, str], key: str
) -> None:
    token = await _token(tools, step)
    if key == "removed":
        platform.updates.pop()
    else:
        platform.updates[0][key] = "2"
    error = await _error(await tools["apply_change"](preview_token=token))
    assert error["code"] == "STALE_PREVIEW"
    assert not _writes()


async def test_changed_problem_resolution_makes_commit_stale(
    tools, platform: Platform
) -> None:
    platform.problems = [platform.problem("ignored")]
    token = await _token(tools, COMMIT)
    platform.problems = [platform.problem("skipped")]
    error = await _error(await tools["apply_change"](preview_token=token))
    assert error["code"] == "STALE_PREVIEW"
    assert not _writes()


async def test_wrong_source_is_rejected(tools, platform: Platform) -> None:
    other = {**RETRIEVE, "source_id": "9" * 32}
    error = await _error(await tools["update_set_preview"](**other))
    assert error["code"] == "SOURCE_NOT_ALLOWED"
    assert not http_mock.calls

    token = await _token(tools, COMMIT)
    platform.imported["update_source"] = {"value": "9" * 32}
    error = await _error(await tools["apply_change"](preview_token=token))
    assert error["code"] == "SOURCE_NOT_ALLOWED"
    assert not _writes()


async def test_source_pointing_elsewhere_after_preview_is_stale(
    tools, platform: Platform
) -> None:
    token = await _token(tools, RETRIEVE)
    platform.source["url"] = "https://other.service-now.com"
    error = await _error(await tools["apply_change"](preview_token=token))
    assert error["code"] == "STALE_PREVIEW"
    platform.source["active"] = "false"
    error = await _error(await tools["update_set_preview"](**RETRIEVE))
    assert error["code"] == "SOURCE_INACTIVE"
    assert not _writes()


async def test_target_without_approved_source_is_rejected_offline(
    coordinator, settings: Settings
) -> None:
    settings.update_set_allowed_sources = {"https://other.service-now.com": [SOURCE]}
    for step in (RETRIEVE, PREVIEW, COMMIT):
        error = await _error(await coordinator[1]["update_set_preview"](**step))
        assert error["code"] == "TARGET_NOT_ALLOWED"
    assert not http_mock.calls


async def test_withdrawn_approval_stops_apply_before_any_request(
    coordinator, platform: Platform, settings: Settings
) -> None:
    token = await _token(coordinator[1], COMMIT)
    count = len(http_mock.calls)
    settings.update_set_allowed_sources = {}
    error = await _error(await coordinator[1]["apply_change"](preview_token=token))
    assert error["code"] == "TARGET_NOT_ALLOWED"
    assert len(http_mock.calls) == count


async def test_reference_missing_in_set_and_target_is_reported_and_bound(
    tools, platform: Platform
) -> None:
    platform.columns["sp_widget"] = ["script"]
    payload = (
        '<record_update table="sp_widget"><sp_widget action="INSERT_OR_UPDATE">'
        f"<sys_id>{'3' * 32}</sys_id><sys_scope>global</sys_scope>"
        "<script>new AbsentHelper();</script></sp_widget></record_update>"
    )
    platform.updates.append(
        platform.update("4" * 32, f"sp_widget_{'3' * 32}", payload=payload)
    )
    includes: list[dict[str, str]] = []
    http_mock.get(f"{TABLES}/sys_script_include").mock(
        side_effect=lambda _: Platform._page(includes)
    )
    preview = decode_response(await tools["update_set_preview"](**COMMIT))["data"]
    dependencies = preview["summary"]["dependencies"]
    assert dependencies["resolutions"] == {"unresolved": 1}
    assert dependencies["unresolved"][0]["to"]["name"] == "AbsentHelper"
    assert "new AbsentHelper" not in str(preview)
    includes.append({"sys_id": "5" * 32, "name": "AbsentHelper", "sys_scope": "global"})
    token = preview["preview_token"]
    error = await _error(await tools["apply_change"](preview_token=token))
    assert error["code"] == "STALE_PREVIEW"
    preview = decode_response(await tools["update_set_preview"](**COMMIT))["data"]
    assert preview["summary"]["dependencies"]["resolutions"] == {"visible_on_target": 1}


async def test_production_is_blocked_before_any_request(
    coordinator, settings: Settings
) -> None:
    settings.servicenow_env = "prod"
    error = await _error(await coordinator[1]["update_set_preview"](**COMMIT))
    assert "production" in error["message"]
    assert not http_mock.calls


async def test_expired_token_makes_no_request(coordinator, platform: Platform) -> None:
    value, tools = coordinator
    token = await _token(tools, COMMIT)
    value.store.ttl_seconds = -1
    count = len(http_mock.calls)
    error = await _error(await tools["apply_change"](preview_token=token))
    assert error["code"] == "PREVIEW_EXPIRED"
    assert len(http_mock.calls) == count


@pytest.mark.parametrize(
    ("step", "path"),
    [
        (RETRIEVE, "retrieve"),
        (PREVIEW, f"preview/{IMPORTED}"),
        (COMMIT, f"commit/{IMPORTED}"),
    ],
    ids=["retrieve", "preview", "commit"],
)
@pytest.mark.parametrize("failure", ["timeout", "server", "no_job", "invalid_json"])
async def test_uncertain_start_is_never_repeated(
    tools, platform: Platform, step: dict[str, str], path: str, failure: str
) -> None:
    route = _start(path)
    if failure == "timeout":
        route.mock(side_effect=httpx2.ReadTimeout("private-marker"))
    elif failure == "server":
        route.respond(500, json={"error": {"message": "private-marker"}})
    elif failure == "no_job":
        route.respond(json={"result": {**JOB_RESPONSE, "links": {}}})
    else:
        route.respond(content=b"private-marker")
    token = await _token(tools, step)
    error = await _error(await tools["apply_change"](preview_token=token))
    assert error["code"] == "UNKNOWN_OUTCOME"
    assert error["outcome"]["sys_id"] == step["sys_id"]
    assert ("imported_set_check" in error["outcome"]) is (step is RETRIEVE)
    error = await _error(await tools["apply_change"](preview_token=token))
    assert error["code"] == "PREVIEW_EXPIRED"
    assert route.call_count == 1


async def test_rejected_start_hides_upstream_text(tools, platform: Platform) -> None:
    route = _start(f"commit/{IMPORTED}").respond(
        409, json={"error": {"message": "private-marker"}}
    )
    token = await _token(tools, COMMIT)
    error = await _error(await tools["apply_change"](preview_token=token))
    assert error["code"] == "TRANSPORT_REJECTED"
    assert error["outcome"] == {"action": "commit", "http_status": 409}
    assert route.call_count == 1


@pytest.mark.parametrize(
    ("rows", "count"),
    [
        ([Platform.problem("ignored")], "2"),
        ([], "1"),
        ([], "unknown"),
        ([Platform.problem(None)], None),
        ([Platform.problem("new_status")], None),
        ([Platform.problem("ignored", remote_update_set="9" * 32)], None),
    ],
    ids=[
        "partial",
        "hidden",
        "no-count",
        "hidden-status",
        "new-status",
        "different-set",
    ],
)
async def test_unreadable_problems_block_commit(
    tools, platform: Platform, rows: list[dict[str, Any]], count: str | None
) -> None:
    platform.problems, platform.count = rows, count
    error = await _error(await tools["update_set_preview"](**COMMIT))
    assert error["code"] == "PREVIEW_PROBLEMS_UNVERIFIED"


async def test_denied_problem_table_blocks_commit(tools, platform: Platform) -> None:
    http_mock.get(f"{BASE}/api/now/stats/sys_update_preview_problem").respond(
        403, json={"error": {"message": "private-marker"}}
    )
    error = await _error(await tools["update_set_preview"](**COMMIT))
    assert error["code"] == "PREVIEW_PROBLEMS_UNVERIFIED"


@pytest.mark.parametrize("column", ["remote_update_set", "type", "status"])
async def test_unknown_problem_column_blocks_commit_before_problem_read(
    tools, platform: Platform, column: str
) -> None:
    platform.columns["sys_update_preview_problem"].remove(column)
    error = await _error(await tools["update_set_preview"](**COMMIT))
    assert error["code"] == "SCHEMA_UNVERIFIED"
    assert not any(
        call.request.url.path.endswith("sys_update_preview_problem")
        for call in http_mock.calls
    )


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"state": "loaded"}, "UPDATE_SET_STATE"),
        ({"state": "previewing"}, "UPDATE_SET_STATE"),
        ({"state": "previewed_in_hierarchy"}, "UPDATE_SET_STATE"),
        ({"parent": {"value": "9" * 32}}, "UPDATE_SET_BATCH"),
        ({"remote_parent_id": "9" * 32}, "UPDATE_SET_BATCH"),
        ({"update_source": ""}, "SOURCE_UNVERIFIED"),
        ({"sys_mod_count": ""}, "REVISION_UNVERIFIED"),
        ({"sys_updated_on": "2025-12-31 23:59:59"}, "PREVIEW_OUTDATED"),
    ],
)
async def test_commit_requires_a_standalone_previewed_revision(
    tools, platform: Platform, change: dict[str, Any], code: str
) -> None:
    platform.imported.update(change)
    error = await _error(await tools["update_set_preview"](**COMMIT))
    assert error["code"] == code


async def test_batch_base_is_rejected(tools, platform: Platform) -> None:
    platform.children = [{"sys_id": "9" * 32}]
    for step in (PREVIEW, COMMIT):
        error = await _error(await tools["update_set_preview"](**step))
        assert error["code"] == "UPDATE_SET_BATCH"


async def test_hidden_customer_updates_block_transport(
    tools, platform: Platform
) -> None:
    http_mock.get(f"{TABLES}/sys_update_xml").mock(
        side_effect=lambda _: httpx2.Response(
            200, json={"result": platform.updates[:1]}, headers={"X-Total-Count": "2"}
        )
    )
    for step in (PREVIEW, COMMIT):
        error = await _error(await tools["update_set_preview"](**step))
        assert error["code"] == "REVISION_UNVERIFIED"


@pytest.mark.parametrize("name", [f"oauth_entity_{OBJECT}", "oauth_entity_synthetic"])
async def test_commit_applies_table_write_policy(
    tools, platform: Platform, name: str
) -> None:
    platform.updates.append(platform.update("3" * 32, name, payload=""))
    error = await _error(await tools["update_set_preview"](**COMMIT))
    assert "oauth_entity" in error["message"]


async def test_running_import_blocks_second_retrieve(tools, platform: Platform) -> None:
    platform.imports = [{**platform.imported, "state": "previewing"}]
    error = await _error(await tools["update_set_preview"](**RETRIEVE))
    assert error["code"] == "UPDATE_SET_STATE"
    assert error["outcome"] == {"sys_id": IMPORTED, "state": "previewing"}


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "retrieve", "sys_id": SOURCE_SET},
        {**COMMIT, "source_id": SOURCE},
        {**COMMIT, "sys_id": "../commit"},
        {**COMMIT, "sys_id": f"{IMPORTED}\n"},
        {**COMMIT, "action": "export"},
    ],
)
async def test_invalid_inputs_make_no_request(tools, arguments: dict[str, str]) -> None:
    error = await _error(await tools["update_set_preview"](**arguments))
    assert error["code"] == "INVALID_REQUEST"
    assert not http_mock.calls


def _clients(settings: Settings):
    auth = OAuthPKCEProvider(settings)
    return lambda: ServiceNowClient(settings, auth)


@pytest.mark.parametrize(
    ("status", "state", "terminal", "warned"),
    [
        ("0", "pending", False, False),
        ("1", "running", False, False),
        ("2", "successful", True, False),
        ("3", "failed", True, True),
        ("4", "canceled", True, True),
        ("9", "unknown", None, True),
    ],
)
async def test_job_status_maps_documented_states(
    settings: Settings, status: str, state: str, terminal: bool | None, warned: bool
) -> None:
    route = http_mock.get(f"{CICD}/progress/{JOB}").respond(
        json={
            "result": {
                **JOB_RESPONSE,
                "status": status,
                "status_message": "password=private-marker",
                "status_detail": "x" * 1001,
            }
        }
    )
    value = (await job_status(_clients(settings), JOB)).to_payload()
    job = value["data"]["job"]
    assert (job["id"], job["state"], job["terminal"]) == (JOB, state, terminal)
    assert len(job["detail"]) == 1000 and job["truncated_text"] == ["detail"]
    assert "private-marker" not in str(value) and "https" not in str(value)
    assert ("warnings" in value) is warned
    assert route.call_count == 1


async def test_job_status_rejects_other_identity_and_hides_upstream_text(
    settings: Settings,
) -> None:
    with pytest.raises(CapabilityError):
        await job_status(_clients(settings), "../update_set")
    assert not http_mock.calls
    route = http_mock.get(f"{CICD}/progress/{JOB}")
    other = {"links": {"progress": {"id": IMPORTED}}, "status": "2"}
    for response in (
        httpx2.Response(200, json={"result": other}),
        httpx2.Response(404, json={"error": {"message": "private-marker"}}),
        httpx2.Response(403, json={"error": {"message": "private-marker"}}),
    ):
        route.mock(return_value=response)
        with pytest.raises(Exception) as failure:
            await job_status(_clients(settings), JOB)
        assert "private-marker" not in str(failure.value)


def test_allowed_sources_come_from_json_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVICENOW_INSTANCE_URL", BASE)
    monkeypatch.setenv("SERVICENOW_OAUTH_CLIENT_ID", "test-client")
    assert Settings(_env_file=None).update_set_allowed_sources == {}
    monkeypatch.setenv("UPDATE_SET_ALLOWED_SOURCES", f'{{"{BASE}/": ["{SOURCE}"]}}')
    assert Settings(_env_file=None).update_set_allowed_sources == {BASE: [SOURCE]}
    for value in (
        f'{{"http://test.service-now.com": ["{SOURCE}"]}}',
        f'{{"{BASE}": ["*"]}}',
        f'{{"{BASE}": ["{SOURCE}"], "{BASE}/": []}}',
    ):
        monkeypatch.setenv("UPDATE_SET_ALLOWED_SOURCES", value)
        with pytest.raises(ValidationError):
            Settings(_env_file=None)
