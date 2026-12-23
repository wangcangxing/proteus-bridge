# schematic/ — vendored offline schematic compiler

These modules are vendored from the MIT-licensed project
[`zgxaxdd/proteus-811-automation`](https://github.com/zgxaxdd/proteus-811-automation)
(commit `2053589b354a7218d8bdb43152af68da4c944b80`, 2026-11-08), which was
verified by its authors on the same Proteus 8.11 Build 30052 installed here.
See `LICENSE` in this directory for the upstream MIT license.

## Local patches by proteus-bridge

The files are no longer byte-identical to upstream: reverse conversion of real
Proteus sheets needed broader decoding, while the original compiler deliberately
rejected anything it could not fully account for. Patches are kept minimal and
covered by `tests/multisection.test.mjs` / `tests/schematic.test.mjs`:

- `proteus_project.py` / `component_codec.py` / `wire_codec.py` / `net_objects.py`:
  - entity tail `[blob length][blob][property index][aux]`; `aux` carries a
    multi-section ordinal (0..255), and multi-section entities (`U25:A` /
    `U25:B` / …) share one property record (`U25`);
  - opaque entity extension blobs are preserved for byte-roundtrip and rebuild;
  - wire labels on one-pin stubs / floating wires become `pin_labels` and merge
    into same-name nets;
  - same-coordinate pins and native zero-length wire records are accepted;
  - imported analogue primitives whose properties contain a nested model block
    keep the native hidden-properties layout (avoids Proteus `Device '' used but
    not in library` on open).
- `design.py`: section suffix (`U25:A`) allowed in references.
- `driver/proteus_schematic.py` (outside this directory): reverse export folds
  reserved power label nets into power/ground terminals, selects the library
  whose embedded device body matches the source project, and preserves original
  properties where available.

Upstream attribution and the MIT license remain unchanged; when syncing from
upstream, re-apply these patches or merge them upstream first.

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

`proteus-bridge` keeps the glue in `driver/proteus_schematic.py`,
`src/schematic.mjs`, `src/cli.mjs` and `src/mcp.mjs`.
