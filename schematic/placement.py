"""Measure real symbol geometry and place a design without the GUI.

The generator in ``examples/8051-keypad-4x4`` hard-codes every coordinate and a
hand-written table of symbol extents.  This module replaces both: it reads the
drawn outline of each device out of its own definition block, then lays the
parts out automatically from the design's connectivity.

Measurement
-----------
A device definition stores its symbol drawing in the graphics block that starts
at ``body + 16`` (the pin table follows it).  The block is::

    u32 total_length, u32 record_count, u32 reserved(==1), records...

Each record is ``u32 size, u32 <secondary>, u8 kind, u8 flags, u8 style, ...``,
a short header, a NUL-terminated child name (``"COMPONENT"``, ``"MARKER"``,
``"PIN"``, ...) and a fixed payload.  The kinds that draw something decode as:

===  ===================  ===========================================
0    line                 ``i32 x1, y1, x2, y2``
1    rectangle            ``i32 x, y, radius, width, height`` (signed)
2    circle               ``i32 cx, cy, radius``
3    cubic Bezier         ``i32`` control points, four of them
4    text marker          anchor point, then font data
7    polyline             ``u32 n, i32 bbox[4], u16 flag``, ``n`` points
===  ===================  ===========================================

Everything else (``$MKRORIGIN`` style origin markers, actuator glyphs, the sheet
frame records in the *graphics* group) contributes no ink and is ignored.  A
record whose payload does not match its kind's exact size is left undecoded and
counted, so a caller can see when a measurement rests on pins alone.

Pin tips are always known and a pin stub is a straight line from its root to its
tip, so ``union(shapes, pin tips, pin roots)`` is a hard lower bound on the
drawn extent; the published box is padded outwards from there.  The padding is
what keeps the placer honest: the bounding box may be too generous, never too
small.

Placement
---------
Deterministic and fast.  Parts are visited in breadth-first order from the
best-connected part, so a part's neighbours are usually already placed when its
turn comes.  Each part is shelf-packed into rows no wider than ``row_width``;
when the preferred slot is occupied (by a pinned part, or by an earlier part
whose snapped position reaches into the row) the cursor steps past the blocking
box.  A short gravity pass then pulls each part towards the centroid of its
electrical neighbours while refusing every move that would collide, which undoes
the worst of the shelf order without ever breaking the no-overlap rule.

Coordinates are native units throughout (``100000`` per millimetre, Y up).  A
part's origin is snapped to its *natural* grid: the greatest common divisor of
its pin-tip coordinates and the 0.1 inch sheet grid.  A BUTTON, whose pins sit
at half-grid positions relative to its origin, therefore lands on an odd
multiple of ``127000`` and still wires up on the 0.1 inch lattice.
"""
import argparse
import json
import math
import re
import struct
import sys

import design
from design import GRID
from pin_geometry import _definitions, symbol_pins, transform

__all__ = ["PlacementError", "Placement", "symbol_metrics", "plan", "verify",
           "centring", "SHEET", "DEFAULT_GAP"]

#: Default padding added around the measured drawn outline (one grid step).
DEFAULT_PAD = GRID

#: Default clearance between two occupied boxes (two grid steps).
DEFAULT_GAP = 2 * GRID

#: A4 landscape expressed in grid steps, the frame the Proteus templates use.
SHEET = (117 * GRID, 83 * GRID)

#: Estimated advance of one character of a part label, for reserving text.
TEXT_ADVANCE = GRID // 2
TEXT_HEIGHT = GRID

#: Records whose payload is a fixed size; anything else is not that kind.
_FIXED_PAYLOAD = {0: 16, 1: 20, 2: 12, 3: 32}

#: Refuse a decoded shape further than this from the origin (sanity clamp).
_LIMIT = 1000 * GRID

#: Cache of rotation-0 measurements keyed by definition identity.
_METRICS = {}


class PlacementError(RuntimeError):
    """The design cannot be placed, or a finished plan is self-inconsistent."""


# --------------------------------------------------------------------------
# Symbol measurement
# --------------------------------------------------------------------------
def _records(block):
    """Split a definition graphics block into raw records, or return None."""
    if len(block) < 12:
        return None
    count, reserved = struct.unpack_from("<II", block, 4)
    if not (0 <= count <= 4096) or reserved != 1:
        return None
    records, pos = [], 12
    for _ in range(count):
        if pos + 12 > len(block):
            return None
        size = struct.unpack_from("<I", block, pos)[0]
        if size < 12 or pos + size > len(block):
            return None
        records.append(block[pos:pos + size])
        pos += size
    return records if pos == len(block) else None


def _payload_ok(kind, payload):
    """Whether a payload has exactly the shape the record kind implies."""
    size = len(payload)
    if kind in _FIXED_PAYLOAD:
        return size == _FIXED_PAYLOAD[kind]
    if kind == 7:
        if size < 22:
            return False
        count = struct.unpack_from("<I", payload, 0)[0]
        return 1 < count < 4096 and size == 22 + 10 * count
    if kind == 4:                       # text marker: anchor plus font data
        return 40 <= size <= 260
    if kind in (6, 8):                  # $MKR... references, no ink
        return 8 <= size <= 11
    return False


def _decode_record(record):
    """Return ``(kind, child_name, payload)``; the name is None when unknown.

    The header length varies by a couple of bytes between record styles, so the
    child name is located by trying each plausible start and keeping the first
    one whose payload validates.
    """
    kind = record[8]
    limit = min(len(record) - 4, 64)
    for start in range(12, max(limit, 12)):
        stop = record.find(b"\0", start)
        if stop <= start:
            continue
        raw = record[start:stop]
        if not (2 <= len(raw) < 40 and all(32 <= byte < 127 for byte in raw)):
            continue
        payload = record[stop + 1:]
        if _payload_ok(kind, payload):
            return kind, raw.decode("ascii"), payload
    return kind, None, None


def _record_extent(kind, payload):
    """The bounding box one decoded record contributes, or None."""
    if kind == 0:                                   # line
        x1, y1, x2, y2 = struct.unpack_from("<4i", payload)
        return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
    if kind == 1:                                   # rectangle
        x, y, _radius, width, height = struct.unpack_from("<5i", payload)
        return (min(x, x + width), min(y, y + height),
                max(x, x + width), max(y, y + height))
    if kind == 2:                                   # circle
        cx, cy, radius = struct.unpack_from("<3i", payload)
        radius = abs(radius)
        return (cx - radius, cy - radius, cx + radius, cy + radius)
    if kind == 3:                                   # cubic Bezier
        values = struct.unpack_from("<8i", payload)
        xs, ys = values[0::2], values[1::2]
        return (min(xs), min(ys), max(xs), max(ys))
    if kind == 7:                                   # polyline
        count = struct.unpack_from("<I", payload, 0)[0]
        points = [struct.unpack_from("<ii", payload, 22 + 8 * index)
                  for index in range(count)]
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        return (min(xs), min(ys), max(xs), max(ys))
    if kind == 4:                                   # text marker anchor
        x, y = struct.unpack_from("<ii", payload, 0)
        return (x, y, x, y)
    return None


def _union(boxes):
    boxes = [box for box in boxes if box is not None]
    if not boxes:
        return None
    return (min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes))


def _graphics_block(dsn, name):
    """Return ``(block, timestamp)`` for a definition's graphics, or None."""
    for body, end in _definitions(dsn, name):
        if body + 20 > end:
            continue
        geometry_end = body + struct.unpack_from("<I", dsn, body + 4)[0]
        if not (body + 20 <= geometry_end <= end):
            continue
        length = struct.unpack_from("<I", dsn, body + 16)[0]
        if not (12 <= length <= geometry_end - body - 16):
            continue
        block = bytes(dsn[body + 16: body + 16 + length])
        if _records(block) is None:
            continue
        return block, struct.unpack_from("<I", dsn, body - 4)[0]
    return None


