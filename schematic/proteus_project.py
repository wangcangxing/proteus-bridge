"""Conservative, offline Proteus project edits. Python standard library only.

Supported: single-sheet (``ROOT``) projects whose CDB container uses any of the
observed CDB versions 2 to 7. The exact record widths of each container are not
taken from the version number: they are detected by walking the entity and
property tables and are only accepted when the walk consumes the member
exactly. Edits preserve byte lengths and all unrecognised bytes; the detected
layout is stored so that saving reproduces it byte for byte.

This is an experimental file adapter, not a complete description of the
Proteus format.
"""
import argparse
import json
import re
import struct
import zipfile
from pathlib import Path

import paths


class UnsupportedFormat(ValueError):
    """Raised when a project uses a container the adapter cannot decode."""


def _need(condition, message):
    if not condition:
        raise UnsupportedFormat(message)


def _lp(data, offset):
    _need(0 <= offset < len(data), "String outside member")
    size = data[offset]
    # ponytail: short ASCII strings only; decode extended string lengths when needed.
    _need(size < 255 and offset + 1 + size <= len(data), "Unsupported string length")
    start = offset + 1
    raw = bytes(data[start:start + size])
    _need(all(x in (9, 10, 13) or 32 <= x < 127 for x in raw), "Non-ASCII field")
    return raw.decode("ascii"), (start, start + size), start + size


def _raw_lp(data, offset):
    """Return the raw bytes and end offset of one length-prefixed string."""
    _need(0 <= offset < len(data), "String outside member")
    size = data[offset]
    _need(size < 255 and offset + 1 + size <= len(data), "Unsupported string length")
    return bytes(data[offset + 1:offset + 1 + size]), offset + 1 + size


# --- CDB layout detection -------------------------------------------------

#: Entity header widths observed in the wild: v2..v4 use 3 dwords
#: (index, kind, object id), v5+ use 4 (index, kind, zero, object id).
ENTITY_HEADER_WIDTHS = (3, 4)
#: Property header widths: v2..v4 use 3 dwords (id, sheet, zero), later
#: containers use 4 or 5.
PROPERTY_HEADER_WIDTHS = (3, 4, 5)
#: The bridge between the entity and property tables opens with three ones and
#: stores the number of property records in its fourth dword.
BRIDGE_PREFIX = (1, 1, 1)
#: Some containers finish the property table with four zero bytes.
PROPERTY_TERMINATORS = (0, 4)
#: The entity table follows the sheet header after a variable run of sheet
#: records, so its offset is searched rather than computed.
TABLE_SEARCH = 320


def _valid_auxiliary(value):
    """True for the observed entity auxiliary words: -1, 0, or a section ordinal."""
    return value == 0xFFFFFFFF or value <= 0xFF


def _base_reference(reference):
    """The part reference without a multi-section suffix (U25:A -> U25)."""
    return reference.split(":", 1)[0]


