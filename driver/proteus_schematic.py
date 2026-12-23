"""Offline schematic bridge for proteus-bridge.

Wraps the vendored ``schematic/`` compiler (design JSON -> placed & routed
Proteus project) behind one JSON-per-invocation command line so the Node CLI
and MCP server can call it. Nothing here launches Proteus or touches the
installation; ``verify`` is orchestrated in Node and reuses the isolated
desktop driver in ``proteus_driver.py``.

Subcommands:
    build <design.json> [--out out.pdsprj] [--template t.pdsprj]
                        [--no-label-fallback] [--title T] [--exe PDS.EXE]
    export-design <project.pdsprj> [--out design.json]
    expect <design.json> [--template t.pdsprj] [--exe PDS.EXE]
    validate <design.json> [--exe PDS.EXE]
    library --search <query> [--limit N] [--exe PDS.EXE]
    library --pins <device> [--library NAME] [--exe PDS.EXE]

Every command prints a single JSON object on the last stdout line; failures
print ``{"ok": false, "error": "..."}`` and exit with code 1.
"""
import argparse
import json
import os
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMATIC = ROOT / "schematic"
if str(SCHEMATIC) not in sys.path:
    sys.path.insert(0, str(SCHEMATIC))


def _emit(payload):
    print(json.dumps(payload, ensure_ascii=False))


def _configure_paths(exe=None):
    """Resolve the Proteus installation, honouring --exe / PROTEUS_EXE."""
    import paths

    exe_path = exe or os.environ.get("PROTEUS_EXE")
    if exe_path:
        resolved = Path(exe_path).expanduser().resolve()
        if not resolved.is_file():
            raise RuntimeError(f"PDS.EXE not found: {resolved}")
        # PDS.EXE lives in <install>/BIN; DATA/ and LIBRARY live under <install>.
        paths.configure(install=str(resolved.parent.parent))
    installation = paths.current()
    if installation.library is None:
        raise RuntimeError(
            "No installed Proteus DEVICE LIBRARY was found; "
            "pass --exe <PDS.EXE> or set PROTEUS_EXE / PROTEUS_PATH")
    return installation


def _resolve_pin(compiler_module, pin_cache, ref, pin, where):
    available = pin_cache.get(ref, {})
    if pin in available:
        return pin
    guess = compiler_module._match_pin(pin, available)
    if guess is None:
        raise RuntimeError(
            f"{where}: {ref} has no pin {pin!r}; "
            f"available pins: {', '.join(sorted(available))[:400]}")
    return guess


def cmd_build(args):
    import compile as compiler
    import design as design_module

    _configure_paths(args.exe)
    model = design_module.Design.load(args.design).validate()
    destination = args.out or str(Path(args.design).with_suffix(".pdsprj"))
    path, report = compiler.compile_design(
        model,
        destination,
        template=args.template,
        label_fallback=not args.no_label_fallback,
        title=args.title,
    )
    payload = report.to_dict()
    payload["ok"] = True
    payload["output"] = str(path)
    return payload


class CommandFailure(Exception):
    """A failure with an explicit machine-readable payload (code/fallback/...)."""

    def __init__(self, message, **extra):
        super().__init__(message)
        self.payload = {"ok": False, "error": message, **extra}


IMAGE_FALLBACK_HINT = (
    "该 .pdsprj 无法离线解码为原理图结构。请转向图片理解：在 Proteus 中打开工程并截取原理图，"
    "把截图粘贴/拖入聊天，由模型直接看图分析。"
)


RESERVED_POWER_NAMES = ("GND", "VCC", "VDD", "VSS", "VEE")


