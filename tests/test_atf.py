"""Offline Table API scenarios for the registered ATF read tool."""

import re
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from mcp.server import MCPServer

from servicenow_mcp.auth import OAuthPKCEProvider
from servicenow_mcp.mcp.tools.atf import register_tools
from tests._mock_transport import http_mock
from tests.helpers import decode_response, get_tool_functions

if TYPE_CHECKING:
    from servicenow_mcp.config import Settings

API = "https://test.service-now.com/api/now/table"
TEST, OTHER_TEST = "a1" * 16, "a2" * 16
RUN, OTHER_RUN = "b1" * 16, "b2" * 16
STEPS = ["c1" * 16, "c2" * 16, "c3" * 16]
CONFIG = "d1" * 16
STEP_RESULTS = ["e1" * 16, "e2" * 16, "e3" * 16]
SECRET = "synthetic-secret-value"

PARENTS = {"sys_atf_test_result_step": "sys_atf_test_result_item"}
COLUMNS = {
    "sys_atf_test": "sys_id name description active enable_parameterized_testing",
    "sys_atf_step": "sys_id test order active step_config display_name description table",
    "sys_atf_step_config": "sys_id name active",
    "sys_atf_test_result": "sys_id test status start_time end_time run_time first_failing_step",
    "sys_atf_test_result_step": "order origin_test",
    "sys_atf_test_result_item": (
        "sys_id test_result step status start_time end_time run_time run_time_millis "
        "summary description output type"
    ),
}


class FakeAtf:
    """Serve one finished run; hidden rows are counted but not returned."""

    def __init__(self) -> None:
        self.columns = {table: names.split() for table, names in COLUMNS.items()}
        self.hidden: set[str] = set()
        self.fail: dict[str, int] = {}
        self.counts = True
        self.rows: dict[str, list[dict[str, Any]]] = {
            "sys_atf_test": [
                {
                    "sys_id": TEST,
                    "name": "Synthetic B",
                    "active": "true",
                    "description": f"Uses password={SECRET}",
                    "enable_parameterized_testing": "false",
                },
                {"sys_id": OTHER_TEST, "name": "Synthetic A", "active": "false"},
            ],
            "sys_atf_step": [
                {
                    "sys_id": sys_id,
                    "test": TEST,
                    "order": str(order),
                    "active": "true",
                    "step_config": CONFIG,
                    "step_config.name": "Open a New Form",
                    "display_name": f"Step {order}",
                    "description": "",
                    "table": "incident",
                }
                for sys_id, order in zip(STEPS, (10, 9, 1), strict=True)
            ],
            "sys_atf_test_result": [
                {
                    "sys_id": RUN,
                    "test": TEST,
                    "status": "success",
                    "start_time": "2026-01-01 10:00:00",
                    "end_time": "2026-01-01 10:01:05",
                    "run_time": "1970-01-01 00:01:05",
                    "first_failing_step": "",
                }
            ],
            "sys_atf_test_result_step": [
                {
                    "sys_id": sys_id,
                    "test_result": RUN,
                    "step": step,
                    "status": "success",
                    "order": str(order),
                    "run_time": "1970-01-01 00:00:02",
                    "run_time_millis": "1500",
                    "summary": "synthetic ok",
                    "output": "synthetic ok",
                    "description": "Open the form",
                }
                for order, (sys_id, step) in enumerate(
                    zip(STEP_RESULTS, STEPS, strict=True)
                )
            ],
        }

    @property
    def run(self) -> dict[str, Any]:
        return self.rows["sys_atf_test_result"][0]

    @property
    def steps(self) -> list[dict[str, Any]]:
        return self.rows["sys_atf_test_result_step"]

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        table, _, sys_id = request.url.path.removeprefix("/api/now/table/").partition(
            "/"
        )
        params = request.url.params
        query = params.get("sysparm_query", "")
        if table in self.fail:
            return httpx2.Response(
                self.fail[table],
                json={"error": {"message": SECRET}},
                request=request,
            )
        if table == "sys_db_object":
            name = query.removeprefix("name=")
            return self._reply(
                request,
                [{"super_class.name": PARENTS.get(name, ""), "super_class": ""}],
            )
        if table == "sys_dictionary":
            name = query.split("^")[0].removeprefix("name=")
            return self._reply(
                request,
                [
                    {"element": column, "internal_type.name": "string"}
                    for column in self.columns.get(name, [])
                ],
            )
        fields = params["sysparm_fields"].split(",")
        if sys_id:
            row = next((r for r in self.rows[table] if r["sys_id"] == sys_id), None)
            if row is None or sys_id in self.hidden:
                return httpx2.Response(
                    404, json={"error": {"message": "missing"}}, request=request
                )
            return httpx2.Response(
                200, json={"result": self._project(row, fields)}, request=request
            )
        rows = list(self.rows[table])
        orders = []
        for term in query.split("^"):
            if term.startswith("ORDERBY"):
                orders.append(term.removeprefix("ORDERBY"))
            else:
                column, value = term.split("=")
                rows = [r for r in rows if r[column] == value]
        for column in reversed(orders):
            rows.sort(key=lambda r: int(r[column]) if column == "order" else r[column])
        start = int(params.get("sysparm_offset", "0"))
        page = rows[start : start + int(params["sysparm_limit"])]
        return self._reply(
            request,
            [self._project(r, fields) for r in page if r["sys_id"] not in self.hidden],
            len(rows),
        )

    @staticmethod
    def _project(row: dict[str, Any], fields: list[str]) -> dict[str, Any]:
        references = {
            "test",
            "step",
            "step_config",
            "test_result",
            "first_failing_step",
        }
        return {
            name: {"link": f"{API}/x/{row[name]}", "value": row[name]}
            if name in references and row.get(name)
            else row.get(name, "")
            for name in fields
        }

    def _reply(
        self, request: httpx2.Request, rows: list[dict[str, Any]], total: int = 0
    ) -> httpx2.Response:
        headers = {"X-Total-Count": str(total)} if total and self.counts else {}
        return httpx2.Response(
            200, json={"result": rows}, headers=headers, request=request
        )