def _walk_entities(data, table, header, allow_empty=False):
    """Walk ``count`` entity records starting at ``table``.

    Returns ``(records, order, end)`` or raises ``UnsupportedFormat``.
    ``records`` maps a non-empty unique reference to its decoded fields and
    ``order`` is the stored sequence of ``(reference, record)`` pairs, so
    duplicate or empty references stay addressable. Pin order is preserved.
    """
    _need(table + 4 <= len(data), "Truncated CDB entity count")
    count = struct.unpack_from("<I", data, table)[0]
    if allow_empty and count == 0:
        return {}, [], table + 4
    _need(0 < count <= 30000, f"Implausible CDB entity count {count}")
    position, records, order = table + 4, {}, []
    previous = 0
    for index in range(count):
        _need(position + 4 * header <= len(data), "Truncated CDB entity header")
        fields = struct.unpack_from(f"<{header}I", data, position)
        position += 4 * header
        stored_index, kind = fields[0], fields[1]
        object_id = fields[-1]
        _need(kind == 2, f"Unsupported CDB entity kind {kind}")
        # Stored indices are object identifiers, not a dense counter: they are
        # positive and increasing, but deletions leave gaps.
        _need(0 < stored_index <= 0x7FFFFFFF and stored_index > previous,
              "CDB entity identifiers are not increasing")
        previous = stored_index
        # A three-dword header stores (index, kind, object id); the four-dword
        # form inserts a zero word, so the object id is always the last field.
        reference, _, position = _lp(data, position)
        _need(position + 4 <= len(data), "Truncated CDB entity pin count")
        pin_count = struct.unpack_from("<I", data, position)[0]
        position += 4
        _need(pin_count < 512, "Unsupported CDB entity pin count")
        pins = []
        for _ in range(pin_count):
            name, _, position = _lp(data, position)
            number, _, position = _lp(data, position)
            pins.append((name, number))
        # The tail opens with a length-prefixed opaque blob (empty in older
        # containers), then the owning property index and an auxiliary word.
        # Some devices carry a non-empty blob (pin/simulation data of a model
        # device); it is preserved verbatim.
        _need(position + 4 <= len(data), "Truncated CDB entity tail")
        blob_length = struct.unpack_from("<I", data, position)[0]
        position += 4
        _need(blob_length <= 65535 and position + blob_length + 8 <= len(data),
              "Unsupported CDB entity tail")
        blob = bytes(data[position:position + blob_length])
        position += blob_length
        property_index, auxiliary = struct.unpack_from("<2I", data, position)
        position += 8
        # Native ADI property edits change this auxiliary tail word from -1 to
        # 0 on the edited entity. Multi-section parts store the section ordinal
        # (0, 1, 2, ...) here instead.
        _need(_valid_auxiliary(auxiliary), "Unsupported CDB entity auxiliary word")
        record = {"index": stored_index, "object_id": object_id, "pins": pins,
                  "property_index": property_index, "auxiliary": auxiliary,
                  "pin_count": pin_count, "blob": blob}
        if reference:
            _need(reference not in records, "Duplicate CDB entity reference")
            records[reference] = record
        order.append((reference, record))
    return records, order, position


def _walk_properties(data, position, header, count):
    """Walk ``count`` property records; accept only an exact end of member.

    Each record's first dword repeats the property index of the entity it
    belongs to. That index is sparse in real files (pseudo entities consume
    indices without owning a record), so it only has to increase.
    """
    records, order = [], []
    previous = 0
    for index in range(count):
        _need(position + 4 * header <= len(data), "Truncated CDB property header")
        fields = struct.unpack_from(f"<{header}I", data, position)
        position += 4 * header
        _need(0 < fields[0] < 30000 and fields[0] > previous,
              "CDB property index is not increasing")
        previous = fields[0]
        reference, span, position = _lp(data, position)
        value, _, position = _lp(data, position)
        device, _, position = _lp(data, position)
        package, _, position = _lp(data, position)
        _need(position + 4 <= len(data), "Truncated CDB property length")
        length = struct.unpack_from("<I", data, position)[0]
        position += 4
        _need(5 <= length and position + length - 4 <= len(data), "Invalid CDB property length")
        blob = bytes(data[position:position + length - 4])
        position += length - 4
        _need(blob.endswith(b"\0"), "Unterminated CDB properties")
        try:
            properties = blob[:-1].decode("ascii")
        except UnicodeDecodeError as exc:
            raise UnsupportedFormat("Non-ASCII CDB properties") from exc
        records.append({"instance_id": fields[0], "ref": reference, "value": value,
                        "device": device, "package": package, "properties_raw": properties,
                        "value_span": span,
                        # Dwords after the record index are opaque bookkeeping
                        # that differs between files; keep them for rewriting.
                        "header_rest": list(fields[1:])})
        order.append(reference)
    return records, order, position


def _accepts_terminator(data, position, terminator):
    """True when exactly ``terminator`` bytes remain and all of them are zero."""
    if position + terminator != len(data):
        return False
    return terminator == 0 or bytes(data[position:position + terminator]) == b"\0" * terminator


def _measure_property_end(data, position, header, count):
    """Return the offset just past ``count`` property records, or raise."""
    for _ in range(count):
        _need(position + 4 * header <= len(data), "Truncated CDB property header")
        position += 4 * header
        for _ in range(4):
            _need(position < len(data), "Truncated CDB property string")
            position += 1 + data[position]
        _need(position + 4 <= len(data), "Truncated CDB property length")
        length = struct.unpack_from("<I", data, position)[0]
        pos_after = position + 4 + length - 4
        _need(4 <= length and pos_after <= len(data), "Invalid CDB property length")
        position = pos_after
    return position


