"""Compile a :mod:`design` model into a real Proteus 8.11 project.

This is the top of the file layer: it owns the sequence

    design  ->  import devices  ->  place parts  ->  route nets  ->  save

and nothing else. Each stage is delegated: geometry to :mod:`placement`,
net strategy to :mod:`routing`, native records to :mod:`component_codec`. The
value here is that the order is fixed, the failure modes are explicit, and every
run produces a report that says what actually happened rather than what was
intended.

Design principles
-----------------
* **The design is the only input.** No native offsets, no byte counts, no
  hard-coded coordinates in a caller. A model writes JSON; this module compiles it.
* **Fail loudly, never silently degrade.** If a net is required to be a real wire
  and the router cannot draw it, the compile fails. Falling back to a label is a
  decision recorded in the report, and only allowed where the design permits it.
* **Report what was drawn.** ``CompileReport`` distinguishes parts placed, wires
  drawn, nets joined by label, and anything skipped, so a caller (human or model)
  can check the claim against the artifact.
"""
import json
from pathlib import Path

import design as _design

GRID = _design.GRID

#: Catalogues that hold the current definition when a device name is duplicated.
#: ``DEVIEEE`` is the legacy mirror shipped alongside ``DEVICE``.
CANONICAL_LIBRARIES = ("DEVICE", "DIGITAL", "ANALOG", "DISPLAY", "MEMORY",
                       "MCS8051", "MICRO", "PLD", "TTL", "CMOS")


class CompileError(RuntimeError):
    """The design could not be turned into a project. Nothing was saved."""


class CompileReport:
    """What a compile actually did, per part and per net."""

    def __init__(self, design_model):
        self.design = design_model
        self.template = None
        self.output = None
        self.parts = []            # refs actually placed
        self.positions = {}        # ref -> (x, y) native
        self.nets = []             # one dict per net
        self.terminals = []
        self.bbox = None
        self.warnings = []
        self.strategy = {}         # net name -> "wire" | "trunk" | "label" | "none"
        self.routing = {}          # the router's own summary

    # -- accounting --------------------------------------------------------
    def counts(self):
        by_style = {}
        for net in self.nets:
            by_style[net["style"]] = by_style.get(net["style"], 0) + 1
        return {"parts": len(self.parts), "nets": len(self.nets),
                "terminals": len(self.terminals), "by_style": by_style,
                "wire_length_mm": round(sum(net.get("length", 0) for net in self.nets) / 100000.0, 2)}

    def to_dict(self):
        return {"schema": "proteus811.compile.v1", "output": self.output,
                "template": self.template, "counts": self.counts(),
                "routing": self.routing,
                "positions": {ref: list(xy) for ref, xy in sorted(self.positions.items())},
                "nets": self.nets, "terminals": self.terminals,
                "bbox": list(self.bbox) if self.bbox else None,
                "warnings": list(self.warnings)}

    def to_json(self, indent=1):
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)

    def summary(self):
        counts = self.counts()
        styles = ", ".join(f"{k} {v}" for k, v in sorted(counts["by_style"].items()))
        return (f"{counts['parts']} parts, {counts['nets']} nets ({styles}), "
                f"{counts['terminals']} terminals, {counts['wire_length_mm']} mm of wire")


def default_template(installation=None):
    """Pick an installed sample that the writer round-trips exactly.

    The codec accepts several CDB generations but only some layouts survive a
    write, so the template choice is not cosmetic. These are the verified ones on
    an 8.11 install; the registry lookup keeps it machine independent.
    """
    import paths

    installation = installation or paths.current()
    samples = installation.samples
    if samples is None:
        raise CompileError("No installed Proteus SAMPLES directory was found")
    preferred = [
        samples / "Graph Based Simulation" / "Regulators" / "UC3525A Pwm Controller .pdsprj",
        samples / "Interactive Simulation" / "Animated Circuits" / "Seq01.pdsprj",
    ]
    for candidate in preferred:
        if candidate.exists():
            return candidate
    fallback = installation.template()
    if fallback is None:
        raise CompileError("No usable Proteus sample was found to use as a template")
    return fallback


def _grid_of(units):
    """Design units -> native units per design unit."""
    if units == "native":
        return 1
    return GRID


