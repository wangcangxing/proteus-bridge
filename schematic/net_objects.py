"""Native wire, junction and terminal records; unknown sheet bytes are reported."""
import math
import re
import struct

from proteus_project import Project, UnsupportedFormat, _lp, _cstring, _need
from pin_geometry import _definitions, _u32, _string, transform

TERMINALS = {"label": ("$TERDEFAULT", 9), "input": ("$TERINPUT", 10),
             "output": ("$TEROUTPUT", 11), "bidir": ("$TERBIDIR", 12),
             "power": ("$TERPOWER", 13), "ground": ("$TERGROUND", 13)}


def _text(data, offset, style, role):
    _need(data[offset] == 255, "Missing label text marker")
    value, span, position = _lp(data, offset + 1)
    _need(struct.unpack_from("<I", data, position + 14)[0] == role, "Unexpected label text role")
    font, end = _cstring(data, position + 34)
    actual_style, end = _cstring(data, end)
    _need(font and actual_style == style and data[end:end + 4] == bytes(4), "Unexpected label text style")
    return {"text": value, "span": span, "xy_offset": position,
            "position": struct.unpack_from("<ii", data, position),
            "tail_hex": bytes(data[position:end + 4]).hex()}, end + 4


def read_wire(data, offset):
    _need(data[offset:offset + 6] == b"\0\x1d\0\0\0\0" and data[offset + 25:offset + 30] == b"WIRE\0", "Not a plain native wire")
    count = struct.unpack_from("<H", data, offset + 30)[0]
    _need(count < 100, "Too many wire labels")
    position, labels = offset + 32, []
    for _ in range(count):
        label, position = _text(data, position, "WIRE LABEL", 48)
        labels.append(label)
    count = struct.unpack_from("<H", data, position)[0]
    position += 2
    _need(2 <= count <= 10000 and position + count * 8 <= len(data), "Truncated wire point array")
    points = [struct.unpack_from("<ii", data, position + i * 8) for i in range(count)]
    return {"offset": offset, "end": position + count * 8, "points": points, "labels": labels}


def read_terminal(data, offset):
    _need(data[offset] == 0x10, "Not a terminal")
    x, y, rotation = struct.unpack_from("<iiI", data, offset + 1)
    symbol, _, position = _lp(data, offset + 13)
    matches = [kind for kind, (name, _) in TERMINALS.items() if name == symbol]
    _need(len(matches) == 1, "Unknown terminal symbol")
    kind = matches[0]
    terminal_type, flags = struct.unpack_from("<IH", data, position)
    _need(terminal_type == TERMINALS[kind][1] and flags == 0, "Unknown terminal fields")
    label, position = _text(data, position + 6, "TERMINAL LABEL", 52)
    reference = struct.unpack_from("<I", data, position)[0]
    return {"offset": offset, "end": position + 4, "kind": kind, "symbol": symbol,
            "name": label["text"], "position": (x, y), "rotation": rotation,
            "label": label, "wire": reference}


def terminal_markers(dsn, symbol):
    candidates = []
    for body, end in _definitions(dsn, symbol):
        count, reserved = struct.unpack_from("<II", dsn, body + 4)
        if reserved != 1 or count > 100:
            continue
        position, markers = body + 12, {}
        for _ in range(count):
            size = _u32(dsn, position)
            _need(size >= 12 and position + size <= end, "Invalid terminal glyph record")
            if size >= 40 and dsn[position + 8:position + 10] == b"\x06\x02":
                name, _ = _string(dsn, position + 28, position + size)
                if name in ("$MKRNODE", "$MKRLABEL"):
                    markers[name] = struct.unpack_from("<ii", dsn, position + 16)
            position += size
        if position == end and "$MKRNODE" in markers and "$MKRLABEL" in markers:
            candidates.append(markers)
    _need(len(candidates) == 1, "Missing or ambiguous terminal glyph")
    return candidates[0]


