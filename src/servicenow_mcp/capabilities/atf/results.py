"""Read one ATF execution and derive an outcome that never overstates success."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal

from servicenow_mcp.capabilities._table_read import ref, text
from servicenow_mcp.capabilities.atf._rows import (
    columns,
    integer,
    linked,
    root,
    safe_text,
)
from servicenow_mcp.query_builder import ServiceNowQuery

if TYPE_CHECKING:
    from servicenow_mcp.capabilities._table_read import Reader

type Outcome = Literal["passed", "failed", "running", "unknown"]

_RESULT: Final[str] = "sys_atf_test_result"
_STEP_RESULT: Final[str] = "sys_atf_test_result_step"
_HINT: Final[str] = (
    "Pass an execution id, not a sys_atf_test definition id. "
    "ServiceNow deletes old results; the default retention is 30 days."
)
# Stored values behind the documented labels Success, Failure, Error, Waiting, Running.
_OUTCOMES: Final[dict[str, Outcome]] = {
    "success": "passed",
    "failure": "failed",
    "error": "failed",
    "waiting": "running",
    "running": "running",
}
_MAX_STEPS_CHECKED: Final[int] = 1000
_EPOCH: Final[datetime] = datetime(1970, 1, 1, tzinfo=UTC)


def outcome_of(state: str | None) -> Outcome:
    return _OUTCOMES.get(state or "", "unknown")


async def get_result(read: Reader, sys_id: str) -> dict[str, Any]:
    fields = await columns(
        read,
        _RESULT,
        ("test", "status"),
        ("start_time", "end_time", "run_time", "first_failing_step"),
    )
    row = await root(read, _RESULT, sys_id, fields, _HINT)
    state = text(row.get("status"))
    outcome = outcome_of(state)
    reason: str | None = None
    if outcome == "passed":
        outcome, reason = await _confirm_pass(
            read, sys_id, bool(text(row.get("first_failing_step")))
        )
    elif outcome == "unknown":
        reason = "STATE_NOT_CONCLUSIVE"
    data: dict[str, Any] = {
        "test_result": sys_id,
        "test": ref(row.get("test")),
        "state": state,
        "outcome": outcome,
        "outcome_reason": reason,
    }
    data.update(_timing(row, fields))
    if "first_failing_step" in fields:
        data["first_failing_step_result"] = ref(row.get("first_failing_step"))
    return data


async def _confirm_pass(
    read: Reader, sys_id: str, has_failing_step: bool
) -> tuple[Outcome, str | None]:
    """Accept a stored success only when every step result is visible and passed."""
    evidence = await read.attempt(
        "steps: cannot verify or read the step results.", _step_outcomes(read, sys_id)
    )
    outcomes, complete = evidence or (set(), False)
    if "failed" in outcomes:
        return "failed", "STEP_FAILED"
    if has_failing_step:
        return "unknown", "FAILING_STEP_REFERENCED"
    if outcomes - {"passed"}:
        return "unknown", "STEP_NOT_PASSED"
    if not complete:
        if evidence is not None:
            read.warn("steps: not every step result is visible.")
        return "unknown", "STEPS_INCOMPLETE"
    return "passed", None


async def _step_outcomes(read: Reader, sys_id: str) -> tuple[set[Outcome], bool]:
    """Return the distinct step outcomes and whether all counted steps were read."""
    fields = await columns(read, _STEP_RESULT, ("test_result", "status"))
    query = ServiceNowQuery().equals("test_result", sys_id).order_by("sys_id").build()
    limit = read.settings.max_row_limit
    seen: dict[str, Outcome] = {}
    totals: set[int] = set()
    for offset in range(0, _MAX_STEPS_CHECKED, limit):
        rows, total = await read.rows(_STEP_RESULT, query, fields, limit, offset)
        totals.add(total)
        for step, row in linked(read, "steps", rows, "test_result", sys_id):
            seen[step] = outcome_of(text(row.get("status")))
        if offset + limit >= total:
            break
    # A missing count is 0, so it can never confirm completeness.
    return set(seen.values()), bool(seen) and totals == {len(seen)}


async def get_step_results(read: Reader, sys_id: str) -> dict[str, Any]:
    result_fields = await columns(read, _RESULT, ("test", "status"))
    fields = await columns(
        read,
        _STEP_RESULT,
        ("test_result", "step", "status", "order"),
        (
            "description",
            "summary",
            "output",
            "start_time",
            "end_time",
            "run_time",
            "run_time_millis",
        ),
    )
    run = await root(read, _RESULT, sys_id, result_fields, _HINT)
    if outcome_of(text(run.get("status"))) == "running":
        read.warn("steps: the run is not finished; more step results can appear.")
    query = (
        ServiceNowQuery()
        .equals("test_result", sys_id)
        .order_by("order")
        .order_by("sys_id")
        .build()
    )
    rows = await read.page("steps", _STEP_RESULT, query, fields)
    if not rows:
        read.warn("steps: no step result is visible on this page.")
    return {
        "test_result": sys_id,
        "test": ref(run.get("test")),
        "steps": [
            _step_result(step, row, fields)
            for step, row in linked(read, "steps", rows, "test_result", sys_id)
        ],
    }


def _step_result(sys_id: str, row: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    state = text(row.get("status"))
    outcome = outcome_of(state)
    step: dict[str, Any] = {
        "step_result": sys_id,
        "step": ref(row.get("step")),
        "order": integer(row.get("order")),
        "state": state,
        "outcome": outcome,
    }
    step.update(_timing(row, fields))
    if "description" in fields:
        step["description"], truncated = safe_text(row.get("description"))
        if truncated:
            step["description_truncated"] = True
    if outcome in ("failed", "unknown"):
        # The summary condenses the output, so one of them is enough.
        message, truncated = safe_text(text(row.get("summary")) or row.get("output"))
        step["message"] = message
        if truncated:
            step["message_truncated"] = True
    return step


def _timing(row: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    timing: dict[str, Any] = {
        name: text(row.get(name))
        for name in ("start_time", "end_time")
        if name in fields
    }
    if "run_time" in fields or "run_time_millis" in fields:
        milliseconds = integer(row.get("run_time_millis"))
        timing["duration_ms"] = (
            _duration(text(row.get("run_time")))
            if milliseconds is None
            else milliseconds
        )
    return timing


def _duration(value: str | None) -> int | None:
    """Convert a stored duration, a UTC time offset from 1970-01-01, to milliseconds."""
    try:
        parsed = datetime.strptime(value or "", "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return None
    return int((parsed - _EPOCH).total_seconds() * 1000)
