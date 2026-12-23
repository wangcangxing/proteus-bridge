import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { resolvePython } from '../src/driver.mjs';
import { buildSchematic, exportSchematicDesign, validateDesign } from '../src/schematic.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, '..');
const SAMPLE = 'C:\\Users\\23106\\Desktop\\蓝桥杯单片机仿真原理图1(2).pdsprj';

function pythonCommand() {
  const py = resolvePython();
  assert.ok(py, '未找到 Python 3.10+');
  return py;
}

function runPython(scriptPath, args) {
  const py = pythonCommand();
  const result = spawnSync(py[0], [...py.slice(1), scriptPath, ...args], {
    encoding: 'utf8',
    windowsHide: true,
  });
  if (result.error) throw result.error;
  assert.equal(result.status, 0, `Python 失败:\n${result.stdout}\n${result.stderr}`);
  return result.stdout;
}

function skipIfNoProteus(t, err) {
  if (/未找到 Python|No installed Proteus|DEVICE LIBRARY|PDS\.EXE not found/.test(err.message)) {
    t.skip(err.message);
    return true;
  }
  return false;
}

const SYNTHETIC_SCRIPT = `
import json
import struct
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / 'schematic'))
sys.path.insert(0, str(root / 'driver'))
import proteus_project as pp
import design as dm
import proteus_schematic as ps


def lp(text):
    raw = text.encode('ascii')
    return bytes([len(raw)]) + raw


# A synthetic CDB v5.1 container with a two-section part (shared property
# index, section ordinals 0/1) and a device whose entity carries an opaque
# extension blob.
header = bytearray(struct.pack('<4I', 5, 1, 1, 0)) + lp('ROOT') + b'\\0\\0\\0'
header += b'\\0' * (80 - len(header))
entities = [
    {'index': 1, 'kind': 2, 'object_id': 4, 'reference': 'U1:A',
     'pins': [('A', '2'), ('B', '3'), ('Y', '1')], 'property_index': 1,
     'auxiliary': 0, 'blob': b''},
    {'index': 2, 'kind': 2, 'object_id': 5, 'reference': 'U1:B',
     'pins': [('A', '5'), ('B', '6'), ('Y', '4')], 'property_index': 1,
     'auxiliary': 1, 'blob': b''},
    {'index': 3, 'kind': 2, 'object_id': 6, 'reference': 'U2',
     'pins': [('DQ', '2'), ('VCC', '3'), ('GND', '1')], 'property_index': 2,
     'auxiliary': 0xFFFFFFFF, 'blob': bytes(range(9))},
]
properties = [
    {'instance_id': 1, 'ref': 'U1', 'value': '74HC02', 'device': '74HC02',
     'package': 'DIL14', 'properties': '{PACKAGE=DIL14}\\n', 'header_rest': [1, 0, 0, 0]},
    {'instance_id': 2, 'ref': 'U2', 'value': 'DS18B20', 'device': 'DS18B20',
     'package': 'TO92', 'properties': '{PACKAGE=TO92}\\n', 'header_rest': [1, 0, 0, 0]},
]
shapes = {'property_header': 5, 'entity_header': 4, 'terminator': 4}
cdb = pp.emit_cdb(bytes(header), shapes, entities, properties)

layout = pp.detect_layout(cdb)
assert layout['ambiguous'] is False, layout
assert layout['table_offset'] == 80
assert layout['property_count'] == 2
assert layout['property_header'] == 5 and layout['entity_header'] == 4
assert set(layout['entities']) == {'U1:A', 'U1:B', 'U2'}
assert layout['entities']['U1:A']['property_index'] == 1
assert layout['entities']['U1:A']['auxiliary'] == 0
assert layout['entities']['U1:B']['property_index'] == 1
assert layout['entities']['U1:B']['auxiliary'] == 1
assert layout['entities']['U2']['blob'] == bytes(range(9))
assert layout['entities']['U2']['auxiliary'] == 0xFFFFFFFF
assert [p['ref'] for p in layout['properties']] == ['U1', 'U2']

rebuilt = pp.emit_cdb(
    bytes(header), shapes,
    [{'index': record['index'], 'kind': 2, 'object_id': record['object_id'],
      'reference': reference, 'pins': record['pins'],
      'property_index': record['property_index'], 'auxiliary': record['auxiliary'],
      'blob': record['blob']}
     for reference, record in layout['entity_order']],
    [{'instance_id': record['instance_id'], 'ref': record['ref'], 'value': record['value'],
      'device': record['device'], 'package': record['package'],
      'properties': record['properties_raw'], 'header_rest': record['header_rest']}
     for record in layout['properties']])
assert rebuilt == cdb, 'emit_cdb must round-trip section ordinals and entity blobs'

# The design schema accepts sectioned references and validates them.
model = dm.Design.from_dict({
    'schema': dm.SCHEMA, 'title': 'sections', 'units': 'grid',
    'parts': [{'ref': 'U1:A', 'device': '74HC02', 'value': '74HC02'},
              {'ref': 'U1:B', 'device': '74HC02', 'value': '74HC02'}],
    'nets': [{'name': 'GATE', 'pins': ['U1:A.Y', 'U1:B.A'], 'style': 'label'}],
    'terminals': [],
}).validate()
assert model.stats()['parts'] == 2

# Driver export: wire labels on one-pin stubs become label terminals, merge
# labels name multi-pin nets, and synthetic names avoid all label names.
class StubCircuit:
    _title = 'stub'

    def components(self):
        return [{'ref': f'U{index}', 'device': 'D', 'value': 'D',
                 'position': {'x': 100 * index, 'y': 0}, 'rotation_raw': 0}
                for index in range(1, 6)]

    def terminals(self):
        return []

    def nets(self):
        return [[('U1', 'A'), ('U1', 'B')], [('U2', 'A'), ('U3', 'A')],
                [('U4', 'A')], [('U5', 'A')]]

    def pin_labels(self):
        return {('U1', 'A'): ['SIG'], ('U4', 'A'): ['N1'], ('U5', 'A'): ['SINGLE']}


design, stats, warnings, layout_parts = ps._export_design_data(StubCircuit(), Path('stub.pdsprj'))
nets = {net['name']: net for net in design['nets']}
assert nets['SIG']['style'] == 'label' and nets['SIG']['pins'] == ['U1.A', 'U1.B']
assert 'N2' in nets and nets['N2']['style'] == 'auto' and nets['N2']['pins'] == ['U2.A', 'U3.A']
assert 'N1' not in nets, 'synthetic net name collided with a label'
terms = design['terminals']
assert {'kind': 'label', 'name': 'N1', 'pin': 'U4.A'} in terms
assert {'kind': 'label', 'name': 'SINGLE', 'pin': 'U5.A'} in terms
assert stats['unconnected_pins'] == 2
assert len(layout_parts) == 5
print(json.dumps({'ok': True, 'nets': sorted(nets), 'terminals': len(terms)}))
`;

