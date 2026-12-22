"""Statically visible class names in script text; never evidence of execution."""

import re
from typing import Final

_NEW_CLASS: Final[re.Pattern[str]] = re.compile(
    r"\bnew\s+([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*\("
)
# Forms that can load a class whose name the text does not establish.
_DYNAMIC: Final[re.Pattern[str]] = re.compile(
    r"\bnew\s*\(|\bnew\s+[A-Za-z_$][\w$.]*\s*\[|\beval\s*\(|\bgs\.include\s*\("
    r"|\bnew\s+(?:Function|GlideAjax|GlideEvaluator|GlideScopedEvaluator)\s*\("
)
_NATIVE: Final[frozenset[str]] = frozenset(
    {
        *("Array", "ArrayBuffer", "Blob", "Boolean", "CustomEvent", "DOMParser"),
        *("DataView", "Date", "Error", "Event", "File", "FileReader", "FormData"),
        *("Function", "Headers", "Image", "Intl", "Map", "MutationObserver"),
        *("Number", "Object", "Promise", "Proxy", "RangeError", "RegExp"),
        *("Request", "Set", "String", "SyntaxError", "TypeError", "URL"),
        *("URLSearchParams", "Uint8Array", "WeakMap", "WeakSet", "XMLHttpRequest"),
        *("GlideAggregate", "GlideAjax", "GlideDate", "GlideDateTime"),
        *("GlideDialogWindow", "GlideDuration", "GlideEmailOutbound"),
        *("GlideEvaluator", "GlideFilter", "GlideModal", "GlideRecord"),
        *("GlideRecordSecure", "GlideSchedule", "GlideScopedEvaluator"),
        *("GlideSysAttachment", "GlideTime", "XMLDocument", "XMLDocument2"),
    }
)


def class_candidates(script: str) -> list[str]:
    """Return distinct names from literal `new Name(` expressions, sorted."""
    return sorted(set(_NEW_CLASS.findall(script)))


def external_class_candidates(script: str) -> list[str]:
    """Drop native constructors and classes that the same script declares."""
    return [
        name
        for name in class_candidates(script)
        if name not in _NATIVE and not _declares(script, name)
    ]


def has_dynamic_reference(script: str) -> bool:
    return _DYNAMIC.search(script) is not None


def _declares(script: str, name: str) -> bool:
    if "." in name:
        return False
    escaped = re.escape(name)
    # Anchor to the line start so prose in a comment does not hide a dependency.
    return (
        re.search(
            rf"^[ \t]*(?:function[ \t]+{escaped}[ \t]*\("
            rf"|class[ \t]+{escaped}[ \t]*(?:\{{|extends\b)"
            rf"|(?:(?:var|let|const)[ \t]+)?{escaped}[ \t]*=[ \t]*"
            r"(?:Class\.create|function|class)\b)",
            script,
            re.MULTILINE,
        )
        is not None
    )
