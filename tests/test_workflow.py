"""Offline Table API scenarios for the registered classic workflow tool.

A small in-memory Table API evaluates the encoded queries the tool sends, so the
tests pin observable results rather than one particular query layout.
"""

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from mcp.server import MCPServer

from servicenow_mcp.auth import OAuthPKCEProvider
from servicenow_mcp.mcp.tools.workflow import register_tools
from servicenow_mcp.platform.metadata._dictionary import (
    DictionaryField,
    DictionaryRegistry,
)
from tests._mock_transport import http_mock
from tests.helpers import decode_response, get_tool_functions

if TYPE_CHECKING:
    from servicenow_mcp.config import Settings

API = "https://test.service-now.com/api/now/table"


def _id(tag: int) -> str:
    return f"{tag:032x}"


WF, WF_OTHER = _id(0xA1), _id(0xA2)
V_OLD, V_PUB, V_NEW, V_X = _id(0xB1), _id(0xB2), _id(0xB3), _id(0xB4)
P1, P2, N1, O1, O2, O3 = (_id(tag) for tag in range(0xC1, 0xC7))
T_P, T_O1, T_O2, T_O3 = (_id(tag) for tag in range(0xD1, 0xD5))
C_P, C_O, C_HIDDEN = _id(0xE1), _id(0xE2), _id(0xE3)
VD_SCRIPT, VD_TEXT, VD_SECRET = _id(0xF1), _id(0xF2), _id(0xF3)
CAT, CAT_OTHER = _id(0x201), _id(0x202)
RITM, CTX = _id(0x301), _id(0x401)
H1, H2, H3 = _id(0x501), _id(0x502), _id(0x503)
NUMBER = "RITM0010001"
WF_NAME = "Synthetic request flow"
SCRIPT_PUB = "var helper = new SyntheticPublishedUtil(); // synthetic-published-script"
SCRIPT_NEW = "new SyntheticNewUtil(); // synthetic-unpublished-script"
SCRIPT_OLD = "new SyntheticOldUtil(); // synthetic-old-script"
SCRIPT_MARKERS = ("synthetic-published-script", "synthetic-unpublished-script")
CONDITION_TEXT = "synthetic-plain-value"
SECRET_TEXT = "synthetic-secret-value new SyntheticSecretUtil();"
SINCE = "2026-01-01 00:00:00"
KIB = 1024

# Table -> field -> dictionary internal type. Reference targets are in REFS.
COLUMNS: dict[str, dict[str, str]] = {
    "wf_workflow": {"sys_id": "GUID", "name": "string"},
    "wf_workflow_version": {
        "sys_id": "GUID",
        "name": "string",
        "workflow": "reference",
        "published": "boolean",
        "active": "boolean",
        "sys_updated_on": "glide_date_time",
    },
    "wf_activity": {
        "sys_id": "GUID",
        "name": "string",
        "workflow_version": "reference",
    },
    "wf_transition": {
        "sys_id": "GUID",
        "from": "reference",
        "to": "reference",
        "condition": "reference",
    },
    "wf_condition": {"sys_id": "GUID", "name": "string", "activity": "reference"},
    "sys_variable_value": {
        "sys_id": "GUID",
        "document": "string",
        "document_key": "document_id",
        "variable": "reference",
        "value": "string",
    },
    "var_dictionary": {
        "sys_id": "GUID",
        "name": "string",
        "element": "string",
        "internal_type": "reference",
    },
    "sc_cat_item": {"sys_id": "GUID", "name": "string", "workflow": "reference"},
    "sc_req_item": {"sys_id": "GUID", "number": "string", "cat_item": "reference"},
    "wf_context": {
        "sys_id": "GUID",
        "name": "string",
        "table": "table_name",
        "id": "document_id",
        "workflow": "reference",
        "workflow_version": "reference",
        "state": "string",
        "started": "glide_date_time",
        "ended": "glide_date_time",
        "sys_created_on": "glide_date_time",
    },
    "wf_history": {
        "sys_id": "GUID",
        "context": "reference",
        "activity": "reference",
        "state": "string",
        "sys_created_on": "glide_date_time",
    },
}
REFS: dict[str, dict[str, str]] = {
    "wf_workflow_version": {"workflow": "wf_workflow"},
    "wf_activity": {"workflow_version": "wf_workflow_version"},
    "wf_transition": {
        "from": "wf_activity",
        "to": "wf_activity",
        "condition": "wf_condition",
    },
    "wf_condition": {"activity": "wf_activity"},
    "sys_variable_value": {"variable": "var_dictionary"},
    "var_dictionary": {"internal_type": "sys_glide_object"},
    "sys_dictionary": {"internal_type": "sys_glide_object"},
    "sc_cat_item": {"workflow": "wf_workflow"},
    "sc_req_item": {"cat_item": "sc_cat_item"},
    "wf_context": {
        "workflow": "wf_workflow",
        "workflow_version": "wf_workflow_version",
    },
    "wf_history": {"context": "wf_context", "activity": "wf_activity"},
}
_CONDITION = re.compile(
    r"^(?P<field>[a-z0-9_.]+?)"
    r"(?P<op>ISNOTEMPTY|ISEMPTY|NOT IN|IN|STARTSWITH|>=|<=|!=|=|>|<)(?P<value>.*)$",
    re.DOTALL,
)


