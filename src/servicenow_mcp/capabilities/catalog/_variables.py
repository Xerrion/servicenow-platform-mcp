"""Assemble and mask submitted requested-item variable answers without platform I/O."""

import re
from dataclasses import dataclass
from typing import Any, Final

from servicenow_mcp.capabilities.contracts import CapabilityResult
from servicenow_mcp.capabilities.contracts import result as operation_result
from servicenow_mcp.policy import MASK_VALUE, is_sensitive_field
from servicenow_mcp.validation import resolve_ref_value

_MRVS_TYPES: Final[frozenset[str]] = frozenset({"multi_row_variable_set"})
_LIST_COLLECTOR_TYPES: Final[frozenset[str]] = frozenset(
    {"21", "list_collector", "list collector"}
)
_SENSITIVE_VARIABLE_RE: Final[re.Pattern[str]] = re.compile(
    r"password|token|secret|credential|api[\s_-]*key|private[\s_-]*key",
    re.IGNORECASE,
)


def _is_sensitive_definition(definition: dict[str, Any]) -> bool:
    return any(
        is_sensitive_field(value) or bool(_SENSITIVE_VARIABLE_RE.search(value))
        for key in ("name", "question_text")
        if (value := resolve_ref_value(definition.get(key)))
    )


def _has_complete_definition_metadata(definition: dict[str, Any]) -> bool:
    return all(
        resolve_ref_value(definition.get(key)) for key in ("name", "question_text")
    )


def _is_list_collector(variable_type: str) -> bool:
    return variable_type.strip().casefold() in _LIST_COLLECTOR_TYPES


def _is_multi_value(variable_type: str, raw_value: str, definition_count: int) -> bool:
    if _is_list_collector(variable_type):
        return len([value for value in raw_value.split(",") if value.strip()]) > 1
    return definition_count > 1


@dataclass(frozen=True)
class SubmittedVariablesSnapshot:
    """Rows and page completeness loaded for one requested item."""

    sys_id: str
    links: list[dict[str, Any]]
    options: list[dict[str, Any]]
    definitions: list[dict[str, Any]]
    has_mrvs: bool
    total: int
    effective_limit: int
    effective_offset: int


def submitted_answers(
    snapshot: SubmittedVariablesSnapshot,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return masked answer entries and unique warnings for one item's loaded rows."""
    links = snapshot.links
    options = snapshot.options
    options_by_id = {resolve_ref_value(row.get("sys_id")): row for row in options}
    definitions = snapshot.definitions
    definitions_by_id = {
        resolve_ref_value(row.get("sys_id")): row for row in definitions
    }
    definition_counts: dict[str, int] = {}
    for option_row in options:
        definition_id = resolve_ref_value(option_row.get("item_option_new"))
        definition_counts[definition_id] = definition_counts.get(definition_id, 0) + 1

    warnings: list[str] = []
    entries: list[dict[str, Any]] = []
    seen_options: set[str] = set()
    for link in links:
        option_id = resolve_ref_value(link.get("sc_item_option"))
        submitted_option = options_by_id.get(option_id)
        if submitted_option is None:
            warnings.append(
                "A submitted-answer link referenced an inaccessible or missing option."
            )
            entries.append(
                {"answer_sys_id": option_id or None, "status": "orphaned_option"}
            )
            continue
        definition_id = resolve_ref_value(submitted_option.get("item_option_new"))
        definition: dict[str, Any] | None = definitions_by_id.get(definition_id)
        if definition is None:
            warnings.append(
                "A submitted answer referenced an inaccessible or missing variable definition."
            )
            entries.append(
                {
                    "answer_sys_id": option_id,
                    "definition_sys_id": definition_id or None,
                    "raw_value": MASK_VALUE,
                    "status": "inaccessible_definition",
                },
            )
            continue
        raw_value = resolve_ref_value(submitted_option.get("value"))
        variable_type = resolve_ref_value(definition.get("type"))
        reference_target = resolve_ref_value(definition.get("reference"))
        has_complete_metadata = _has_complete_definition_metadata(definition)
        is_masked = not has_complete_metadata or _is_sensitive_definition(definition)
        is_mrvs = variable_type.lower() in _MRVS_TYPES
        is_list_collector = _is_list_collector(variable_type)
        if not has_complete_metadata:
            warnings.append(
                "One or more variable definitions had incomplete metadata; affected answers were conservatively "
                "masked.",
            )
        if is_mrvs:
            warnings.append(
                "Multi-row variable-set answers are not decoded because no stable Table API representation is "
                "guaranteed.",
            )
        if (reference_target or is_list_collector) and raw_value:
            warnings.append(
                "Reference answers retain raw sys_ids because a generic display field cannot be resolved reliably.",
            )
        if option_id in seen_options:
            warnings.append("Duplicate submitted-answer links were preserved.")
        seen_options.add(option_id)
        entries.append(
            {
                "answer_sys_id": option_id,
                "definition_sys_id": definition_id,
                "name": resolve_ref_value(definition.get("name")),
                "label": resolve_ref_value(definition.get("question_text")),
                "type": variable_type,
                "raw_value": MASK_VALUE if is_masked else raw_value,
                "reference_target": reference_target or None,
                "variable_set": resolve_ref_value(definition.get("variable_set"))
                or None,
                "multi_value": _is_multi_value(
                    variable_type,
                    raw_value,
                    definition_counts.get(definition_id, 0),
                ),
                "masked": is_masked,
                "status": (
                    "inaccessible_definition_metadata"
                    if not has_complete_metadata
                    else ("unsupported_mrvs" if is_mrvs else "resolved")
                ),
            },
        )

    if snapshot.has_mrvs:
        warnings.append(
            "Multi-row variable-set answers are present but are not decoded or retrieved from their payload fields.",
        )
    return entries, list(dict.fromkeys(warnings))


def assemble_submitted_variables(
    snapshot: SubmittedVariablesSnapshot,
) -> CapabilityResult:
    """Assemble and mask submitted answers without platform I/O."""
    entries, warnings = submitted_answers(snapshot)
    return operation_result(
        data={
            "table": "sc_req_item",
            "sys_id": snapshot.sys_id,
            "unsupported_features": {
                "multi_row_variable_sets": {
                    "present": snapshot.has_mrvs,
                    "payload_fields_retrieved": False,
                },
            },
            "entry_count": len(entries),
            "entries": entries,
        },
        pagination={
            "offset": snapshot.effective_offset,
            "limit": snapshot.effective_limit,
            "total": snapshot.total,
        },
        warnings=warnings or None,
    )
