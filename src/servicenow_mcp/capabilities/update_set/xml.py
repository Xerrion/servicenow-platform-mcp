"""Read the primary record of a serialized update without resolving DTDs."""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from hashlib import sha256
from typing import Never

_MAX_PAYLOAD_BYTES = 2 * 1024 * 1024
_XML_ENCODING = re.compile(r"""\ufeff?<\?xml\s[^?]*\bencoding\s*=\s*['"]([^'"]+)['"]""")
OBJECT_NAME = re.compile(r"([a-z0-9_]+)_([0-9a-f]{32})")
_XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
WRITE_ACTIONS = ("INSERT_OR_UPDATE", "INSERT", "UPDATE")
_RELATED_ACTIONS = (
    *WRITE_ACTIONS,
    "DELETE",
    "DELETE_MULTIPLE",
    "delete_multiple",
    None,
)


@dataclass(frozen=True, slots=True)
class SerializedRecord:
    """The primary record of one payload, without its related sibling records."""

    operation: str
    fields: dict[str, str]
    # Columns with nested XML have no plain stored text to compare.
    structured: list[str]
    related: int


class _RecordBuilder(ET.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> Never:
        # Reject the DTD before the parser processes any entity declarations.
        # Declaration-like text in a script's CDATA is ordinary field content.
        raise ET.ParseError("Document types are not supported.")


def _primary_record(root: ET.Element, table: str) -> ET.Element | None:
    if (
        root.tag != "record_update"
        or root.get("table", table) != table
        or (root.text or "").strip()
    ):
        return None

    primary = None
    for child in root:
        if (child.text or "").strip() or (child.tail or "").strip():
            return None
        if child.tag == table:
            # A second record for the same table is ambiguous even with another ID.
            if primary is not None:
                return None
            primary = child
            continue
        # Related tables can have independent operations, including bulk deletes.
        # Accept only sibling records, never wrappers around a nested primary.
        if (
            not re.fullmatch(r"[a-z0-9_]+", child.tag)
            or child.tag == "record_update"
            or child.get("action") not in _RELATED_ACTIONS
            or any(
                len(field) or "action" in field.attrib or (field.tail or "").strip()
                for field in child
            )
        ):
            return None
    return primary


def payload_digest(payload: str) -> bytes | None:
    """Fingerprint the original UTF-8 payload, never a reserialized XML tree."""
    if not payload or len(payload) > _MAX_PAYLOAD_BYTES:
        return None
    encoded = payload.encode("utf-8")
    return sha256(encoded).digest() if len(encoded) <= _MAX_PAYLOAD_BYTES else None


def parse_update(
    payload: str, table: str, record_id: str, action: str
) -> tuple[dict[str, str], int] | None:
    """Return the primary record's direct fields and the excluded sibling count."""
    if action not in WRITE_ACTIONS and action != "DELETE":
        return None
    record = parse_record(payload, table, record_id, action)
    return None if record is None else (record.fields, record.related)


def parse_record(
    payload: str, table: str, record_id: str, action: str | None = None
) -> SerializedRecord | None:
    """Read one identified record; without action, the record must declare its own."""
    if not isinstance(payload, str) or not payload or len(payload) > _MAX_PAYLOAD_BYTES:
        return None
    try:
        if not payload.isascii() and len(payload.encode("utf-8")) > _MAX_PAYLOAD_BYTES:
            return None
        declaration = _XML_ENCODING.match(payload)
        if declaration and declaration[1].lower() not in ("utf-8", "utf8"):
            return None
        parser = ET.XMLParser(encoding="utf-8", target=_RecordBuilder())
        root = ET.fromstring(payload, parser=parser)
    except UnicodeEncodeError, ET.ParseError:
        return None

    record = _primary_record(root, table)
    if record is None:
        return None
    if action is None:
        action = record.get("action")
        if action not in WRITE_ACTIONS and action != "DELETE":
            return None
    elif action == "DELETE" and record.get("action") != "DELETE":
        return None
    # INSERT_OR_UPDATE can accompany a more specific INSERT or UPDATE, but
    # conflicting operations and unknown actions are not positive evidence.
    operation = action
    for declared in (root.get("action"), record.get("action")):
        if declared is None or declared == operation:
            continue
        if operation == "DELETE" or declared not in WRITE_ACTIONS:
            return None
        if operation == "INSERT_OR_UPDATE":
            operation = declared
        elif declared != "INSERT_OR_UPDATE":
            return None

    fields: dict[str, str] = {}
    structured = []
    seen = set()
    for field in record:
        if (
            field.tag in seen
            or field.tag in (table, "record_update")
            or "action" in field.attrib
            or field.get("truncated") in ("true", "1")
            or field.get(_XSI_NIL) in ("true", "1")
            or (field.tail or "").strip()
        ):
            return None
        seen.add(field.tag)
        if len(field):
            # Structured columns have no plain stored text. Omit them so a
            # requested complex value stays unverified, even if its text is empty.
            if any(
                node.tag in (table, "record_update") or "action" in node.attrib
                for node in field.iter()
            ):
                return None
            structured.append(field.tag)
            continue
        fields[field.tag] = field.text or ""
    if fields.get("sys_id") != record_id:
        return None
    # Empty siblings are cleanup instructions (for example delete_multiple) and carry no record content.
    related = sum(1 for sibling in root if sibling is not record and len(sibling))
    return SerializedRecord(operation, fields, structured, related)
