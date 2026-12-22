"""Read ATF test definitions and their ordered steps."""

from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._table_read import READ_ERRORS, ref, text
from servicenow_mcp.capabilities.atf._rows import (
    boolean,
    columns,
    integer,
    linked,
    root,
    safe_text,
)
from servicenow_mcp.query_builder import ServiceNowQuery

if TYPE_CHECKING:
    from servicenow_mcp.capabilities._table_read import Reader

_TEST: Final[str] = "sys_atf_test"
_STEP: Final[str] = "sys_atf_step"
_STEP_CONFIG: Final[str] = "sys_atf_step_config"


async def list_tests(read: Reader) -> dict[str, Any]:
    fields = await columns(read, _TEST, ("name", "active"))
    query = ServiceNowQuery().order_by("name").order_by("sys_id").build()
    tests = []
    for row in await read.page("tests", _TEST, query, fields):
        sys_id = ref(row.get("sys_id"))
        if sys_id is None:
            read.warn("tests: some ids are not visible; rows omitted.")
            continue
        tests.append(
            {
                "test": sys_id,
                "name": text(row.get("name")),
                "active": boolean(row.get("active")),
            }
        )
    return {"tests": tests}


async def inspect_test(read: Reader, sys_id: str) -> dict[str, Any]:
    fields = await columns(
        read,
        _TEST,
        ("name", "active"),
        ("description", "enable_parameterized_testing"),
    )
    step_fields = await columns(
        read,
        _STEP,
        ("test", "order", "step_config"),
        ("active", "display_name", "description", "table"),
    )
    try:
        await read.verify(_STEP_CONFIG, ("name",))
        step_fields.append("step_config.name")
    except READ_ERRORS:
        read.warn(f"Cannot verify {_STEP_CONFIG}.name; step_config_name omitted.")

    row = await root(
        read,
        _TEST,
        sys_id,
        fields,
        "Pass a test definition id from list_tests, not an execution id.",
    )
    data: dict[str, Any] = {
        "test": sys_id,
        "name": text(row.get("name")),
        "active": boolean(row.get("active")),
    }
    if "description" in fields:
        _add_text(data, "description", row)
    if "enable_parameterized_testing" in fields:
        data["parameterized"] = boolean(row.get("enable_parameterized_testing"))

    query = (
        ServiceNowQuery()
        .equals("test", sys_id)
        .order_by("order")
        .order_by("sys_id")
        .build()
    )
    rows = await read.page("steps", _STEP, query, step_fields)
    data["steps"] = [
        _step(step, step_row, step_fields)
        for step, step_row in linked(read, "steps", rows, "test", sys_id)
    ]
    return data


def _step(sys_id: str, row: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    step: dict[str, Any] = {
        "step": sys_id,
        "order": integer(row.get("order")),
        "step_config": ref(row.get("step_config")),
    }
    if "step_config.name" in fields:
        step["step_config_name"] = text(row.get("step_config.name"))
    if "active" in fields:
        step["active"] = boolean(row.get("active"))
    if "table" in fields:
        step["table"] = text(row.get("table"))
    for name in ("display_name", "description"):
        if name in fields:
            _add_text(step, name, row)
    return step


def _add_text(target: dict[str, Any], name: str, row: dict[str, Any]) -> None:
    target[name], truncated = safe_text(row.get(name))
    if truncated:
        target[f"{name}_truncated"] = True