def _outline(dsn, symbol):
    """Union of every drawn shape in a definition, plus the undecoded count."""
    found = _graphics_block(dsn, symbol)
    if found is None:
        return None, 0, 0
    records = _records(found[0]) or []
    boxes, undecoded = [], 0
    for record in records:
        kind, _child, payload = _decode_record(record)
        if payload is None:
            if kind in (0, 1, 2, 3, 7):
                undecoded += 1
            continue
        extent = _record_extent(kind, payload)
        if extent is not None and max(abs(value) for value in extent) < _LIMIT:
            boxes.append(extent)
    return _union(boxes), undecoded, len(records)


def _phase(pins, step, base):
    """Offset on ``step`` that puts every pin tip back on the ``base`` grid."""
    if not pins:
        return (0, 0)
    residues_x = {point[0] % base for point in pins.values()}
    residues_y = {point[1] % base for point in pins.values()}
    if len(residues_x) != 1 or len(residues_y) != 1:
        return (0, 0)
    phase_x = (-next(iter(residues_x))) % base
    phase_y = (-next(iter(residues_y))) % base
    if phase_x % step or phase_y % step:
        return (0, 0)
    return (phase_x, phase_y)


def _label_offsets(circuit, device):
    """Reference/value label offsets in rotation-0 symbol space, or ().

    A template cloned from a sample instance stores its text offsets already
    turned by that instance's own orientation, so they are turned back here and
    re-applied with everything else once the template orientation is known.
    """
    template = circuit.templates.get(device)
    if not template:
        return ()
    try:
        raw = struct.unpack_from("<I", template["instance"], 8)[0]
        origin = (template["x"], template["y"])
        anchors = []
        for index, role in ((0, "reference"), (1, "value")):
            x, y = struct.unpack_from("<ii", template["text_tails"][index], 0)
            offset = _untransform((x - origin[0], y - origin[1]), raw)
            anchors.append((offset[0], offset[1], role))
        return tuple(anchors)
    except (KeyError, IndexError, struct.error):
        return ()


def _untransform(point, rotation_raw):
    """Undo a native rotation word (reflections are not inverted here)."""
    if not rotation_raw or rotation_raw & 0x30000:
        return point
    angle = struct.unpack("<h", struct.pack("<H", rotation_raw & 0xFFFF))[0]
    return transform(point, (-angle) % 3600)


def _text_box(anchor, chars):
    """The rectangle a label of ``chars`` characters needs, anchored left/low."""
    x, y, _role = anchor
    return (x, y, x + max(1, chars) * TEXT_ADVANCE, y + TEXT_HEIGHT)


def _template_orientation(circuit, device):
    """The rotation word a freshly added instance of this device carries.

    ``Circuit.add(device, ref, value, x, y)`` copies the template instance and
    leaves its rotation word alone, so ``Circuit.pins()`` reports every pin
    already turned by this word.  A definition embedded in a template therefore
    has an *instance* orientation as well as its own drawing orientation, and
    measurement has to agree with ``Circuit.pins()`` or the placer and the
    router will disagree about which way the part faces.
    """
    template = circuit.templates.get(device)
    if not template:
        return 0
    try:
        return struct.unpack_from("<I", template["instance"], 8)[0]
    except (KeyError, struct.error):
        return 0


def _legal_box(box, tips):
    """Grow ``box`` outwards until no pin tip lies strictly inside it.

    The router treats a part rectangle as solid except for its boundary, so a
    pin tip strictly inside it is a pin the router cannot leave.  The fix is
    always to push the *nearest* side out to that tip, which only ever enlarges
    the rectangle: it stays a superset of the drawn outline, so the placer's
    no-overlap guarantee is unaffected, and every tip ends up on the boundary.
    """
    x0, y0, x1, y1 = box
    for px, py in tips:
        if not (x0 < px < x1 and y0 < py < y1):
            continue
        gaps = ((px - x0, "left"), (x1 - px, "right"),
                (py - y0, "bottom"), (y1 - py, "top"))
        _distance, side = min(gaps)
        if side == "left":
            x0 = px
        elif side == "right":
            x1 = px
        elif side == "bottom":
            y0 = py
        else:
            y1 = py
    return (x0, y0, x1, y1)


def _pad_outline(box, tips, pad):
    """Pad a drawn outline outwards and keep every pin tip out of the interior."""
    x0, y0, x1, y1 = box
    return _legal_box((x0 - pad, y0 - pad, x1 + pad, y1 + pad), tips)


def _measure(circuit, device):
    """Measure a device in the orientation ``Circuit.pins()`` reports."""
    template = circuit.templates.get(device)
    if template is None:
        raise KeyError(device)
    dsn = circuit._members["ROOT.DSN"]
    symbol = template["symbol"]
    orientation = _template_orientation(circuit, device)
    found = _graphics_block(dsn, symbol)
    key = (device, symbol, orientation, 0 if found is None else len(found[0]),
           0 if found is None else found[1])
    cached = _METRICS.get(key)
    if cached is not None:
        return cached

    geometry = symbol_pins(dsn, symbol)
    pins, directions, lengths = {}, {}, []
    for pin in geometry:
        pins[pin["name"]] = pin["tip"]
        dx = pin["tip"][0] - pin["anchor"][0]
        dy = pin["tip"][1] - pin["anchor"][1]
        directions[pin["name"]] = ((dx > 0) - (dx < 0), (dy > 0) - (dy < 0))
        lengths.append(max(abs(dx), abs(dy)))
    shapes, undecoded, total = _outline(dsn, symbol)
    roots = [(pin["anchor"][0], pin["anchor"][1]) for pin in geometry]
    drawn = _union([shapes,
                    _union([(x, y, x, y) for x, y in pins.values()]),
                    _union([(x, y, x, y) for x, y in roots])])
    if drawn is None:
        drawn = (0, 0, 0, 0)
    anchors = _label_offsets(circuit, device)

    # Express the rotation-0 measurement in the template's instance
    # orientation, which is the frame Circuit.pins() uses for a new part.
    if orientation:
        pins = {name: transform(point, orientation)
                for name, point in pins.items()}
        directions = {name: transform(point, orientation)
                      for name, point in directions.items()}
        drawn = _turn_box(drawn, orientation)
        anchors = tuple((transform(anchor[:2], orientation)[0],
                         transform(anchor[:2], orientation)[1], anchor[2])
                        for anchor in anchors)

    step = GRID
    for point in pins.values():
        step = math.gcd(step, math.gcd(abs(point[0]), abs(point[1])))
    step = max(step, 1)
    core = {
        "device": device,
        "symbol": symbol,
        "orientation": orientation,
        "outline": drawn,
        "pins": pins,
        "directions": directions,
        "pin_length": max(lengths) if lengths else 0,
        "grid": step,
        "phase": _phase(pins, step, GRID),
        "label_anchors": anchors,
        "records": total,
        "undecoded": undecoded,
    }
    _METRICS[key] = core
    return core


