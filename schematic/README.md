# schematic/ — vendored offline schematic compiler

These modules are copied **unmodified** from the MIT-licensed project
[`zgxaxdd/proteus-811-automation`](https://github.com/zgxaxdd/proteus-811-automation)
(commit `2053589b354a7218d8bdb43152af68da4c944b80`, 2026-11-08), which was
verified by its authors on the same Proteus 8.11 Build 30052 installed here.
See `LICENSE` in this directory for the upstream MIT license.

| Module | Role |
|---|---|
| `design.py` | Design model (`proteus811.design.v1` JSON: parts / nets / terminals) |
| `device_library.py` | Read installed `*.LIB` catalogues, search devices, read real pin names |
| `placement.py` | Measure symbol outlines, place parts (no overlap, pin-facing heuristics) |
| `routing.py` | A* maze router on a 0.1" grid; wires / trunks / labels with per-net reasons |
| `component_codec.py`, `wire_codec.py`, `net_objects.py`, `net_edit.py`, `pin_geometry.py` | CDB v2–v7 byte-level project read/write (ROOT.DSN records, symbols, wires, terminals) |
| `proteus_project.py` | `.pdsprj` ZIP container + `PROJECT.XML` handling |
| `compile.py` | Orchestrates load → place → route → save and produces the compile report |
| `paths.py` | Locate the installed Proteus (registry / `PROTEUS_PATH` / explicit install) |

`proteus-bridge` keeps the upstream files untouched so a future sync is a plain
copy; the glue lives in `driver/proteus_schematic.py`, `src/schematic.mjs`,
`src/cli.mjs` and `src/mcp.mjs`.
