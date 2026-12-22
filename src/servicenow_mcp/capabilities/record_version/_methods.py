"""Method-name candidates from JavaScript declarations at the start of a line."""

import re
from typing import Final

_NAME: Final[str] = r"([A-Za-z_$][\w$]*)"
_PROPERTY: Final[re.Pattern[str]] = re.compile(
    rf"""^[ \t]*(['"]?){_NAME}\1[ \t]*:[ \t]*(?:async[ \t]+)?function\b""", re.MULTILINE
)
_FUNCTION: Final[re.Pattern[str]] = re.compile(
    rf"^[ \t]*(?:async[ \t]+)?function\b[ \t]*\*?[ \t]*{_NAME}[ \t]*\(", re.MULTILINE
)
# The opening brace separates a method declaration from a plain call.
_SHORTHAND: Final[re.Pattern[str]] = re.compile(
    rf"^[ \t]*(?:(?:static|async|get|set)[ \t]+)*\*?[ \t]*{_NAME}[ \t]*\([^()]*\)\s*\{{",
    re.MULTILINE,
)
_CONTROL_WORDS: Final[frozenset[str]] = frozenset(
    {"catch", "for", "function", "if", "switch", "while", "with"}
)


def method_candidates(script: str) -> set[str]:
    """Return declared names; text inside comments or strings can also match."""
    names: set[str] = {match[2] for match in _PROPERTY.finditer(script)}
    names.update(_FUNCTION.findall(script))
    names.update(_SHORTHAND.findall(script))
    return names - _CONTROL_WORDS