def symbol_metrics(circuit, device, *, pad=None):
    """Measure one imported device's true drawn geometry.

    Returns a dict with:

    ``bbox``
        ``(x0, y0, x1, y1)`` in native units: the drawn outline (including pin
        stubs) plus ``pad``, relative to the part origin at rotation 0.
    ``outline``
        The same box before padding, i.e. the union of the decoded shapes, the
        pin tips and the pin roots.
    ``pins``
        ``{pin_name: (x, y)}`` pin tips relative to the origin.
    ``directions``
        ``{pin_name: (dx, dy)}`` outward exit direction of each pin.
    ``pin_length``
        The longest observed pin stub, in native units.
    ``grid``
        The natural placement pitch: the GCD of the pin-tip coordinates and
        the 0.1 inch sheet grid.
    ``phase``
        The offset on ``grid`` that puts every pin tip back on the sheet grid.
    ``label_anchors`` / ``label_boxes``
        Reference and value text anchors and the nominal boxes reserved for
        them (sized for an eight-character label; :func:`plan` and
        :func:`verify` widen them to each part's real text).

    ``circuit`` is a :class:`component_codec.Circuit` with the device already
    imported.  Measurements are cached per definition, so a fresh circuit that
    imported the same definition reuses them.

    Every coordinate here is in the orientation ``Circuit.pins()`` reports for
    an instance created by ``circuit.add(device, ref, value, x, y)`` with the
    default rotation.  That is the orientation of the definition *as embedded
    in the template*, which is not necessarily rotation 0: the stock ``RES``
    template instance is stored turned 90 degrees, so its pins run vertically.
    :func:`plan` layers the design's own ``rotation``/``mirror`` on top of this
    frame, so the two never disagree.
    """
    core = _measure(circuit, device)
    padding = DEFAULT_PAD if pad is None else int(pad)
    result = dict(core)
    result["bbox"] = _pad_outline(core["outline"],
                                  list(core["pins"].values()), padding)
    result["label_boxes"] = tuple(_text_box(anchor, 8)
                                  for anchor in core["label_anchors"])
    return result


# --------------------------------------------------------------------------
# Orientation
# --------------------------------------------------------------------------
def _delta(rotation, mirror):
    """Native rotation/reflection word for an orthogonal part orientation."""
    value = (int(rotation) % 360) * 10
    if mirror[0]:
        value |= 0x10000
    if mirror[1]:
        value |= 0x20000
    return value