@dataclass
class FakeTable:
    """Visible rows answer queries; hidden rows count in X-Total-Count only."""

    tables: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    fail: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def add(self, table: str, /, **row: Any) -> dict[str, Any]:
        self.tables.setdefault(table, []).append(row)
        return row

    def _find(self, table: str, sys_id: str) -> dict[str, Any] | None:
        rows = self.tables.get(table, [])
        if table == "sys_dictionary":
            rows = [*rows, *self.tables.get("var_dictionary", [])]
        return next((row for row in rows if row.get("sys_id") == sys_id), None)

    def _raw(self, table: str, row: dict[str, Any], path: str, *, acl: bool) -> Any:
        head, _, rest = path.partition(".")
        value = row.get(head, "")
        if not rest:
            return value
        target = REFS.get(table, {}).get(head)
        if target == "sys_glide_object":
            return ""
        linked = self._find(target, value) if target and value else None
        if linked is None or (acl and linked.get("_hidden")):
            return ""
        return self._raw(target or "", linked, rest, acl=acl)

    def _present(self, table: str, row: dict[str, Any], path: str, links: bool) -> Any:
        value = self._raw(table, row, path, acl=True)
        if isinstance(value, bool):
            return str(value).lower()
        target = REFS.get(table, {}).get(path)
        if target and value and links:
            return {"link": f"{API}/{target}/{value}", "value": value}
        return value

    def _matches(self, table: str, row: dict[str, Any], term: str) -> bool:
        match = _CONDITION.match(term)
        if match is None:
            self.errors.append(f"{table}: unsupported condition {term!r}")
            return False
        path, op, expected = match["field"], match["op"], match["value"]
        actual = self._raw(table, row, path, acl=False)
        actual = str(actual).lower() if isinstance(actual, bool) else str(actual)
        if expected.startswith("javascript:"):
            self.errors.append(f"{table}: script value in query")
            return False
        match op:
            case "=":
                return actual.lower() == expected.lower()
            case "!=":
                return actual.lower() != expected.lower()
            case "IN":
                return actual in expected.split(",")
            case "NOT IN":
                return actual not in expected.split(",")
            case "ISEMPTY":
                return not actual
            case "ISNOTEMPTY":
                return bool(actual)
            case "STARTSWITH":
                return actual.lower().startswith(expected.lower())
            case ">=":
                return actual >= expected
            case "<=":
                return actual <= expected
            case ">":
                return actual > expected
            case _:
                return actual < expected

    def _select(self, table: str, query: str) -> list[dict[str, Any]]:
        rows = list(self.tables.get(table, []))
        orders: list[tuple[str, bool]] = []
        groups: list[list[list[str]]] = [[]]
        for term in filter(None, query.split("^")):
            if term == "NQ":
                groups.append([])
            elif term.startswith("ORDERBYDESC"):
                orders.append((term.removeprefix("ORDERBYDESC"), True))
            elif term.startswith("ORDERBY"):
                orders.append((term.removeprefix("ORDERBY"), False))
            elif term.startswith("OR") and groups[-1]:
                groups[-1][-1].append(term.removeprefix("OR"))
            else:
                groups[-1].append([term])
        rows = [
            row
            for row in rows
            if any(
                all(
                    any(self._matches(table, row, term) for term in alternatives)
                    for alternatives in group
                )
                for group in groups
            )
        ]
        for path, descending in reversed(orders):
            rows.sort(
                key=lambda row, path=path: str(self._raw(table, row, path, acl=False)),
                reverse=descending,
            )
        return rows

    def _row(
        self, table: str, row: dict[str, Any], fields: list[str] | None, links: bool
    ) -> dict[str, Any]:
        names = fields or [name for name in row if not name.startswith("_")]
        return {name: self._present(table, row, name, links) for name in names}

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        if request.method != "GET":
            self.errors.append(f"{request.method} {request.url.path}")
            return httpx2.Response(405, request=request)
        parts = request.url.path.removeprefix("/api/now/table/").split("/")
        table = parts[0]
        if table in self.fail:
            return httpx2.Response(
                self.fail[table],
                json={"error": {"message": "synthetic failure"}},
                request=request,
            )
        params = request.url.params
        fields = (
            params["sysparm_fields"].split(",") if "sysparm_fields" in params else None
        )
        links = params.get("sysparm_exclude_reference_link", "false") != "true"
        if len(parts) == 2:
            row = self._find(table, parts[1])
            if row is None or row.get("_hidden"):
                return httpx2.Response(
                    404,
                    json={"error": {"message": "No Record found"}},
                    request=request,
                )
            return httpx2.Response(
                200,
                json={"result": self._row(table, row, fields, links)},
                request=request,
            )
        matched = self._select(table, params.get("sysparm_query", ""))
        offset = int(params.get("sysparm_offset", "0"))
        limit = int(params.get("sysparm_limit", str(len(matched) or 1)))
        page = [
            self._row(table, row, fields, links)
            for row in matched[offset : offset + limit]
            if not row.get("_hidden")
        ]
        return httpx2.Response(
            200,
            json={"result": page},
            headers={"X-Total-Count": str(len(matched))},
            request=request,
        )

    def calls(self, table: str) -> list[httpx2.Request]:
        prefix = f"/api/now/table/{table}"
        return [
            call.request
            for call in http_mock.calls
            if call.request.url.path == prefix
            or call.request.url.path.startswith(f"{prefix}/")
        ]


