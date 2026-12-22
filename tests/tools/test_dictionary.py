"""Tests for ``servicenow_mcp.platform.metadata._dictionary``.

Covers the registry's super_class walk, type filter, attribute heuristic,
exclusion list, cycle/depth guards, and per-table cache. The registry talks to
``sys_db_object`` (super_class chain) and ``sys_dictionary`` (field rows); both
are mocked with the httpx2 mock transport routed by URL.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, patch

import httpx2
import pytest

from servicenow_mcp.auth import OAuthPKCEProvider
from servicenow_mcp.platform.metadata._dictionary import (
    DictionaryField,
    DictionaryRegistry,
)
from servicenow_mcp.platform.metadata._dictionary_classification import (
    attributes_admit_heuristic,
)
from servicenow_mcp.telemetry import CacheName, HttpTelemetry
from tests._mock_transport import http_mock

if TYPE_CHECKING:
    from servicenow_mcp.config import Settings
    from servicenow_mcp.platform.client import ServiceNowClientProvider


BASE_URL = "https://test.service-now.com"
DB_OBJECT_URL = f"{BASE_URL}/api/now/table/sys_db_object"
DICTIONARY_URL = f"{BASE_URL}/api/now/table/sys_dictionary"


@pytest.fixture()
def auth_provider(settings: Settings) -> OAuthPKCEProvider:
    """OAuthPKCEProvider for dictionary-registry tests."""
    return OAuthPKCEProvider(settings)


def _row(element: str, internal_type: str, attributes: str = "") -> dict[str, str]:
    """Build a ``sys_dictionary`` row stub with the columns the registry reads."""
    return {
        "element": element,
        "internal_type": internal_type,
        "attributes": attributes,
    }


def _mock_root_table(dictionary_rows: list[dict[str, Any]]) -> None:
    """Mock a root table (empty super_class) returning ``dictionary_rows``."""
    http_mock.get(DB_OBJECT_URL).mock(
        return_value=httpx2.Response(200, json={"result": [{"super_class.name": ""}]})
    )
    http_mock.get(DICTIONARY_URL).mock(
        return_value=httpx2.Response(200, json={"result": dictionary_rows})
    )


# ---------------------------------------------------------------------------
# Type filter & exclusion list
# ---------------------------------------------------------------------------


class TestSelectedFields:
    """Write validation fetches only supplied columns, without a broad field load."""

    async def test_child_override_and_inherited_types(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        def objects(request: httpx2.Request) -> httpx2.Response:
            parent = (
                "u_parent"
                if request.url.params["sysparm_query"] == "name=u_child"
                else ""
            )
            return httpx2.Response(200, json={"result": [{"super_class.name": parent}]})

        def dictionary(request: httpx2.Request) -> httpx2.Response:
            query = request.url.params["sysparm_query"]
            assert (
                request.url.params["sysparm_fields"]
                == "element,internal_type.name,max_length"
            )
            if "name=u_child^" in query:
                assert "elementINname,overridden,u_local,u_markup" in query
                rows = [
                    {
                        "element": "overridden",
                        "internal_type.name": "string",
                        "max_length": "12",
                    },
                    {"element": "u_local", "internal_type.name": "string"},
                ]
            else:
                assert query == "name=u_parent^elementINname,u_markup^active=true"
                rows = [
                    {
                        "element": "name",
                        "internal_type.name": "string",
                        "max_length": "40",
                    },
                    {"element": "u_markup", "internal_type.name": "xml"},
                ]
            return httpx2.Response(200, json={"result": rows})

        http_mock.get(DB_OBJECT_URL).mock(side_effect=objects)
        metadata = http_mock.get(DICTIONARY_URL).mock(side_effect=dictionary)
        fields = await DictionaryRegistry(settings, auth_provider).get_fields(
            "u_child", ["overridden", "u_local", "name", "u_markup"]
        )
        assert [
            (
                field.name,
                field.internal_type,
                field.inherited_from,
                field.metadata.get("max_length"),
            )
            for field in fields
        ] == [
            ("overridden", "string", None, "12"),
            ("u_local", "string", None, None),
            ("name", "string", "u_parent", "40"),
            ("u_markup", "xml", "u_parent", None),
        ]
        assert metadata.call_count == 2

    async def test_repeated_selection_uses_cache(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        _mock_root_table([_row("active", "boolean")])
        registry = DictionaryRegistry(settings, auth_provider)

        first = await registry.get_fields("incident", ["active"])
        second = await registry.get_fields("incident", ["active"])

        assert [field.name for field in first] == ["active"]
        assert second == first
        assert len(http_mock.calls) == 2


class TestTypeFilter:
    """The unambiguous-type list admits fields regardless of attributes."""

    @pytest.mark.asyncio()
    async def test_excluded_elements_dropped(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        _mock_root_table(
            [
                _row("script", "script"),
                _row("translated_html", "html", "tinymce_allow_all=true"),
                _row("conditions", "script"),
            ],
        )
        registry = DictionaryRegistry(settings, auth_provider)
        fields = await registry.get_script_fields("some_table")

        assert [f.name for f in fields] == ["script"]


class TestHeuristicAdmission:
    """``html`` and ``xml`` require a heuristic flag in attributes to admit."""

    @pytest.mark.asyncio()
    async def test_internal_type_fallback_queries_dot_walk_name(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        dictionary = http_mock.get(DICTIONARY_URL).mock(
            side_effect=[
                httpx2.Response(
                    200,
                    json={
                        "result": [
                            {
                                "element": "comments",
                                "internal_type": {"value": "a" * 32},
                            },
                        ],
                    },
                ),
                httpx2.Response(
                    200,
                    json={
                        "result": [
                            {
                                "element": "comments",
                                "internal_type.name": "journal_input",
                            },
                        ],
                    },
                ),
            ],
        )
        http_mock.get(DB_OBJECT_URL).mock(
            return_value=httpx2.Response(
                200, json={"result": [{"super_class.name": ""}]}
            ),
        )

        fields = await DictionaryRegistry(settings, auth_provider).get_all_fields(
            "task"
        )

        assert fields[0].internal_type == "journal_input"
        assert dictionary.call_count == 2
        assert (
            dictionary.calls[1].request.url.params["sysparm_fields"]
            == "element,internal_type.name"
        )

    @pytest.mark.asyncio()
    async def test_html_sanitize_false_alone_admits(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        _mock_root_table([_row("body", "html", "html_sanitize=false")])
        registry = DictionaryRegistry(settings, auth_provider)
        fields = await registry.get_script_fields("custom_table")

        assert [f.name for f in fields] == ["body"]
        assert fields[0].via_heuristic is True


class TestAttributesAdmitHeuristic:
    """The heuristic parses tokens at comma boundaries, not by substring."""

    def test_empty_string_not_admitted(self) -> None:
        assert attributes_admit_heuristic("") is False


# ---------------------------------------------------------------------------
# super_class walk
# ---------------------------------------------------------------------------


class TestSuperClassChain:
    """Inherited fields from parent tables are walked and attributed correctly."""

    @pytest.mark.asyncio()
    async def test_inherited_fields_merge_with_parent_attribution(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        # Child returns parent="sys_script_client"; parent returns "" (root).
        http_mock.get(DB_OBJECT_URL).mock(
            side_effect=[
                httpx2.Response(
                    200, json={"result": [{"super_class.name": "sys_script_client"}]}
                ),
                httpx2.Response(200, json={"result": [{"super_class.name": ""}]}),
            ],
        )
        http_mock.get(DICTIONARY_URL).mock(
            side_effect=[
                # child sys_dictionary rows
                httpx2.Response(
                    200,
                    json={"result": [_row("ui_type", "integer")]},
                ),
                # parent sys_dictionary rows
                httpx2.Response(
                    200,
                    json={"result": [_row("script", "script")]},
                ),
            ],
        )

        registry = DictionaryRegistry(settings, auth_provider)
        fields = await registry.get_script_fields("catalog_script_client")

        assert [f.name for f in fields] == ["script"]
        assert fields[0].inherited_from == "sys_script_client"

        chain = await registry.get_chain("catalog_script_client")
        assert chain == ["catalog_script_client", "sys_script_client"]

    @pytest.mark.asyncio()
    async def test_child_wins_on_field_collision(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        http_mock.get(DB_OBJECT_URL).mock(
            side_effect=[
                httpx2.Response(
                    200, json={"result": [{"super_class.name": "parent_table"}]}
                ),
                httpx2.Response(200, json={"result": [{"super_class.name": ""}]}),
            ],
        )
        http_mock.get(DICTIONARY_URL).mock(
            side_effect=[
                httpx2.Response(200, json={"result": [_row("script", "script")]}),
                httpx2.Response(200, json={"result": [_row("script", "script_plain")]}),
            ],
        )

        registry = DictionaryRegistry(settings, auth_provider)
        fields = await registry.get_script_fields("child_table")

        assert len(fields) == 1
        # Child's row wins: internal_type from child, inherited_from is None.
        assert fields[0].internal_type == "script"
        assert fields[0].inherited_from is None


class TestCycleAndDepthGuards:
    """The chain walker bails out on cycles and at the depth ceiling."""

    @pytest.mark.asyncio()
    async def test_cycle_detected_and_truncated(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        # a -> b -> a (cycle). Each call returns the cyclic parent.
        responses = {
            "a": httpx2.Response(200, json={"result": [{"super_class.name": "b"}]}),
            "b": httpx2.Response(200, json={"result": [{"super_class.name": "a"}]}),
        }

        def _route(request: httpx2.Request) -> httpx2.Response:
            query = request.url.params.get("sysparm_query", "")
            if "name=a" in query:
                return responses["a"]
            if "name=b" in query:
                return responses["b"]
            return httpx2.Response(200, json={"result": []})

        http_mock.get(DB_OBJECT_URL).mock(side_effect=_route)
        http_mock.get(DICTIONARY_URL).mock(
            return_value=httpx2.Response(200, json={"result": []})
        )

        registry = DictionaryRegistry(settings, auth_provider)
        chain = await registry.get_chain("a")
        # Cycle is broken once "a" is re-seen.
        assert chain == ["a", "b"]


# ---------------------------------------------------------------------------
# Caching
# ---------------------------------------------------------------------------


class TestCache:
    """The registry caches per-table results to avoid re-querying."""

    @pytest.mark.asyncio()
    async def test_flush_invalidates_cache(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        db_route = http_mock.get(DB_OBJECT_URL).mock(
            return_value=httpx2.Response(
                200, json={"result": [{"super_class.name": ""}]}
            ),
        )
        dict_route = http_mock.get(DICTIONARY_URL).mock(
            return_value=httpx2.Response(
                200, json={"result": [_row("script", "script")]}
            ),
        )

        registry = DictionaryRegistry(settings, auth_provider)
        await registry.get_script_fields("sys_script")
        registry.flush("sys_script")
        await registry.get_script_fields("sys_script")

        assert db_route.call_count == 2
        assert dict_route.call_count == 2

    @pytest.mark.asyncio()
    async def test_chain_cache_hit_precedes_client_creation(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """A fresh chain hit does not construct or enter another client context."""
        entered = 0

        class ClientContext:
            async def __aenter__(self) -> object:
                nonlocal entered
                entered += 1
                return object()

            async def __aexit__(self, *args: object) -> None:
                return None

        client_factory = cast("ServiceNowClientProvider", ClientContext)
        registry = DictionaryRegistry(settings, auth_provider, client_factory)
        with patch(
            "servicenow_mcp.platform.metadata._dictionary.resolve_chain",
            new_callable=AsyncMock,
        ) as resolver:
            from servicenow_mcp.platform.metadata._dictionary_models import (
                TableInheritance,
            )

            resolver.return_value = TableInheritance(tables=["incident"], complete=True)
            assert await registry.get_chain("incident") == ["incident"]
            assert await registry.get_chain("incident") == ["incident"]
            resolver.assert_awaited_once()
        assert entered == 1

    @pytest.mark.asyncio()
    async def test_same_table_field_load_is_single_flight(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Concurrent calls for one table share dictionary metadata loading."""
        registry = DictionaryRegistry(settings, auth_provider)
        gate = asyncio.Event()
        calls = 0

        async def load(table: str) -> list[DictionaryField]:
            del table
            nonlocal calls
            calls += 1
            await gate.wait()
            return []

        monkeypatch.setattr(registry, "get_all_fields", load)
        first = asyncio.create_task(registry.get_script_fields("incident"))
        second = asyncio.create_task(registry.get_script_fields("incident"))
        await asyncio.sleep(0)
        gate.set()

        assert await asyncio.gather(first, second) == [[], []]
        assert calls == 1

    @pytest.mark.asyncio()
    async def test_cache_telemetry_uses_fixed_dictionary_names(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """Dictionary cache counters omit the requested table name."""
        http_mock.get(DB_OBJECT_URL).mock(
            return_value=httpx2.Response(
                200, json={"result": [{"super_class.name": ""}]}
            ),
        )
        telemetry = HttpTelemetry()
        registry = DictionaryRegistry(settings, auth_provider, telemetry=telemetry)

        await registry.get_chain("sensitive_customer_table")
        await registry.get_chain("sensitive_customer_table")

        context = telemetry.cache_sentry_context()
        assert context[CacheName.DICTIONARY_CHAINS.value]["hits"] == 1
        assert "sensitive_customer_table" not in str(context)
