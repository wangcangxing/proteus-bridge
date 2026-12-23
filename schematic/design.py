"""Design specification: the interchange format an AI writes, and the engine compiles.

A design is plain JSON so a language model can author it directly and a human can
read the diff. It names devices, references, values and *connections only*. It
never contains native offsets, byte counts or file-format details: everything
below this layer is the compiler's job.

Schema (``proteus811.design.v1``)::

    {
      "schema": "proteus811.design.v1",
      "title": "80C51 4x4 keypad",
      "units": "grid",                     # "grid" (0.1 inch) or "native"
      "parts": [
        {"ref": "U1", "device": "80C51", "value": "80C51",
         "library": null, "at": [-40, 6], "rotation": 0,
         "mirror": [false, false], "group": "mcu", "fixed": false}
      ],
      "nets": [
        {"name": "P20", "pins": ["U1.P2.0/A8", "RP1.R1"], "style": "auto"}
      ],
      "terminals": [
        {"kind": "power", "name": "VCC", "pin": "U1.VCC"}
      ]
    }

Units
-----
``"grid"`` means one unit is one 0.1 inch grid step, which is the only pitch a
Proteus schematic grid snaps to. Native units are ``100000`` per millimetre, so
one grid step is ``254000``. ``"native"`` is accepted for callers that already
work in native units (the placement engine emits them).

Net styles
----------
``auto``   The compiler decides: a real wire for two pins, a shared trunk for a
           small fan-out, net labels when the geometry would be unreadable.
``wire``   A real wire (or a trunk of real wires) is required. The compiler
           fails rather than silently falling back to a label.
``trunk``  Force the bus idiom: every pin leaves in its own exit direction and
           runs to one shared trunk beside the part.
``label``  Join the pins with net labels only. This is what makes a 16-key
           matrix readable and is exactly what a hand-drawn sheet does.
``none``   Declare the connection without drawing it (power rails, nets that a
           template already provides).

Why a separate model exists
---------------------------
The native codec is deliberately conservative: it rejects anything it cannot
reproduce byte for byte. That is the right contract for a file writer, and the
wrong one for an author. This module is where authoring intent is expressed,
validated and normalized, so the layers below only ever see well-formed input.
"""
import json
import re
from pathlib import Path

SCHEMA = "proteus811.design.v1"

#: One 0.1 inch grid step in native units (100000 native units = 1 mm).
GRID = 254000

#: Accepted ``style`` values for a net.
STYLES = ("auto", "wire", "trunk", "label", "none")

#: Accepted terminal kinds, mirroring the native terminal records.
TERMINAL_KINDS = ("label", "power", "ground", "input", "output", "bidir")

#: A sectioned part appends its section letter: ``U25:A`` .. ``U25:D``.
_REF = re.compile(r"^[A-Z][A-Z0-9_]*[0-9][A-Z0-9_]*(?::[A-Z0-9]+)?$")


class DesignError(ValueError):
    """The design is malformed or inconsistent. Nothing has been written."""


def _need(condition, message):
    if not condition:
        raise DesignError(message)


def _coordinate(value, where):
    _need(isinstance(value, (list, tuple)) and len(value) == 2,
          f"{where}: a coordinate is a two-element array")
    _need(all(type(item) is int for item in value),
          f"{where}: coordinates must be integers (grid steps or native units)")
    return int(value[0]), int(value[1])


def _split_pin(text, where):
    """``"U1.P2.0/A8"`` -> ``("U1", "P2.0/A8")``; split on the *first* dot only."""
    _need(isinstance(text, str) and text.count(".") >= 1,
          f"{where}: a pin is written REF.PIN, for example U1.P2.0/A8")
    ref, pin = text.split(".", 1)
    _need(_REF.match(ref), f"{where}: invalid component reference {ref!r}")
    _need(pin.strip(), f"{where}: empty pin name")
    return ref, pin