def _variable(sys_id: str, element: str, internal_type: str) -> dict[str, Any]:
    return {
        "sys_id": sys_id,
        "name": "var__m_synthetic_activity",
        "element": element,
        "internal_type": internal_type,
    }


def _world() -> FakeTable:
    """Three versions of one workflow and a RITM whose context ran the oldest one."""
    fake = FakeTable()
    fake.add("wf_workflow", sys_id=WF, name=WF_NAME)
    fake.add("wf_workflow", sys_id=WF_OTHER, name="Synthetic other flow")
    for sys_id, published, active, updated in (
        (V_OLD, False, False, "2025-01-01 00:00:00"),
        (V_PUB, True, True, "2025-06-01 00:00:00"),
        (V_NEW, False, True, "2026-06-01 00:00:00"),
    ):
        fake.add(
            "wf_workflow_version",
            sys_id=sys_id,
            name=WF_NAME,
            workflow=WF,
            published=published,
            active=active,
            sys_updated_on=updated,
        )
    fake.add(
        "wf_workflow_version",
        sys_id=V_X,
        name="Synthetic other flow",
        workflow=WF_OTHER,
        published=True,
        active=True,
        sys_updated_on="2025-01-01 00:00:00",
    )
    for sys_id, name, version in (
        (P2, "Run script", V_PUB),
        (P1, "Begin", V_PUB),
        (N1, "Begin", V_NEW),
        (O1, "Begin", V_OLD),
        (O2, "Approval", V_OLD),
        (O3, "End", V_OLD),
    ):
        fake.add("wf_activity", sys_id=sys_id, name=name, workflow_version=version)
    fake.add("wf_condition", sys_id=C_P, name="Always", activity=P1)
    fake.add("wf_condition", sys_id=C_O, name="Always", activity=O1)
    fake.add(
        "wf_condition", sys_id=C_HIDDEN, name="Approved", activity=O2, _hidden=True
    )
    for sys_id, source, target, condition in (
        (T_P, P1, P2, C_P),
        (T_O1, O1, O2, C_O),
        (T_O2, O2, O3, C_HIDDEN),
        (T_O3, O1, O3, ""),
    ):
        fake.add(
            "wf_transition",
            sys_id=sys_id,
            to=target,
            condition=condition,
            **{"from": source},
        )
    fake.add("var_dictionary", **_variable(VD_SCRIPT, "script", "script"))
    fake.add("var_dictionary", **_variable(VD_TEXT, "message", "string"))
    for number, (activity, variable, value) in enumerate(
        (
            (P2, VD_SCRIPT, SCRIPT_PUB),
            (P1, VD_TEXT, CONDITION_TEXT),
            (N1, VD_SCRIPT, SCRIPT_NEW),
            (O2, VD_SCRIPT, SCRIPT_OLD),
        ),
        start=0x601,
    ):
        _value(fake, number, activity, variable, value)
    fake.add("sc_cat_item", sys_id=CAT, name="Synthetic laptop", workflow=WF)
    fake.add("sc_cat_item", sys_id=CAT_OTHER, name="Synthetic phone", workflow=WF_OTHER)
    fake.add("sc_req_item", sys_id=RITM, number=NUMBER, cat_item=CAT)
    fake.add(
        "wf_context",
        sys_id=CTX,
        name=WF_NAME,
        table="sc_req_item",
        id=RITM,
        workflow=WF,
        workflow_version=V_OLD,
        state="finished",
        started="2026-01-01 10:00:00",
        ended="2026-01-01 11:00:00",
        sys_created_on="2026-01-01 10:00:00",
    )
    # Inserted out of order; H2 and H3 share a timestamp and sort by sys_id.
    for sys_id, activity, at in (
        (H3, O3, "2026-01-01 10:05:00"),
        (H1, O1, "2026-01-01 10:00:00"),
        (H2, O2, "2026-01-01 10:05:00"),
    ):
        fake.add(
            "wf_history",
            sys_id=sys_id,
            context=CTX,
            activity=activity,
            state="finished",
            sys_created_on=at,
        )
    return fake


def _value(fake: FakeTable, tag: int, activity: str, variable: str, value: str) -> None:
    fake.add(
        "sys_variable_value",
        sys_id=_id(tag),
        document="wf_activity",
        document_key=activity,
        variable=variable,
        value=value,
    )