test('合成 CDB：多段器件共享属性记录、实体扩展块与 emit_cdb 往返', (t) => {
  if (!resolvePython()) {
    t.skip('未找到 Python 3.10+');
    return;
  }
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-multi-synth-'));
  try {
    const script = path.join(dir, 'check.py');
    fs.writeFileSync(script, SYNTHETIC_SCRIPT, 'utf8');
    const out = runPython(script, [REPO_ROOT]);
    const parsed = JSON.parse(out.trim().split(/\r?\n/).pop());
    assert.equal(parsed.ok, true);
    assert.deepEqual(parsed.nets, ['N2', 'SIG']);
    assert.equal(parsed.terminals, 2);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('真实桌面样例（若存在）：export-design 反解多段器件、线标与标注对象', (t) => {
  if (!fs.existsSync(SAMPLE)) {
    t.skip(`样例不存在: ${SAMPLE}`);
    return;
  }
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-multi-real-'));
  try {
    const copy = path.join(dir, 'sample.pdsprj');
    fs.copyFileSync(SAMPLE, copy);
    const out = path.join(dir, 'design.json');
    const exported = exportSchematicDesign({ project: copy, out });
    assert.equal(exported.ok, true);
    assert.equal(exported.output, path.resolve(out));
    assert.equal(exported.stats.parts, 41);
    assert.equal(exported.stats.nets, 56);
    assert.equal(exported.stats.terminals, 88);
    assert.equal(exported.stats.pins, 163);
    assert.equal(exported.stats.unconnected_pins, 74);
    assert.equal(exported.stats.multi_pin_nets, 15);
    assert.deepEqual(exported.stats.net_styles, { label: 46, auto: 10 });
    assert.deepEqual(exported.warnings, []);

    const parts = new Map(exported.design.parts.map((part) => [part.ref, part]));
    for (const section of ['U25:A', 'U25:B', 'U25:C', 'U25:D']) {
      assert.equal(parts.get(section)?.device, '74HC02');
    }
    assert.equal(parts.get('U19')?.device, 'DS1302');
    assert.equal(parts.get('U5')?.device, 'DS18B20');
    assert.equal(parts.get('U1')?.device, 'AT89C52');
    // DIODE exists in several libraries; the embedded definition matches DISPLAY.
    assert.equal(parts.get('D1')?.library, 'DISPLAY');

    const nets = new Map(exported.design.nets.map((net) => [net.name, net]));
    assert.equal(nets.get('P00').style, 'label');
    assert.deepEqual(nets.get('P00').pins,
      ['LCD1602.D0', 'RP1.R1', 'U1.P0.0/AD0', 'U6.D0', 'U7.D0', 'U8.D0', 'U9.D0']);
    assert.equal(nets.get('WR').pins.length, 4);
    assert.deepEqual(nets.get('WR').pins,
      ['U25:A.B', 'U25:B.B', 'U25:C.B', 'U25:D.B']);
    assert.equal(nets.get('P20/SCL').pins.length, 4);
    // Reserved power names are converted to real power/ground terminals instead
    // of label nets (Proteus' Netlist Compiler corrupts GND/VCC label nets).
    assert.equal(nets.has('VCC'), false);
    assert.equal(nets.has('GND'), false);
    const powerTerms = exported.design.terminals.filter((term) => term.kind === 'power');
    const groundTerms = exported.design.terminals.filter((term) => term.kind === 'ground');
    assert.equal(powerTerms.length, 22);
    assert.equal(groundTerms.length, 22);
    assert.ok(powerTerms.every((term) => term.name === 'VCC'));
    assert.ok(groundTerms.every((term) => term.name === 'GND'));
    assert.ok(exported.design.terminals.some(
      (term) => term.kind === 'power' && term.name === 'VCC' && term.pin === 'RP1.C'));
    assert.ok(exported.design.terminals.some(
      (term) => term.kind === 'ground' && term.name === 'GND' && term.pin === 'U3.GND'));
    assert.ok(exported.design.terminals.some(
      (term) => term.kind === 'label' && term.name === 'P22' && term.pin === 'U1.P2.2/A10'));

    const validated = validateDesign({ design: out });
    assert.equal(validated.stats.parts, 41);
    assert.equal(validated.stats.nets, 56);
    assert.equal(validated.stats.terminals, 88);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('真实桌面样例（若存在且已安装 Proteus）：反解设计可重新 build 并再次反解', (t) => {
  if (!fs.existsSync(SAMPLE)) {
    t.skip(`样例不存在: ${SAMPLE}`);
    return;
  }
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-multi-build-'));
  try {
    const copy = path.join(dir, 'sample.pdsprj');
    fs.copyFileSync(SAMPLE, copy);
    const design = path.join(dir, 'design.json');
    exportSchematicDesign({ project: copy, out: design });
    const rebuilt = path.join(dir, 'rebuilt.pdsprj');
    let report;
    try {
      report = buildSchematic({ design, out: rebuilt });
    } catch (err) {
      if (skipIfNoProteus(t, err)) return;
      throw err;
    }
    assert.equal(report.ok, true);
    assert.equal(report.counts.parts, 41);
    assert.equal(report.counts.nets, 56);
    assert.deepEqual([...fs.readFileSync(rebuilt).subarray(0, 4)], [0x50, 0x4b, 0x03, 0x04]);

    const second = path.join(dir, 'design2.json');
    const again = exportSchematicDesign({ project: rebuilt, out: second });
    assert.equal(again.ok, true);
    assert.equal(again.stats.parts, 41);
    assert.equal(again.stats.nets, 56);
    assert.equal(again.stats.terminals, 88);
    const parts = new Set(again.design.parts.map((part) => `${part.ref}:${part.device}`));
    for (const section of ['U25:A', 'U25:B', 'U25:C', 'U25:D']) {
      assert.ok(parts.has(`${section}:74HC02`), `missing ${section}`);
    }
    const nets = new Map(again.design.nets.map((net) => [net.name, net]));
    assert.deepEqual(nets.get('WR').pins,
      ['U25:A.B', 'U25:B.B', 'U25:C.B', 'U25:D.B']);
    assert.equal(validateDesign({ design: second }).stats.parts, 41);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