class Part:
    """One placed component."""

    __slots__ = ("ref", "device", "value", "library", "at", "rotation",
                 "mirror", "group", "fixed", "properties")

    def __init__(self, ref, device, value=None, library=None, at=None,
                 rotation=0, mirror=(False, False), group=None, fixed=False,
                 properties=None):
        self.ref = ref
        self.device = device
        self.value = value if value is not None else device
        self.library = library
        self.at = at
        self.rotation = rotation
        self.mirror = tuple(mirror)
        self.group = group
        self.fixed = fixed
        self.properties = dict(properties or {})

    @property
    def placed(self):
        return self.at is not None

    def to_dict(self):
        return {"ref": self.ref, "device": self.device, "value": self.value,
                "library": self.library,
                "at": list(self.at) if self.at is not None else None,
                "rotation": self.rotation, "mirror": list(self.mirror),
                "group": self.group, "fixed": self.fixed,
                "properties": dict(self.properties)}

    @classmethod
    def from_dict(cls, raw, where="part"):
        _need(isinstance(raw, dict), f"{where}: a part is an object")
        ref = raw.get("ref")
        _need(isinstance(ref, str) and _REF.match(ref),
              f"{where}: invalid reference {ref!r} (a letter, then a digit)")
        device = raw.get("device")
        _need(isinstance(device, str) and device.strip(),
              f"{where} ({ref}): a device name is required")
        at = raw.get("at")
        if at is not None:
            at = _coordinate(at, f"{where} ({ref})")
        rotation = raw.get("rotation", 0)
        _need(type(rotation) is int and rotation % 90 == 0,
              f"{where} ({ref}): rotation must be a multiple of 90")
        mirror = raw.get("mirror", [False, False])
        _need(isinstance(mirror, (list, tuple)) and len(mirror) == 2
              and all(type(item) is bool for item in mirror),
              f"{where} ({ref}): mirror is [x, y] booleans")
        library = raw.get("library")
        _need(library is None or isinstance(library, str),
              f"{where} ({ref}): library is a name or null")
        return cls(ref=ref, device=device, value=raw.get("value"),
                   library=library, at=at, rotation=rotation, mirror=mirror,
                   group=raw.get("group"), fixed=bool(raw.get("fixed", False)),
                   properties=raw.get("properties"))


class Net:
    """One electrical net: a set of pins that must end up connected."""

    __slots__ = ("name", "pins", "style")

    def __init__(self, name, pins, style="auto"):
        self.name = name
        self.pins = list(pins)
        self.style = style

    def to_dict(self):
        return {"name": self.name,
                "pins": [f"{ref}.{pin}" for ref, pin in self.pins],
                "style": self.style}

    @classmethod
    def from_dict(cls, raw, where="net"):
        _need(isinstance(raw, dict), f"{where}: a net is an object")
        style = raw.get("style", "auto")
        _need(style in STYLES, f"{where}: style must be one of {', '.join(STYLES)}")
        pins = raw.get("pins")
        _need(isinstance(pins, list) and len(pins) >= 2,
              f"{where}: a net needs at least two pins")
        resolved = []
        for index, item in enumerate(pins):
            if isinstance(item, (list, tuple)) and len(item) == 2:
                item = f"{item[0]}.{item[1]}"
            resolved.append(_split_pin(item, f"{where} pin #{index + 1}"))
        _need(len(set(resolved)) == len(resolved), f"{where}: duplicate pin in one net")
        name = raw.get("name") or ""
        _need(isinstance(name, str), f"{where}: name must be a string")
        return cls(name=name, pins=resolved, style=style)


class Terminal:
    """One native terminal symbol (power rail, ground, or a net label)."""

    __slots__ = ("kind", "name", "pin")

    def __init__(self, kind, name, pin):
        self.kind = kind
        self.name = name
        self.pin = pin

    def to_dict(self):
        return {"kind": self.kind, "name": self.name,
                "pin": f"{self.pin[0]}.{self.pin[1]}"}

    @classmethod
    def from_dict(cls, raw, where="terminal"):
        _need(isinstance(raw, dict), f"{where}: a terminal is an object")
        kind = raw.get("kind", "label")
        _need(kind in TERMINAL_KINDS,
              f"{where}: kind must be one of {', '.join(TERMINAL_KINDS)}")
        name = raw.get("name")
        _need(isinstance(name, str) and name.strip(), f"{where}: a name is required")
        pin = raw.get("pin")
        if isinstance(pin, (list, tuple)) and len(pin) == 2:
            pin = f"{pin[0]}.{pin[1]}"
        return cls(kind=kind, name=name, pin=_split_pin(pin, f"{where} pin"))


