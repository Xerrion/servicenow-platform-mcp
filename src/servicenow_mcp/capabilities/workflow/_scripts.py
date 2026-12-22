"""Byte budgets for workflow script text."""

from dataclasses import dataclass
from typing import Final

MAX_SCRIPT_BYTES: Final[int] = 32 * 1024
MAX_TOTAL_SCRIPT_BYTES: Final[int] = 128 * 1024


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