async def _call(settings: Settings, fake: FakeAtf, **arguments: Any) -> dict[str, Any]:
    http_mock.get(re.compile(rf"^{re.escape(API)}/")).mock(side_effect=fake.handle)
    mcp = MCPServer("test")
    register_tools(mcp, settings, OAuthPKCEProvider(settings))
    assert not http_mock.calls
    response = decode_response(await get_tool_functions(mcp)["atf"](**arguments))
    assert all(call.request.method == "GET" for call in http_mock.calls)
    assert SECRET not in str(response)
    return response


async def _outcome(settings: Settings, fake: FakeAtf) -> tuple[Any, Any]:
    response = await _call(settings, fake, action="get_result", sys_id=RUN)
    assert response["data"]["state"] == (fake.run["status"] or None)
    return response["data"]["outcome"], response["data"]["outcome_reason"]


async def test_list_tests_pages_definitions(settings: Settings) -> None:
    response = await _call(settings, FakeAtf(), action="list_tests", limit=1)
    assert response["data"]["tests"] == [
        {"test": OTHER_TEST, "name": "Synthetic A", "active": False}
    ]
    assert response["truncation"]["tests"] == {"reason": "page_limit", "next_offset": 1}


async def test_inspect_test_orders_steps_and_masks_text(settings: Settings) -> None:
    response = await _call(settings, FakeAtf(), action="inspect_test", sys_id=TEST)
    data = response["data"]
    assert data["test"] == TEST
    assert data["parameterized"] is False
    assert data["description"] == "Uses password=***MASKED***"
    assert [(s["step"], s["order"]) for s in data["steps"]] == [
        (STEPS[2], 1),
        (STEPS[1], 9),
        (STEPS[0], 10),
    ]
    assert data["steps"][0]["step_config"] == CONFIG
    assert data["steps"][0]["step_config_name"] == "Open a New Form"
    assert "warnings" not in response


