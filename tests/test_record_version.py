"""Offline Table API scenarios for the registered record_version tool."""

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from mcp.server import MCPServer

from servicenow_mcp.auth import OAuthPKCEProvider
from servicenow_mcp.capabilities.record_version._methods import method_candidates
from servicenow_mcp.mcp.tools.record_version import register_tools
from servicenow_mcp.platform.metadata._dictionary import (
    DictionaryField,
    DictionaryRegistry,
)
from tests._mock_transport import http_mock
from tests.helpers import decode_response, get_tool_functions

if TYPE_CHECKING:
    from servicenow_mcp.config import Settings
    from tests._mock_transport import Route

API = "https://test.service-now.com/api/now/table"
TABLE = "sys_script_include"
RECORD, OTHER_RECORD = "a" * 32, "b" * 32
OLD, NEW, LATE = "1" * 32, "2" * 32, "3" * 32
SET = "c" * 32
TARGET: dict[str, Any] = {"table": TABLE, "sys_id": RECORD}
DIFF: dict[str, Any] = {**TARGET, "action": "diff", "version_a": OLD, "version_b": NEW}
HISTORY_QUERY = (
    f"name={TABLE}_{RECORD}{{since}}^ORDERBYDESCsys_recorded_at^ORDERBYsys_id"
)
COLUMNS = {
    "sys_update_version": {
        "name": "string",
        "state": "string",
        "source": "document_id",
        "source_table": "table_name",
        "payload": "xml",
        "sys_recorded_at": "string",
        "sys_created_on": "glide_date_time",
    },
    "sys_update_set": {"name": "string"},
    TABLE: {
        "name": "string",
        "script": "script",
        "client_script": "script_client",
        "api_token_script": "script",
        "conditions_xml": "script",
        "description": "string",
        "sys_updated_on": "glide_date_time",
    },
}
SCRIPT_OLD = """var SyntheticUtil = Class.create();
SyntheticUtil.prototype = {
    initialize: function() {
    },
    keep: function(a) {
        if (a < 1 && a > 0) {
            this.retired(a);
        }
    },
    retired: function(a) {
        return a;
    },
};
"""
SCRIPT_NEW = SCRIPT_OLD.replace(
    "    retired: function(a) {\n        return a;\n    },\n", ""
)


def _record(
    fields: dict[str, str],
    *,
    table: str = TABLE,
    sys_id: str = RECORD,
    operation: str = "INSERT_OR_UPDATE",
    extra: str = "",
) -> str:
    columns = "".join(
        f"<{name}><![CDATA[{value}]]></{name}>" for name, value in fields.items()
    )
    return (
        f'<{table} action="{operation}"><sys_id>{sys_id}</sys_id>{columns}{extra}'
        f"</{table}>"
    )


def _payload(*records: str) -> str:
    body = "".join(records)
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><record_update table="{TABLE}">'
        f"{body}</record_update>"
    )


def _row(sys_id: str, payload: str, **values: Any) -> dict[str, Any]:
    return {
        "sys_id": sys_id,
        "name": f"{TABLE}_{RECORD}",
        "state": "previous",
        "source": "",
        "source_table": "",
        "payload": payload,
        "sys_recorded_at": "2026-01-01 00:00:00",
        "sys_created_on": "2026-01-01 00:00:01",
        **values,
    }


def _versions(*rows: dict[str, Any], total: int | None = None) -> Route:
    return http_mock.get(f"{API}/sys_update_version").respond(
        json={"result": list(rows)},
        headers={"X-Total-Count": str(len(rows) if total is None else total)},
    )


def _pair(old: dict[str, str], new: dict[str, str]) -> Route:
    return _versions(
        _row(OLD, _payload(_record(old))), _row(NEW, _payload(_record(new)))
    )