class Design:
    """A validated design: parts, nets and terminals.

    The object is mutable while being authored and normalizes on read: parts are
    keyed by reference, nets own their pin lists, and every referenced pin is
    checked against the parts that exist. :meth:`validate` is what the compiler
    calls before it touches a project.
    """

    def __init__(self, title=None, units="grid"):
        self.title = title
        self.units = units
        self.parts = {}
        self.nets = []
        self.terminals = []

    # -- authoring ---------------------------------------------------------
    def add_part(self, device, ref=None, value=None, **kwargs):
        """Add a part. ``ref`` defaults to a name derived from the device."""
        ref = ref or self.next_ref(device)
        _need(_REF.match(ref), f"invalid reference {ref!r}")
        _need(ref not in self.parts, f"duplicate reference {ref}")
        self.parts[ref] = Part(ref, device, value, **kwargs)
        return ref

    def add_net(self, name, pins, style="auto"):
        net = Net(name, [self._pin(item) for item in pins], style)
        self.nets.append(net)
        return net

    def add_terminal(self, kind, name, pin):
        self.terminals.append(Terminal(kind, name, self._pin(pin)))
        return self

    def next_ref(self, device):
        """First free ``<PREFIX><n>`` for a device, using the usual EDA prefixes."""
        prefix = REF_PREFIXES.get(device.upper(), _default_prefix(device))
        used = {ref for ref in self.parts}
        index = 1
        while f"{prefix}{index}" in used:
            index += 1
        return f"{prefix}{index}"

    # -- queries -----------------------------------------------------------
    def _pin(self, item):
        if isinstance(item, (list, tuple)) and len(item) == 2:
            return (item[0], item[1])
        return _split_pin(item, "pin")

    def devices(self):
        """Devices required by this design, in first-use order."""
        seen = []
        for part in self.parts.values():
            if part.device not in seen:
                seen.append(part.device)
        return seen

    def libraries(self):
        """``{device: library}`` for the devices that pin a specific library."""
        return {part.device: part.library for part in self.parts.values()
                if part.library}

    def pins_of(self, ref):
        return [pin for net in self.nets for r, pin in net.pins if r == ref]

    def nets_of(self, ref):
        return [net for net in self.nets if any(r == ref for r, _ in net.pins)]

    def degree(self, ref):
        return sum(1 for net in self.nets for r, _ in net.pins if r == ref)

    def stats(self):
        return {"parts": len(self.parts), "nets": len(self.nets),
                "terminals": len(self.terminals),
                "pins": sum(len(net.pins) for net in self.nets),
                "multi_pin_nets": sum(1 for net in self.nets if len(net.pins) > 2)}

    # -- validation --------------------------------------------------------
    def validate(self):
        """Raise :class:`DesignError` unless the design can be compiled."""
        _need(self.parts, "a design needs at least one part")
        for net in self.nets:
            for ref, pin in net.pins:
                _need(ref in self.parts,
                      f"net {net.name or '(unnamed)'} refers to unknown part {ref}")
            _need(len(net.pins) >= 2,
                  f"net {net.name or '(unnamed)'} needs at least two pins")
        for terminal in self.terminals:
            ref = terminal.pin[0]
            _need(ref in self.parts,
                  f"terminal {terminal.name} is attached to unknown part {ref}")
        seen = {}
        for net in self.nets:
            for pin in net.pins:
                if pin in seen and seen[pin] is not net:
                    raise DesignError(
                        f"pin {pin[0]}.{pin[1]} belongs to two nets: "
                        f"{seen[pin].name!r} and {net.name!r}")
                seen[pin] = net
        # A label-joined net is a real net in Proteus only if the label text is
        # unique per net and shared by its members; an empty name would merge
        # every label net into one.
        for net in self.nets:
            if net.style == "label":
                _need(net.name, "a label-style net needs a name")
        names = [net.name for net in self.nets if net.name]
        _need(len(names) == len(set(names)), "two nets share one name")
        return self

    def undriven_pins(self, device_pins):
        """Pins the device exposes that no net mentions. ``device_pins`` maps
        ``device`` to a list of logical pin names."""
        result = {}
        for part in self.parts.values():
            known = set(device_pins.get(part.device, ()))
            if not known:
                continue
            used = {pin for net in self.nets for ref, pin in net.pins if ref == part.ref}
            missing = sorted(known - used)
            if missing:
                result[part.ref] = missing
        return result

    # -- serialization -----------------------------------------------------
    def to_dict(self):
        return {"schema": SCHEMA, "title": self.title, "units": self.units,
                "parts": [part.to_dict() for part in self.parts.values()],
                "nets": [net.to_dict() for net in self.nets],
                "terminals": [term.to_dict() for term in self.terminals]}

    def to_json(self, indent=2):
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)

    @classmethod
    def from_dict(cls, raw):
        _need(isinstance(raw, dict), "a design is a JSON object")
        schema = raw.get("schema", SCHEMA)
        _need(schema == SCHEMA,
              f"unsupported design schema {schema!r}; expected {SCHEMA}")
        units = raw.get("units", "grid")
        _need(units in ("grid", "native"), "units must be 'grid' or 'native'")
        design = cls(title=raw.get("title"), units=units)
        for index, item in enumerate(raw.get("parts") or []):
            part = Part.from_dict(item, f"parts[{index}]")
            _need(part.ref not in design.parts, f"duplicate reference {part.ref}")
            design.parts[part.ref] = part
        for index, item in enumerate(raw.get("nets") or []):
            design.nets.append(Net.from_dict(item, f"nets[{index}]"))
        for index, item in enumerate(raw.get("terminals") or []):
            design.terminals.append(Terminal.from_dict(item, f"terminals[{index}]"))
        return design

    @classmethod
    def load(cls, path):
        path = Path(path)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DesignError(f"cannot read design {path}: {exc}") from exc
        return cls.from_dict(raw)

    def save(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json() + "\n", encoding="utf-8")
        return path

    def scaled(self, factor):
        """Return a copy whose explicit ``at`` coordinates are multiplied."""
        if factor == 1:
            return self
        clone = Design(self.title, self.units)
        clone.parts = {ref: Part(part.ref, part.device, part.value, part.library,
                                 None if part.at is None else (part.at[0] * factor,
                                                               part.at[1] * factor),
                                 part.rotation, part.mirror, part.group,
                                 part.fixed, part.properties)
                       for ref, part in self.parts.items()}
        clone.nets = [Net(net.name, net.pins, net.style) for net in self.nets]
        clone.terminals = [Terminal(t.kind, t.name, t.pin) for t in self.terminals]
        return clone

    def __repr__(self):
        return f"<Design {self.title!r} {self.stats()}>"