def _dictionary(
    settings: Settings,
    auth: OAuthPKCEProvider,
    fake: FakeTable,
    omit: set[tuple[str, str]],
) -> DictionaryRegistry:
    def fields(table: str) -> list[DictionaryField]:
        columns = dict(COLUMNS.get(table, {}))
        for row in fake.tables.get("var_dictionary", []):
            if row["name"] == table and not row.get("_hidden"):
                columns[row["element"]] = row["internal_type"]
        return [
            DictionaryField(
                name=name, internal_type=kind, attributes="", inherited_from=None
            )
            for name, kind in columns.items()
            if (table, name) not in omit
        ]

    async def named(table: str, names: list[str]) -> list[DictionaryField]:
        return [item for item in fields(table) if item.name in names]

    dictionary = DictionaryRegistry(settings, auth)
    dictionary.get_all_fields = AsyncMock(side_effect=fields)  # type: ignore[method-assign]
    dictionary.get_fields = AsyncMock(side_effect=named)  # type: ignore[method-assign]
    return dictionary


async def _call(
    settings: Settings,
    fake: FakeTable | None = None,
    *,
    omit: set[tuple[str, str]] | None = None,
    **arguments: Any,
) -> dict[str, Any]:
    fake = fake if fake is not None else _world()
    http_mock.get(re.compile(rf"^{re.escape(API)}/")).mock(side_effect=fake.handle)
    auth = OAuthPKCEProvider(settings)
    mcp = MCPServer("test")
    register_tools(
        mcp, settings, auth, dictionary=_dictionary(settings, auth, fake, omit or set())
    )
    raw = await get_tool_functions(mcp)["workflow"](**arguments)
    assert fake.errors == []
    assert all(call.request.method == "GET" for call in http_mock.calls)
    return decode_response(raw)


def _wire(result: dict[str, Any]) -> str:
    return json.dumps(result, sort_keys=True)