async def _call(
    settings: Settings, *, omit: tuple[str, str] | None = None, **arguments: Any
) -> dict[str, Any]:
    def fields(table: str) -> list[DictionaryField]:
        return [
            DictionaryField(
                name=name, internal_type=kind, attributes="", inherited_from=None
            )
            for name, kind in COLUMNS[table].items()
            if (table, name) != omit
        ]

    auth = OAuthPKCEProvider(settings)
    dictionary = DictionaryRegistry(settings, auth)
    dictionary.get_all_fields = AsyncMock(side_effect=fields)  # type: ignore[method-assign]
    mcp = MCPServer("test")
    register_tools(mcp, settings, auth, dictionary=dictionary)
    assert not http_mock.calls
    raw = await get_tool_functions(mcp)["record_version"](**arguments)
    assert all(call.request.method == "GET" for call in http_mock.calls)
    wire = raw.model_dump_json()
    assert "record_update" not in wire and "CDATA" not in wire
    return decode_response(raw)


def _warned(result: dict[str, Any], *words: str) -> bool:
    return any(
        all(word in warning for word in words) for warning in result.get("warnings", [])
    )


def _error(result: dict[str, Any]) -> dict[str, Any]:
    assert result["status"] == "error"
    return result["error"]


# -- history -----------------------------------------------------------------


async def test_history_separates_recording_creation_and_object_dates(
    settings: Settings,
) -> None:
    stored = {"sys_updated_on": "2025-03-01 08:00:00", "script": "synthetic-source"}
    versions = _versions(
        _row(
            LATE,
            _payload(_record(stored)),
            state="current",
            source=SET,
            source_table="sys_update_set",
            sys_recorded_at="2026-05-01 10:00:00",
            sys_created_on="2026-05-01 10:00:05",
        ),
        _row(OLD, _payload(_record(stored)), source=SET, source_table="sys_upgrade"),
    )
    sets = http_mock.get(f"{API}/sys_update_set").respond(
        json={"result": [{"sys_id": SET, "name": "Synthetic release"}]}
    )
    result = await _call(settings, action="history", **TARGET)
    assert result["data"] == {
        "versions": [
            {
                "sys_id": LATE,
                "state": "current",
                "source": SET,
                "source_table": "sys_update_set",
                "source_update_set": {"sys_id": SET, "name": "Synthetic release"},
                "sys_recorded_at": "2026-05-01 10:00:00",
                "sys_created_on": "2026-05-01 10:00:05",
                "object_updated_on": "2025-03-01 08:00:00",
            },
            {
                "sys_id": OLD,
                "state": "previous",
                "source": SET,
                # A source in another table is never linked to an update set.
                "source_table": "sys_upgrade",
                "source_update_set": None,
                "sys_recorded_at": "2026-01-01 00:00:00",
                "sys_created_on": "2026-01-01 00:00:01",
                "object_updated_on": "2025-03-01 08:00:00",
            },
        ]
    }
    assert result["pagination"] == {"offset": 0, "limit": 10}
    assert "warnings" not in result and "truncation" not in result
    assert "synthetic-source" not in json.dumps(result)
    params = versions.calls.last.request.url.params
    assert params["sysparm_query"] == HISTORY_QUERY.format(since="")
    assert params["sysparm_limit"] == "10"
    assert versions.call_count == sets.call_count == 1


async def test_history_applies_since_and_reports_the_next_page(
    settings: Settings,
) -> None:
    settings.date_filter_required_tables = "sys_update_version"
    blocked = await _call(settings, action="history", **TARGET)
    assert _error(blocked)["code"] == "QUERYSAFETYERROR"
    assert not http_mock.calls

    versions = _versions(_row(NEW, _payload(_record({}))), total=3)
    result = await _call(
        settings,
        action="history",
        **TARGET,
        limit=1,
        offset=1,
        since="2026-01-01 00:00:00",
    )
    params = versions.calls.last.request.url.params
    assert params["sysparm_query"] == HISTORY_QUERY.format(
        since="^sys_created_on>=2026-01-01 00:00:00"
    )
    assert params["sysparm_offset"] == "1"
    assert result["truncation"] == {
        "versions": {"reason": "page_limit", "next_offset": 2}
    }