def _reserved_power_info(name):
    """Map a reserved power label (e.g. GND, VCC, VCC/VDD) to a terminal kind/name.

    Proteus' Netlist Compiler corrupts its output when a plain label/wire net
    carries a reserved power name. Reverse-exported sheets therefore turn such
    label groups into real power/ground terminals per pin, mirroring the SDF
    converter's rule. Returns ``None`` for ordinary net names.
    """
    tokens = [part.strip().upper() for part in str(name or "").split("/") if part.strip()]
    if not tokens or any(token not in RESERVED_POWER_NAMES for token in tokens):
        return None
    if "GND" in tokens:
        return ("ground", "GND")
    for preferred in ("VCC", "VDD", "VSS", "VEE"):
        if preferred in tokens:
            return ("power", preferred)
    return ("power", tokens[0])


def _decode_rotation(raw):
    """Decode the native instance rotation word into (degrees, mirror_x, mirror_y)."""
    value = int(raw or 0)
    low = value & 0xFFFF
    if low >= 0x8000:
        low -= 0x10000
    if low % 900 != 0:
        return None, bool(value & 0x10000), bool(value & 0x20000)
    return (low // 10) % 360, bool(value & 0x10000), bool(value & 0x20000)


def _embedded_device_bodies(project):
    """Return ``{device_name: definition_body}`` embedded in the project's ROOT.DSN."""
    try:
        import zipfile
        import device_library

        with zipfile.ZipFile(project) as archive:
            dsn = archive.read("ROOT.DSN")
        groups = device_library.definition_groups(dsn)
        return {name: item.get("body") for name, item in groups.get("devices", {}).items()}
    except Exception:  # noqa: BLE001 - best effort
        return {}


def _ambiguous_device_libraries(devices, project=None):
    """Return ``{device: library}`` for device names shipped by several LIBs.

    The design format needs an explicit ``library`` only when a device name is
    ambiguous (e.g. RES/CAP exist in DEVICE and DEVIEEE). When the source
    project embeds its own device definition, prefer the catalogue whose
    definition matches it byte for byte (e.g. DIODE's generic DEVICE entry has
    no model parameters, while the sheet's DIODE matches DISPLAY's); otherwise
    fall back to the canonical catalogue. Best-effort: without a local Proteus
    catalogue the design is exported without selectors.
    """
    try:
        import device_library
        import paths

        root = paths.library_root()
        if root is None:
            return {}
        catalogue = device_library.Library(root)
        entries = getattr(catalogue, "_entries", [])
        by_name = {}
        for entry in entries:
            by_name.setdefault(str(entry.get("name", "")).casefold(), set()).add(str(entry.get("library", "")))
        canonical = ("DEVICE", "DIGITAL", "ANALOG", "DISPLAY", "MEMORY",
                     "MCS8051", "MICRO", "PLD", "TTL", "CMOS")
        embedded = _embedded_device_bodies(project) if project else {}
        resolved = {}
        for device in devices:
            libraries = sorted(by_name.get(str(device).casefold(), ()))
            if len(libraries) <= 1:
                continue
            preferred = [name for name in libraries if name.upper() in canonical]
            chosen = None
            target = embedded.get(device)
            if target:
                ordered = preferred + [name for name in libraries if name not in preferred]
                for library_name in ordered:
                    try:
                        _, body = catalogue.definition(device, library_name)
                    except Exception:  # noqa: BLE001 - try the next candidate
                        continue
                    if body == target:
                        chosen = library_name
                        break
            if chosen is None:
                chosen = preferred[0] if preferred else libraries[0]
            resolved[device] = chosen
        return resolved
    except Exception:  # noqa: BLE001 - export stays usable without a Proteus install
        return {}


def _export_design_data(circuit, project):
    """Convert a decoded Circuit into a buildable proteus811.design.v1 dict."""
    import design as design_module

    parts_raw = circuit.components()
    terminals_raw = circuit.terminals()
    groups = circuit.nets()
    warnings = []

    parts = []
    layout_parts = []
    libraries = _ambiguous_device_libraries([str(item.get("device") or "") for item in parts_raw], project)
    for item in parts_raw:
        ref = str(item.get("ref") or "")
        device = str(item.get("device") or "")
        value = str(item.get("value") or device)
        part = {"ref": ref, "device": device, "value": value}
        if libraries.get(device):
            part["library"] = libraries[device]
        parts.append(part)
        rotation, mirror_x, mirror_y = _decode_rotation(item.get("rotation_raw"))
        if rotation is None:
            warnings.append(f"{ref}: 无法识别的旋转值 {item.get('rotation_raw')}，layout 中按 0° 记录")
            rotation = 0
        pos = item.get("position") or {}
        layout_parts.append({
            "ref": ref,
            "x": pos.get("x"),
            "y": pos.get("y"),
            "rotation": rotation,
            "mirror": [mirror_x, mirror_y],
        })

    # Non-label terminals (power/ground/input/output/bidir) are emitted as-is;
    # label terminals are folded into label-style nets below.
    terminal_pins = {}
    terminals = []
    seen_terminals = set()
    for item in terminals_raw:
        kind = item.get("kind") or "label"
        pin = item.get("pin")
        if not pin:
            continue
        pin_key = (pin[0], pin[1])
        if kind != "label":
            terminal_pins.setdefault(pin_key, []).append((kind, item.get("name") or ""))
            name = item.get("name") or ("GND" if kind == "ground" else "VCC" if kind == "power" else "")
            if not name:
                warnings.append(f"端子 {pin[0]}.{pin[1]} 缺少名称，已跳过")
                continue
            key = (kind, name, pin_key)
            if key in seen_terminals:
                continue
            seen_terminals.add(key)
            terminals.append({"kind": kind, "name": name, "pin": f"{pin_key[0]}.{pin_key[1]}"})

    label_by_pin = {}
    label_terminals = []
    for item in terminals_raw:
        if (item.get("kind") or "label") != "label":
            continue
        pin = item.get("pin")
        name = item.get("name")
        if not pin or not name:
            continue
        pin_key = (pin[0], pin[1])
        label_by_pin.setdefault(pin_key, []).append(name)
        label_terminals.append((pin_key, name))
    # Net-name wire labels stored on dangling/one-pin wire stubs behave like
    # native label terminals: Proteus joins equal texts across the sheet.
    getter = getattr(circuit, "pin_labels", None)
    if callable(getter):
        for pin_key, names in (getter() or {}).items():
            if not (isinstance(pin_key, (tuple, list)) and len(pin_key) == 2):
                continue
            for name in names or []:
                if not name:
                    continue
                bucket = label_by_pin.setdefault((pin_key[0], pin_key[1]), [])
                if name not in bucket:
                    bucket.append(name)
                label_terminals.append(((pin_key[0], pin_key[1]), name))

    def _is_pure_terminal_group(pin_keys):
        if not pin_keys or any(pin not in terminal_pins for pin in pin_keys):
            return False
        names = {name for pin in pin_keys for _, name in terminal_pins[pin] if name}
        return len(names) == 1

    nets = []
    consumed_labels = set()
    multi_group_pins = set()
    unconnected = 0
    physical_nets = 0
    synthetic = 0
    # Synthetic names must not collide with any label name that Proteus will
    # join by text, even before that net has been emitted.
    used_names = {name for names in label_by_pin.values() for name in names}
    used_names.update(term["name"] for term in terminals)
    for group in groups:
        pin_keys = sorted((ref, pin) for ref, pin in group)
        if len(pin_keys) < 2:
            unconnected += len(pin_keys)
            continue
        physical_nets += 1
        multi_group_pins.update(pin_keys)
        if _is_pure_terminal_group(pin_keys):
            # Joined only by same-name power/ground/port terminals: those
            # terminals already describe the connection, so no net is needed.
            continue
        label_names = sorted({name for pin in pin_keys for name in label_by_pin.get(pin, [])})
        if len(label_names) == 1:
            name = label_names[0]
            power = _reserved_power_info(name)
            if power is not None:
                kind, power_name = power
                for pin in pin_keys:
                    if name in label_by_pin.get(pin, []):
                        consumed_labels.add((pin, name))
                    key = (kind, power_name, pin)
                    if key in seen_terminals:
                        continue
                    seen_terminals.add(key)
                    terminals.append({
                        "kind": kind,
                        "name": power_name,
                        "pin": f"{pin[0]}.{pin[1]}",
                    })
                continue
            style = "label"
            for pin in pin_keys:
                if name in label_by_pin.get(pin, []):
                    consumed_labels.add((pin, name))
        else:
            if len(label_names) > 1:
                warnings.append(
                    f"网络内存在多个标签 {label_names}，改用自动布线网络（原名只能保留一个）")
            synthetic += 1
            name = f"N{synthetic}"
            while name in used_names:
                synthetic += 1
                name = f"N{synthetic}"
            used_names.add(name)
            style = "auto"
        nets.append({
            "name": name,
            "pins": [f"{ref}.{pin}" for ref, pin in pin_keys],
            "style": style,
        })

    for pin_key, name in label_terminals:
        if (pin_key, name) in consumed_labels or pin_key in multi_group_pins:
            continue
        key = ("label", name, pin_key)
        if key in seen_terminals:
            continue
        seen_terminals.add(key)
        terminals.append({"kind": "label", "name": name, "pin": f"{pin_key[0]}.{pin_key[1]}"})

    title = getattr(circuit, "_title", None) or Path(project).stem
    design = {
        "schema": design_module.SCHEMA,
        "title": title,
        "units": "grid",
        "parts": parts,
        "nets": nets,
        "terminals": terminals,
    }
    try:
        model = design_module.Design.from_dict(design).validate()
    except Exception as exc:  # noqa: BLE001
        raise CommandFailure(
            f"反解结果未通过设计校验: {exc}",
            code="PROJECT_UNREADABLE",
            fallback="image",
            fallbackHint=IMAGE_FALLBACK_HINT,
        ) from exc
    stats = model.stats()
    stats.update({
        "pins": sum(len(net["pins"]) for net in nets),
        "unconnected_pins": unconnected,
        "native_nets": physical_nets,
        "net_styles": {
            "label": sum(1 for net in nets if net["style"] == "label"),
            "auto": sum(1 for net in nets if net["style"] == "auto"),
        },
    })
    return design, stats, warnings, layout_parts


def cmd_export_design(args):
    """Offline reverse conversion: .pdsprj -> proteus811.design.v1.

    Reads only the project file (no Proteus launch, no installation lookup).
    Projects the vendored codec cannot fully decode produce an explicit
    ``fallback: "image"`` failure so the caller can switch to screenshot/image
    understanding instead of silently guessing.
    """
    from component_codec import Circuit

    project = Path(args.project).expanduser()
    if not project.is_file():
        raise CommandFailure(f"工程文件不存在: {project}", code="PROJECT_NOT_FOUND")
    try:
        ok, reason = Circuit.editable(str(project))
    except Exception as exc:  # noqa: BLE001
        ok, reason = False, f"{type(exc).__name__}: {exc}"
    if not ok:
        raise CommandFailure(
            f"无法离线读取原理图: {reason}",
            code="PROJECT_UNREADABLE",
            fallback="image",
            fallbackHint=IMAGE_FALLBACK_HINT,
        )
    try:
        circuit = Circuit.open(str(project))
    except Exception as exc:  # noqa: BLE001
        raise CommandFailure(
            f"无法离线读取原理图: {type(exc).__name__}: {exc}",
            code="PROJECT_UNREADABLE",
            fallback="image",
            fallbackHint=IMAGE_FALLBACK_HINT,
        ) from exc

    design, stats, warnings, layout_parts = _export_design_data(circuit, project)
    payload = {
        "ok": True,
        "project": str(project.resolve()),
        "design": design,
        "stats": stats,
        "layout": {
            "units": "native",
            "parts": layout_parts,
        },
        "warnings": warnings,
    }
    if args.out:
        destination = Path(args.out).expanduser().resolve()
        if destination == project.resolve():
            raise CommandFailure("输出路径不能与工程文件相同", code="INVALID_INPUT")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(design, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        payload["output"] = str(destination)
    return payload


def cmd_expect(args):
    """Resolve a design against the installed libraries without writing a project.

    Returns the same logical connectivity the compiler will draw: every design
    pin mapped to the symbol's real pin name, plus the terminal groups. Used by
    ``verify`` to compare against the SDF netlist Proteus exports.
    """
    import compile as compiler
    import design as design_module

    _configure_paths(args.exe)
    model = design_module.Design.load(args.design).validate()
    build_compiler = compiler.Compiler(model, args.template)
    build_compiler.load()
    build_compiler.place()
    pin_cache = build_compiler._pin_cache

    nets = []
    for net in model.nets:
        members = []
        for ref, pin in net.pins:
            real = _resolve_pin(compiler, pin_cache, ref, pin,
                                f"net {net.name or '(unnamed)'}")
            members.append(f"{ref}.{real}")
        nets.append({"name": net.name, "style": net.style, "pins": members})

    terminals = []
    for terminal in model.terminals:
        ref, pin = terminal.pin
        real = _resolve_pin(compiler, pin_cache, ref, pin,
                            f"terminal {terminal.name}")
        terminals.append({"kind": terminal.kind, "name": terminal.name,
                          "pin": f"{ref}.{real}"})

    parts = [{"ref": part.ref, "device": part.device, "value": part.value}
             for part in model.parts.values()]
    return {"ok": True, "schema": "proteus811.netlist.v1",
            "title": model.title, "parts": parts,
            "nets": nets, "terminals": terminals, "stats": model.stats()}


def cmd_validate(args):
    import design as design_module

    model = design_module.Design.load(args.design).validate()
    return {"ok": True, "stats": model.stats(), "devices": model.devices(),
            "parts": [{"ref": part.ref, "device": part.device, "value": part.value}
                      for part in model.parts.values()]}


def cmd_library(args):
    import device_library

    installation = _configure_paths(args.exe)
    library = device_library.Library(installation.library)
    if args.search is not None:
        limit = int(args.limit or 40)
        hits = library.search(args.search, limit=limit)
        return {"ok": True, "action": "search", "query": args.search,
                "count": len(hits),
                "devices": [{"name": item["name"], "library": item["library"]}
                            for item in hits]}
    if args.pins is not None:
        described = library.get(args.pins, args.library)
        pins = described.get("pins") or []
        return {"ok": True, "action": "pins", "device": args.pins,
                "library": described.get("library"),
                "description": described.get("description", ""),
                "pins": [{"name": pin.get("name"), "number": pin.get("number"),
                          "direction": pin.get("direction")} for pin in pins]}
    raise RuntimeError("library 需要 --search <query> 或 --pins <device>")


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build")
    build.add_argument("design")
    build.add_argument("--out")
    build.add_argument("--template")
    build.add_argument("--no-label-fallback", action="store_true")
    build.add_argument("--title")
    build.add_argument("--exe")
    build.set_defaults(func=cmd_build)

    export_design = sub.add_parser("export-design")
    export_design.add_argument("project")
    export_design.add_argument("--out")
    export_design.set_defaults(func=cmd_export_design)

    expect = sub.add_parser("expect")
    expect.add_argument("design")
    expect.add_argument("--template")
    expect.add_argument("--exe")
    expect.set_defaults(func=cmd_expect)

    validate = sub.add_parser("validate")
    validate.add_argument("design")
    validate.add_argument("--exe")
    validate.set_defaults(func=cmd_validate)

    library = sub.add_parser("library")
    library.add_argument("--search")
    library.add_argument("--pins")
    library.add_argument("--library")
    library.add_argument("--limit")
    library.add_argument("--exe")
    library.set_defaults(func=cmd_library)
    return parser


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        payload = args.func(args)
        _emit(payload)
        return 0
    except Exception as exc:  # noqa: BLE001 - every failure becomes one JSON line
        payload = getattr(exc, "payload", None)
        if payload is None:
            payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                       "traceback": traceback.format_exc()[-2000:]}
        _emit(payload)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
