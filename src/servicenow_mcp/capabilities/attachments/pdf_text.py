"""PDF text extraction through a local Poppler ``pdftotext`` process.

Document text and extractor diagnostics never reach errors or logs. A failure
carries a stable ``outcome.reason`` instead.
"""

import asyncio
import shutil
from itertools import pairwise
from typing import TYPE_CHECKING, Any, NoReturn

from servicenow_mcp.capabilities.contracts import CapabilityError

if TYPE_CHECKING:
    from asyncio.subprocess import Process

DEFAULT_PAGE_COUNT = 10
MAX_PAGE_SPAN = 20
MAX_OUTPUT_BYTES = 1024 * 1024
EXTRACTION_TIMEOUT_SECONDS = 10.0

# pdftotext parses page numbers as C ints and silently wraps larger values to
# another page.
_MAX_PAGE_NUMBER = 2**31 - 1
_READ_CHUNK_BYTES = 64 * 1024

_EXIT_OPEN_FAILED = 1
_EXIT_NOT_PERMITTED = 3
_EXIT_PAGE_RANGE = 99


def fail(reason: str, message: str, **details: int) -> NoReturn:
    """Raise ``PDF_EXTRACTION_FAILED`` with a stable, content-free reason."""
    raise CapabilityError(
        message, "PDF_EXTRACTION_FAILED", outcome={"reason": reason, **details}
    )


def _unavailable() -> CapabilityError:
    return CapabilityError(
        "PDF text extraction needs the Poppler program pdftotext on the MCP server's PATH. "
        "Use action='download' to read the file instead.",
        "PDF_EXTRACTOR_UNAVAILABLE",
    )


def find_extractor() -> str:
    """Return the ``pdftotext`` path or raise ``PDF_EXTRACTOR_UNAVAILABLE``."""
    binary = shutil.which("pdftotext")
    if binary is None:
        raise _unavailable()
    return binary


def validate_pages(pages: list[int] | None) -> None:
    """Reject a page selection that one bounded extraction cannot serve."""
    if pages is None:
        return
    if (
        not pages
        or pages[0] < 1
        or pages[-1] > _MAX_PAGE_NUMBER
        or any(following <= page for page, following in pairwise(pages))
        or pages[-1] - pages[0] >= MAX_PAGE_SPAN
    ):
        fail(
            "invalid_pages",
            "pages must be a non-empty list of unique page numbers in ascending order, starting at 1. "
            f"The first and last page must be within one range of {MAX_PAGE_SPAN} pages.",
        )


async def extract_text(
    binary: str, content: bytes, pages: list[int] | None
) -> tuple[dict[str, Any], list[str] | None, dict[str, Any] | None]:
    """Return ``(data, warnings, truncation)`` for validated ``pages``."""
    if not content.startswith(b"%PDF-"):
        fail("not_pdf", "The attachment content is not a PDF file.")

    first, last = (pages[0], pages[-1]) if pages else (1, DEFAULT_PAGE_COUNT)
    try:
        async with asyncio.timeout(EXTRACTION_TIMEOUT_SECONDS):
            exit_code, output = await _run(binary, content, first, last)
    except TimeoutError:
        fail(
            "timeout",
            f"PDF text extraction exceeded {EXTRACTION_TIMEOUT_SECONDS:g} seconds. Request fewer pages.",
        )
    if output is None:
        fail(
            "output_too_large",
            f"The extracted text exceeds {MAX_OUTPUT_BYTES} bytes. Request fewer pages.",
        )
    if exit_code:
        _raise_for_exit_code(exit_code, content)

    # pdftotext ends every page with a form feed and drops form feeds from page text.
    texts = output.decode("utf-8", errors="replace").split("\f")[:-1]
    page_count = first + len(texts) - 1
    if pages and last > page_count:
        fail(
            "page_out_of_range",
            "A requested page is after the last page of the PDF.",
            page_count=page_count,
        )

    selected = pages or range(first, page_count + 1)
    extracted = [{"page": page, "text": texts[page - first]} for page in selected]
    without_text = [item["page"] for item in extracted if not str(item["text"]).strip()]
    return (
        {"pages": extracted, "pages_without_text": without_text},
        [
            "pages_without_text lists blank, image-only, or unreadable pages. OCR was not performed."
        ]
        if without_text
        else None,
        {"reason": "default_page_limit", "next_page": last + 1, "more_pages": "unknown"}
        if pages is None and page_count == last
        else None,
    )


def _raise_for_exit_code(exit_code: int, content: bytes) -> NoReturn:
    if exit_code == _EXIT_PAGE_RANGE:
        fail(
            "page_out_of_range",
            "The first requested page is after the last page of the PDF.",
        )
    # An encrypted PDF names /Encrypt in its trailer, which is never encrypted.
    if exit_code == _EXIT_NOT_PERMITTED or (
        exit_code == _EXIT_OPEN_FAILED and b"/Encrypt" in content
    ):
        fail(
            "encrypted", "The PDF is encrypted or does not permit copying of its text."
        )
    if exit_code == _EXIT_OPEN_FAILED:
        fail("unreadable_pdf", "The PDF is damaged and cannot be opened.")
    fail("extractor_failed", "The PDF text extractor stopped unexpectedly.")


async def _run(
    binary: str, content: bytes, first: int, last: int
) -> tuple[int | None, bytes | None]:
    """Run one extraction. Output is ``None`` when it exceeds the byte limit."""
    try:
        process = await asyncio.create_subprocess_exec(
            binary,
            "-layout",
            "-enc",
            "UTF-8",
            "-f",
            str(first),
            "-l",
            str(last),
            "-",
            "-",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        raise _unavailable() from None

    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(_feed(process, content))
            output = await _read_bounded(process)
            if output is None:
                # Unblocks the feeder, which waits for the process to read.
                _kill(process)
        await process.wait()
    finally:
        _kill(process)
        # Drains the pipes and reaps the process, also when this call is cancelled again.
        await asyncio.shield(process.communicate())
    return process.returncode, output


def _kill(process: Process) -> None:
    if process.returncode is None:
        process.kill()


async def _feed(process: Process, content: bytes) -> None:
    stdin = process.stdin
    if stdin is None:
        raise RuntimeError("pdftotext was started without a stdin pipe")
    try:
        stdin.write(content)
        await stdin.drain()
    except BrokenPipeError, ConnectionResetError:
        # The process stopped reading. Its exit code gives the reason.
        pass
    finally:
        stdin.close()


async def _read_bounded(process: Process) -> bytes | None:
    stdout = process.stdout
    if stdout is None:
        raise RuntimeError("pdftotext was started without a stdout pipe")
    output = bytearray()
    while chunk := await stdout.read(_READ_CHUNK_BYTES):
        output += chunk
        if len(output) > MAX_OUTPUT_BYTES:
            return None
    return bytes(output)
