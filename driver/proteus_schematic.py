"""Offline schematic bridge for proteus-bridge.

Wraps the vendored ``schematic/`` compiler (design JSON -> placed & routed
Proteus project) behind one JSON-per-invocation command line so the Node CLI
and MCP server can call it. Nothing here launches Proteus or touches the
installation; ``verify`` is orchestrated in Node and reuses the isolated
desktop driver in ``proteus_driver.py``.

Subcommands:
    build <design.json> [--out out.pdsprj] [--template t.pdsprj]
                        [--no-label-fallback] [--title T] [--exe PDS.EXE]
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
    args = _parser().parse_args(argv)
    try:
        payload = args.func(args)
        _emit(payload)
        return 0
    except Exception as exc:  # noqa: BLE001 - every failure becomes one JSON line
        _emit({"ok": False, "error": f"{type(exc).__name__}: {exc}",
               "traceback": traceback.format_exc()[-2000:]})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
