"""CI/CD job progress. A job state never verifies update set content."""

from typing import TYPE_CHECKING, Any, Final

from servicenow_mcp.capabilities._table_read import SYS_ID, ref
from servicenow_mcp.capabilities.contracts import (
    CapabilityError,
    CapabilityResult,
    result,
)
from servicenow_mcp.capabilities.records._query_modes import replace_message
from servicenow_mcp.errors import (
    AuthError,
    ForbiddenError,
    NotFoundError,
    ServerError,
    ServiceNowMCPError,
)
from servicenow_mcp.policy import mask_sensitive_text

if TYPE_CHECKING:
    from servicenow_mcp.platform.client import ServiceNowClientProvider

_STATES: Final[dict[str, str]] = {
    "0": "pending",
    "1": "running",
    "2": "successful",
    "3": "failed",
    "4": "canceled",
}
_RUNNING: Final[frozenset[str]] = frozenset({"pending", "running"})
_TEXTS: Final[dict[str, str]] = {
    "status_message": "message",
    "status_detail": "detail",
    "error": "error",
}
_MAX_TEXT: Final[int] = 1000


def started_job(value: Any) -> str | None:
    """Return the progress id from a CI/CD response, if it is valid."""
    for key in ("links", "progress"):
        value = value.get(key) if isinstance(value, dict) else None
    return ref(value.get("id")) if isinstance(value, dict) else None


def job_state(value: Any) -> str:
    raw = value.get("status") if isinstance(value, dict) else None
    return _STATES.get(str(raw), "unknown")


def job_view(value: dict[str, Any], identifier: str) -> dict[str, Any]:
    """Project one CI/CD response to stable keys; URLs are never followed or returned."""
    state = job_state(value)
    view: dict[str, Any] = {
        "id": identifier,
        "state": state,
        # An unknown state gives no evidence that polling can stop or must continue.
        "terminal": None if state == "unknown" else state not in _RUNNING,
    }
    percent = value.get("percent_complete")
    if isinstance(percent, int | float) and not isinstance(percent, bool):
        view["percent_complete"] = percent
    shortened = []
    for source, name in _TEXTS.items():
        content = value.get(source)
        if isinstance(content, str) and content:
            safe = mask_sensitive_text(content)
            view[name] = safe[:_MAX_TEXT]
            if len(safe) > _MAX_TEXT:
                shortened.append(name)
    if shortened:
        view["truncated_text"] = shortened
    return view


async def job_status(
    clients: ServiceNowClientProvider, job_id: str
) -> CapabilityResult:
    """Read one job once. The caller decides whether to poll again."""
    if not SYS_ID.fullmatch(job_id):
        raise CapabilityError(
            "sys_id must be a job id: 32 lowercase hexadecimal characters."
        )
    async with clients() as client:
        try:
            value = await client.get_cicd_progress(job_id)
        except AuthError:
            raise
        except NotFoundError as exc:
            raise replace_message(
                exc, "No CI/CD job with this id is visible. Use job.id from apply."
            ) from None
        except ForbiddenError as exc:
            raise replace_message(
                exc, "The CI/CD API requires sn_cicd.sys_ci_automation or admin."
            ) from None
        except ServiceNowMCPError as exc:
            raise replace_message(exc, "Cannot read the CI/CD job.") from None
    if not isinstance(value, dict) or started_job(value) not in (None, job_id):
        raise ServerError("The CI/CD response does not identify the requested job.")
    view = job_view(value, job_id)
    warnings = None
    if view["state"] in {"failed", "canceled"}:
        warnings = [
            (
                "This state does not prove that nothing changed. Read transport_status for the "
                "imported set. For a preview job, also read preview_problems."
            )
        ]
    elif view["state"] == "unknown":
        warnings = ["The job status value is not documented. Do not assume an outcome."]
    return result({"job": view}, warnings=warnings)