@pytest.mark.parametrize("visible", [True, False])
async def test_history_without_source_table_links_only_a_visible_set(
    settings: Settings, visible: bool
) -> None:
    row = _row(NEW, _payload(_record({"sys_updated_on": "2026-01-01 00:00:00"})))
    row["source"] = SET
    del row["source_table"]
    _versions(row)
    found = [{"sys_id": SET, "name": "Synthetic release"}] if visible else []
    http_mock.get(f"{API}/sys_update_set").respond(json={"result": found})
    result = await _call(
        settings,
        omit=("sys_update_version", "source_table"),
        action="history",
        **TARGET,
    )
    (version,) = result["data"]["versions"]
    assert version["source_table"] is None
    assert version["source_update_set"] == (found[0] if visible else None)
    assert _warned(result, "source_update_set") is not visible


async def test_history_reports_unusable_rows_and_payloads(settings: Settings) -> None:
    wrong = _payload(_record({"sys_updated_on": "2026-01-01 00:00:00"}, sys_id=SET))
    _versions(
        _row(NEW, wrong, source="Synthetic source label"),
        _row(OLD, "", name=f"{TABLE}_{OTHER_RECORD}"),
    )
    result = await _call(settings, action="history", **TARGET)
    (version,) = result["data"]["versions"]
    assert version["sys_id"] == NEW
    assert version["object_updated_on"] is None
    assert version["source"] == "Synthetic source label"
    assert version["source_update_set"] is None
    assert _warned(result, "matching name")
    assert _warned(result, "object_updated_on")
    assert _warned(result, "source_update_set")


async def test_empty_history_is_not_reported_as_absence(settings: Settings) -> None:
    _versions()
    result = await _call(settings, action="history", **TARGET)
    assert result["data"] == {"versions": []}
    assert _warned(result, "not evidence")


# -- diff --------------------------------------------------------------------


async def test_diff_finds_one_removed_method_in_cdata_script(
    settings: Settings,
) -> None:
    versions = _pair(
        {"script": SCRIPT_OLD, "sys_updated_on": "2025-01-01 00:00:00"},
        {"script": SCRIPT_NEW, "sys_updated_on": "2025-02-01 00:00:00"},
    )
    result = await _call(settings, **DIFF, field="script")
    data = result["data"]
    assert data["version_a"] == {
        "sys_id": OLD,
        "operation": "INSERT_OR_UPDATE",
        "sys_recorded_at": "2026-01-01 00:00:00",
        "object_updated_on": "2025-01-01 00:00:00",
    }
    assert data["fields"] == {
        "added": [],
        "removed": [],
        "changed": ["script", "sys_updated_on"],
    }
    assert data["unverified"] == []
    field_diff = data["field_diff"]
    assert field_diff["status"] == "changed"
    assert field_diff["format"] == "unified_diff"
    assert field_diff["truncated"] is False
    assert field_diff["methods_added"] == []
    assert field_diff["methods_removed"] == ["retired"]
    lines = field_diff["diff"].splitlines()
    assert lines[:2] == ["--- a/script", "+++ b/script"]
    assert [line for line in lines[2:] if line[0] in "+-"] == [
        "-    retired: function(a) {",
        "-        return a;",
        "-    },",
    ]
    assert "pagination" not in result
    assert _warned(result, "heuristic")
    assert versions.call_count == 1
    query = versions.calls.last.request.url.params["sysparm_query"]
    assert query == f"sys_idIN{OLD},{NEW}^ORDERBYsys_id"