#: Conventional Proteus reference prefixes, so generated sheets read normally.
REF_PREFIXES = {
    "80C51": "U", "AT89C51": "U", "AT89C52": "U", "PIC16F877A": "U",
    "ATMEGA328P": "U", "STM32F103R6": "U", "4082": "U", "4081": "U", "4071": "U",
    "RES": "R", "RESISTOR": "R", "RESPACK-8": "RP", "POT-HG": "RV",
    "CAP": "C", "CAPACITOR": "C", "CAP-ELEC": "C", "CRYSTAL": "X",
    "INDUCTOR": "L", "DIODE": "D", "LED-RED": "D", "LED-GREEN": "D",
    "7SEG-COM-ANODE": "LED", "7SEG-COM-CATHODE": "LED",
    "BUTTON": "SW", "SWITCH": "SW", "SW-SPST": "SW",
    "NPN": "Q", "PNP": "Q", "SPEAKER": "LS", "BUZZER": "BZ",
    "MOTOR": "M", "RELAY": "K", "FUSE": "F", "LAMP": "LP",
}


def _default_prefix(device):
    """Fall back to ``U`` for parts Proteus models as subcircuits."""
    letters = re.sub(r"[^A-Za-z]", "", device).upper()
    return (letters[:1] or "U")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Validate and summarize a design JSON file")
    parser.add_argument("design", help="design .json file")
    parser.add_argument("--json", action="store_true", help="print the normalized design")
    args = parser.parse_args()
    model = Design.load(args.design).validate()
    print(json.dumps(model.stats(), indent=2))
    if args.json:
        print(model.to_json())