def _by_id(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {row["sys_id"]: row for row in rows}


def _scripts(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        script
        for activity in data["activities"]
        for script in activity.get("scripts", [])
    ]


def _warned(result: dict[str, Any], *words: str) -> bool:
    return any(
        all(word in warning for word in words) for warning in result.get("warnings", [])
    )


# -- 1. Selected version versus historical execution --------------------------


async def test_inspect_selects_published_version_not_latest(settings: Settings) -> None:
    fake = _world()
    result = await _call(
        settings, fake, action="inspect", name=WF_NAME, include_scripts=True
    )
    assert result["status"] == "success"
    data = result["data"]
    assert data["workflow"] == {"sys_id": WF, "name": WF_NAME}
    assert data["versions"] == [
        {"sys_id": V_OLD, "published": False, "active": False, "selected": False},
        {"sys_id": V_PUB, "published": True, "active": True, "selected": True},
        {"sys_id": V_NEW, "published": False, "active": True, "selected": False},
    ]
    assert data["selected_version"] == {
        "sys_id": V_PUB,
        "published": True,
        "active": True,
    }
    activities = _by_id(data["activities"])
    assert set(activities) == {P1, P2}
    assert activities[P1]["name"] == "Begin"
    assert activities[P1]["variables"] == ["message"]
    assert activities[P2]["variables"] == ["script"]
    assert activities[P2]["scripts"] == [
        {"variable": "script", "text": SCRIPT_PUB, "truncated": False}
    ]
    assert data["transitions"] == [
        {
            "sys_id": T_P,
            "from": P1,
            "to": P2,
            "condition": {"sys_id": C_P, "name": "Always"},
        }
    ]
    assert data["catalog_items"] == [{"sys_id": CAT, "name": "Synthetic laptop"}]
    wire = _wire(result)
    assert "synthetic-unpublished-script" not in wire
    assert "synthetic-old-script" not in wire
    # A string-typed variable is never returned as script text.
    assert CONDITION_TEXT not in wire
    assert not fake.calls("wf_context") and not fake.calls("wf_history")


async def test_inspect_by_sys_id_and_explicit_unpublished_version(
    settings: Settings,
) -> None:
    result = await _call(
        settings, action="inspect", sys_id=WF, version=V_NEW, include_scripts=True
    )
    data = result["data"]
    assert data["selected_version"] == {
        "sys_id": V_NEW,
        "published": False,
        "active": True,
    }
    assert [row["sys_id"] for row in data["versions"] if row["selected"]] == [V_NEW]
    assert [row["sys_id"] for row in data["activities"]] == [N1]
    assert _scripts(data) == [
        {"variable": "script", "text": SCRIPT_NEW, "truncated": False}
    ]
    assert data["transitions"] == []
    assert "draft" not in _wire(data).lower()


@pytest.mark.parametrize("record", [NUMBER, NUMBER.lower(), RITM])
async def test_trace_reports_the_version_the_context_actually_ran(
    settings: Settings, record: str
) -> None:
    fake = _world()
    result = await _call(settings, fake, action="trace", record=record)
    assert result["status"] == "success"
    data = result["data"]
    assert data["record"] == {"sys_id": RITM, "number": NUMBER}
    (context,) = data["contexts"]
    assert context["sys_id"] == CTX
    assert context["state"] == "finished"
    assert context["workflow_version"] == V_OLD
    assert context.get("workflow", WF) == WF
    assert (context["started"], context["ended"]) == (
        "2026-01-01 10:00:00",
        "2026-01-01 11:00:00",
    )
    transitions = sorted(
        (
            {key: row[key] for key in ("from", "to", "condition")}
            for row in context["possible_transitions"]
        ),
        key=lambda row: (row["from"], row["to"]),
    )
    assert transitions == [
        {"from": O1, "to": O2, "condition": {"sys_id": C_O, "name": "Always"}},
        {"from": O1, "to": O3, "condition": None},
        {"from": O2, "to": O3, "condition": None},
    ]
    assert data["history_available"] is True
    assert data["history"] == [
        {
            "context": CTX,
            "activity": O1,
            "activity_name": "Begin",
            "state": "finished",
            "at": "2026-01-01 10:00:00",
        },
        {
            "context": CTX,
            "activity": O2,
            "activity_name": "Approval",
            "state": "finished",
            "at": "2026-01-01 10:05:00",
        },
        {
            "context": CTX,
            "activity": O3,
            "activity_name": "End",
            "state": "finished",
            "at": "2026-01-01 10:05:00",
        },
    ]
    wire = _wire(result)
    assert V_PUB not in wire
    assert not any(
        marker in wire for marker in (*SCRIPT_MARKERS, "synthetic-old-script")
    )
    assert not fake.calls("sc_cat_item")


# -- 2. Branches, visibility and identity ------------------------------------


async def test_hidden_or_missing_condition_is_null_in_inspect(
    settings: Settings,
) -> None:
    result = await _call(settings, action="inspect", sys_id=WF, version=V_OLD)
    transitions = _by_id(result["data"]["transitions"])
    assert transitions[T_O1]["condition"] == {"sys_id": C_O, "name": "Always"}
    assert transitions[T_O2]["condition"] is None
    assert transitions[T_O3]["condition"] is None
    assert (transitions[T_O2]["from"], transitions[T_O2]["to"]) == (O2, O3)
    assert "Approved" not in _wire(result)


async def test_hidden_history_is_reported_not_treated_as_absent(
    settings: Settings,
) -> None:
    fake = _world()
    next(row for row in fake.tables["wf_history"] if row["sys_id"] == H2)["_hidden"] = (
        True
    )
    result = await _call(settings, fake, action="trace", record=NUMBER)
    assert result["status"] == "success"
    assert [row["activity"] for row in result["data"]["history"]] == [O1, O3]
    assert "history" in result["truncation"]
    assert _warned(result, "history")


async def test_unreadable_transitions_are_omitted_with_a_warning(
    settings: Settings,
) -> None:
    fake = _world()
    fake.fail["wf_transition"] = 403
    result = await _call(settings, fake, action="trace", record=NUMBER)
    assert result["status"] == "success"
    (context,) = result["data"]["contexts"]
    assert context["workflow_version"] == V_OLD
    assert "possible_transitions" not in context
    assert _warned(result, "transition")
    assert len(result["data"]["history"]) == 3


async def test_duplicate_workflow_name_returns_candidates(settings: Settings) -> None:
    fake = _world()
    twin = _id(0xA3)
    fake.add("wf_workflow", sys_id=twin, name=WF_NAME)
    result = await _call(settings, fake, action="inspect", name=WF_NAME)
    error = result["error"]
    assert error["code"] == "AMBIGUOUS_MATCH"
    assert "sys_id" in error["message"]
    assert sorted(error["outcome"]["candidates"], key=lambda row: row["sys_id"]) == [
        {"sys_id": WF, "name": WF_NAME},
        {"sys_id": twin, "name": WF_NAME},
    ]
    assert result["data"] is None
    assert not fake.calls("wf_workflow_version")


async def test_ambiguous_candidates_are_bounded(settings: Settings) -> None:
    fake = _world()
    for tag in range(0x1000, 0x1019):
        fake.add("wf_workflow", sys_id=_id(tag), name=WF_NAME)
    result = await _call(settings, fake, action="inspect", name=WF_NAME)
    assert result["error"]["code"] == "AMBIGUOUS_MATCH"
    candidates = result["error"]["outcome"]["candidates"]
    assert 2 <= len(candidates) <= 20
    assert len({row["sys_id"] for row in candidates}) == len(candidates)


async def test_no_published_version_lists_versions(settings: Settings) -> None:
    fake = _world()
    for row in fake.tables["wf_workflow_version"]:
        if row["sys_id"] == V_PUB:
            row["published"] = False
    result = await _call(settings, fake, action="inspect", sys_id=WF)
    error = result["error"]
    assert error["code"] == "NO_PUBLISHED_VERSION"
    assert "version" in error["message"]
    versions = sorted(error["outcome"]["versions"], key=lambda row: row["sys_id"])
    assert [row["sys_id"] for row in versions] == [V_OLD, V_PUB, V_NEW]
    assert all(row["published"] is False for row in versions)
    assert [row["active"] for row in versions] == [False, True, True]
    assert not fake.calls("wf_activity")


async def test_several_published_versions_are_ambiguous(settings: Settings) -> None:
    fake = _world()
    for row in fake.tables["wf_workflow_version"]:
        if row["sys_id"] == V_NEW:
            row["published"] = True
    result = await _call(settings, fake, action="inspect", sys_id=WF)
    error = result["error"]
    assert error["code"] == "AMBIGUOUS_MATCH"
    outcome = _wire(error["outcome"])
    assert V_PUB in outcome and V_NEW in outcome
    assert not fake.calls("wf_activity")


async def test_version_of_another_workflow_is_rejected(settings: Settings) -> None:
    fake = _world()
    result = await _call(settings, fake, action="inspect", sys_id=WF, version=V_X)
    assert result["error"]["code"] == "INVALID_REQUEST"
    assert not fake.calls("wf_activity")


@pytest.mark.parametrize(
    "arguments,message",
    [
        (
            {"action": "inspect", "name": "Synthetic missing flow"},
            "No visible workflow matches the name.",
        ),
        ({"action": "trace", "record": "RITM0019999"}, "No visible record matches."),
    ],
)
async def test_absent_root_is_an_error(
    settings: Settings, arguments: dict[str, Any], message: str
) -> None:
    result = await _call(settings, **arguments)
    assert result["error"] == {"code": "INVALID_REQUEST", "message": message}
    assert result["data"] is None


async def test_duplicate_record_number_is_ambiguous(settings: Settings) -> None:
    fake = _world()
    twin = _id(0x302)
    fake.add("sc_req_item", sys_id=twin, number=NUMBER, cat_item=CAT)
    result = await _call(settings, fake, action="trace", record=NUMBER)
    assert result["error"]["code"] == "AMBIGUOUS_MATCH"
    assert {row["sys_id"] for row in result["error"]["outcome"]["candidates"]} == {
        RITM,
        twin,
    }
    assert not fake.calls("wf_context")


# -- 3. Script text, masking and bounds --------------------------------------


@pytest.mark.parametrize("include_scripts", [None, False])
async def test_default_output_has_no_script_text(
    settings: Settings, include_scripts: bool | None
) -> None:
    arguments: dict[str, Any] = (
        {} if include_scripts is None else {"include_scripts": include_scripts}
    )
    result = await _call(settings, action="inspect", sys_id=WF, **arguments)
    data = result["data"]
    assert all("scripts" not in activity for activity in data["activities"])
    assert isinstance(data["script_references"], list)
    wire = _wire(result)
    assert not any(marker in wire for marker in (*SCRIPT_MARKERS, CONDITION_TEXT))


@pytest.mark.parametrize("case", ["blank_type", "hidden_definition"])
async def test_unconfirmed_script_type_returns_no_text(
    settings: Settings, case: str
) -> None:
    fake = _world()
    definition = next(
        row for row in fake.tables["var_dictionary"] if row["sys_id"] == VD_SCRIPT
    )
    if case == "blank_type":
        definition["internal_type"] = ""
    else:
        definition["_hidden"] = True
    result = await _call(
        settings, fake, action="inspect", sys_id=WF, include_scripts=True
    )
    assert result["status"] == "success"
    data = result["data"]
    assert _scripts(data) == []
    assert data["script_references"] == []
    assert _warned(result, "activities")
    wire = _wire(result)
    assert "synthetic-published-script" not in wire
    assert "SyntheticPublishedUtil" not in wire


async def test_sensitive_variable_name_is_masked(settings: Settings) -> None:
    fake = _world()
    fake.add("var_dictionary", **_variable(VD_SECRET, "api_token_script", "script"))
    _value(fake, 0x6FF, P2, VD_SECRET, SECRET_TEXT)
    result = await _call(
        settings, fake, action="inspect", sys_id=WF, include_scripts=True
    )
    activity = _by_id(result["data"]["activities"])[P2]
    assert set(activity["variables"]) == {"script", "api_token_script"}
    wire = _wire(result)
    assert "synthetic-secret-value" not in wire
    assert "SyntheticSecretUtil" not in wire
    assert {"variable": "script", "text": SCRIPT_PUB, "truncated": False} in activity[
        "scripts"
    ]


async def test_script_references_are_candidates_with_one_warning(
    settings: Settings,
) -> None:
    result = await _call(settings, action="inspect", sys_id=WF, include_scripts=True)
    assert result["data"]["script_references"] == [
        {"activity": P2, "variable": "script", "class": "SyntheticPublishedUtil"}
    ]
    assert sum("script_references" in warning for warning in result["warnings"]) == 1


async def test_single_script_is_cut_at_32_kib(settings: Settings) -> None:
    fake = _world()
    big = "new SyntheticBigUtil();" + "x" * (40 * KIB)
    next(
        row for row in fake.tables["sys_variable_value"] if row["value"] == SCRIPT_PUB
    )["value"] = big
    result = await _call(
        settings, fake, action="inspect", sys_id=WF, include_scripts=True
    )
    (script,) = _scripts(result["data"])
    assert script["truncated"] is True
    assert 0 < len(script["text"].encode()) <= 32 * KIB
    assert big.startswith(script["text"])


async def test_total_script_text_is_cut_at_128_kib(settings: Settings) -> None:
    fake = _world()
    for index in range(5):
        variable = _id(0x700 + index)
        fake.add(
            "var_dictionary", **_variable(variable, f"script_{index}", "script_plain")
        )
        _value(
            fake, 0x710 + index, P2, variable, f"// part {index}\n" + "y" * (30 * KIB)
        )
    result = await _call(
        settings, fake, action="inspect", sys_id=WF, include_scripts=True
    )
    assert result["status"] == "success"
    scripts = _scripts(result["data"])
    assert sum(len(script["text"].encode()) for script in scripts) <= 128 * KIB
    assert len(scripts) < 6 or any(script["truncated"] for script in scripts)
    assert result["truncation"]
    assert result["warnings"]


# -- 4. Dictionary evidence ----------------------------------------------------


@pytest.mark.parametrize("column", ["context", "activity", "state", "sys_created_on"])
async def test_unverified_history_columns_degrade_to_contexts_only(
    settings: Settings, column: str
) -> None:
    fake = _world()
    result = await _call(
        settings, fake, omit={("wf_history", column)}, action="trace", record=NUMBER
    )
    assert result["status"] == "success"
    data = result["data"]
    assert data["history"] == []
    assert data["history_available"] is False
    assert data["contexts"][0]["workflow_version"] == V_OLD
    assert _warned(result, "history")
    assert not fake.calls("wf_history")


async def test_unverified_context_time_columns_are_omitted(settings: Settings) -> None:
    result = await _call(
        settings,
        omit={("wf_context", "started"), ("wf_context", "ended")},
        action="trace",
        record=NUMBER,
    )
    (context,) = result["data"]["contexts"]
    assert "started" not in context and "ended" not in context
    assert context["workflow_version"] == V_OLD


@pytest.mark.parametrize(
    "missing,section",
    [
        (("wf_activity", "workflow_version"), "wf_activity"),
        (("wf_workflow", "name"), "wf_workflow"),
    ],
)
async def test_unverified_core_column_stops_before_the_query(
    settings: Settings, missing: tuple[str, str], section: str
) -> None:
    fake = _world()
    result = await _call(settings, fake, omit={missing}, action="inspect", name=WF_NAME)
    assert result["error"]["code"] == "SCHEMA_UNVERIFIED"
    assert ".".join(missing) in result["error"]["message"]
    assert not fake.calls(section)


# -- 5. Arguments, policy, nulls and determinism -----------------------------


@pytest.mark.parametrize(
    "arguments,missing",
    [
        ({"action": "unknown", "name": WF_NAME}, None),
        ({"action": "inspect"}, {"name", "sys_id"}),
        ({"action": "inspect", "name": WF_NAME, "sys_id": WF}, None),
        ({"action": "inspect", "sys_id": "not-a-sys-id"}, None),
        ({"action": "inspect", "sys_id": WF.upper() + "0"}, None),
        ({"action": "inspect", "name": WF_NAME, "record": NUMBER}, None),
        ({"action": "inspect", "name": WF_NAME, "since": SINCE}, None),
        ({"action": "inspect", "name": WF_NAME, "version": "latest"}, None),
        ({"action": "inspect", "name": WF_NAME, "version": "draft"}, None),
        ({"action": "inspect", "name": WF_NAME, "version": V_PUB[:-1]}, None),
        ({"action": "trace"}, {"record"}),
        ({"action": "trace", "record": "INC0010001"}, None),
        ({"action": "trace", "record": "RITM001000"}, None),
        ({"action": "trace", "record": "g" * 32}, None),
        ({"action": "trace", "record": NUMBER, "name": WF_NAME}, None),
        ({"action": "trace", "record": NUMBER, "sys_id": WF}, None),
        ({"action": "trace", "record": NUMBER, "version": V_PUB}, None),
        ({"action": "trace", "record": NUMBER, "include_scripts": True}, None),
        ({"action": "trace", "record": NUMBER, "include_transitions": False}, None),
        ({"action": "trace", "record": NUMBER, "since": "2026-01-01"}, None),
        ({"action": "trace", "record": NUMBER, "since": "2026-02-30 00:00:00"}, None),
        ({"action": "trace", "record": NUMBER, "since": "2026-01-01T00:00:00Z"}, None),
        ({"action": "inspect", "name": WF_NAME, "limit": 0}, None),
        ({"action": "inspect", "name": WF_NAME, "limit": 101}, None),
        ({"action": "trace", "record": NUMBER, "limit": 101}, None),
        ({"action": "inspect", "name": WF_NAME, "offset": -1}, None),
    ],
)
async def test_invalid_arguments_stop_before_rest(
    settings: Settings, arguments: dict[str, Any], missing: set[str] | None
) -> None:
    assert settings.max_row_limit == 100
    result = await _call(settings, **arguments)
    assert result["status"] == "error"
    assert result["error"]["code"] == "INVALID_REQUEST"
    if missing is not None:
        reported = set(result["error"]["missing_arguments"])
        assert reported and reported <= missing
    assert not http_mock.calls


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "inspect", "name": WF_NAME},
        {"action": "trace", "record": NUMBER},
    ],
)
async def test_explicit_nulls_equal_defaults(
    settings: Settings, arguments: dict[str, Any]
) -> None:
    nulls = {
        key: None
        for key in (
            "name",
            "sys_id",
            "version",
            "include_scripts",
            "include_transitions",
            "record",
            "since",
            "limit",
            "offset",
        )
        if key not in arguments
    }
    default = await _call(settings, **arguments)
    assert default["status"] == "success"
    assert await _call(settings, **arguments, **nulls) == default