class Compiler:
    """Compile a design into a project, stage by stage.

    ``Compiler(model)`` then :meth:`place`, :meth:`route`, :meth:`save`. Each
    stage is separate so a caller can inspect or override the placement before
    routing, which is what an interactive or AI-driven loop wants.
    """

    def __init__(self, model, template=None, *, installation=None):
        model.validate()
        self.model = model
        self.report = CompileReport(model)
        self.template = Path(template) if template else default_template(installation)
        self.report.template = str(self.template)
        self.circuit = None
        self._scale = _grid_of(model.units)
        self._pin_cache = {}
        self._boxes = {}
        self._body_boxes = {}

    # -- stage 1: devices --------------------------------------------------
    def load(self):
        """Create the circuit and import every device the design needs.

        A device name can exist in more than one installed catalogue (``RES`` is
        in both ``DEVICE`` and ``DEVIEEE``). That is a lookup detail, not a
        design error, so it is resolved here rather than pushed onto the author:
        an explicit ``library`` in the design always wins, and otherwise the
        canonical catalogue is preferred.
        """
        import component_codec as codec
        import device_library
        import paths

        self.circuit = codec.Circuit(template_project=self.template)
        libraries = self.model.libraries()
        catalogue = device_library.Library(paths.library_root())
        for device in self.model.devices():
            library = libraries.get(device)
            if library is None:
                library = _canonical_library(catalogue, device)
            try:
                self.circuit.import_device(device, library=library)
            except Exception as exc:
                # The template may already embed the device. That is the ideal
                # case, not an error: the definition is present and valid.
                if _already_present(exc):
                    continue
                raise CompileError(f"cannot import device {device!r}: {exc}") from exc
        return self

    # -- stage 2: placement ------------------------------------------------
    def place(self, positions=None):
        """Place parts. ``positions`` overrides the automatic placement.

        If every part in the design carries an explicit ``at`` and is marked
        ``fixed``, the positions are used as-is and the placer is not invoked.
        """
        import placement

        if self.circuit is None:
            self.load()
        if positions is None:
            explicit = {ref: part.at for ref, part in self.model.parts.items()
                        if part.at is not None}
            if len(explicit) == len(self.model.parts):
                # Every part has an explicit position — use them as-is,
                # no placement pass needed.
                positions = {ref: (int(x * self._scale), int(y * self._scale))
                             for ref, (x, y) in explicit.items()}
            else:
                try:
                    plan = placement.plan(self.circuit, self.model)
                    positions = dict(plan.positions)
                    self._boxes = dict(getattr(plan, "boxes", {}) or {})
                    # The router needs the symbol body, which never reaches past a
                    # pin tip; the placement box reserves label text as well and
                    # would forbid a wire from leaving its own pin.
                    self._body_boxes = dict(getattr(plan, "body_boxes", {}) or {})
                except Exception as exc:
                    raise CompileError(f"automatic placement failed: {exc}") from exc
        self._place_at(positions)
        return self

    def _place_at(self, positions):
        missing = [ref for ref in self.model.parts if ref not in positions]
        if missing:
            raise CompileError(f"no position for {', '.join(sorted(missing))}")
        for ref, part in self.model.parts.items():
            x, y = positions[ref]
            self.circuit.add(part.device, ref, part.value, int(x), int(y),
                             rotation=part.rotation,
                             mirror_x=part.mirror[0], mirror_y=part.mirror[1],
                             properties=part.properties or None)
            self.report.parts.append(ref)
            self.report.positions[ref] = (int(x), int(y))
        self._measure()

    def _measure(self):
        """Cache pin geometry and both obstacle box families.

        Two kinds of box are needed and they are not interchangeable: the
        placement box reserves the label text so parts never overlap, while the
        body box is what a wire must avoid. Using the placement box as an
        obstacle would forbid a wire from leaving its own pin, because a label
        box reaches past the pin tip.
        """
        import placement

        metrics = {}
        for ref in self.report.parts:
            part = self.model.parts[ref]
            pins = self.circuit.pins(ref)
            self._pin_cache[ref] = {pin["name"]: (pin["position"], pin["direction"])
                                    for pin in pins}
            try:
                metrics[ref] = placement.symbol_metrics(self.circuit, part.device)
            except Exception:
                metrics[ref] = None
        bodies = {}
        for ref, item in metrics.items():
            if item is None:
                continue
            part = self.model.parts[ref]
            x, y = self.report.positions[ref]
            x0, y0, x1, y1 = item["outline"]
            if part.rotation or any(part.mirror):
                from pin_geometry import transform

                delta = (part.rotation % 360) * 10
                if part.mirror[0]:
                    delta |= 0x10000
                if part.mirror[1]:
                    delta |= 0x20000
                corners = [transform(point, delta) for point in
                           ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
                xs = [point[0] for point in corners]
                ys = [point[1] for point in corners]
                x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
            bodies[ref] = (x0 + x, y0 + y, x1 + x, y1 + y)
        self._body_boxes = bodies
        if not self._boxes:
            self._boxes = _fallback_boxes(self._pin_cache, self.report.positions)

    def pin_map(self):
        """``{(ref, pin): (position, direction)}`` for every placed pin."""
        result = {}
        for ref, pins in self._pin_cache.items():
            for name, value in pins.items():
                result[(ref, name)] = value
        return result

    def boxes(self):
        return dict(self._boxes)

    # -- stage 3: nets -----------------------------------------------------
    def route(self, *, label_fallback=True, sheet=None):
        """Turn the design's nets into wires, trunks or labels.

        The router decides the strategy per net and reports why; this method
        only applies the decisions and records them. A net the design marked
        ``wire`` or ``trunk`` that the router could not draw raises here, which
        is the difference between a compile and an attempt.

        Obstacles are the symbol *bodies*, not the label-inclusive placement
        boxes: a wire may legitimately pass beside a reference text, and a
        label box reaches past a part's own pin tips, which would forbid the
        wire from leaving the pin.
        """
        import routing

        if not self._pin_cache:
            raise CompileError("place() must run before route()")
        self._resolve_nets()
        plan = routing.plan(self.model, self.pin_map(), self._obstacles(),
                            sheet=sheet, label_fallback=label_fallback)
        for result in plan.nets:
            self._apply_net(result)
        self._add_terminals()
        self.report.bbox = _bounding_box(self._boxes, self.report.positions)
        self.report.routing = plan.report()["summary"]
        return self

    def _obstacles(self):
        """Body boxes for routing, falling back to the placement boxes."""
        if self._body_boxes:
            return dict(self._body_boxes)
        return dict(self._boxes)

    def _resolve_nets(self):
        """Map every design net's pins to the device's real logical pin names.

        A design may name a pin the way a datasheet does (``P2.0``) or the way the
        symbol does (``P2.0/A8``). Resolving here means one clear error listing the
        real names instead of a codec exception from deep inside the writer. The
        resolved model is cached so the router sees exactly what will be drawn.
        """
        resolved = {}
        for net in self.model.nets:
            members = []
            for ref, pin in net.pins:
                available = self._pin_cache.get(ref, {})
                if pin in available:
                    members.append((ref, pin))
                    continue
                guess = _match_pin(pin, available)
                if guess is None:
                    raise CompileError(
                        f"net {net.name or '(unnamed)'}: {ref} has no pin {pin!r}; "
                        f"available pins: {', '.join(sorted(available))[:400]}")
                members.append((ref, guess))
            resolved[net.name] = members
        self._resolved = resolved
        return resolved

    def _apply_net(self, result):
        """Draw one routed net and record what it became."""
        members = self._resolved.get(result.name)
        if members is None:
            members = list(result.pins)
        entry = {"name": result.name, "style": result.style,
                 "requested": result.requested, "strategy": result.strategy,
                 "pins": [f"{ref}.{pin}" for ref, pin in members],
                 "length": int(result.length), "bends": int(result.bends)}
        if result.reason:
            entry["reason"] = result.reason
        if result.error:
            entry["error"] = result.error
        try:
            result.apply(self.circuit)
        except Exception as exc:
            raise CompileError(
                f"net {result.name or '(unnamed)'} could not be drawn as "
                f"{result.style}: {exc}") from exc
        if result.style == "label":
            for ref, pin in members:
                self.report.terminals.append({"kind": "label", "name": result.name,
                                              "pin": f"{ref}.{pin}"})
        self.report.nets.append(entry)
        self.report.strategy[result.name or f"#{len(self.report.nets)}"] = result.style

    def _add_terminals(self):
        """Place power/ground/label terminals declared by the design."""
        import paths

        wanted = [term for term in self.model.terminals]
        if not wanted:
            return
        kinds = {term.kind for term in wanted}
        if kinds & {"power", "ground"}:
            # $TERPOWER is embedded in almost no installed sample; borrow the
            # glyph from the one that has it before placing power symbols.
            donor = paths.current().samples
            donor = donor / "Generator Scripts" / "Noise Generator.pdsprj" if donor else None
            if donor is not None and Path(donor).exists():
                self.circuit.import_graphics(donor)
        for term in wanted:
            ref, pin = self._resolve_terminal_pin(term)
            self.circuit.add_terminal(term.kind, term.name, (ref, pin))
            self.report.terminals.append({"kind": term.kind, "name": term.name,
                                          "pin": f"{ref}.{pin}"})

    def _resolve_terminal_pin(self, term):
        ref, pin = term.pin
        available = self._pin_cache.get(ref, {})
        if pin in available:
            return ref, pin
        guess = _match_pin(pin, available)
        if guess is None:
            raise CompileError(f"terminal {term.name}: {ref} has no pin {pin!r}")
        return ref, guess

    # -- stage 4: save -----------------------------------------------------
    def save(self, destination, *, title=None, overwrite=True):
        if not self.report.nets and self.model.nets:
            raise CompileError("route() must run before save()")
        destination = Path(destination).resolve()
        self.circuit.save(destination, title=title or self.model.title,
                          overwrite=overwrite)
        self.report.output = str(destination)
        return destination


def _already_present(exc):
    """True when an import failed only because the definition is already there.

    ``Circuit.import_device`` refuses to overwrite, which is the right contract
    for an editor. For a compiler, a definition the template already embeds is
    exactly what it wanted, so the error is a no-op.
    """
    message = str(exc)
    return ("already imported" in message
            or "already exists" in message)


def _canonical_library(catalogue, device):
    """Pick one installed catalogue for an ambiguous device name, or None.

    Several names ship in both a current and a legacy catalogue. The canonical
    one is ``DEVICE``; the legacy duplicates are ``DEVIEEE`` and friends. A name
    that exists in exactly one catalogue needs no selector at all.
    """
    try:
        hits = [entry["library"] for entry in catalogue.search(device, limit=64)
                if entry["name"].casefold() == device.casefold()]
    except Exception:
        return None
    if len(hits) <= 1:
        return None
    preferred = [name for name in hits if name.upper() in CANONICAL_LIBRARIES]
    if preferred:
        return preferred[0]
    return sorted(hits)[0]


def _pin_tokens(name):
    """Split a symbol pin name into the alternative names a datasheet would use.

    Symbols on this install write a pin as ``P2.0/A8``, ``P3.2/$INT0$`` or plain
    ``A``. The alternatives are the ``/``-separated pieces with Proteus's
    ``$``-quoting removed, so ``P3.2/$INT0$`` yields ``{"P3.2", "INT0"}``.
    """
    tokens = []
    for piece in str(name).split("/"):
        piece = piece.replace("$", "").strip()
        if piece:
            tokens.append(piece)
    return tokens


def _match_pin(wanted, available):
    """Match a datasheet-style pin name against the symbol's own pin names.

    A design may say ``P2.0``, ``INT0`` or ``A`` where the symbol says
    ``P2.0/A8``, ``P3.2/$INT0$`` or ``A``. Matching is deliberately
    conservative: an exact name wins, then a unique alias, and anything
    ambiguous is refused. Guessing beyond that would silently mis-wire a sheet,
    which is far worse than an error message that lists the real pin names.
    """
    if not available:
        return None
    wanted = str(wanted).strip()
    if wanted in available:
        return wanted
    wanted_tokens = set(_pin_tokens(wanted))
    if not wanted_tokens:
        return None
    hits = [name for name in available if wanted_tokens & set(_pin_tokens(name))]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        # Prefer a pin whose *first* alias is the requested name; that is the
        # primary name on this install and resolves cases like P1 vs P1.0.
        primary = [name for name in hits if _pin_tokens(name)[0] == wanted]
        if len(primary) == 1:
            return primary[0]
        return None
    return None


def _fallback_boxes(pin_cache, positions):
    """A conservative occupied rectangle per part, from its pins plus a margin."""
    boxes = {}
    for ref, pins in pin_cache.items():
        xs = [value[0][0] for value in pins.values()]
        ys = [value[0][1] for value in pins.values()]
        if not xs:
            x, y = positions[ref]
            boxes[ref] = (x, y, x, y)
            continue
        boxes[ref] = (min(xs) - GRID, min(ys) - GRID, max(xs) + GRID, max(ys) + GRID)
    return boxes


def _bounding_box(boxes, positions):
    if boxes:
        return (min(b[0] for b in boxes.values()), min(b[1] for b in boxes.values()),
                max(b[2] for b in boxes.values()), max(b[3] for b in boxes.values()))
    if not positions:
        return None
    xs = [xy[0] for xy in positions.values()]
    ys = [xy[1] for xy in positions.values()]
    return (min(xs), min(ys), max(xs), max(ys))


def compile_design(model, destination, *, template=None, installation=None,
                   label_fallback=True, positions=None, title=None):
    """Compile a design and save it. Returns ``(path, CompileReport)``."""
    compiler = Compiler(model, template, installation=installation)
    compiler.load()
    compiler.place(positions)
    compiler.route(label_fallback=label_fallback)
    path = compiler.save(destination, title=title)
    return path, compiler.report


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        description="Compile a design JSON into a Proteus 8.11 project")
    parser.add_argument("design", help="design .json file")
    parser.add_argument("--out", default=None, help="output .pdsprj")
    parser.add_argument("--template", default=None, help="sample used as the empty sheet")
    parser.add_argument("--report", default=None, help="write the compile report here")
    parser.add_argument("--no-label-fallback", action="store_true",
                        help="fail instead of joining an unroutable net with labels")
    args = parser.parse_args(argv)
    model = _design.Design.load(args.design).validate()
    out = args.out or str(Path(args.design).with_suffix(".pdsprj"))
    path, report = compile_design(model, out, template=args.template,
                                  label_fallback=not args.no_label_fallback)
    print(report.summary())
    print(f"saved {path}")
    if args.report:
        Path(args.report).write_text(report.to_json(), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
