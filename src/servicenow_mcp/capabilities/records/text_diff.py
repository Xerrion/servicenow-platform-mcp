"""Bounded unified diffs of already masked field text."""

from difflib import unified_diff
from io import StringIO
from typing import Any, Final

MAX_DIFF_BYTES: Final[int] = 32 * 1024


def text_diff(
    name: str, old: str | None, new: str | None, context: int
) -> dict[str, Any]:
    """Diff two field texts; None marks a side without the field, unlike empty text."""
    if old == new:
        return {"format": "unified_diff", "diff": "", "truncated": False}
    # Split on LF only: preserve CRLF and literal Unicode separators in scripts.
    lines = unified_diff(
        StringIO(old or "").readlines(),
        StringIO(new or "").readlines(),
        fromfile="/dev/null" if old is None else f"a/{name}",
        tofile="/dev/null" if new is None else f"b/{name}",
        n=context,
    )
    remaining = MAX_DIFF_BYTES
    parts = []
    truncated = False
    for line in lines:
        if len(line) > remaining:
            truncated = True
            break
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        size = len(line.encode("utf-8"))
        if size > remaining:
            truncated = True
            break
        parts.append(line)
        remaining -= size
    return {"format": "unified_diff", "diff": "".join(parts), "truncated": truncated}
