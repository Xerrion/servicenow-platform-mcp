"""Tests for the unified ``attachment`` and ``attachment_write`` tools (Phase 3a)."""

from __future__ import annotations

import asyncio
import base64
import importlib
import os
import shutil
from typing import TYPE_CHECKING, Any

import anyio
import httpx2
import pytest
from mcp import ClientSession
from mcp.server import MCPServer
from mcp.shared.memory import create_client_server_memory_streams

from servicenow_mcp.auth import OAuthPKCEProvider
from servicenow_mcp.bootstrap.stdio import create_mcp_server
from servicenow_mcp.capabilities.attachments import pdf_text
from servicenow_mcp.mcp.tools.attachment import register_tools as register_read_tools
from servicenow_mcp.policy import DENIED_TABLES
from tests._mock_transport import http_mock
from tests.helpers import (
    decode_response,
    get_tool_functions,
    preview_and_apply,
    register_changes,
)

if TYPE_CHECKING:
    from pathlib import Path

    from servicenow_mcp.config import Settings


BASE_URL = "https://test.service-now.com"
ATTACHMENT_SYS_ID = "a" * 32
TABLE_SYS_ID = "b" * 32

_attachment_common: Any = importlib.import_module(
    "servicenow_mcp.capabilities.attachments.common"
)
MAX_ATTACHMENT_BYTES = _attachment_common.MAX_ATTACHMENT_BYTES


@pytest.fixture()
def auth_provider(settings: Settings) -> OAuthPKCEProvider:
    """OAuthPKCEProvider for the unified attachment test scope."""
    return OAuthPKCEProvider(settings)


def _register_and_get_tools(
    settings: Settings, auth_provider: OAuthPKCEProvider
) -> dict[str, Any]:
    """Register the unified attachment tools on a fresh MCP and return callables."""
    mcp = MCPServer("test")
    register_read_tools(mcp, settings, auth_provider)
    register_changes(mcp, settings, auth_provider, frozenset({"attachments"}))
    return get_tool_functions(mcp)


def _metadata(
    *,
    table_name: str = "incident",
    sys_id: str = ATTACHMENT_SYS_ID,
    size_bytes: str = "5",
) -> dict[str, str]:
    """Build a representative attachment metadata payload."""
    return {
        "sys_id": sys_id,
        "table_name": table_name,
        "table_sys_id": TABLE_SYS_ID,
        "file_name": "hello.txt",
        "content_type": "text/plain",
        "size_bytes": size_bytes,
    }


# ---------------------------------------------------------------------------
# attachment (read) — 9 tests
# ---------------------------------------------------------------------------


