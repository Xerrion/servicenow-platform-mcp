"""Register the unified ServiceNow record-query tool."""

from typing import TYPE_CHECKING, Literal

from servicenow_mcp.capabilities.records._query_by_ids import (
    prepare_ids_request,
    run_query_by_ids,
)
from servicenow_mcp.capabilities.records._query_modes import (
    run_aggregate,
    run_auto_list,
    run_list,
    run_single_record,
)
from servicenow_mcp.capabilities.records._query_parsing import (
    AggregateOperation,
    AutoPagination,
    LabelPair,
    Projection,
)
from servicenow_mcp.capabilities.records._query_preparation import (
    check_auto_pagination,
    check_mode_conflicts,
    prepare_aggregate_request,
    prepare_list_projection,
    prepare_list_request,
    prepare_single_record,
    prepare_table,
    validate_query_fields,
)
from servicenow_mcp.capabilities.records._query_preparation import (
    resolve_labels as prepare_resolved_labels,
)
from servicenow_mcp.capabilities.records.presentation import ReferenceFormat
from servicenow_mcp.platform.client import ServiceNowClient, ServiceNowClientProvider
from servicenow_mcp.platform.metadata._dictionary import DictionaryRegistry

if TYPE_CHECKING:
    from servicenow_mcp.auth import OAuthPKCEProvider
    from servicenow_mcp.capabilities.contracts import CapabilityResult
    from servicenow_mcp.config import Settings
    from servicenow_mcp.platform.metadata.choices import ChoiceRegistry


class QueryCapability:
    def __init__(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        choices: ChoiceRegistry | None = None,
        dictionary: DictionaryRegistry | None = None,
        client_factory: ServiceNowClientProvider | None = None,
    ) -> None:
        """Bind the operation's platform and metadata dependencies."""
        client_factory = client_factory or (
            lambda: ServiceNowClient(settings, auth_provider)
        )

        self.auth_provider = auth_provider
        self.choices = choices
        self.client_factory = client_factory
        self.dictionary = dictionary
        self.settings = settings
        self._type_dictionary = dictionary

    async def _reference_types(
        self, table: str, reference_format: ReferenceFormat
    ) -> dict[str, str] | None:
        """Return dictionary field types only when references are flattened."""
        if reference_format != "value":
            return None
        if self._type_dictionary is None:
            self._type_dictionary = DictionaryRegistry(
                self.settings, self.auth_provider, self.client_factory
            )
        fields = await self._type_dictionary.get_all_fields(table)
        return {field.name: field.internal_type for field in fields}

    async def query_by_ids(
        self,
        table: str,
        sys_ids: list[str],
        fields: list[str],
        reference_format: ReferenceFormat | None = "native",
        include_url: bool | None = False,
        since: str | None = None,
    ) -> CapabilityResult:
        """Read known records by sys_id in sequential batches, in input order."""
        request = prepare_ids_request(table, sys_ids, fields, since, self.settings)
        return await run_query_by_ids(
            request,
            self.client_factory,
            await self._reference_types(table, reference_format or "native"),
            self.settings.servicenow_instance_url if include_url else None,
        )

    async def query(
        self,
        table: str,
        sys_id: str | None = None,
        encoded_query: str | None = None,
        fields: list[str] | Literal["*"] | None = None,
        limit: int | None = 20,
        offset: int | None = 0,
        order_by: str | None = None,
        display_values: bool | None = False,
        aggregate: list[AggregateOperation] | None = None,
        group_by: list[str] | None = None,
        resolve_labels: list[LabelPair] | None = None,
        reference_format: ReferenceFormat | None = "native",
        include_url: bool | None = False,
        pagination: AutoPagination | None = None,
    ) -> CapabilityResult:
        """Execute the query capability with native typed inputs."""
        limit = 20 if limit is None else limit
        offset = 0 if offset is None else offset
        display_values = False if display_values is None else display_values
        reference_format = reference_format or "native"
        include_url = bool(include_url)

        check_mode_conflicts(
            sys_id,
            aggregate,
            group_by,
            display_values,
            reference_format,
            include_url,
        )
        check_auto_pagination(
            pagination, sys_id, aggregate, group_by, limit, offset, self.settings
        )
        prepare_table(table)
        url_host = self.settings.servicenow_instance_url if include_url else None

        if sys_id:
            projection = prepare_single_record(sys_id, fields)
            return await run_single_record(
                table,
                sys_id,
                projection,
                display_values,
                self.client_factory,
                await self._reference_types(table, reference_format),
                url_host,
            )

        list_projection = None
        if not aggregate:
            list_projection = prepare_list_projection(fields)

        warnings: list[str] = []
        prepared_query = encoded_query or ""
        if resolve_labels:
            resolved = await prepare_resolved_labels(
                table, prepared_query, resolve_labels, self.choices
            )
            prepared_query, label_warnings = resolved
            warnings.extend(label_warnings)

        if aggregate:
            aggregate_request = prepare_aggregate_request(
                table,
                prepared_query,
                aggregate,
                group_by or [],
                self.settings,
            )
            if self.dictionary is not None:
                warnings.extend(
                    await validate_query_fields(table, prepared_query, self.dictionary)
                )
            return await run_aggregate(
                table, prepared_query, aggregate_request, self.client_factory, warnings
            )

        assert isinstance(list_projection, Projection)
        list_request = prepare_list_request(
            table,
            prepared_query,
            list_projection,
            limit if pagination is None else pagination.page_size,
            order_by or "",
            self.settings,
        )
        if self.dictionary is not None:
            warnings.extend(
                await validate_query_fields(table, prepared_query, self.dictionary)
            )
        if pagination is not None:
            return await run_auto_list(
                table,
                prepared_query,
                list_request,
                offset,
                pagination,
                display_values,
                self.client_factory,
                warnings,
                await self._reference_types(table, reference_format),
                url_host,
            )
        return await run_list(
            table,
            prepared_query,
            list_request,
            offset,
            display_values,
            self.client_factory,
            warnings,
            await self._reference_types(table, reference_format),
            url_host,
        )
