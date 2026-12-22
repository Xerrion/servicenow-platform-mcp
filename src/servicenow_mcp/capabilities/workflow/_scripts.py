"""Byte budgets and class-name candidates for workflow script text."""

import re
from dataclasses import dataclass
from typing import Final

MAX_SCRIPT_BYTES: Final[int] = 32 * 1024
MAX_TOTAL_SCRIPT_BYTES: Final[int] = 128 * 1024
_NEW_CLASS: Final[re.Pattern[str]] = re.compile(
    r"\bnew\s+([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*\("
)


def class_candidates(script: str) -> list[str]:
    """Return distinct names from literal `new Name(` expressions, sorted."""
    return sorted(set(_NEW_CLASS.findall(script)))


@dataclass
class ScriptBudget:
    """Bound each script and the total script text returned by one call."""

    remaining: int = MAX_TOTAL_SCRIPT_BYTES
    exhausted: bool = False

    def take(self, script: str) -> tuple[str, bool] | None:
        """Return the text that fits and whether it was cut, or None when spent.

        `exhausted` becomes true once the total budget, not the per-script limit,
        cuts or drops a script.
        """
        allowance = min(MAX_SCRIPT_BYTES, self.remaining)
        raw = script.encode()
        if len(raw) <= allowance:
            self.remaining -= len(raw)
            return script, False
        self.exhausted = self.exhausted or allowance < MAX_SCRIPT_BYTES
        if allowance <= 0:
            return None
        cut = raw[:allowance].decode(errors="ignore")
        self.remaining -= len(cut.encode())
        if not cut:
            return None
        return cut, True