def _try_layout(data, table, entity_header):
    """Attempt one complete reading of the CDB starting at ``table``.

    Returns a layout dictionary, or None when any step fails. Acceptance needs
    the entity walk, a bridge opening with three ones whose fourth dword is the
    property-record count, and a property table that consumes the rest of the
    member exactly (allowing a four-byte zero terminator).
    """
    try:
        entities, entity_order, entity_end = _walk_entities(data, table, entity_header, True)
    except (UnsupportedFormat, struct.error):
        return None
    if entity_end + 16 > len(data):
        return None
    bridge = struct.unpack_from("<4I", data, entity_end)
    if bridge[:3] != BRIDGE_PREFIX:
        return None
    property_count = bridge[3]
    # A property record's own index field names the entity that owns it: it
    # repeats that entity's property index. The indices are sparse in real
    # files, because entities such as pseudo placements take an index without
    # storing a property record, so only uniqueness and ordering are required.
    # Several entities may share one property index: the sections of a
    # multi-section part (U25:A .. U25:D) own one property record whose
    # reference is the base name (U25).
    indexed = {}
    for reference, record in entity_order:
        index = record["property_index"]
        if not index:
            continue
        indexed.setdefault(index, []).append((reference, record))
    if not 0 <= property_count <= max(len(entities), 1):
        return None
    # The bridge count is authoritative; a container that stores one record per
    # entity instead is also tolerated when the two disagree.
    totals = [property_count]
    if property_count != len(indexed) and len(indexed) <= len(entities):
        totals.append(len(indexed))
    # An empty sheet stores no property records at all; the bridge then ends the
    # member directly, optionally followed by the container's zero terminator.
    if not entities and not property_count:
        for terminator in PROPERTY_TERMINATORS:
            if _accepts_terminator(data, entity_end + 16, terminator):
                return {
                    "version": version_of(data),
                    "sub_version": struct.unpack_from("<I", data, 4)[0],
                    "sheet_count": struct.unpack_from("<I", data, 8)[0],
                    "title": None, "table_offset": table,
                    "entity_header": entity_header,
                    "bridge": tuple(bridge), "bridge_length": 16,
                    "property_count": 0, "count_from_bridge": True,
                    "property_header": 5, "property_start": entity_end + 16,
                    "entity_end": entity_end, "property_end": entity_end + 16,
                    "terminator": terminator,
                    "entities": {}, "entity_order": [],
                    "entities_by_reference": {},
                    "properties": [], "property_order": [],
                }
    for total in totals:
        if total == 0:
            continue
        for property_header in PROPERTY_HEADER_WIDTHS:
            start = entity_end + 16
            try:
                properties, property_order, end = _walk_properties(
                    data, start, property_header, total)
                measured = _measure_property_end(data, start, property_header, total)
            except (UnsupportedFormat, struct.error):
                continue
            if measured != end:
                continue
            for terminator in PROPERTY_TERMINATORS:
                if not _accepts_terminator(data, end, terminator):
                    continue
                # Every record must name an entity, and the pairing must cover
                # exactly the entities that carry a property index.
                if {record["instance_id"] for record in properties} - set(indexed):
                    continue
                expected = {}
                for index in sorted(indexed):
                    group = indexed[index]
                    base = _base_reference(group[0][0])
                    # Every section of one part must share the base reference,
                    # and a sectioned part must not also store the bare name.
                    if any(_base_reference(reference) != base for reference, _ in group):
                        expected = None
                        break
                    if len(group) > 1 and any(reference == base for reference, _ in group):
                        expected = None
                        break
                    # A multi-section group owns the base property record. A
                    # lone entity may carry its own sectioned name (a rebuilt
                    # single gate) or share the base record.
                    expected[index] = {base} if len(group) > 1 else {base, group[0][0]}
                if expected is None:
                    continue
                if total == len(indexed) and [record["instance_id"] for record in properties] != sorted(indexed):
                    continue
                if any(record["ref"] not in expected.get(record["instance_id"], ())
                       for record in properties):
                    continue
                # Entities without a property index are internal pseudo objects
                # (``P0000000E``); the schematic never names them, so they are
                # only addressable through their stored reference.
                by_reference = {}
                for reference, entity in entity_order:
                    index = entity["property_index"]
                    if index and index in indexed:
                        by_reference.setdefault(reference, entity)
                    elif reference:
                        by_reference.setdefault(reference, entity)
                return {
                    "version": version_of(data),
                    "sub_version": struct.unpack_from("<I", data, 4)[0],
                    "sheet_count": struct.unpack_from("<I", data, 8)[0],
                    "title": None, "table_offset": table,
                    "entity_header": entity_header,
                    "bridge": tuple(bridge), "bridge_length": 16,
                    "property_count": total, "count_from_bridge": total == property_count,
                    "property_header": property_header,
                    "property_start": start, "entity_end": entity_end,
                    "property_end": end, "terminator": terminator,
                    "entities": entities, "entity_order": entity_order,
                    "entities_by_reference": by_reference,
                    "properties": properties, "property_order": property_order,
                }
    return None