class TestUnifiedAttachmentRead:
    """Tests for the unified ``attachment`` action-dispatching tool."""

    @pytest.mark.asyncio()
    async def test_unknown_action_returns_error(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """An unrecognized action yields an error envelope, not an exception."""
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(await tools["attachment"](action="bogus"))

        assert result["status"] == "error"
        assert result["error"]["code"] == "INVALID_REQUEST"

    @pytest.mark.asyncio()
    async def test_list_action_lists_attachments(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """The list action returns attachment metadata for the parent record."""
        http_mock.get(f"{BASE_URL}/api/now/attachment").mock(
            return_value=httpx2.Response(
                200, json={"result": [_metadata()]}, headers={"X-Total-Count": "1"}
            ),
        )

        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["attachment"](
                action="list", table="incident", table_sys_id=TABLE_SYS_ID
            )
        )

        assert result["status"] == "success"
        assert result["data"][0]["sys_id"] == ATTACHMENT_SYS_ID
        assert result["pagination"]["total"] == 1

    @pytest.mark.asyncio()
    async def test_list_action_missing_table_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """The list action requires a table identifier."""
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["attachment"](action="list", table_sys_id=TABLE_SYS_ID)
        )

        assert result["status"] == "error"
        assert "table is required" in result["error"]["message"]

    @pytest.mark.asyncio()
    async def test_get_action_returns_metadata(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """The get action returns masked metadata for a single attachment."""
        http_mock.get(f"{BASE_URL}/api/now/attachment/{ATTACHMENT_SYS_ID}").mock(
            return_value=httpx2.Response(200, json={"result": _metadata()}),
        )

        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["attachment"](action="get", sys_id=ATTACHMENT_SYS_ID)
        )

        assert result["status"] == "success"
        assert result["data"]["table_name"] == "incident"
        assert result["data"]["sys_id"] == ATTACHMENT_SYS_ID

    @pytest.mark.asyncio()
    async def test_get_action_missing_sys_id_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """The get action requires a sys_id."""
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(await tools["attachment"](action="get"))

        assert result["status"] == "error"
        assert "sys_id" in result["error"]["message"]

    @pytest.mark.asyncio()
    async def test_download_action_returns_content_base64(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """The download action returns metadata plus base64-encoded payload."""
        http_mock.get(f"{BASE_URL}/api/now/attachment/{ATTACHMENT_SYS_ID}").mock(
            return_value=httpx2.Response(200, json={"result": _metadata()}),
        )
        http_mock.get(f"{BASE_URL}/api/now/attachment/{ATTACHMENT_SYS_ID}/file").mock(
            return_value=httpx2.Response(200, content=b"hello"),
        )

        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["attachment"](action="download", sys_id=ATTACHMENT_SYS_ID)
        )

        assert result["status"] == "success"
        assert result["data"]["content_base64"] == base64.b64encode(b"hello").decode(
            "ascii"
        )

    @pytest.mark.asyncio()
    async def test_download_by_name_action_returns_content_base64(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """The download_by_name action resolves metadata then downloads payload."""
        http_mock.get(f"{BASE_URL}/api/now/table/sys_attachment").mock(
            return_value=httpx2.Response(
                200, json={"result": [_metadata()]}, headers={"X-Total-Count": "1"}
            ),
        )
        http_mock.get(f"{BASE_URL}/api/now/attachment/{ATTACHMENT_SYS_ID}/file").mock(
            return_value=httpx2.Response(200, content=b"hello"),
        )

        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["attachment"](
                action="download_by_name",
                table="incident",
                table_sys_id=TABLE_SYS_ID,
                file_name="hello.txt",
            ),
        )

        assert result["status"] == "success"
        assert result["data"]["sys_id"] == ATTACHMENT_SYS_ID
        assert result["data"]["content_base64"] == base64.b64encode(b"hello").decode(
            "ascii"
        )

    @pytest.mark.asyncio()
    async def test_download_by_name_missing_args_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """The download_by_name action requires table, table_sys_id, and file_name."""
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["attachment"](
                action="download_by_name",
                table="incident",
                table_sys_id=TABLE_SYS_ID,
                # file_name missing
            ),
        )

        assert result["status"] == "error"
        assert "file_name" in result["error"]["message"]

    @pytest.mark.asyncio()
    async def test_denied_table_returns_error(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """Listing attachments on a denied table is rejected by policy."""
        denied_table = next(iter(DENIED_TABLES))
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await tools["attachment"](
                action="list", table=denied_table, table_sys_id=TABLE_SYS_ID
            ),
        )

        assert result["status"] == "error"
        assert "denied" in result["error"]["message"].lower()


# ---------------------------------------------------------------------------
# attachment extract_text
# ---------------------------------------------------------------------------

METADATA_URL = f"{BASE_URL}/api/now/attachment/{ATTACHMENT_SYS_ID}"
needs_poppler = pytest.mark.skipif(
    shutil.which("pdftotext") is None, reason="Poppler pdftotext is not installed"
)