async def test_trace_accepts_explicit_default_inspect_options(
    settings: Settings,
) -> None:
    default = await _call(settings, action="trace", record=NUMBER)
    explicit = await _call(
        settings,
        action="trace",
        record=NUMBER,
        version="published",
        include_scripts=False,
        include_transitions=True,
        limit=100,
        offset=0,
    )
    assert explicit == default


async def test_date_policy_error_is_surfaced_without_since(settings: Settings) -> None:
    settings.date_filter_required_tables = "wf_context,wf_history"
    fake = _world()
    result = await _call(settings, fake, action="trace", record=NUMBER)
    assert result["status"] == "error"
    assert result["error"]["code"] == "QUERYSAFETYERROR"
    assert "date-bounded filter" in result["error"]["message"]
    assert not fake.calls("wf_context") and not fake.calls("wf_history")


async def test_since_bounds_context_and_history_queries(settings: Settings) -> None:
    settings.date_filter_required_tables = "wf_context,wf_history"
    fake = _world()
    result = await _call(settings, fake, action="trace", record=NUMBER, since=SINCE)
    assert result["status"] == "success"
    assert len(result["data"]["history"]) == 3
    for table in ("wf_context", "wf_history"):
        (request,) = fake.calls(table)
        assert f"sys_created_on>={SINCE}" in request.url.params["sysparm_query"]