def version_of(data):
    """The CDB container version number."""
    return struct.unpack_from("<I", data, 0)[0]


def detect_layout(data):
    """Recover the ROOT CDB layout by walking it; returns a layout dictionary.

    Neither the entity-table offset nor the record widths are taken from the
    version number: every candidate reading is validated by consuming the whole
    member, so a coincidental alignment cannot be mistaken for a layout.
    """
    _need(len(data) >= 64, "Truncated CDB member")
    version, sub_version, sheet_count, reserved = struct.unpack_from("<4I", data, 0)
    _need(0 < version <= 8, f"Unsupported CDB version {version}")
    _need(reserved == 0, "Unsupported CDB header flags")
    _need(sheet_count >= 1, "Unsupported CDB sheet count")
    sheet_name, _, position = _lp(data, 16)
    _need(sheet_name.upper() == "ROOT", f"Only a ROOT sheet is supported, found {sheet_name!r}")
    # The sheet title is a second length-prefixed string; depending on the
    # container it sits right after the sheet name or at a fixed offset, so the
    # earliest readable candidate wins and the table search absorbs the rest.
    title, title_end = b"", position
    for offset in (position, 21, 50):
        if offset >= len(data) - 8:
            continue
        try:
            candidate, candidate_end = _raw_lp(data, offset)
        except UnsupportedFormat:
            continue
        if not all(32 <= byte < 127 for byte in candidate):
            continue
        title, title_end = candidate, candidate_end
        break
    accepted = []
    for table in range(title_end, min(len(data) - 8, title_end + TABLE_SEARCH)):
        for entity_header in ENTITY_HEADER_WIDTHS:
            layout = _try_layout(data, table, entity_header)
            if layout is not None:
                layout["title"] = title.decode("ascii") if title else ""
                accepted.append(layout)
    _need(accepted, "Cannot decode the ROOT CDB layout")
    # Prefer a reading that actually decodes instances; an empty table is only
    # believable when nothing else in the member matches.
    accepted.sort(key=lambda item: (-len(item["entities"]), not item["count_from_bridge"],
                                    item["entity_header"], item["table_offset"]))
    best = accepted[0]
    signatures = {(item["table_offset"], item["entity_header"], item["property_header"],
                   item["terminator"], item["property_count"]) for item in accepted}
    best["ambiguous"] = len(signatures) > 1
    best["candidates"] = len(accepted)
    return best


def layout_signature(layout):
    """A stable, human-readable description of a detected layout."""
    return (f"CDB v{layout['version']}.{layout['sub_version']} "
            f"title={layout['title']!r} table@{layout['table_offset']} "
            f"entity{layout['entity_header']}d bridge={layout['bridge_length']}B "
            f"property{layout['property_header']}d n={layout['property_count']} "
            f"terminator={layout['terminator']}")


def _cstring(data, offset):
    end = data.find(b"\0", offset, min(len(data), offset + 256))
    _need(end >= offset, "Unterminated style/font")
    raw = bytes(data[offset:end])
    _need(all(32 <= x < 127 for x in raw), "Invalid style/font")
    return raw.decode("ascii"), end + 1


def _text(data, offset, style):
    _need(offset < len(data) and data[offset] == 255, "Missing text marker")
    value, span, pos = _lp(data, offset + 1)
    _need(pos + 34 <= len(data), "Truncated text attributes")
    _need(data[pos + 13] in (0, 0x10) and data[pos + 31] == 0x20
          and data[pos + 32] == 0xFF, "Unknown text attribute layout")
    role = struct.unpack_from("<I", data, pos + 14)[0]
    _need(role == {"COMPONENT ID": 50, "COMPONENT VALUE": 53, "SUBCKT NAME": 49, "PROPERTIES": 48}[style],
          "Text role/style mismatch")
    font, end = _cstring(data, pos + 34)
    actual_style, end = _cstring(data, end)
    _need(font and actual_style == style, "Unexpected text style")
    _need(bytes(data[end:end + 4]) == b"\0" * 4, "Unknown text record suffix")
    return {"text": value, "span": span, "xy_offset": pos}, end + 4