def _pdf(*pages: str, encrypted: bool = False) -> bytes:
    """Build a synthetic PDF with one line of text per page. An empty string gives a blank page."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    kids = []
    for text in pages:
        number = len(objects) + 1
        kids.append(b"%d 0 R" % number)
        stream = (
            b"BT /F1 12 Tf 72 720 Td (" + text.encode("cp1252") + b") Tj ET"
            if text
            else b""
        )
        objects += [
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>"
            % (number + 1),
            b"<< /Length %d >>\nstream\n%b\nendstream" % (len(stream), stream),
        ]
    objects[1] = b"<< /Type /Pages /Kids [%b] /Count %d >>" % (
        b" ".join(kids),
        len(pages),
    )
    content = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(b"%010d 00000 n \n" % len(content))
        content += b"%d 0 obj\n%b\nendobj\n" % (number, body)
    encryption = (
        b"/Encrypt << /Filter /Standard /V 1 /R 2 /P -4 /O <%b> /U <%b> >> /ID [<00> <00>]"
        % (b"11" * 32, b"22" * 32)
        if encrypted
        else b""
    )
    start = len(content)
    content += b"xref\n0 %d\n0000000000 65535 f \n%b" % (
        len(objects) + 1,
        b"".join(offsets),
    )
    content += b"trailer\n<< /Size %d /Root 1 0 R %b >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        encryption,
        start,
    )
    return bytes(content)


def _mock_pdf(content: bytes, **metadata: str) -> Any:
    """Route the attachment as a PDF and return its content route."""
    http_mock.get(METADATA_URL).respond(
        200,
        json={
            "result": _metadata(size_bytes=str(len(content)))
            | {"file_name": "synthetic.pdf", "content_type": "application/pdf"}
            | metadata
        },
    )
    return http_mock.get(f"{METADATA_URL}/file").mock(
        return_value=httpx2.Response(200, content=content)
    )


def _install_extractor(
    monkeypatch: pytest.MonkeyPatch, directory: Path, body: str
) -> None:
    """Put a stand-in ``pdftotext`` shell script first on PATH."""
    script = directory / "pdftotext"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}/usr/bin{os.pathsep}/bin")


def _assert_reaped(pid_file: Path) -> None:
    """A killed but unreaped child would still accept signal 0."""
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


class TestAttachmentExtractText:
    """Tests for ``attachment(action="extract_text")``."""

    async def _extract(
        self, settings: Settings, auth_provider: OAuthPKCEProvider, **arguments: Any
    ) -> dict[str, Any]:
        tools = _register_and_get_tools(settings, auth_provider)
        return decode_response(
            await tools["attachment"](
                action="extract_text",
                **({"sys_id": ATTACHMENT_SYS_ID} | arguments),
            )
        )

    @needs_poppler
    async def test_poppler_returns_only_the_requested_page_through_the_dispatcher(
        self, settings: Settings
    ) -> None:
        _mock_pdf(_pdf("Side et", "Blåbærgrød på øen ÆØÅ"))
        settings.mcp_tool_package = "core_readonly"
        server = create_mcp_server(settings)
        async with (
            create_client_server_memory_streams() as (client_streams, server_streams),
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(
                server._lowlevel_server.run,
                *server_streams,
                server._lowlevel_server.create_initialization_options(),
            )
            async with ClientSession(*client_streams) as session:
                await session.initialize()
                response = await session.call_tool(
                    "attachment",
                    {
                        "action": "extract_text",
                        "sys_id": ATTACHMENT_SYS_ID,
                        "pages": [2],
                    },
                )

                assert not response.is_error
                assert response.structured_content is not None
                data = response.structured_content["data"]
                assert set(data) == {"sys_id", "pages", "pages_without_text"}
                assert [page["page"] for page in data["pages"]] == [2]
                assert data["pages"][0]["text"].strip() == "Blåbærgrød på øen ÆØÅ"
                assert data["pages_without_text"] == []
            tasks.cancel_scope.cancel()

    @needs_poppler
    async def test_poppler_marks_blank_pages_and_keeps_page_numbers(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        _mock_pdf(_pdf("en", "", "tre"))
        result = await self._extract(settings, auth_provider)

        assert [
            (page["page"], page["text"].strip()) for page in result["data"]["pages"]
        ] == [(1, "en"), (2, ""), (3, "tre")]
        assert result["data"]["pages_without_text"] == [2]
        assert "OCR was not performed" in result["warnings"][0]
        assert "truncation" not in result

    @needs_poppler
    async def test_poppler_default_stops_at_ten_pages_with_a_continuation(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        _mock_pdf(_pdf(*(f"nr {number}" for number in range(1, 13))))
        result = await self._extract(settings, auth_provider)

        assert [page["page"] for page in result["data"]["pages"]] == list(range(1, 11))
        assert result["truncation"] == {
            "reason": "default_page_limit",
            "next_page": 11,
            "more_pages": "unknown",
        }

    @needs_poppler
    @pytest.mark.parametrize(
        ("content", "pages", "outcome"),
        [
            (
                _pdf("en", "to"),
                [2, 3],
                {"reason": "page_out_of_range", "page_count": 2},
            ),
            (_pdf("en", "to"), [3], {"reason": "page_out_of_range"}),
            (_pdf("hemmelig", encrypted=True), None, {"reason": "encrypted"}),
            (b"%PDF-1.4\nhemmelig", None, {"reason": "unreadable_pdf"}),
        ],
        ids=["last-page-missing", "all-pages-missing", "encrypted", "damaged"],
    )
    async def test_poppler_failures_have_content_free_reasons(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        content: bytes,
        pages: list[int] | None,
        outcome: dict[str, Any],
    ) -> None:
        _mock_pdf(content)
        result = await self._extract(settings, auth_provider, pages=pages)

        assert result["error"]["code"] == "PDF_EXTRACTION_FAILED"
        assert result["error"]["outcome"] == outcome
        assert "hemmelig" not in str(result)

    async def test_page_gaps_map_to_the_requested_pages(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _install_extractor(
            monkeypatch,
            tmp_path,
            f"echo \"$*\" > '{tmp_path}/args'; cat > '{tmp_path}/stdin'; printf 'to\\ftre\\ffire\\f'",
        )
        content = b"%PDF-" + b"x" * 1_000_000
        _mock_pdf(content)
        result = await self._extract(settings, auth_provider, pages=[2, 4])

        assert result["data"]["pages"] == [
            {"page": 2, "text": "to"},
            {"page": 4, "text": "fire"},
        ]
        assert (tmp_path / "args").read_text() == "-layout -enc UTF-8 -f 2 -l 4 - -\n"
        assert (tmp_path / "stdin").read_bytes() == content

    async def test_missing_extractor_fails_before_any_request(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.setenv("PATH", str(tmp_path))
        result = await self._extract(settings, auth_provider)

        assert result["error"]["code"] == "PDF_EXTRACTOR_UNAVAILABLE"
        assert not http_mock.calls.called

    @pytest.mark.parametrize(
        ("metadata", "code", "message"),
        [
            (
                {"size_bytes": str(MAX_ATTACHMENT_BYTES + 1)},
                "INVALID_REQUEST",
                "exceeds the maximum supported size",
            ),
            (
                {"table_name": next(iter(DENIED_TABLES))},
                "POLICYERROR",
                "denied",
            ),
            (
                {"content_type": "text/plain"},
                "PDF_EXTRACTION_FAILED",
                "content type",
            ),
        ],
        ids=["oversize", "denied-table", "wrong-type"],
    )
    async def test_metadata_rejections_happen_before_download(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        metadata: dict[str, str],
        code: str,
        message: str,
    ) -> None:
        _install_extractor(monkeypatch, tmp_path, "exit 0")
        download = _mock_pdf(b"%PDF-", **metadata)
        result = await self._extract(settings, auth_provider)

        assert result["error"]["code"] == code
        assert message in result["error"]["message"].lower()
        assert not download.called

    async def test_upstream_access_failure_is_not_a_pdf_failure(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _install_extractor(monkeypatch, tmp_path, "exit 0")
        http_mock.get(METADATA_URL).respond(403, json={"error": {"message": "no"}})
        result = await self._extract(settings, auth_provider)

        assert result["error"]["code"] in {"FORBIDDEN", "ACL_DENIED"}

    async def test_content_without_pdf_signature_is_not_extracted(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _install_extractor(monkeypatch, tmp_path, f"touch '{tmp_path}/started'")
        _mock_pdf(b"PK synthetic")
        result = await self._extract(settings, auth_provider)

        assert result["error"]["outcome"] == {"reason": "not_pdf"}
        assert not (tmp_path / "started").exists()

    @pytest.mark.parametrize(
        ("body", "timeout", "reason"),
        [("exec sleep 30", 0.5, "timeout"), ("exec yes", 10.0, "output_too_large")],
        ids=["timeout", "overflow"],
    )
    async def test_limits_stop_and_reap_the_extractor(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        body: str,
        timeout: float,
        reason: str,
    ) -> None:
        pid_file = tmp_path / "pid"
        _install_extractor(monkeypatch, tmp_path, f"echo $$ > '{pid_file}'; {body}")
        monkeypatch.setattr(pdf_text, "EXTRACTION_TIMEOUT_SECONDS", timeout)
        # Larger than a pipe buffer: the feeder is blocked when the limit is reached.
        _mock_pdf(b"%PDF-" + b"x" * 1_000_000)
        result = await self._extract(settings, auth_provider)

        assert result["error"]["code"] == "PDF_EXTRACTION_FAILED"
        assert result["error"]["outcome"] == {"reason": reason}
        _assert_reaped(pid_file)

    async def test_cancellation_stops_and_reaps_the_extractor(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        pid_file = tmp_path / "pid"
        _install_extractor(
            monkeypatch, tmp_path, f"echo $$ > '{pid_file}'; exec sleep 30"
        )
        extraction = asyncio.create_task(
            pdf_text.extract_text(
                pdf_text.find_extractor(), b"%PDF-" + b"x" * 1_000_000, None
            )
        )
        async with asyncio.timeout(5):
            while not (pid_file.exists() and pid_file.read_text()):
                await asyncio.sleep(0.01)
        extraction.cancel()
        with pytest.raises(asyncio.CancelledError):
            await extraction
        _assert_reaped(pid_file)

    @pytest.mark.parametrize(
        "pages", [[], [0], [-1, 1], [2, 1], [1, 1], [1, 21], [2**32 + 1]]
    )
    async def test_invalid_pages_fail_before_any_request(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
        pages: list[int],
    ) -> None:
        result = await self._extract(settings, auth_provider, pages=pages)

        assert result["error"]["code"] == "PDF_EXTRACTION_FAILED"
        assert result["error"]["outcome"] == {"reason": "invalid_pages"}
        assert not http_mock.calls.called

    async def test_invalid_argument_combinations_fail_before_any_request(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        tools = _register_and_get_tools(settings, auth_provider)
        missing = decode_response(await tools["attachment"](action="extract_text"))
        wrong_action = decode_response(
            await tools["attachment"](
                action="download", sys_id=ATTACHMENT_SYS_ID, pages=[1]
            )
        )
        extra = await self._extract(settings, auth_provider, table="incident")

        assert missing["error"]["missing_arguments"] == ["sys_id"]
        assert wrong_action["error"]["code"] == "INVALID_REQUEST"
        assert extra["error"]["code"] == "INVALID_REQUEST"
        assert not http_mock.calls.called


# ---------------------------------------------------------------------------
# attachment_write — 6 tests
# ---------------------------------------------------------------------------


class TestUnifiedAttachmentWrite:
    """Tests for the unified ``attachment_write`` action-dispatching tool."""

    @pytest.mark.asyncio()
    async def test_upload_action_remains_gated_in_production(
        self,
        prod_settings: Settings,
        prod_auth_provider: OAuthPKCEProvider,
    ) -> None:
        """The opt-in write group retains runtime production gating."""
        tools = _register_and_get_tools(prod_settings, prod_auth_provider)
        result = decode_response(
            await preview_and_apply(
                tools,
                "attachment_preview",
                action="upload",
                table="incident",
                table_sys_id=TABLE_SYS_ID,
                file_name="hello.txt",
                content_base64=base64.b64encode(b"hello").decode("ascii"),
            ),
        )

        assert result["status"] == "error"
        assert "production" in result["error"]["message"].lower()
        assert not http_mock.calls.called

    @pytest.mark.asyncio()
    async def test_upload_action_creates_attachment(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """The upload action decodes content and posts via the attachment API."""
        http_mock.get(f"{BASE_URL}/api/now/table/incident/{TABLE_SYS_ID}").respond(
            200,
            json={"result": {"sys_id": TABLE_SYS_ID}},
        )
        route = http_mock.post(f"{BASE_URL}/api/now/attachment/file").mock(
            return_value=httpx2.Response(201, json={"result": _metadata()}),
        )

        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await preview_and_apply(
                tools,
                "attachment_preview",
                action="upload",
                table="incident",
                table_sys_id=TABLE_SYS_ID,
                file_name="hello.txt",
                content_base64=base64.b64encode(b"hello").decode("ascii"),
                content_type="text/plain",
            ),
        )

        assert result["status"] == "success"
        assert result["data"]["sys_id"] == ATTACHMENT_SYS_ID
        assert route.calls.last is not None
        assert route.calls.last.request.content == b"hello"

    @pytest.mark.asyncio()
    async def test_upload_action_missing_args_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """The upload action requires table, table_sys_id, file_name, content_base64."""
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await preview_and_apply(
                tools,
                "attachment_preview",
                action="upload",
                table="incident",
                table_sys_id=TABLE_SYS_ID,
                content_base64=base64.b64encode(b"hello").decode("ascii"),
            ),
        )

        assert result["status"] == "error"
        assert "file_name" in result["error"]["message"]

    @pytest.mark.asyncio()
    async def test_upload_oversize_returns_error(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """Uploads whose base64 decodes above the cap are rejected before HTTP."""
        oversized_b64 = base64.b64encode(b"x" * (MAX_ATTACHMENT_BYTES + 1)).decode(
            "ascii"
        )

        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await preview_and_apply(
                tools,
                "attachment_preview",
                action="upload",
                table="incident",
                table_sys_id=TABLE_SYS_ID,
                file_name="hello.txt",
                content_base64=oversized_b64,
            ),
        )

        assert result["status"] == "error"
        assert "exceeds the maximum supported size" in result["error"]["message"]

    @pytest.mark.asyncio()
    async def test_delete_action_removes_attachment(
        self, settings: Settings, auth_provider: OAuthPKCEProvider
    ) -> None:
        """The delete action looks up metadata then issues DELETE."""
        http_mock.get(f"{BASE_URL}/api/now/attachment/{ATTACHMENT_SYS_ID}").mock(
            return_value=httpx2.Response(200, json={"result": _metadata()}),
        )
        delete_route = http_mock.delete(
            f"{BASE_URL}/api/now/attachment/{ATTACHMENT_SYS_ID}"
        ).mock(
            return_value=httpx2.Response(204),
        )

        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await preview_and_apply(
                tools, "attachment_preview", action="delete", sys_id=ATTACHMENT_SYS_ID
            ),
        )

        assert result["status"] == "success"
        assert result["data"]["deleted"] is True
        assert delete_route.called

    @pytest.mark.asyncio()
    async def test_delete_action_missing_sys_id_returns_error(
        self,
        settings: Settings,
        auth_provider: OAuthPKCEProvider,
    ) -> None:
        """The delete action requires a sys_id."""
        tools = _register_and_get_tools(settings, auth_provider)
        result = decode_response(
            await preview_and_apply(tools, "attachment_preview", action="delete")
        )

        assert result["status"] == "error"
        assert "sys_id" in result["error"]["message"]