def label_record(name, position, style="TERMINAL LABEL", role=52, tail_hex=None):
    raw = name.encode("ascii")
    _need(len(raw) < 255 and all(32 <= value < 127 for value in raw), "Use a short printable ASCII net name")
    if tail_hex is not None:
        tail = bytearray.fromhex(tail_hex)
        _need(len(tail) >= 38, "Truncated stored label style")
        struct.pack_into("<ii", tail, 0, *position)
        encoded = b"\xff" + bytes([len(raw)]) + raw + tail
        _, end = _text(encoded, 0, style, role)
        _need(end == len(encoded), "Unexpected stored label suffix")
        return encoded
    # Text layout and font fields are from the installed Rescap terminal label.
    attributes = bytearray(bytes.fromhex("00 00 00 00 08 10 34 00 00 00 30 e0 03 00 c0 19 03 00 00 00 00 00 01 20 ff 01"))
    struct.pack_into("<I", attributes, 6, role)
    return (b"\xff" + bytes([len(raw)]) + raw + struct.pack("<ii", *position) + attributes
            + b"Default Font\0" + style.encode("ascii") + bytes(5))


def terminal_record(dsn, kind, name, contact, rotation=0, label=None):
    _need(kind in TERMINALS, "Unknown terminal kind")
    symbol, terminal_type = TERMINALS[kind]
    markers = terminal_markers(dsn, symbol)
    node = transform(markers["$MKRNODE"], rotation)
    anchor = tuple(contact[i] - node[i] for i in (0, 1))
    label_tip = transform(markers["$MKRLABEL"], rotation)
    label_position = tuple(anchor[i] + label_tip[i] for i in (0, 1))
    if label is not None:
        label_position = label["position"]
    raw = symbol.encode("ascii")
    record = b"\x10" + struct.pack("<iiI", *anchor, rotation) + bytes([len(raw)]) + raw
    record += struct.pack("<IH", terminal_type, 0) + label_record(name, label_position, tail_hex=label.get("tail_hex") if label else None) + bytes(4)
    direction = ((node[0] > 0) - (node[0] < 0), (node[1] > 0) - (node[1] < 0))
    _need(direction in ((1, 0), (-1, 0), (0, 1), (0, -1)), "Unsupported terminal contact direction")
    return record, direction


def encode_net_body(objects, parts, templates, connections, body_offset, dsn, terminals=()):
    """Add actual native terminal objects; pseudo pins exist only inside the encoder."""
    from wire_codec import encode_connected_body
    objects, parts, connections = list(objects), list(parts), list(connections)
    by_ref = {part["ref"]: part for part in parts}
    for index, terminal in enumerate(terminals):
        kind, name = terminal["kind"], terminal.get("name", "")
        endpoint = terminal.get("pin")
        if endpoint is not None:
            ref, pin = endpoint
            _need(ref in by_ref, "Terminal component does not exist")
            part = by_ref[ref]
            template = part.get("template") or templates[part["device"]]
            _need(pin in template["pin_offsets"], "Terminal pin does not exist")
            tip = tuple(part[axis] + template["pin_offsets"][pin][i] for i, axis in enumerate(("x", "y")))
            direction = template["pin_directions"][pin]
            contact = terminal.get("position") or tuple(tip[i] + direction[i] * 508000 for i in (0, 1))
        else:
            contact = terminal.get("position")
            _need(contact is not None, "An unconnected terminal needs an explicit contact position")
        rotation = terminal.get("rotation")
        if rotation is None and endpoint is not None:
            node = terminal_markers(dsn, TERMINALS[kind][0])["$MKRNODE"]
            rotations = [angle for angle in (0, 900, 1800, 2700)
                         if tuple((v > 0) - (v < 0) for v in transform(node, angle)) == tuple(-v for v in direction)]
            _need(rotations, "Cannot orient terminal toward pin")
            rotation = rotations[0]
        elif rotation is None:
            rotation = 0
        record, terminal_direction = terminal_record(dsn, kind, name, contact, rotation, terminal.get("label"))
        pseudo = "@TERMINAL_" + terminal.get("id", "T" + str(index + 1))
        _need(pseudo not in by_ref, "Reserved terminal reference collision")
        term_template = {"pins": [("PIN", "")], "pin_offsets": {"PIN": (0, 0)},
                         "pin_directions": {"PIN": terminal_direction}}
        objects.append(record)
        parts.append({"ref": pseudo, "device": "@TERMINAL", "x": contact[0], "y": contact[1], "template": term_template})
        if endpoint is not None:
            connections.append({"first": (ref, pin), "second": (pseudo, "PIN"), "points": terminal.get("points"),
                                "layout": terminal.get("layout"), "labels": terminal.get("labels", []),
                                "preserve_geometry": terminal.get("preserve_geometry", False)})
    return encode_connected_body(objects, parts, templates, connections, body_offset)