def _dsn_component(data, offset):
    fields = []
    end = offset
    for index, style in enumerate(("COMPONENT ID", "COMPONENT VALUE", "COMPONENT VALUE", "PROPERTIES")):
        try:
            field, end = _text(data, end, style)
        except UnsupportedFormat:
            _need(index == 2, "Unsupported component text layout")
            field, end = _text(data, end, "SUBCKT NAME")
        fields.append(field)
    _need(end + 6 <= len(data), "Truncated component tail")
    length = struct.unpack_from("<I", data, end)[0]
    end += 4
    _need(length <= 65535, "Oversized component properties")
    if length != len(fields[3]["text"]):
        _need(end + length + 2 <= len(data), "Truncated component properties")
        fields[3]["display_text"] = fields[3]["text"]
        try:
            fields[3]["text"] = bytes(data[end:end + length]).decode("ascii")
        except UnicodeDecodeError as exc:
            raise UnsupportedFormat("Non-ASCII component properties") from exc
        end += length
    pin_count = struct.unpack_from("<H", data, end)[0]
    _need(0 < pin_count <= 256, "Unknown component tail")
    symbol, _, pos = _lp(data, end + 2)
    _need(symbol and pos + 33 <= len(data), "Truncated component instance")
    # The trailing 32-bit values point into connected wire records in Rescap.
    # Preserve this opaque connectivity data: moving does not reconnect pins.
    instance_id = struct.unpack_from("<I", data, pos + 12)[0]
    _need(instance_id > 0, "Invalid instance id")
    return {"fields": fields, "symbol": symbol, "xy_offset": pos, "pin_count": pin_count,
            "instance_id": instance_id, "dsn_record_start": offset}