async def test_diff_without_field_returns_names_only(settings: Settings) -> None:
    _pair(
        {"script": "synthetic-old", "description": "", "name": "Same"},
        {"script": "synthetic-new", "client_script": "", "name": "Same"},
    )
    result = await _call(settings, **DIFF)
    data = result["data"]
    # An empty value on one side is still an added or removed field.
    assert data["fields"] == {
        "added": ["client_script"],
        "removed": ["description"],
        "changed": ["script"],
    }
    assert "field_diff" not in data
    assert "synthetic-" not in json.dumps(result)
    assert "warnings" not in result


@pytest.mark.parametrize(
    "old,new,expected",
    [
        (None, "", {"status": "added", "diff": ""}),
        ("x\n", None, {"status": "removed"}),
        ("same", "same", {"status": "unchanged", "diff": ""}),
        (None, None, {"status": "absent"}),
    ],
)
async def test_diff_distinguishes_missing_from_empty_field(
    settings: Settings, old: str | None, new: str | None, expected: dict[str, str]
) -> None:
    sides = [{} if value is None else {"script": value} for value in (old, new)]
    _pair(*sides)
    result = await _call(settings, **DIFF, field="script")
    field_diff = result["data"]["field_diff"]
    assert expected.items() <= field_diff.items()
    if new is None and old is not None:
        assert field_diff["diff"].startswith("--- a/script\n+++ /dev/null\n")


@pytest.mark.parametrize("field", ["api_token_script", "conditions_xml"])
async def test_diff_masks_sensitive_and_reports_structured_fields(
    settings: Settings, field: str
) -> None:
    private = "synthetic-private"
    nested = "<conditions_xml><item>x</item></conditions_xml>"
    old = _record({"api_token_script": f"{private}-1"}, extra=nested)
    new = _record({"api_token_script": f"{private}-2"})
    _versions(_row(OLD, _payload(old)), _row(NEW, _payload(new)))
    result = await _call(settings, **DIFF, field=field)
    data = result["data"]
    assert data["fields"] == {"added": [], "removed": [], "changed": []}
    assert data["unverified"] == ["api_token_script", "conditions_xml"]
    assert data["field_diff"] == {"status": "unverified"}
    assert _warned(result, "unverified")
    assert private not in json.dumps(result)


async def test_diff_of_a_plain_field_gives_status_without_text(
    settings: Settings,
) -> None:
    _pair({"description": "synthetic-old"}, {"description": "synthetic-new"})
    result = await _call(settings, **DIFF, field="description")
    assert result["data"]["field_diff"] == {"status": "changed"}
    assert _warned(result, "script field")
    assert "synthetic-" not in json.dumps(result)


async def test_diff_marks_deletion_and_related_records(settings: Settings) -> None:
    related = _record({"name": "x"}, table="sys_es_latest_script", sys_id=SET)
    _versions(
        _row(OLD, _payload(_record({"script": "x"}), related)),
        _row(NEW, _payload(_record({"script": "x"}, operation="DELETE"))),
    )
    result = await _call(settings, **DIFF)
    assert result["data"]["version_b"]["operation"] == "DELETE"
    assert result["data"]["fields"]["changed"] == []
    assert _warned(result, "DELETE")
    assert _warned(result, "related records")


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param("", id="missing"),
        pytest.param(_payload(_record({}))[:-20], id="incomplete"),
        pytest.param(_payload(_record({}), _record({})), id="two-records"),
        pytest.param(_payload(_record({}, sys_id=OTHER_RECORD)), id="other-record"),
        pytest.param(_payload(_record({}, table="sp_widget")), id="other-table"),
        pytest.param(_payload(_record({}, operation="UNKNOWN")), id="operation"),
        pytest.param(
            _payload(_record({}).replace(' action="INSERT_OR_UPDATE"', "")),
            id="undeclared-operation",
        ),
        pytest.param(
            f'<!DOCTYPE x [<!ENTITY e "v">]><record_update>{_record({})}</record_update>',
            id="dtd",
        ),
    ],
)
async def test_diff_rejects_unusable_xml(settings: Settings, payload: str) -> None:
    _versions(_row(OLD, _payload(_record({}))), _row(NEW, payload))
    error = _error(await _call(settings, **DIFF, field="script"))
    assert error["code"] == "VERSION_UNREADABLE"
    assert error["outcome"] == {"version_ids": [NEW]}