async def test_complete_success_is_passed(settings: Settings) -> None:
    settings.max_row_limit = 2  # The step check must read every page.
    response = await _call(settings, FakeAtf(), action="get_result", sys_id=RUN)
    assert response == {
        "status": "success",
        "data": {
            "test_result": RUN,
            "test": TEST,
            "state": "success",
            "outcome": "passed",
            "outcome_reason": None,
            "start_time": "2026-01-01 10:00:00",
            "end_time": "2026-01-01 10:01:05",
            "duration_ms": 65000,
            "first_failing_step_result": None,
        },
    }


@pytest.mark.parametrize(
    ("state", "outcome", "reason"),
    [
        ("failure", "failed", None),
        ("error", "failed", None),
        ("waiting", "running", None),
        ("running", "running", None),
        ("success_with_warnings", "unknown", "STATE_NOT_CONCLUSIVE"),
        ("skipped", "unknown", "STATE_NOT_CONCLUSIVE"),
        ("canceled", "unknown", "STATE_NOT_CONCLUSIVE"),
        ("pending", "unknown", "STATE_NOT_CONCLUSIVE"),
        ("paused", "unknown", "STATE_NOT_CONCLUSIVE"),
        ("synthetic_new_state", "unknown", "STATE_NOT_CONCLUSIVE"),
        ("", "unknown", "STATE_NOT_CONCLUSIVE"),
    ],
)
async def test_stored_state_maps_to_outcome(
    settings: Settings, state: str, outcome: str, reason: str | None
) -> None:
    fake = FakeAtf()
    fake.run["status"] = state
    assert await _outcome(settings, fake) == (outcome, reason)


@pytest.mark.parametrize(
    ("step_state", "outcome", "reason"),
    [
        ("failure", "failed", "STEP_FAILED"),
        ("error", "failed", "STEP_FAILED"),
        ("running", "unknown", "STEP_NOT_PASSED"),
        ("ignored", "unknown", "STEP_NOT_PASSED"),
        ("", "unknown", "STEP_NOT_PASSED"),
    ],
)
async def test_contradicting_step_blocks_passed(
    settings: Settings, step_state: str, outcome: str, reason: str
) -> None:
    fake = FakeAtf()
    fake.steps[2]["status"] = step_state
    assert await _outcome(settings, fake) == (outcome, reason)


@pytest.mark.parametrize(
    "case", ["hidden", "none", "forbidden", "no_count", "unlinked", "schema"]
)
async def test_incomplete_steps_block_passed(settings: Settings, case: str) -> None:
    fake = FakeAtf()
    match case:
        case "hidden":
            fake.hidden.add(STEP_RESULTS[1])
        case "none":
            fake.steps.clear()
        case "forbidden":
            fake.fail["sys_atf_test_result_step"] = 403
        case "no_count":
            fake.counts = False
        case "unlinked":
            fake.steps[1]["sys_id"] = ""
        case _:
            fake.columns["sys_atf_test_result_item"].remove("status")
    response = await _call(settings, fake, action="get_result", sys_id=RUN)
    assert response["data"]["outcome"] == "unknown"
    assert response["data"]["outcome_reason"] == "STEPS_INCOMPLETE"
    assert any(warning.startswith("steps: ") for warning in response["warnings"])


async def test_referenced_failing_step_blocks_passed(settings: Settings) -> None:
    fake = FakeAtf()
    fake.run["first_failing_step"] = STEP_RESULTS[0]
    assert await _outcome(settings, fake) == ("unknown", "FAILING_STEP_REFERENCED")