class Project:
    """A single-sheet Proteus project with byte-preserving edits."""

    def __init__(self, path):
        self.path = Path(path).resolve()
        with zipfile.ZipFile(self.path) as archive:
            self._infos = archive.infolist()
            names = archive.namelist()
            _need(len(set(names)) == len(names), "Duplicate ZIP member names")
            _need(all(i.file_size <= 64 * 1024 * 1024 for i in self._infos), "Oversized ZIP member")
            _need(sum(i.file_size for i in self._infos) <= 128 * 1024 * 1024, "Oversized project")
            self._members = {i.filename: archive.read(i) for i in self._infos}
            self._comment = archive.comment
        _need({"ROOT.DSN", "ROOT.CDB", "PROJECT.XML"} <= self._members.keys(), "Not a supported project")
        self._dsn = bytearray(self._members["ROOT.DSN"])
        self._cdb = bytearray(self._members["ROOT.CDB"])
        self._layout = None
        self._parse()

    # -- container --------------------------------------------------------
    @property
    def layout(self):
        """The detected CDB layout description (a dictionary)."""
        _need(self._layout is not None, "Project has no decoded CDB layout")
        return self._layout

    def layout_signature(self):
        """A short human-readable description of the detected CDB layout."""
        return layout_signature(self.layout)

    def cdb_version(self):
        """The container version number stored in the CDB header."""
        return struct.unpack_from("<I", self._cdb, 0)[0]

    # -- parsing ----------------------------------------------------------
    def _parse(self):
        dsn, cdb = self._dsn, self._cdb
        _need(dsn.startswith(b"ISIS SCHEMATIC FILE\x1a"), "Unknown DSN header")
        layout = detect_layout(cdb)
        self._layout = layout
        self._properties_by_ref = {record["ref"]: record for record in layout["properties"]}
        self._properties_by_index = {record["instance_id"]: record
                                     for record in layout["properties"]}
        entities = layout["entities_by_reference"]
        self._instance_base = self._detect_instance_base()
        candidates = []
        # A candidate is accepted only after four complete typed text records,
        # an instance tail, and an exact independently decoded CDB record agree.
        for match in re.finditer(rb"\xff[\x01-\x3f][A-Z][A-Z0-9_+?\-]*", dsn):
            try:
                item = _dsn_component(dsn, match.start())
                ref, value, device, props = (f["text"] for f in item["fields"])
                _need(re.fullmatch(
                    r"[A-Z][A-Z0-9_+?\-]*[0-9][A-Z0-9_+?\-]*(?::[A-Z0-9]+)?", ref),
                    "Not a reference")
                record = entities.get(ref)
                _need(record is not None, "Component has no CDB entity")
                # Sections of a multi-section part (U25:A) own the property
                # record of their base part through the shared property index.
                other = self._properties_by_index.get(record["property_index"])
                _need(other is not None, "Component has no CDB properties")
                base = other["ref"]
                _need(ref == base or ref.startswith(base + ":"), "Component/property reference mismatch")
                needle = b"".join(bytes([len(s)]) + s.encode("ascii")
                                  for s in (base, value, device))
                found = cdb.find(needle)
                _need(found >= 24 and cdb.find(needle, found + 1) < 0, "Ambiguous/missing CDB component")
                _need((value, device, props) == (other["value"],
                      other["device"], other["properties_raw"]), "DSN/CDB fields disagree")
                item["ref"] = ref
                item["cdb_offset"] = found
                item["cdb"] = other
                item["entity"] = record
                item["instance_base"] = self._instance_base
                candidates.append(item)
            except (UnsupportedFormat, struct.error):
                continue
        if candidates:
            self._components = {item["ref"]: item for item in candidates}
            _need(len(self._components) == len(candidates), "Duplicate component references")
            counted = {record["instance_id"] for record in layout["properties"]}
            covered = {item["cdb"]["instance_id"] for item in candidates}
            _need(counted == covered,
                  "Not every CDB component has a supported DSN record")
        else:
            # A project with no instances is still a valid template.
            _need(not layout["properties"], "No supported components found")
            self._components = {}

    def _detect_instance_base(self):
        """Find where an instance's pin-to-wire references start.

        A placed component stores its instance header followed by one 32-bit
        wire reference per pin. The header length is not part of the container
        version, so it is measured: the base whose references point at real
        wire records at the pins' own coordinates is the right one.
        """
        dsn = self._dsn
        wires = set()
        root = dsn.find(b"ISIS CIRCUIT FILE\x1a\0")
        if root < 0:
            return 21
        body = dsn.find(b"OBJECT DATA\0", root)
        if body < 0:
            return 21
        body += 12
        end = dsn.find(b"ISIS CIRCUIT FILE\x1a\0", body)
        if end < 0:
            return 21
        # A plain native wire starts with this marker; its offset is the
        # "WIRE\0" tag minus 25 bytes. Detecting the tag alone is enough to
        # prove that a stored reference is a wire rather than random data.
        for match in re.finditer(b"WIRE\0", dsn[body:end]):
            offset = body + match.start() - 25
            if body <= offset and dsn[offset:offset + 6] == b"\0\x1d\0\0\0\0":
                wires.add(offset)
        if not wires:
            return 21
        best, best_score = 21, -1
        for base in (21, 25, 29):
            score = 0
            for position, count in self._component_offsets():
                for index in range(count):
                    at = position + base + 4 * index
                    if at + 4 > len(dsn):
                        break
                    target = struct.unpack_from("<I", dsn, at)[0]
                    if target and target in wires:
                        score += 1
            if score > best_score:
                best, best_score = base, score
        return best

    def _component_offsets(self):
        """Yield (xy_offset, pin_count) for every decodable placed instance."""
        for match in re.finditer(rb"\xff[\x01-\x3f][A-Z][A-Z0-9_+?\-]*", self._dsn):
            try:
                item = _dsn_component(self._dsn, match.start())
            except (UnsupportedFormat, struct.error):
                continue
            yield (item["xy_offset"], item["pin_count"])

    def _property_record(self, cdb, ref):
        for record in self._layout["properties"]:
            if record["ref"] == ref:
                return record
        return None

    # -- queries ----------------------------------------------------------
    def components(self):
        result = []
        for ref, item in self._components.items():
            x, y, rotation = struct.unpack_from("<iiI", self._dsn, item["xy_offset"])
            props = {}
            for line in item["cdb"]["properties_raw"].splitlines():
                line = line.strip().strip("{}")
                if "=" in line:
                    key, value = line.split("=", 1)
                    props[key] = value
            result.append({"ref": ref, "value": item["fields"][1]["text"],
                           "device": item["fields"][2]["text"], "symbol": item["symbol"],
                           "position": {"x": x, "y": y}, "rotation_raw": rotation,
                           "instance_id": item["instance_id"], "properties": props,
                           "properties_raw": item["cdb"]["properties_raw"]})
        return result

    def set_value(self, ref, value):
        item = self._components[ref]
        raw = value.encode("ascii")
        _need(raw and all(32 <= x < 127 for x in raw), "Value must be printable ASCII")
        spans = (item["fields"][1]["span"], item["cdb"]["value_span"])
        _need(all(len(raw) == end - start for start, end in spans),
              "Value must retain its encoded byte length; use native ADI for length changes")
        for data, (start, end) in zip((self._dsn, self._cdb), spans):
            data[start:end] = raw
        self._parse()
        return self

    def move(self, ref, dx, dy):
        """Translate symbol + its four text anchors in raw DSN units; wires stay put."""
        _need(type(dx) is int and type(dy) is int, "Offsets must be integers")
        item = self._components[ref]
        offsets = [item["xy_offset"]] + [f["xy_offset"] for f in item["fields"]]
        changes = []
        for offset in offsets:
            x, y = struct.unpack_from("<ii", self._dsn, offset)
            _need(-2**31 <= x + dx < 2**31 and -2**31 <= y + dy < 2**31, "Coordinate overflow")
            changes.append((offset, struct.pack("<ii", x + dx, y + dy)))
        for offset, value in changes:
            self._dsn[offset:offset + 8] = value
        self._parse()
        return self

    def save(self, path):
        """Write a new project. Never replace the source or an existing destination."""
        target = Path(path).resolve()
        _need(target != self.path, "Save must use a new project path")
        target.parent.mkdir(parents=True, exist_ok=True)
        members = dict(self._members, **{"ROOT.DSN": bytes(self._dsn), "ROOT.CDB": bytes(self._cdb)})
        with target.open("xb") as stream, zipfile.ZipFile(stream, "w") as archive:
            archive.comment = self._comment
            for info in self._infos:
                archive.writestr(info, members[info.filename])
        return target

    # -- round-trip -------------------------------------------------------
    def seek(self, offset):
        """The start offset of the CDB region this adapter is allowed to rebuild."""
        return self.layout["table_offset"]

    def rebuild_cdb(self, entities=None, properties=None):
        """Re-emit the CDB entity/bridge/property region, preserving every other byte.

        ``entities`` is a list of dictionaries with ``index``, ``kind``,
        ``object_id``, ``reference``, ``pins``, ``property_index`` and
        ``auxiliary``; ``properties`` is a list with ``ref``, ``value``,
        ``device``, ``package`` and ``properties`` (the raw ASCII body without
        its NUL terminator). When either argument is omitted the decoded values
        are reused unchanged, which reproduces the member byte for byte.

        The entity count, the bridge's property count and the container's
        trailing zeros all follow from the records actually emitted, so a
        single call cannot leave them inconsistent.
        """
        layout = self.layout
        table = layout["table_offset"]
        tail = layout["property_end"]
        terminator = layout["terminator"]
        _need(bytes(self._cdb[tail:tail + terminator]) == b"\0" * terminator,
              "Unexpected CDB trailer")
        if entities is None:
            entities = [{"index": record["index"], "kind": 2,
                         "object_id": record["object_id"],
                         "reference": reference,
                         "pins": list(record["pins"]),
                         "property_index": record["property_index"],
                         "auxiliary": record["auxiliary"],
                         "blob": record.get("blob", b"")}
                        for reference, record in layout["entity_order"]]
        if properties is None:
            properties = [{"instance_id": record["instance_id"],
                           "ref": record["ref"], "value": record["value"],
                           "device": record["device"], "package": record["package"],
                           "properties": record["properties_raw"],
                           "header_rest": record["header_rest"]}
                          for record in layout["properties"]]
        _need(len(entities) < 30000 and len(properties) < 30000, "Too many CDB records")
        cdb = emit_cdb(bytes(self._cdb[:table]), layout, entities, properties)
        _need(cdb[:4] == bytes(self._cdb[:4]), "CDB header must not change")
        self._cdb = bytearray(cdb)
        self._refresh_layout()
        return self

    def _refresh_layout(self):
        """Re-detect the layout after a rebuild and re-match schematic components.

        A project whose schematic objects this adapter cannot name is still a
        valid container: the layout is refreshed, but the component map stays
        empty and edits that need a reference remain unavailable.
        """
        layout = detect_layout(self._cdb)
        previous = self._layout
        _need(layout["table_offset"] == previous["table_offset"]
              and layout["entity_header"] == previous["entity_header"]
              and layout["property_header"] == previous["property_header"]
              and layout["terminator"] == previous["terminator"],
              "Rebuilt CDB no longer decodes to its detected layout")
        self._layout = layout
        self._properties_by_ref = {record["ref"]: record for record in layout["properties"]}
        self._properties_by_index = {record["instance_id"]: record
                                     for record in layout["properties"]}
        if self._components:
            self._parse()

    def save_roundtrip(self, path):
        """Write a copy without changing any record; used to prove preservation."""
        return self.save(path)