def power_rails_bytes(rails, bindings=()):
    """Serialize the public text PWRRAILS.DAT format observed in official samples."""
    def safe(name):
        _need(isinstance(name, str) and name and all(32 <= ord(c) < 127 and c not in "{}=,\r\n" for c in name),
              "Invalid power rail name")
        return name
    rows = ["{*RAILS}"]
    for name, value in dict(rails).items():
        voltage, flags = (value["voltage"], value.get("flags", "POWER")) if isinstance(value, dict) else (value, "POWER")
        _need(type(voltage) in (int, float) and math.isfinite(voltage), "Rail voltage must be finite")
        _need(flags in ("", "POWER"), "Unknown power rail flags")
        rows.append("{" + safe(name) + "=" + format(voltage, ".15g") + "," + flags + "}")
    rows.append("{*BINDINGS}")
    for name, rail in dict(bindings).items():
        _need(rail in dict(rails), "Binding target rail does not exist")
        rows.append("{" + safe(name) + "=" + safe(rail) + "}")
    return ("\n".join(rows) + "\n").encode("ascii")


def read_power_rails(data):
    text = data.decode("ascii")
    rails, bindings, unknown, section = {}, {}, [], None
    for raw in text.splitlines():
        line = raw.strip().strip("{}")
        if not line:
            continue
        if line in ("*RAILS", "*BINDINGS"):
            section = line
        elif section == "*RAILS" and "=" in line:
            name, value = line.split("=", 1)
            voltage, _, flags = value.partition(",")
            try:
                voltage = float(voltage)
                _need(math.isfinite(voltage), "Invalid stored rail voltage")
            except ValueError:
                unknown.append(raw)
                continue
            rails[name] = {"voltage": voltage, "flags": flags}
        elif section == "*BINDINGS" and "=" in line:
            name, rail = line.split("=", 1)
            bindings[name] = rail
        else:
            unknown.append(raw)
    return {"rails": rails, "bindings": bindings, "unknown_lines": unknown}