async def test_sections_page_by_limit_and_offset(settings: Settings) -> None:
    first = await _call(settings, action="inspect", sys_id=WF, version=V_OLD, limit=1)
    second = await _call(
        settings, action="inspect", sys_id=WF, version=V_OLD, limit=1, offset=1
    )
    assert len(first["data"]["activities"]) == len(second["data"]["activities"]) == 1
    assert first["data"]["activities"] != second["data"]["activities"]
    assert first["truncation"]["activities"]["next_offset"] == 1
    assert second["truncation"]["activities"]["next_offset"] == 2
    assert {
        row["sys_id"]
        for row in first["data"]["activities"] + second["data"]["activities"]
    } <= {O1, O2, O3}
    trace = await _call(settings, action="trace", record=NUMBER, limit=2)
    assert [row["activity"] for row in trace["data"]["history"]] == [O1, O2]
    assert trace["truncation"]["history"]["next_offset"] == 2


async def test_trace_history_pages_keep_the_same_contexts(settings: Settings) -> None:
    first = await _call(settings, action="trace", record=NUMBER, limit=2)
    second = await _call(settings, action="trace", record=NUMBER, limit=2, offset=2)
    assert [row["activity"] for row in second["data"]["history"]] == [O3]
    assert second["data"]["contexts"] == first["data"]["contexts"]
    assert not second.get("truncation")


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "inspect", "sys_id": WF, "version": V_OLD, "include_scripts": True},
        {"action": "trace", "record": NUMBER},
    ],
)
async def test_output_is_deterministic(
    settings: Settings, arguments: dict[str, Any]
) -> None:
    first = await _call(settings, **arguments)
    second = await _call(settings, **arguments)
    assert first["status"] == "success"
    assert _wire(first) == _wire(second)
    assert json.dumps(first) == json.dumps(second)


# -- 6. Root failures ----------------------------------------------------------


@pytest.mark.parametrize(
    "table,arguments",
    [
        ("wf_workflow", {"action": "inspect", "name": WF_NAME}),
        ("wf_workflow", {"action": "inspect", "sys_id": WF}),
        ("sc_req_item", {"action": "trace", "record": NUMBER}),
        ("sc_req_item", {"action": "trace", "record": RITM}),
    ],
)
async def test_root_failure_is_an_error_not_empty_success(
    settings: Settings, table: str, arguments: dict[str, Any]
) -> None:
    fake = _world()
    fake.fail[table] = 500
    result = await _call(settings, fake, **arguments)
    assert result["status"] == "error"
    assert result["data"] is None
    assert result["error"]["code"] not in {"INVALID_REQUEST", "INTERNAL_ERROR"}