def _short(value):
    """Encode one length-prefixed ASCII string, as the CDB members store them."""
    raw = value.encode("ascii")
    _need(len(raw) < 255 and all(x in (9, 10, 13) or 32 <= x < 127 for x in raw),
          "Requires short ASCII strings")
    return bytes([len(raw)]) + raw


def emit_cdb(header, layout, entities, properties):
    """Rebuild a CDB member from a layout and the records to store.

    ``header`` must be the bytes preceding the entity count (the container and
    sheet headers); everything else is re-derived, so the entity count, the
    bridge's property count and the trailing zeros can never disagree with the
    records actually emitted.
    """
    property_width = layout["property_header"]
    entity_bytes = bytearray(struct.pack("<I", len(entities)))
    for entity in entities:
        kind = entity.get("kind", 2)
        index = entity["index"]
        object_id = entity.get("object_id", index)
        auxiliary = entity.get("auxiliary", 0xFFFFFFFF)
        blob = entity.get("blob", b"")
        _need(kind == 2 and 0 < index < 0x7FFFFFFF, "Invalid CDB entity header")
        _need(_valid_auxiliary(auxiliary), "Unknown entity auxiliary word")
        _need(isinstance(blob, (bytes, bytearray)) and len(blob) <= 65535,
              "Invalid CDB entity blob")
        header_words = [index, kind, object_id] if layout["entity_header"] == 3 \
            else [index, kind, 0, object_id]
        entity_bytes += struct.pack(f"<{len(header_words)}I", *header_words)
        entity_bytes += _short(entity.get("reference", ""))
        pins = entity["pins"]
        _need(len(pins) < 512, "Too many entity pins")
        entity_bytes += struct.pack("<I", len(pins))
        for name, number in pins:
            entity_bytes += _short(name) + _short(number)
        entity_bytes += struct.pack("<I", len(blob)) + bytes(blob)
        entity_bytes += struct.pack("<2I", entity.get("property_index", 0), auxiliary)
    bridge = struct.pack("<4I", *BRIDGE_PREFIX, len(properties))
    template_rest = None
    for record in properties:
        if record.get("header_rest") is not None:
            template_rest = list(record["header_rest"])
            break
    template_rest = (template_rest or [])[:property_width - 1]
    template_rest = (template_rest + [0] * (property_width - 1))[:property_width - 1]
    property_bytes = bytearray()
    for position, record in enumerate(properties):
        rest = record.get("header_rest")
        rest = list(rest) if rest is not None else template_rest
        rest = (rest + [0] * (property_width - 1))[:property_width - 1]
        # A record's first dword repeats the property index of its entity; the
        # indices are sparse, so a decoded record keeps its own number and a
        # freshly generated one is numbered from one.
        identifier = record.get("instance_id", position + 1)
        _need(0 < identifier < 30000, "Invalid CDB property index")
        property_bytes += struct.pack(f"<{property_width}I", identifier, *rest)
        property_bytes += _short(record["ref"]) + _short(record["value"])
        property_bytes += _short(record["device"]) + _short(record.get("package", ""))
        body = record.get("properties", "").encode("ascii") + b"\0"
        _need(all(32 <= value < 127 or value in (9, 10, 13) for value in body[:-1]),
              "CDB properties must stay printable ASCII")
        property_bytes += struct.pack("<I", len(body) + 4) + body
    return (bytes(header) + bytes(entity_bytes) + bridge + bytes(property_bytes)
            + b"\0" * layout["terminator"])


def describe(path):
    """Report the detected container layout of one project without modifying it."""
    project = Project(path)
    return {"path": str(project.path), "cdb": project.layout_signature(),
            "components": [item["ref"] for item in project.components()]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("--layout", action="store_true", help="Print the detected CDB layout")
    args = parser.parse_args()
    if args.layout:
        print(json.dumps(describe(args.project), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(Project(args.project).components(), ensure_ascii=False, indent=2))