def decode_net_objects(project):
    project = project if isinstance(project, Project) else Project(project)
    dsn = project._dsn
    circuits = [match.start() for match in re.finditer(b"ISIS CIRCUIT FILE\x1a\0", dsn)]
    _need(len(circuits) == 2, "Requires one root sheet and one default sheet")
    start = dsn.index(b"OBJECT DATA\0", circuits[0]) + 12
    end = circuits[1] - 1
    _need(dsn[end] == 255, "Unexpected sheet terminator")
    wires, terminals, junctions, wire_ends, ranges = {}, [], [], [], []
    from component_codec import _entities
    entities, _ = _entities(project._cdb)
    pin_references = {}
    for ref, component in project._components.items():
        position = component["xy_offset"] + 25
        names = [name for name, number in entities[ref]["pins"]]
        _need(len(names) == component["pin_count"], "Entity pin count mismatch")
        for index, name in enumerate(names):
            pin_references[(ref, name)] = struct.unpack_from("<I", dsn, position + 4 * index)[0]
        ranges.append((component["dsn_record_start"] - 1, position + 4 * len(names), "component"))
    for match in re.finditer(b"WIRE\0", dsn[start:end]):
        offset = start + match.start() - 25
        try:
            wire = read_wire(dsn, offset)
            _need(start <= offset < wire["end"] <= end, "Wire outside sheet")
        except (UnsupportedFormat, struct.error, IndexError):
            continue
        wires[offset] = wire
        ranges.append((offset, wire["end"], "wire"))
    for match in re.finditer(rb"\x10.{12}[\x08-\x0f]\$TER[A-Z]+", dsn[start:end], re.DOTALL):
        offset = start + match.start()
        try:
            terminal = read_terminal(dsn, offset)
            _need(terminal["end"] <= end, "Terminal outside sheet")
        except (UnsupportedFormat, struct.error, IndexError):
            continue
        terminals.append(terminal)
        ranges.append((offset, terminal["end"], "terminal"))
    occupied = {position for left, right, _ in ranges for position in range(left, right)}
    # Every 0x01 node record lists the wires that meet at its position. Two to
    # four references are a wire junction; one reference is a wire's free end
    # (a dangling stub, often carrying a net label). Both are recognized sheet
    # objects; only real junctions join wire networks.
    for position in range(start, end - 24):
        if position in occupied or dsn[position] != 1:
            continue
        node_position = struct.unpack_from("<ii", dsn, position + 1)
        slots = struct.unpack_from("<4I", dsn, position + 9)
        references = [reference for reference in slots if reference]
        if not (1 <= len(references) <= 4 and len(set(references)) == len(references)
                and all(reference in wires for reference in references)
                and all(node_position in (wires[reference]["points"][0],
                                          wires[reference]["points"][-1])
                        for reference in references)):
            continue
        if len(references) == 1:
            wire_ends.append({"offset": position, "end": position + 25,
                              "position": node_position, "wire": references[0]})
            ranges.append((position, position + 25, "wire_end"))
        else:
            junctions.append({"offset": position, "end": position + 25,
                              "position": node_position, "wires": references})
            ranges.append((position, position + 25, "junction"))
        occupied.update(range(position, position + 25))
    unknown, cursor = [], start
    for left, right, kind in sorted(ranges):
        if left > cursor:
            unknown.append({"start": cursor, "end": left, "prefix": bytes(dsn[cursor:min(left, cursor + 16)]).hex()})
        _need(left >= cursor, "Overlapping recognized object records")
        cursor = right
    if cursor < end:
        unknown.append({"start": cursor, "end": end, "prefix": bytes(dsn[cursor:min(end, cursor + 16)]).hex()})
    # Sheet annotations (graphic template blocks, text regions and probes)
    # are non-electrical; they are reported separately and never block decoding
    # connectivity. Anything else stays an unknown object.
    ignored_tags = {0x08: "graphic", 0x22: "annotation", 0x30: "probe"}
    annotations, remaining = [], []
    for item in unknown:
        tag = dsn[item["start"]] if item["start"] < len(dsn) else None
        if tag in ignored_tags:
            annotations.append({"start": item["start"], "end": item["end"],
                                "tag": tag, "kind": ignored_tags[tag]})
        else:
            remaining.append(item)
    unknown = remaining
    missing = sorted({reference for reference in pin_references.values() if reference and reference not in wires}
                     | {terminal["wire"] for terminal in terminals if terminal["wire"] and terminal["wire"] not in wires})
    parents = {offset: offset for offset in wires}
    def find(offset):
        while parents[offset] != offset:
            offset = parents[offset]
        return offset
    def merge(references):
        for reference in references[1:]:
            parents[find(reference)] = find(references[0])
    for junction in junctions:
        merge(junction["wires"])
    # Keep geometrical connectivity separate from the later name-based electrical union.
    physical = {}
    for offset in wires:
        physical.setdefault(find(offset), {"wires": [], "pins": [], "terminals": []})["wires"].append(offset)
    for pin, reference in pin_references.items():
        if reference in parents:
            physical[find(reference)]["pins"].append(pin)
    for index, terminal in enumerate(terminals):
        if terminal["wire"] in parents:
            physical[find(terminal["wire"])]["terminals"].append(index)
    physical_junctions = {}
    for junction in junctions:
        physical_junctions.setdefault(find(junction["wires"][0]), []).append(junction)
    from pin_geometry import pin_position
    locations = {}
    def location(pin):
        if pin not in locations:
            item = project._components[pin[0]]
            x, y, rotation = struct.unpack_from("<iiI", dsn, item["xy_offset"])
            locations[pin] = pin_position(dsn, item["symbol"], pin[1], (x, y), rotation)
        return locations[pin]
    def orient(points, first, second):
        if tuple(points[0]) == first and tuple(points[-1]) == second:
            return points
        if tuple(points[-1]) == first and tuple(points[0]) == second:
            return list(reversed(points))
        raise UnsupportedFormat("Stored wire does not end at its referenced pin/node")
    connections, semantic_terminals, unsupported = [], {}, []
    pin_labels, floating_labels = {}, []

    def contact_of(terminal):
        if "contact" not in terminal:
            tip = transform(terminal_markers(dsn, terminal["symbol"])["$MKRNODE"], terminal["rotation"])
            terminal["contact"] = tuple(terminal["position"][i] + tip[i] for i in (0, 1))
        return terminal["contact"]

    def remember_labels(key, labels):
        texts = [label["text"] for label in labels if label.get("text")]
        if not texts:
            return
        if key is None:
            floating_labels.extend(text for text in texts if text not in floating_labels)
            return
        bucket = pin_labels.setdefault(key, [])
        for text in texts:
            if text not in bucket:
                bucket.append(text)

    for index, terminal in enumerate(terminals):
        if not terminal["wire"]:
            semantic_terminals[index] = {"id": "T" + str(index + 1), "kind": terminal["kind"], "name": terminal["name"], "pin": None,
                                        "position": contact_of(terminal), "rotation": terminal["rotation"], "label": terminal["label"]}
    for group_id, group in physical.items():
        try:
            nodes = physical_junctions.get(group_id, [])
            endpoints = {pin: (location(pin), pin_references[pin]) for pin in group["pins"]}
            for index in group["terminals"]:
                terminal = terminals[index]
                endpoints[("@TERMINAL_T" + str(index + 1), "PIN")] = (contact_of(terminal), terminal["wire"])
            # Model the group as a tree whose edges are wires and whose nodes
            # are junctions, pins/terminals, or free wire ends. A 0x01 record
            # with a single reference, and any unmatched wire end, is a free end.
            def wire_node_pair(wire):
                offset = wire["offset"]
                starts = (tuple(wire["points"][0]), tuple(wire["points"][-1]))
                degenerate = starts[0] == starts[1]
                choices = []
                for end, position in enumerate(starts):
                    options = [("junction", junction["offset"]) for junction in nodes
                               if offset in junction["wires"]
                               and tuple(junction["position"]) == position]
                    options += [("endpoint", key) for key, (point, reference) in endpoints.items()
                                if reference == offset and (tuple(point) == position or degenerate)]
                    choices.append(options)
                best = None
                for first in choices[0] + [("free", offset, 0)]:
                    for second in choices[1] + [("free", offset, 1)]:
                        if first == second:
                            continue
                        score = (first[0] != "free") + (second[0] != "free")
                        if best is None or score > best[0]:
                            best = (score, (first, second))
                return best[1]
            wire_nodes = {offset: wire_node_pair(wires[offset]) for offset in group["wires"]}
            # Prune dangling branches that reach no pin or terminal; they carry
            # labels (and drawing geometry) but no connectivity.
            adjacency = {}
            for offset, pair in wire_nodes.items():
                for node in pair:
                    adjacency.setdefault(node, set()).add(offset)
            removed = set()
            queue = [node for node, edges in adjacency.items() if node[0] != "endpoint" and len(edges) <= 1]
            while queue:
                node = queue.pop()
                if node[0] == "endpoint":
                    continue
                active = [edge for edge in adjacency.get(node, ()) if edge not in removed]
                if len(active) > 1:
                    continue
                for edge in active:
                    removed.add(edge)
                    for other in wire_nodes[edge]:
                        if other == node:
                            continue
                        adjacency[other].discard(edge)
                        if other[0] != "endpoint" and len(adjacency[other]) <= 1:
                            queue.append(other)
                adjacency[node].clear()
            kept = [wires[offset] for offset in group["wires"] if offset not in removed]
            group_labels = [label for offset in group["wires"]
                            for label in wires[offset]["labels"] if label.get("text")]
            hub = group["pins"][0] if group["pins"] else None
            if kept:
                remember_labels(hub, group_labels)
            elif group["pins"] or group["terminals"]:
                # A pin or terminal on a purely dangling wire still owns its
                # wire labels; keep them addressable on that pin.
                if hub is not None:
                    remember_labels(hub, group_labels)
                elif group_labels:
                    remember_labels(None, group_labels)
            if not kept:
                for index in group["terminals"]:
                    terminal = terminals[index]
                    semantic_terminals.setdefault(index, {
                        "id": "T" + str(index + 1), "kind": terminal["kind"], "name": terminal["name"],
                        "pin": None, "position": contact_of(terminal), "rotation": terminal["rotation"],
                        "label": terminal["label"]})
                continue
            # Endpoints attached to surviving wires.
            active_edges = set(wire_nodes) & {wire["offset"] for wire in kept}
            active_nodes = {node for offset in active_edges for node in wire_nodes[offset]}
            active_endpoints = {node[1]: (endpoints[node[1]], [offset for offset in active_edges
                               if wire_nodes[offset][0] == node or wire_nodes[offset][1] == node])
                               for node in active_nodes if node[0] == "endpoint"}
            active_pins = [pin for pin in group["pins"] if pin in active_endpoints]
            active_terminals = [index for index in group["terminals"]
                                if ("@TERMINAL_T" + str(index + 1), "PIN") in active_endpoints]
            active_hub = active_pins[0] if active_pins else hub
            for index in group["terminals"]:
                terminal = terminals[index]
                attached = ("@TERMINAL_T" + str(index + 1), "PIN") in active_endpoints
                semantic_terminals[index] = {"id": "T" + str(index + 1), "kind": terminal["kind"],
                    "name": terminal["name"], "pin": active_hub if attached or active_pins else None,
                    "position": contact_of(terminal), "rotation": terminal["rotation"],
                    "label": terminal["label"], "preserve_geometry": True}
            local_connections = [{"first": active_hub, "second": pin, "points": None,
                                  "preserve_geometry": True} for pin in active_pins[1:]]
            junction_nodes = [node for node in active_nodes if node[0] == "junction"]
            if not junction_nodes:
                _need(len(kept) == 1 and len(active_endpoints) == 2,
                      "Only one wire or an explicit junction tree can be rebuilt without changing the route")
                wire = kept[0]
                if active_pins:
                    origin = active_pins[0]
                elif active_terminals:
                    origin = ("@TERMINAL_T" + str(active_terminals[0] + 1), "PIN")
                else:
                    origin = next(iter(active_endpoints))
                other = next(key for key in active_endpoints if key != origin)
                points = orient(wire["points"], active_endpoints[origin][0][0],
                                active_endpoints[other][0][0])
                if local_connections:
                    local_connections[0]["points"] = points
                    local_connections[0]["labels"] = wire["labels"]
                elif active_terminals:
                    semantic_terminals[active_terminals[0]]["points"] = points
                    semantic_terminals[active_terminals[0]]["labels"] = wire["labels"]
            else:
                positions = [junction["position"] for junction in nodes
                             if ("junction", junction["offset"]) in junction_nodes]
                position_of = {("junction", junction["offset"]): tuple(junction["position"])
                               for junction in nodes}
                _need(len(active_edges) == len(active_endpoints) + len(junction_nodes) - 1,
                      "Only one wire or an explicit junction tree can be rebuilt without changing the route")
                paths, labels = {}, {}
                for node, (endpoint, refs) in active_endpoints.items():
                    _need(len(refs) == 1, "Several pins share one branch")
                    wire = wires[refs[0]]
                    pair = wire_nodes[refs[0]]
                    other = pair[1] if pair[0] == ("endpoint", node) else pair[0]
                    _need(other[0] == "junction", "A pin branch must meet exactly one junction")
                    paths[node] = orient(wire["points"], endpoint[0], position_of[other])
                    if wire["labels"]:
                        labels[node] = wire["labels"]
                links = []
                for wire in kept:
                    offset = wire["offset"]
                    if offset not in active_edges:
                        continue
                    pair = wire_nodes[offset]
                    if pair[0][0] == "junction" and pair[1][0] == "junction":
                        first, second = position_of[pair[0]], position_of[pair[1]]
                        links.append({"first": first, "second": second,
                                      "points": orient(wires[offset]["points"], first, second),
                                      "labels": wires[offset]["labels"]})
                layout = {"paths": paths, "labels": labels}
                if len(positions) == 1:
                    layout["junction"] = positions[0]
                else:
                    layout.update(junctions=positions, links=links)
                if local_connections:
                    local_connections[0]["layout"] = layout
                elif active_terminals:
                    semantic_terminals[active_terminals[0]]["layout"] = layout
            connections.extend(local_connections)
        except (UnsupportedFormat, struct.error, IndexError, KeyError) as exc:
            unsupported.append({"wires": group["wires"], "reason": str(exc)})
    for index, terminal in enumerate(terminals):
        semantic_terminals.setdefault(index, {
            "id": "T" + str(index + 1), "kind": terminal["kind"], "name": terminal["name"],
            "pin": None, "position": contact_of(terminal), "rotation": terminal["rotation"],
            "label": terminal["label"]})
    names = {}
    for offset, wire in wires.items():
        for label in wire["labels"]:
            if label["text"]:
                names.setdefault(label["text"], []).append(offset)
    for terminal in terminals:
        name = terminal["name"] or ("GND" if terminal["kind"] == "ground" else "")
        if name and terminal["wire"] in wires:
            names.setdefault(name, []).append(terminal["wire"])
    for references in names.values():
        merge(references)
    nets = {}
    for offset in wires:
        nets.setdefault(find(offset), {"wires": [], "pins": [], "names": [], "terminals": []})["wires"].append(offset)
    for pin, reference in pin_references.items():
        if reference in parents:
            nets[find(reference)]["pins"].append(pin)
        elif reference == 0:
            nets[pin] = {"wires": [], "pins": [pin], "names": [], "terminals": []}
    for name, references in names.items():
        nets[find(references[0])]["names"].append(name)
    for index, terminal in enumerate(terminals):
        if terminal["wire"] in parents:
            nets[find(terminal["wire"])]["terminals"].append(index)
        elif terminal["wire"] == 0:
            name = terminal["name"] or ("GND" if terminal["kind"] == "ground" else "")
            key = find(names[name][0]) if name in names else ("terminal", name or index)
            nets.setdefault(key, {"wires": [], "pins": [], "names": [name] if name else [], "terminals": []})["terminals"].append(index)
    for offset, wire in wires.items():
        wire["pin_references"] = [pin for pin, reference in pin_references.items() if reference == offset]
        wire["terminal_indices"] = [index for index, terminal in enumerate(terminals) if terminal["wire"] == offset]
        wire["junction_indices"] = [index for index, junction in enumerate(junctions) if offset in junction["wires"]]
    return {"wires": list(wires.values()), "terminals": terminals, "junctions": junctions,
            "wire_ends": wire_ends, "annotations": annotations,
            "pin_labels": pin_labels, "floating_labels": floating_labels,
            "nets": list(nets.values()), "connections": connections,
            "semantic_terminals": [semantic_terminals[index] for index in sorted(semantic_terminals)],
            "unsupported_rebuild": unsupported,
            "unknown_ranges": unknown, "missing_wire_references": missing,
            "complete": not unknown and not missing,
            "rebuild_complete": not unknown and not missing and not unsupported}