async def test_step_results_show_masked_bounded_errors(settings: Settings) -> None:
    fake = FakeAtf()
    fake.steps[1].update(
        status="failure",
        summary="",
        output=f'{{"api_token": "{SECRET}", "field": "state"}}' + "x" * 3000,
        run_time_millis="",
    )
    response = await _call(settings, fake, action="get_step_results", sys_id=RUN)
    data = response["data"]
    assert (data["test_result"], data["test"]) == (RUN, TEST)
    assert [row["step_result"] for row in data["steps"]] == STEP_RESULTS
    assert [row["step"] for row in data["steps"]] == STEPS
    passed, failed, _ = data["steps"]
    assert (passed["outcome"], passed["duration_ms"]) == ("passed", 1500)
    assert "message" not in passed
    assert (failed["outcome"], failed["duration_ms"]) == ("failed", 2000)
    assert '"field": "state"' in failed["message"]
    assert len(failed["message"]) < 2100
    assert failed["message_truncated"] is True


async def test_unfinished_and_hidden_step_results_are_reported(
    settings: Settings,
) -> None:
    fake = FakeAtf()
    fake.run["status"] = "running"
    fake.hidden.add(STEP_RESULTS[0])
    response = await _call(settings, fake, action="get_step_results", sys_id=RUN)
    assert len(response["data"]["steps"]) == 2
    assert response["truncation"]["steps"] == {"reason": "incomplete_visibility"}
    assert any("not finished" in warning for warning in response["warnings"])


@pytest.mark.parametrize("action", ["get_result", "get_step_results"])
async def test_denied_access_exposes_no_result(settings: Settings, action: str) -> None:
    fake = FakeAtf()
    fake.fail["sys_atf_test_result"] = 403
    response = await _call(settings, fake, action=action, sys_id=RUN)
    assert response["status"] == "error"
    assert response["error"]["code"] in {"ACL_DENIED", "FORBIDDEN"}
    assert response["data"] is None


@pytest.mark.parametrize(
    ("action", "wrong_id"),
    [("inspect_test", RUN), ("get_result", TEST), ("get_step_results", TEST)],
)
async def test_definition_and_execution_ids_are_not_interchangeable(
    settings: Settings, action: str, wrong_id: str
) -> None:
    response = await _call(settings, FakeAtf(), action=action, sys_id=wrong_id)
    assert response["error"]["code"] == "NOT_FOUND"


async def test_unverified_columns_stop_or_are_omitted(settings: Settings) -> None:
    fake = FakeAtf()
    fake.columns["sys_atf_test_result"].remove("run_time")
    response = await _call(settings, fake, action="get_result", sys_id=RUN)
    assert "duration_ms" not in response["data"]
    assert "sys_atf_test_result.run_time" in response["warnings"][0]


async def test_unverified_required_column_stops_before_data(
    settings: Settings,
) -> None:
    fake = FakeAtf()
    fake.columns["sys_atf_test_result"].remove("status")
    response = await _call(settings, fake, action="get_result", sys_id=RUN)
    assert response["error"]["code"] == "SCHEMA_UNVERIFIED"
    assert not [
        call
        for call in http_mock.calls
        if "/sys_atf_test_result" in call.request.url.path
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "start_test", "sys_id": TEST},
        {"action": "list_tests", "sys_id": TEST},
        {"action": "inspect_test"},
        {"action": "inspect_test", "sys_id": "not-an-id"},
        {"action": "get_result", "sys_id": RUN, "limit": 5},
        {"action": "get_result", "sys_id": RUN, "offset": 1},
        {"action": "list_tests", "limit": 101},
        {"action": "list_tests", "offset": -1},
    ],
)
async def test_invalid_arguments_stop_before_rest(
    settings: Settings, arguments: dict[str, Any]
) -> None:
    response = await _call(settings, FakeAtf(), **arguments)
    assert response["error"]["code"] == "INVALID_REQUEST"
    assert not http_mock.calls
