"""Sentry error tracking for the ServiceNow MCP server.

Provides opt-in error capture with graceful degradation when
sentry-sdk is not installed. All public functions are safe to call
regardless of whether Sentry is available - they silently no-op
when the package is missing or no DSN is configured.
"""

import logging
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Generator

    from sentry_sdk.types import DataCollectionUserOptions, Event, Hint

    from servicenow_mcp.config import Settings


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Dynamic release version
# ---------------------------------------------------------------------------


def _load_release() -> str:
    try:
        return f"servicenow-platform-mcp@{pkg_version('servicenow-platform-mcp')}"
    except ValueError, PackageNotFoundError:
        return "servicenow-platform-mcp@unknown"


_RELEASE = _load_release()

# ---------------------------------------------------------------------------
# Try-import sentry-sdk
# ---------------------------------------------------------------------------


def _load_sentry_sdk() -> tuple[Any, bool]:
    try:
        import sentry_sdk
    except ImportError:
        return None, False
    return sentry_sdk, True


sentry_sdk, HAS_SENTRY = _load_sentry_sdk()


def _load_mcp_integration() -> tuple[Any, bool]:
    if not HAS_SENTRY:
        return None, False
    try:
        from sentry_sdk.integrations.mcp import MCPIntegration
    except ImportError:
        return None, False
    return MCPIntegration, True


MCPIntegration, _HAS_MCP_INTEGRATION = _load_mcp_integration()

# ---------------------------------------------------------------------------
# Module-level state
# ---------------------------------------------------------------------------

_initialized: bool = False

# SDK 3 enables several payload sources by default. Keep request and tool
# evidence restricted to the diagnostics explicitly recorded by this server.
_DATA_COLLECTION: DataCollectionUserOptions = {
    "user_info": False,
    "stack_frame_variables": False,
    "http_bodies": [],
    "http_headers": {"request": {"mode": "off"}},
    "cookies": {"mode": "off"},
    "url_query_params": {"mode": "off"},
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def setup_sentry(settings: Settings) -> None:
    """Initialize Sentry error tracking with the configured DSN.

    No-ops when sentry-sdk is not installed or ``settings.sentry_dsn``
    is empty. Once initialized, subsequent calls have no effect.

    Args:
        settings: Application settings containing Sentry configuration.
    """
    global _initialized

    if _initialized:
        return

    if not HAS_SENTRY:
        logger.debug("Sentry disabled (sentry-sdk not installed)")
        return

    dsn = settings.sentry_dsn.strip()
    if not dsn:
        logger.debug("Sentry disabled (no DSN configured)")
        return

    environment = settings.sentry_environment.strip() or settings.servicenow_env

    integrations: list[Any] = []
    if _HAS_MCP_INTEGRATION:
        integrations.append(MCPIntegration())

    from sentry_sdk.integrations.stdlib import StdlibIntegration

    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        release=_RELEASE,
        data_collection=_DATA_COLLECTION,
        disabled_integrations=[StdlibIntegration()],
        integrations=integrations,
        traces_sample_rate=0.1,
        max_breadcrumbs=50,
    )

    _initialized = True
    logger.info("Sentry initialized (environment=%s)", environment)


def capture_exception(exc: BaseException | None = None) -> None:
    """Capture an exception and send it to Sentry.

    No-ops when sentry-sdk is not installed or Sentry has not been
    initialized (no DSN configured).

    Args:
        exc: The exception to capture. If ``None``, captures the
            current exception from ``sys.exc_info()``.
    """
    if not HAS_SENTRY or not _initialized:
        return
    sentry_sdk.capture_exception(exc)


def set_sentry_tag(key: str, value: str) -> None:
    """Set a tag on the current Sentry isolation scope.

    Tags are indexed key-value pairs used for filtering and searching
    in the Sentry UI.

    No-ops when sentry-sdk is not installed or not initialized.

    Args:
        key: The tag name.
        value: The tag value.
    """
    if not HAS_SENTRY or not _initialized:
        return
    sentry_sdk.set_tag(key, value)


def set_sentry_context(key: str, data: dict[str, Any]) -> None:
    """Set structured context on the current Sentry isolation scope.

    Context provides additional structured data attached to events
    but is not indexed for searching (unlike tags).

    No-ops when sentry-sdk is not installed or not initialized.

    Args:
        key: The context name (e.g. ``"tool"``, ``"servicenow"``).
        data: Structured data dict to attach.
    """
    if not HAS_SENTRY or not _initialized:
        return
    sentry_sdk.set_context(key, data)


@contextmanager
def sentry_tool_scope(tool: str) -> Generator[None]:
    """Isolate tool evidence and attribute error events without renaming shared spans."""
    if not HAS_SENTRY or not _initialized:
        yield
        return

    def identify_tool(event: Event, _hint: Hint) -> Event:
        event["transaction"] = f"tools/call {tool}"
        return event

    with sentry_sdk.isolation_scope() as scope:
        for key in ("tool", "tool_trace", "http", "http_request"):
            scope.remove_context(key)
        for key in ("tool.name", "http.status_code", "http.operation"):
            scope.remove_tag(key)
        scope.clear_breadcrumbs()
        scope.add_event_processor(identify_tool)
        yield


def add_sentry_breadcrumb(
    category: str, data: dict[str, Any], *, is_error: bool = False
) -> None:
    """Add bounded caller-curated evidence to the active tool's request history."""
    if not HAS_SENTRY or not _initialized:
        return
    sentry_sdk.add_breadcrumb(
        category=category, data=data, level="error" if is_error else "info"
    )


def shutdown_sentry() -> None:
    """Flush pending events and shut down the Sentry client.

    Safe to call multiple times or when Sentry was never initialized.
    """
    global _initialized

    if HAS_SENTRY and _initialized:
        try:
            client = sentry_sdk.get_client()
            if client.is_active():
                client.flush(timeout=2.0)
                client.close(timeout=2.0)
            logger.info("Sentry shut down")
        except Exception:
            logger.warning("Error shutting down Sentry", exc_info=True)

    _initialized = False