async def test_diff_rejects_versions_of_another_record(settings: Settings) -> None:
    payload = _payload(_record({}, sys_id=OTHER_RECORD))
    _versions(
        _row(OLD, _payload(_record({}))),
        _row(NEW, payload, name=f"{TABLE}_{OTHER_RECORD}"),
    )
    error = _error(await _call(settings, **DIFF))
    assert error["code"] == "VERSION_OBJECT_MISMATCH"
    assert error["outcome"] == {"version_ids": [NEW]}


async def test_diff_names_a_version_that_is_not_visible(settings: Settings) -> None:
    _versions(_row(OLD, _payload(_record({}))))
    error = _error(await _call(settings, **DIFF))
    assert error["code"] == "NOT_FOUND"
    assert error["outcome"] == {"unresolved_ids": [NEW]}


# -- validation --------------------------------------------------------------


@pytest.mark.parametrize(
    "arguments,omit",
    [
        ({**TARGET, "action": "history"}, ("sys_update_version", "sys_recorded_at")),
        ({**TARGET, "action": "history"}, ("sys_update_version", "name")),
        (DIFF, ("sys_update_version", "payload")),
        ({**DIFF, "field": "script"}, (TABLE, "script")),
    ],
)
async def test_unconfirmed_columns_stop_before_any_data_request(
    settings: Settings, arguments: dict[str, Any], omit: tuple[str, str]
) -> None:
    error = _error(await _call(settings, omit=omit, **arguments))
    assert error["code"] == "SCHEMA_UNVERIFIED"
    assert not http_mock.calls


@pytest.mark.parametrize(
    "arguments,missing",
    [
        ({**TARGET, "action": "history", "field": "script"}, None),
        ({**TARGET, "action": "history", "version_a": OLD}, None),
        ({**TARGET, "action": "history", "limit": 100_000}, None),
        ({**TARGET, "action": "history", "since": "yesterday"}, None),
        ({**TARGET, "action": "history", "table": "sys_script.name"}, None),
        ({**TARGET, "action": "history", "sys_id": "x"}, None),
        ({**TARGET, "action": "diff"}, ["version_a", "version_b"]),
        ({**TARGET, "action": "diff", "version_a": OLD}, ["version_b"]),
        ({**DIFF, "version_b": OLD}, None),
        ({**DIFF, "version_b": "x"}, None),
        ({**DIFF, "field": "parent.script"}, None),
        ({**DIFF, "limit": 5}, None),
    ],
)
async def test_invalid_combinations_make_no_request(
    settings: Settings, arguments: dict[str, Any], missing: list[str] | None
) -> None:
    error = _error(await _call(settings, **arguments))
    assert error["code"] == "INVALID_REQUEST"
    assert error.get("missing_arguments") == missing
    assert not http_mock.calls


async def test_denied_table_makes_no_request(settings: Settings) -> None:
    result = await _call(
        settings, action="history", table="sys_user_token", sys_id=RECORD
    )
    assert _error(result)["code"] == "POLICYERROR"
    assert not http_mock.calls


def test_method_candidates_accept_declarations_not_calls() -> None:
    script = """
initialize: function() {},
'quoted': function inner() {},
later: async function(a) {},
function helper(a) {}
async function loader() {}
  shorthand(a, b) {
  static build() {
  multiline(
      a
  ) {
callOnly(a);
each(items, function(item) {
if (a) {
for (var i in b) {
while (a) {
switch (a) {
// commented: function() {}
value: compute(function() {}),
"""
    assert method_candidates(script) == {
        "initialize",
        "quoted",
        "later",
        "helper",
        "loader",
        "shorthand",
        "build",
        "multiline",
    }