def _turn_box(box, delta):
    """Bounding box of an axis-aligned rectangle after a rotation/reflection."""
    x0, y0, x1, y1 = box
    turned = [transform(point, delta)
              for point in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    xs = [point[0] for point in turned]
    ys = [point[1] for point in turned]
    return (min(xs), min(ys), max(xs), max(ys))


def _oriented(metrics, rotation, mirror, base=GRID):
    """A measurement expressed in one part's actual orientation.

    ``metrics`` must be the padded dict :func:`symbol_metrics` returns (it
    carries ``bbox``), already in the template instance's orientation; the
    design's own ``rotation``/``mirror`` are applied on top of it.
    """
    delta = _delta(rotation, mirror)
    anchors = metrics["label_anchors"]
    if not delta:
        pins = metrics["pins"]
        return {"box": metrics["bbox"],
                "pins": pins,
                "directions": metrics["directions"],
                "labels": tuple(_text_box(anchor, 8) for anchor in anchors),
                "label_anchors": anchors,
                "grid": metrics["grid"],
                "phase": _phase(pins, metrics["grid"], base)}
    pins = {name: transform(point, delta) for name, point in metrics["pins"].items()}
    turned = [(transform(anchor[:2], delta)[0], transform(anchor[:2], delta)[1],
               anchor[2]) for anchor in anchors]
    return {"box": _turn_box(metrics["bbox"], delta),
            "pins": pins,
            "directions": {name: transform(point, delta)
                           for name, point in metrics["directions"].items()},
            "labels": tuple(_text_box(anchor, 8) for anchor in turned),
            "label_anchors": tuple(turned),
            "grid": metrics["grid"],
            "phase": _phase(pins, metrics["grid"], base)}


def _part_labels(oriented, text):
    """Label boxes for one part, sized for the text it will actually show."""
    boxes = []
    for x, y, role in oriented["label_anchors"]:
        chars = len(str(text.get(role, ""))) if text else 8
        boxes.append(_text_box((x, y, role), chars))
    return tuple(boxes)


# --------------------------------------------------------------------------
# Geometry helpers
# --------------------------------------------------------------------------
def _snap(value, step, phase=0):
    """Nearest multiple of ``step`` offset by ``phase``."""
    return phase + int(math.floor((value - phase) / step + 0.5)) * step


def _floor_to(value, step):
    return int(math.floor(value / step)) * step


def _ceil_to(value, step):
    return int(math.ceil(value / step)) * step


def _overlaps(first, second):
    """Strict rectangle intersection: boxes that merely touch do not overlap."""
    return (first[0] < second[2] and second[0] < first[2]
            and first[1] < second[3] and second[1] < first[3])


class _Occupancy:
    """Uniform-grid index of occupied rectangles."""

    def __init__(self, cell):
        self.cell = max(int(cell), 1)
        self.buckets = {}
        self.boxes = {}

    def _span(self, box):
        cell = self.cell
        for column in range(box[0] // cell, box[2] // cell + 1):
            for row in range(box[1] // cell, box[3] // cell + 1):
                yield (column, row)

    def add(self, key, box):
        """Register or re-register a box; a key always maps to one box."""
        self.remove(key)
        self.boxes[key] = box
        for cell in self._span(box):
            self.buckets.setdefault(cell, []).append(key)

    def remove(self, key):
        box = self.boxes.pop(key, None)
        if box is None:
            return
        for cell in self._span(box):
            bucket = self.buckets.get(cell)
            if bucket and key in bucket:
                bucket.remove(key)

    def hit(self, box, clearance=0):
        """The first stored box within ``clearance`` of ``box``, or None."""
        probe = (box[0] - clearance, box[1] - clearance,
                 box[2] + clearance, box[3] + clearance)
        seen = set()
        for cell in self._span(probe):
            for key in self.buckets.get(cell, ()):
                if key in seen:
                    continue
                seen.add(key)
                if _overlaps(probe, self.boxes[key]):
                    return key
        return None


# --------------------------------------------------------------------------
# Connectivity
# --------------------------------------------------------------------------
def _adjacency(model):
    """Part graph weighted by the number of nets that join each pair."""
    weights = {}
    for net in model.nets:
        refs = []
        for ref, _pin in net.pins:
            if ref in model.parts and ref not in refs:
                refs.append(ref)
        for index, first in enumerate(refs):
            for second in refs[index + 1:]:
                key = (first, second) if first < second else (second, first)
                weights[key] = weights.get(key, 0) + 1
    neighbours = {ref: [] for ref in model.parts}
    degree = {ref: 0 for ref in model.parts}
    for (first, second), weight in weights.items():
        degree[first] += weight
        degree[second] += weight
        neighbours[first].append((second, weight))
        neighbours[second].append((first, weight))
    for ref in neighbours:
        neighbours[ref].sort(key=lambda item: (-item[1], item[0]))
    return neighbours, degree


def _natural_key(ref):
    """Sort ``SW2`` before ``SW10``, which plain string order gets backwards."""
    return [int(part) if part.isdigit() else part
            for part in re.split(r"(\d+)", ref)]


def _breadth_first(model, neighbours, degree, members=None):
    """Best-connected part first, then its neighbours, then the next island."""
    pool = list(model.parts) if members is None else list(members)
    inside = set(pool)
    order, seen = [], set()
    for seed in sorted(pool, key=lambda ref: (-degree[ref], _natural_key(ref))):
        if seed in seen:
            continue
        queue = [seed]
        seen.add(seed)
        while queue:
            ref = queue.pop(0)
            order.append(ref)
            for other, _weight in neighbours[ref]:
                if other in inside and other not in seen:
                    seen.add(other)
                    queue.append(other)
    return order


def _clusters(model, neighbours, degree):
    """Group parts that should be laid out together.

    An explicit ``group`` on the parts wins, because the author has said which
    parts belong to one block.  Groups are then **merged along connectivity**:
    a gate in group ``gate`` wired to the MCU in group ``mcu`` belongs with it,
    and treating each group as an island would place them arbitrarily far apart
    and make the connecting wire unroutable.  Parts with neither a group nor a
    net become their own single-part cluster.

    The returned clusters are ordered biggest-block-first, so the dominant
    structure of the design is laid out before its satellites.
    """
    blocks = {}
    for ref, part in model.parts.items():
        if part.group:
            blocks.setdefault(part.group, []).append(ref)

    # Union-find over parts, joining anything that shares a net and any two
    # parts that the author put in the same group.
    parent = {ref: ref for ref in model.parts}

    def find(ref):
        while parent[ref] != ref:
            parent[ref] = parent[parent[ref]]
            ref = parent[ref]
        return ref

    def union(first, second):
        left, right = find(first), find(second)
        if left != right:
            parent[max(left, right)] = min(left, right)

    for group in blocks.values():
        for ref in group[1:]:
            union(group[0], ref)
    for ref in model.parts:
        for other, _weight in neighbours[ref]:
            union(ref, other)

    merged = {}
    for ref in model.parts:
        merged.setdefault(find(ref), []).append(ref)
    ordered = sorted(merged.values(),
                     key=lambda refs: (-len(refs), _natural_key(refs[0])))
    return {("cluster", refs[0]): refs for refs in ordered}


# --------------------------------------------------------------------------
# Placement
# --------------------------------------------------------------------------
class Placement:
    """The result of :func:`plan`: positions, occupied boxes and diagnostics.

    Two box maps are published because the placer and the router need different
    rectangles:

    ``boxes``
        The **full occupied** rectangle per part: symbol body *plus* its
        reference and value text.  This is what :func:`plan` keeps apart, so no
        two entries overlap.
    ``body_boxes``
        The **symbol body** only, for the router's obstacle test.  It never
        reaches past a pin tip, so a wire leaving that pin always has room.
        A part's label text may stick out of it.
    """

    def __init__(self, positions, boxes, diagnostics, body_boxes=None):
        self.positions = positions
        self.boxes = boxes
        self.diagnostics = diagnostics
        self.body_boxes = dict(body_boxes or {})

    @property
    def bbox(self):
        return self.diagnostics["bbox"]

    def report(self):
        data = self.diagnostics
        x0, y0, x1, y1 = data["bbox"]
        return (f"placed {data['placed']}/{data['parts']} parts "
                f"({data['fixed']} fixed) in {data['rows']} row(s), "
                f"bbox ({x0}, {y0}) .. ({x1}, {y1}) = "
                f"{(x1 - x0) // GRID} x {(y1 - y0) // GRID} grid steps, "
                f"{data['iterations']} gravity pass(es)")

    def __repr__(self):
        return f"<Placement {self.report()}>"


def _ring_candidates(centre_box, width, height, gap):
    """Slot probes around an existing box, in a fixed, reproducible order."""
    x0, y0, x1, y1 = centre_box
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    return [
        (x1 + gap, cy - height // 2),                 # right
        (x0 - gap - width, cy - height // 2),         # left
        (cx - width // 2, y1 + gap),                  # above
        (cx - width // 2, y0 - gap - height),         # below
        (x1 + gap, y1 + gap),                         # upper right
        (x0 - gap - width, y1 + gap),                 # upper left
        (x1 + gap, y0 - gap - height),                # lower right
        (x0 - gap - width, y0 - gap - height),        # lower left
    ]


def _net_links(model):
    """Per-part, per-net pin lists, for the routability score.

    ``_adjacency`` collapses a net to "these two parts are connected", which is
    all a distance-based layout needs.  Routing needs more: *which* pins must
    reach each other and which way those pins point.  This keeps that detail.

    Only nets that have to be **drawn** are kept.  A ``label`` net is joined by
    net labels and a ``none`` net is not drawn at all, so neither cares which
    side of its neighbour a part sits on; including them would drag parts
    around for no reason and, worse, drown out the one wire net that genuinely
    constrains the layout.
    """
    links = {}
    for net in model.nets:
        if net.style in ("label", "none"):
            continue
        members = []
        for ref, pin in net.pins:
            if ref in model.parts and (ref, pin) not in members:
                members.append((ref, pin))
        if len(members) < 2:
            continue
        for ref, pin in members:
            links.setdefault(ref, []).append((net.name, pin, members))
    return links


def _pin_exit(geometry, ref, pin):
    """Absolute tip and outward direction of one pin, or None."""
    data = geometry.get(ref)
    if data is None:
        return None
    offset = data["pins"].get(pin)
    if offset is None:
        return None
    return offset, data["directions"].get(pin, (0, 0))


def _routability(origin, ref, pin_links, geometry):
    """How well *this* part's pins can escape towards the pins they must reach.

    A pin leaves its symbol along its own outward direction, so it can only be
    wired cleanly if the pin it has to reach lies that way.  For every net this
    part joins, the score adds ``dot(exit_direction, direction_to_the_partner)``
    normalised to about +-1, and the sum rewards the side of a neighbour that
    the part's own pins actually face.

    Only the part being placed is scored.  Adding the partner's "point back"
    term as well would cancel to zero whenever both pins exit the same way --
    which is exactly the common case (two right-facing outputs), and the
    cancelled score tells the placer nothing.  What matters here is that the
    pin being placed has clear space in front of it.

    ``origin`` is the candidate origin; the other parts keep the positions in
    ``geometry`` (ref -> oriented measurement plus a ``"position"`` entry).
    """
    score = 0.0
    for _name, pin, members in pin_links:
        mine = _pin_exit(geometry, ref, pin)
        if mine is None:
            continue
        (my_dx, my_dy), (ex, ey) = mine
        ax, ay = origin[0] + my_dx, origin[1] + my_dy
        for other, other_pin in members:
            if other == ref:
                continue
            theirs = _pin_exit(geometry, other, other_pin)
            if theirs is None:
                continue
            (their_dx, their_dy), _their_direction = theirs
            position = geometry[other].get("position")
            if position is None:
                continue
            bx = position[0] + their_dx
            by = position[1] + their_dy
            dx, dy = bx - ax, by - ay
            span = abs(dx) + abs(dy)
            if span == 0:
                continue
            score += (ex * dx + ey * dy) / float(span)
    return score


def _slot_score(box, links, boxes):
    """How good a slot is: weighted distance to the parts it is wired to.

    Chebyshev distance is used because a schematic is read on a grid, and the
    alignment bonus rewards sharing an edge coordinate with a neighbour, which
    is what turns a heap of parts into rows and columns.
    """
    score = 0.0
    for other, weight in links:
        target = boxes[other]
        dx = max(0, max(box[0], target[0]) - min(box[2], target[2]))
        dy = max(0, max(box[1], target[1]) - min(box[3], target[3]))
        score += weight * (max(dx, dy) / float(GRID))
        # Prefer flush edges: aligned parts read as a row or a column.
        if box[1] == target[1] or box[3] == target[3]:
            score -= 0.5 * weight
        if box[0] == target[0] or box[2] == target[2]:
            score -= 0.5 * weight
    return score


def _uniform_grid(members, model, threshold=6):
    """The largest repeated-array subset of ``members``, or None.

    A 4x4 keypad, a bank of LEDs or a row of decoupling capacitors is a
    *repeated array*: many parts of one device, joined by shared nets.  Laying
    such a block out as a regular grid is both what a hand-drawn sheet does and
    by far the most readable result, so it is worth recognising instead of
    leaving to the generic growth heuristic.

    The array is usually a subset of a cluster -- a keypad shares its port nets
    with the MCU -- so the biggest same-device subset is taken, provided it is
    large enough that a grid is genuinely the right shape.  ``threshold`` keeps
    the rule from firing on a handful of parts that merely happen to match.
    """
    by_device = {}
    for ref in members:
        by_device.setdefault(model.parts[ref].device, []).append(ref)
    candidates = [(device, refs) for device, refs in by_device.items()
                  if len(refs) >= threshold]
    if not candidates:
        return None
    device, refs = max(candidates, key=lambda item: (len(item[1]), item[0]))
    return sorted(refs, key=_natural_key)


def _grid_layout(members, fulls, phases, occupancy, *, gap, origin, anchors=(),
                 avoid=()):
    """Lay a repeated array out in a near-square grid, filling row-major.

    Members are already sorted naturally (``SW0``, ``SW1``, ... ``SW15``), so
    filling a 4-wide grid reproduces the physical keypad: consecutive switches
    are neighbours on the sheet as they are on the board.  The cell pitch comes
    from the largest member, so a mixed-size array still lines up.

    ``origin`` is a hint and ``anchors`` are boxes the array is wired to: the
    candidate origins are ranked by how close the finished block lands to those
    anchors, so the keypad ends up beside the MCU rather than in a far corner.
    ``avoid`` lists boxes that are occupied but are not neighbours (a pinned
    part, say); they are used as fallback seeds so the block slides clear of
    them.  Returns None only when no candidate origin is free.
    """
    count = len(members)
    columns = max(1, int(math.ceil(math.sqrt(count))))
    pitch_x = max(fulls[ref][2] - fulls[ref][0] for ref in members) + gap
    pitch_y = max(fulls[ref][3] - fulls[ref][1] for ref in members) + gap
    rows = int(math.ceil(count / float(columns)))
    block_w = columns * pitch_x
    block_h = rows * pitch_y

    # Candidate origins hug the anchors, because a block one cell away from its
    # MCU is far better than one a whole block away.  The order is deliberate:
    # to the right of the anchor first, which is the direction a schematic
    # reads, then above, then below, then left.
    # Candidate origins hug the anchors, because a block one cell away from its
    # MCU is far better than one a whole block away.  The order is deliberate:
    # to the right of the anchor first, which is the direction a schematic
    # reads, then above, then below, then left.  The ``avoid`` boxes get the
    # same treatment at the same rank, because they are just as important: a
    # block that lands on the pinned MCU is rejected however good the anchor
    # is, and it has to be able to slide clear of it.
    step = max(gap, 1)
    seeds = []
    for anchor in anchors + list(avoid):
        centre_x = anchor[0] + (anchor[2] - anchor[0] - block_w) // 2
        centre_y = anchor[1] + (anchor[3] - anchor[1] - block_h) // 2
        seeds.append((anchor[2] + gap, centre_y))                  # right
        seeds.append((centre_x, anchor[3] + gap))                  # above
        seeds.append((centre_x, anchor[1] - gap - block_h))        # below
        seeds.append((anchor[0] - gap - block_w, centre_y))        # left
        seeds.append((anchor[2] + gap, anchor[3] - block_h))       # upper right
        seeds.append((anchor[2] + gap, anchor[1]))                 # lower right
    seeds.append((origin[0], origin[1] - block_h))

    candidates = []
    for rank, (seed_x, seed_y) in enumerate(seeds):
        # The ring is generous because clearing a large symbol such as a 40-pin
        # DIL takes several cells; a short ring leaves the block overlapping it.
        for ring in range(0, 16):
            for dx in range(-ring, ring + 1):
                for dy in range(-ring, ring + 1):
                    if ring and max(abs(dx), abs(dy)) != ring:
                        continue
                    candidates.append((rank, ring, seed_x + dx * step,
                                       seed_y + dy * step))
    # Many seeds are close together, so the same origin is offered repeatedly.
    # Deduplicating first keeps the scoring pass (and the search below) small.
    unique = {}
    for rank, ring, x, y in candidates:
        key = (x, y)
        if key not in unique or (rank, ring) < unique[key]:
            unique[key] = (rank, ring)
    scored = []
    for (candidate_x, candidate_y), (rank, ring) in unique.items():
        block = (candidate_x, candidate_y,
                 candidate_x + block_w, candidate_y + block_h)
        # Seed rank dominates: a slot beside the anchor on its preferred side
        # beats a marginally closer one on a worse side.  Distance is the
        # tie-break, then the ring that produced it, so the result is stable.
        if anchors:
            nearest = min(anchors, key=lambda other: _box_gap(block, other))
            distance = _box_gap(block, nearest)
        else:
            distance = 0
        scored.append((rank, distance, ring, candidate_y, candidate_x, block))
    scored.sort(key=lambda item: item[:5])
    # Only the most promising handful are actually tried; testing all of them
    # would dominate the runtime of the whole planner.
    for _rank, _distance, _ring, _y, _x, _block in scored[:64]:
        placed = _try_grid(members, fulls, phases, occupancy, columns=columns,
                           pitch_x=pitch_x, pitch_y=pitch_y,
                           start=(_x, _y), gap=gap)
        if placed is not None:
            return placed
    return None


def _box_gap(first, second):
    """Chebyshev distance between two rectangles; zero when they touch."""
    dx = max(0, max(first[0], second[0]) - min(first[2], second[2]))
    dy = max(0, max(first[1], second[1]) - min(first[3], second[3]))
    return max(dx, dy)


def _try_grid(members, fulls, phases, occupancy, *, columns, pitch_x, pitch_y,
              start, gap):
    """One attempt at a grid at a fixed origin; None when a cell is blocked.

    A failed attempt must leave the occupancy index exactly as it found it,
    otherwise the rejected cells stay registered and every later candidate
    looks blocked -- which makes the array drift away from its anchors for no
    visible reason.
    """
    positions, boxes = {}, {}
    start_x, start_y = start
    for index, ref in enumerate(members):
        column, row = index % columns, index // columns
        x0, y0, x1, y1 = fulls[ref]
        step, phase_x, phase_y = phases[ref]
        slot_x = start_x + column * pitch_x
        slot_y = start_y - row * pitch_y - (y1 - y0)
        px = _snap(slot_x - x0, step, phase_x)
        py = _snap(slot_y - y0, step, phase_y)
        box = (px + x0, py + y0, px + x1, py + y1)
        if occupancy.hit(box, gap) is not None:
            for placed_ref in positions:
                occupancy.remove(placed_ref)
            return None
        positions[ref] = (px, py)
        boxes[ref] = box
        occupancy.add(ref, box)
    return positions, boxes


def _grow(order, sizes, phases, occupancy, neighbours, *, gap, origin,
          pin_links=None, geometry=None, weight=1.0):
    """Place parts outward from the best-connected seed, next to their links.

    Every already-placed neighbour offers the eight slots around its box.  The
    candidates are ranked by :func:`_slot_score` plus, when the pin data is
    available, by how well each slot lets the part's own pins point at the pins
    they must reach.  That second term is what keeps a gate on the correct side
    of the part it drives: two pins that both exit to the right cannot be wired
    if their symbols are the wrong way round.
    """
    positions, boxes = {}, {}
    for ref in order:
        x0, y0, x1, y1 = sizes[ref]
        width, height = x1 - x0, y1 - y0
        step, phase_x, phase_y = phases[ref]
        links = [(other, w) for other, w in neighbours.get(ref, ())
                 if other in boxes]
        slots = []
        for other, _weight in links:
            slots.extend(_ring_candidates(boxes[other], width, height, gap))
        if not slots:
            # A new island starts to the right of everything placed so far.
            if boxes:
                right = max(box[2] for box in boxes.values())
                top = max(box[3] for box in boxes.values())
                slots.append((right + gap, top - height))
            else:
                slots.append((origin[0], origin[1] - height))
        scored = []
        for slot_x, slot_y in slots:
            px = _snap(slot_x - x0, step, phase_x)
            py = _snap(slot_y - y0, step, phase_y)
            box = (px + x0, py + y0, px + x1, py + y1)
            score = _slot_score(box, links, boxes)
            if pin_links is not None and geometry is not None:
                score -= weight * _routability((px, py), ref,
                                               pin_links.get(ref, ()), geometry)
            scored.append((score, px, py, box))
        scored.sort(key=lambda item: (item[0], item[2], item[1]))
        placed = False
        for _score, px, py, box in scored:
            if occupancy.hit(box, gap) is None:
                positions[ref] = (px, py)
                boxes[ref] = box
                occupancy.add(ref, box)
                if geometry is not None:
                    geometry[ref]["position"] = (px, py)
                placed = True
                break
        if not placed:
            # Every neighbour slot is blocked: fall back to a search that
            # spirals outward from the cluster instead of failing the plan.
            box = _search_slot(sizes[ref], phases[ref], occupancy,
                               list(boxes.values()) or [(origin[0], origin[1],
                                                         origin[0], origin[1])],
                               gap=gap, step=step)
            if box is None:
                raise PlacementError(f"cannot find a free slot for {ref}")
            positions[ref] = (box[0] - x0, box[1] - y0)
            boxes[ref] = box
            occupancy.add(ref, box)
            if geometry is not None:
                geometry[ref]["position"] = (box[0] - x0, box[1] - y0)
    return positions, boxes


def _search_slot(size, phase, occupancy, placed_boxes, *, gap, step):
    """Ring search around the placed cluster for the first free slot."""
    x0, y0, x1, y1 = size
    width, height = x1 - x0, y1 - y0
    left = min(box[0] for box in placed_boxes)
    right = max(box[2] for box in placed_boxes)
    bottom = min(box[1] for box in placed_boxes)
    top = max(box[3] for box in placed_boxes)
    span_x, span_y = right - left + width, top - bottom + height
    pitch_x, pitch_y = max(step, gap), max(step, gap)
    for ring in range(1, 4096):
        margin_x, margin_y = ring * pitch_x, ring * pitch_y
        columns = int(span_x // pitch_x) + 2 * ring + 2
        rows = int(span_y // pitch_y) + 2 * ring + 2
        for index in range(columns + 1):
            for slot in (
                    (left - margin_x + index * pitch_x, top + margin_y),
                    (left - margin_x + index * pitch_x, bottom - margin_y - height)):
                px = _snap(slot[0] - x0, step, phase[0])
                py = _snap(slot[1] - y0, step, phase[1])
                box = (px + x0, py + y0, px + x1, py + y1)
                if occupancy.hit(box, gap) is None:
                    return box
        for index in range(rows + 1):
            for slot in (
                    (left - margin_x - width, bottom - margin_y + index * pitch_y),
                    (right + margin_x, bottom - margin_y + index * pitch_y)):
                px = _snap(slot[0] - x0, step, phase[0])
                py = _snap(slot[1] - y0, step, phase[1])
                box = (px + x0, py + y0, px + x1, py + y1)
                if occupancy.hit(box, gap) is None:
                    return box
    return None


def _alignment_targets(box, links, boxes, step):
    """The candidate positions that would line ``box`` up with its neighbours.

    A readable schematic is made of rows and columns, so the interesting moves
    are not "a bit closer" but "share this neighbour's edge".  For every
    neighbour this yields the slots that align the two boxes horizontally or
    vertically, plus the slot that simply sits beside it.
    """
    x0, y0, x1, y1 = box
    width, height = x1 - x0, y1 - y0
    targets = set()
    for other, _weight in links:
        bx0, by0, bx1, by1 = boxes[other]
        other_w, other_h = bx1 - bx0, by1 - by0
        # Align horizontal edges (stack in a column).
        for ty in (by1 - height, by0, by0 + (other_h - height) // 2):
            targets.add((x0, ty))
        # Align vertical edges (line up in a row).
        for tx in (bx0, bx1 - width, bx0 + (other_w - width) // 2):
            targets.add((tx, y0))
        # Sit directly beside it.
        targets.add((bx1 + _gap_for(step), by0 + (other_h - height) // 2))
        targets.add((bx0 - width - _gap_for(step), by0 + (other_h - height) // 2))
        targets.add((bx0 + (other_w - width) // 2, by1 + _gap_for(step)))
        targets.add((bx0 + (other_w - width) // 2, by0 - height - _gap_for(step)))
    return targets


def _gap_for(step):
    return max(step, DEFAULT_GAP)


def _compact(order, sizes, phases, boxes, neighbours, occupancy, fixed, *,
             passes, seed, pin_links=None, geometry=None, weight=1.0):
    """Tighten the drawing by aligning each part with the parts it wires to.

    Three goals, all measured in grid steps so they compare directly: get closer
    to the parts on the other end of this one's nets, share an edge with them,
    and leave every pin pointing at the pin it has to reach.  A move is only
    taken when it improves that score *and* collides with nothing, so the
    no-overlap guarantee survives every step.
    """
    moves = 0
    order = list(order)
    if seed:
        shift = int(seed) % max(len(order), 1)
        order = order[shift:] + order[:shift]

    def score_of(candidate, links, origin):
        value = _placement_score(candidate, links, boxes)
        if pin_links is not None and geometry is not None:
            value -= weight * _routability(origin, ref,
                                           pin_links.get(ref, ()), geometry)
        return value

    for done in range(passes):
        changed = False
        for ref in order:
            if ref in fixed or ref not in boxes:
                continue
            links = [(other, w) for other, w in (neighbours.get(ref) or [])
                     if other in boxes]
            if not links:
                continue
            here = boxes[ref]
            step, phase_x, phase_y = phases[ref]
            x0, y0, x1, y1 = sizes[ref]
            here_origin = (here[0] - x0, here[1] - y0)
            best = score_of(here, links, here_origin)
            best_box = None
            best_origin = None
            for target_x, target_y in _alignment_targets(here, links, boxes, step):
                px = _snap(target_x - x0, step, phase_x)
                py = _snap(target_y - y0, step, phase_y)
                candidate = (px + x0, py + y0, px + x1, py + y1)
                if candidate == here:
                    continue
                score = score_of(candidate, links, (px, py))
                if score >= best:
                    continue
                occupancy.remove(ref)
                blocker = occupancy.hit(candidate, 0)
                occupancy.add(ref, here)
                if blocker is None:
                    best, best_box, best_origin = score, candidate, (px, py)
            if best_box is not None:
                occupancy.remove(ref)
                occupancy.add(ref, best_box)
                boxes[ref] = best_box
                if geometry is not None:
                    geometry[ref]["position"] = best_origin
                changed = True
                moves += 1
        if not changed:
            return done + 1
    return passes


def _placement_score(box, links, boxes):
    """Lower is better: weighted distance to neighbours, minus edge alignment.

    Distance is measured in grid steps and alignment is worth a fixed bonus per
    shared edge.  Alignment has to be worth more than a couple of steps of
    travel or the refinement just makes the drawing tighter while leaving it
    scattered, which is precisely the failure mode this replaced.
    """
    score = 0.0
    for other, weight in links:
        target = boxes[other]
        dx = max(0, max(box[0], target[0]) - min(box[2], target[2]))
        dy = max(0, max(box[1], target[1]) - min(box[3], target[3]))
        score += weight * (max(dx, dy) / float(GRID))
        if box[1] == target[1] or box[3] == target[3]:
            score -= 4.0 * weight
        if box[0] == target[0] or box[2] == target[2]:
            score -= 4.0 * weight
    return score


def _overlap_problems(boxes, clearance):
    """Every pair of occupied boxes closer than ``clearance``."""
    problems = []
    order = sorted(boxes)
    for index, first in enumerate(order):
        left = boxes[first]
        probe = (left[0] - clearance, left[1] - clearance,
                 left[2] + clearance, left[3] + clearance)
        for second in order[index + 1:]:
            if _overlaps(probe, boxes[second]):
                problems.append(f"{first} overlaps {second}")
    return problems


def _available(circuit, device):
    """Whether a device's definition is present in this circuit.

    A template project already embeds the devices its own sample used (the
    stock UC3525A template carries ``RES``, ``CAP``, ``RESISTOR``, ``BATTERY``,
    ``1N4007`` and friends), so a part naming one of them needs no import at
    all.  Membership of ``circuit.templates`` is therefore the only test that
    matters: whether the definition arrived by ``import_device`` or came with
    the template is not a distinction the placer cares about.
    """
    return device in circuit.templates


def _prepare(circuit, model, base):
    """Measure every part and express it in its own orientation."""
    missing = sorted({part.device for part in model.parts.values()
                      if not _available(circuit, part.device)})
    if missing:
        raise PlacementError(
            "these devices are not available in this circuit (import them "
            "first): " + ", ".join(missing))
    measured, oriented = {}, {}
    for ref, part in model.parts.items():
        metrics = symbol_metrics(circuit, part.device)
        measured[ref] = metrics
        oriented[ref] = _oriented(metrics, part.rotation, part.mirror, base)
    return measured, oriented


def _sizes(oriented, model):
    """Two local rectangles per part: the symbol body and the full occupancy.

    ``body``
        The symbol outline only, grid-aligned.  This is the obstacle the router
        must respect: it never reaches past a pin tip, so a wire leaving that
        pin is always free to run.
    ``full``
        The body unioned with the part's reference and value text.  This is what
        the placer keeps apart, because the text is drawn on the sheet and a
        neighbouring part sitting on top of it is an unreadable drawing.

    Keeping them separate is the whole point: a BUTTON's ``"BUTTON A"`` value
    runs well past its right-hand pin, so using the text box as the routing
    obstacle would wall off that pin.

    Both are grown outwards to the part's own grid, which is what keeps a placed
    part on its lattice.  Growing only ever enlarges a box, so a pin tip that
    :func:`symbol_metrics` kept on the boundary can only end up further outside;
    :func:`_legal_box` re-checks that invariant anyway.
    """
    bodies, fulls, phases = {}, {}, {}
    for ref, data in oriented.items():
        step = data["grid"]
        x0, y0, x1, y1 = data["box"]
        body = _legal_box((_floor_to(x0, step), _floor_to(y0, step),
                           _ceil_to(x1, step), _ceil_to(y1, step)),
                          list(data["pins"].values()))
        part = model.parts[ref]
        text = {"reference": ref, "value": part.value}
        full = body
        for label in _part_labels(data, text):
            full = _union([full, label])
        full = (_floor_to(full[0], step), _floor_to(full[1], step),
                _ceil_to(full[2], step), _ceil_to(full[3], step))
        bodies[ref] = body
        fulls[ref] = _legal_box(full, list(data["pins"].values()))
        phases[ref] = (step, data["phase"][0], data["phase"][1])
    return bodies, fulls, phases


def _occupied_boxes(model, positions, local):
    """Absolute occupied rectangles from local boxes, translated per part."""
    boxes = {}
    for ref in model.parts:
        if ref not in positions:
            continue
        x, y = positions[ref]
        x0, y0, x1, y1 = local[ref]
        boxes[ref] = (x + x0, y + y0, x + x1, y + y1)
    return boxes


def plan(circuit, model, *, grid=design.GRID, gap=None, row_width=None,
         origin=(0, 0), respect_fixed=True, seed=0):
    """Place every part of ``model`` and return a :class:`Placement`.

    ``model`` is a :class:`design.Design`; ``circuit`` is a
    :class:`component_codec.Circuit` with every device it names already
    imported.  Parts with an explicit ``at`` keep that coordinate when
    ``respect_fixed`` is true (``"grid"`` designs are scaled by ``grid``).
    Positions are snapped to each device's natural grid, no two occupied boxes
    overlap, and the same input always produces the same output.

    Options: ``grid`` (the sheet pitch, normally :data:`design.GRID`),
    ``gap`` (clearance between occupied boxes, default two grid steps),
    ``origin`` (where the first cluster starts) and ``seed`` (rotates the
    gravity search order without making the result non-deterministic).
    ``row_width`` is accepted for callers that want to bound the drawing width;
    it is advisory, because the growth heuristic decides the shape.
    """
    if not model.parts:
        raise PlacementError("a design needs at least one part")
    base = int(grid)
    if base <= 0:
        raise PlacementError("grid must be a positive integer")
    clearance = DEFAULT_GAP if gap is None else int(gap)
    if clearance < 0:
        raise PlacementError("gap must not be negative")

    measured, oriented = _prepare(circuit, model, base)
    bodies, fulls, phases = _sizes(oriented, model)
    neighbours, degree = _adjacency(model)
    clusters = _clusters(model, neighbours, degree)

    scale = base if model.units == "grid" else 1
    fixed, frozen, positions = set(), set(), {}
    if respect_fixed:
        for ref, part in model.parts.items():
            if part.at is None:
                continue
            positions[ref] = (int(part.at[0]) * scale, int(part.at[1]) * scale)
            fixed.add(ref)
    boxes = _occupied_boxes(model, positions, fulls)

    occupied = _Occupancy(8 * base)
    for ref, box in boxes.items():
        occupied.add(ref, box)

    origin_x = _floor_to(int(origin[0]), base)
    origin_y = _ceil_to(int(origin[1]), base)

    # Lay out one cluster at a time so a block of related parts stays together
    # instead of being interleaved with unrelated ones.  A cluster that already
    # contains a pinned part grows around that part, which is exactly what a
    # user who pinned the MCU asked for.  A cluster that is a repeated array
    # (a 4x4 keypad, a bank of LEDs) is laid out as a regular grid instead,
    # which is both what a hand-drawn sheet does and far more readable.
    # Geometry carries each part's oriented pins, exit directions and (once it
    # is placed) its origin, which is what the routability term reads.
    geometry = {ref: dict(oriented[ref]) for ref in oriented}
    for ref, point in positions.items():
        geometry[ref]["position"] = point
    pin_links = _net_links(model)

    for _key, members in clusters.items():
        order = _breadth_first(model, neighbours, degree, members)
        free = [ref for ref in order if ref not in fixed]
        if not free:
            continue
        array = _uniform_grid(free, model)
        if array is not None:
            # One anchor per *distinct* neighbouring box: sixteen switches each
            # wired to the MCU would otherwise offer the same box sixteen times
            # and crowd the candidate budget with duplicates.
            anchors = []
            for ref in array:
                for other, _weight in neighbours.get(ref, ()):
                    if other in boxes and boxes[other] not in anchors:
                        anchors.append(boxes[other])
            # A pinned part is not a *neighbour* of the array, so it would not
            # appear in ``anchors`` -- but the array still must not be dropped
            # on top of it.  Offering the remaining placed boxes as fallback
            # seeds makes the search slide the block clear of them instead of
            # abandoning the grid entirely.
            placed = _grid_layout(array, fulls, phases, occupied,
                                  gap=clearance, origin=(origin_x, origin_y),
                                  anchors=anchors,
                                  avoid=[box for box in boxes.values()
                                         if box not in anchors])
            if placed is not None:
                positions.update(placed[0])
                boxes.update(placed[1])
                for ref, point in placed[0].items():
                    geometry[ref]["position"] = point
                # A grid is only readable while it stays a grid, so its members
                # are frozen against the refinement pass.
                frozen.update(placed[0])
                free = [ref for ref in free if ref not in placed[0]]
                if not free:
                    continue
        grown_positions, grown_boxes = _grow(
            free, fulls, phases, occupied, neighbours, gap=clearance,
            origin=(origin_x, origin_y), pin_links=pin_links, geometry=geometry)
        positions.update(grown_positions)
        boxes.update(grown_boxes)

    # Refine the free-standing parts towards their neighbours.  Array members
    # are frozen because moving one would break the grid they form; the map
    # still holds an entry for *every* part, fixed or free, because a free
    # part's neighbour may well be a pinned or frozen one.
    free = [ref for ref in _breadth_first(model, neighbours, degree)
            if ref not in fixed and ref not in frozen]
    gravity_boxes = dict(boxes)
    occupied = _Occupancy(8 * base)
    for ref, box in gravity_boxes.items():
        occupied.add(ref, box)
    iterations = _compact(free, fulls, phases, gravity_boxes, neighbours,
                          occupied, fixed | frozen, passes=8, seed=seed,
                          pin_links=pin_links, geometry=geometry)
    for ref in free:
        box = gravity_boxes[ref]
        positions[ref] = (box[0] - fulls[ref][0], box[1] - fulls[ref][1])

    boxes = _occupied_boxes(model, positions, fulls)
    problems = _overlap_problems(boxes, 0)
    if problems:
        raise PlacementError("internal placement error: " + "; ".join(problems))

    bbox = _union(list(boxes.values())) or (0, 0, 0, 0)
    diagnostics = {
        "parts": len(model.parts),
        "placed": len(positions),
        "fixed": len(fixed),
        "rows": _row_count(boxes, base),
        "iterations": iterations,
        "gap": clearance,
        "grid": base,
        "bbox": bbox,
        "nets": len(model.nets),
        "terminals": len(model.terminals),
        "records": sum(data["records"] for data in measured.values()),
        "undecoded_records": sum(data["undecoded"] for data in measured.values()),
        "warnings": [],
    }
    if diagnostics["undecoded_records"]:
        diagnostics["warnings"].append(
            f"{diagnostics['undecoded_records']} graphic record(s) were not "
            f"decoded; those symbols are measured from their pins only")
    result = Placement(dict(positions), dict(boxes), diagnostics,
                       body_boxes=_occupied_boxes(model, positions, bodies))
    return result


def _row_count(boxes, base):
    """How many distinct horizontal bands the drawing occupies."""
    if not boxes:
        return 0
    tops = sorted({_floor_to(box[1], base) for box in boxes.values()}, reverse=True)
    return len(tops)


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------
def verify(circuit, model, positions, *, clearance=0, sheet=None, far=None,
           report=None):
    """Check a proposed placement before anything is written to a project.

    Returns a list of human-readable problems, each prefixed ``error:`` or
    ``warning:``; an empty list means the drawing is safe to build.  It checks
    that no two occupied rectangles overlap (within ``clearance``), that every
    part sits on its natural grid, that the drawing fits the sheet frame, and
    it flags nets whose pins end up far apart.

    ``report``, when given, is a dict the function fills with the drawing
    bounding box, the sheet verdict, the centring shift and a per-net routing
    summary, so a caller can centre and zoom without parsing messages.
    """
    base = int(design.GRID)
    if not model.parts:
        return ["error: the design has no parts"]
    try:
        measured, oriented = _prepare(circuit, model, base)
    except PlacementError as exc:
        return ["error: " + str(exc)]
    bodies, fulls, _phases = _sizes(oriented, model)

    problems = []
    for ref in model.parts:
        if ref not in positions:
            problems.append(f"error: {ref} has no position")
    boxes = _occupied_boxes(model, positions, fulls)

    for message in _overlap_problems(boxes, int(clearance)):
        problems.append("error: " + message)

    for ref in model.parts:
        if ref not in positions:
            continue
        step, phase_x, phase_y = (measured[ref]["grid"],
                                  oriented[ref]["phase"][0],
                                  oriented[ref]["phase"][1])
        x, y = positions[ref]
        if (x - phase_x) % step or (y - phase_y) % step:
            problems.append(
                f"error: {ref} at ({x}, {y}) is off its {step} grid "
                f"(phase ({phase_x}, {phase_y}))")

    bbox = _union(list(boxes.values())) or (0, 0, 0, 0)
    frame = SHEET if sheet is None else sheet
    width = bbox[2] - bbox[0]
    height = bbox[3] - bbox[1]
    if width > frame[0] or height > frame[1]:
        problems.append(
            f"warning: the drawing is {width // GRID} x {height // GRID} grid "
            f"steps, larger than the {frame[0] // GRID} x {frame[1] // GRID} "
            f"sheet frame")

    if far is None:
        far = 40 * GRID
    nets = []
    for net in model.nets:
        points = []
        for ref, pin in net.pins:
            if ref not in positions or ref not in oriented:
                continue
            offset = oriented[ref]["pins"].get(pin)
            if offset is None:
                continue
            x, y = positions[ref]
            points.append((x + offset[0], y + offset[1]))
        if len(points) < 2:
            continue
        span = 0
        for index, first in enumerate(points):
            for second in points[index + 1:]:
                span = max(span, abs(first[0] - second[0]) + abs(first[1] - second[1]))
        nets.append({"name": net.name, "pins": len(points), "span": span,
                     "far": span > far})
        if span > far:
            problems.append(
                f"warning: net {net.name or '(unnamed)'} spans "
                f"{span // GRID} grid steps across {len(points)} pins")

    if report is not None:
        report.update({
            "bbox": bbox,
            "width": width,
            "height": height,
            "sheet": frame,
            "fits_sheet": width <= frame[0] and height <= frame[1],
            "parts": len(boxes),
            "nets": nets,
            "centring": centring(positions, boxes),
        })
    return problems


def centring(positions, boxes, *, target=(0, 0), align=None):
    """Translation that puts the drawing's bounding box centre on ``target``.

    Proteus opens a project at the template's stored scroll position, so a
    drawing built in a local frame can land off screen (the 8051 example works
    around exactly this with a hand-measured ``VIEW_CENTRE``).  Add the
    returned ``(dx, dy)`` to every position to centre the drawing.  Pass
    ``align`` (usually :data:`design.GRID`) to round the shift onto a grid so
    the parts stay on it.
    """
    used = [box for ref, box in boxes.items() if ref in positions] or list(boxes.values())
    if not used:
        return (int(target[0]), int(target[1]))
    x0 = min(box[0] for box in used)
    y0 = min(box[1] for box in used)
    x1 = max(box[2] for box in used)
    y1 = max(box[3] for box in used)
    dx = int(target[0]) - (x0 + x1) // 2
    dy = int(target[1]) - (y0 + y1) // 2
    if align:
        step = int(align)
        dx = int(round(dx / step)) * step
        dy = int(round(dy / step)) * step
    return (dx, dy)


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------
def _import_devices(circuit, model):
    """Import every device the design names, honouring per-part libraries."""
    wanted = {}
    for part in model.parts.values():
        wanted.setdefault(part.device, part.library)
    imported = []
    for device, library in wanted.items():
        if device in circuit.templates:
            continue
        circuit.import_device(device, library=library)
        imported.append(device)
    return imported


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Place a design JSON automatically and report the result")
    parser.add_argument("--design", required=True, help="design .json file")
    parser.add_argument("--template", default=None,
                        help="Proteus sample project used as the empty sheet")
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument("--verify", action="store_true",
                        help="also run verify() on the result")
    args = parser.parse_args(argv)

    import component_codec as codec

    model = design.Design.load(args.design)
    circuit = codec.Circuit(template_project=args.template)
    _import_devices(circuit, model)
    result = plan(circuit, model)
    problems = verify(circuit, model, result.positions) if args.verify else []

    if args.json:
        print(json.dumps({
            "positions": {ref: list(point) for ref, point in result.positions.items()},
            "boxes": {ref: list(box) for ref, box in result.boxes.items()},
            "bbox": list(result.diagnostics["bbox"]),
            "diagnostics": result.diagnostics,
            "problems": problems,
        }, indent=2))
        return 0
    print(result.report())
    width = max(len(ref) for ref in model.parts)
    for ref, point in sorted(result.positions.items()):
        print(f"  {ref:<{width}}  ({point[0]:>10}, {point[1]:>10})  "
              f"{model.parts[ref].device}")
    for problem in problems:
        print("  " + problem)
    return 0


if __name__ == "__main__":
    sys.exit(main())
