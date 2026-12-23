import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import {
  buildSchematic,
  compareNetlists,
  expectSchematicNetlist,
  exportSchematicDesign,
  parseSdfNetlist,
  validateDesign,
} from '../src/schematic.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const CLI_PATH = path.resolve(__dirname, '..', 'src', 'cli.mjs');
const FIXTURES = path.join(__dirname, 'fixtures');
const RC_DESIGN = path.join(FIXTURES, 'rc-lowpass.json');
const SAMPLE_SDF = path.join(FIXTURES, 'keypad-expected.sdf');

function skipIfNoEnvironment(t, err) {
  if (/未找到 Python|No installed Proteus|No such project|PDS\.EXE not found/.test(err.message)) {
    t.skip(err.message);
    return true;
  }
  return false;
}

test('parseSdfNetlist 解析真实 SDF 夹具（器件/命名网络/忽略端子行）', () => {
  const sdf = parseSdfNetlist(fs.readFileSync(SAMPLE_SDF, 'utf8'));
  assert.equal(Object.keys(sdf.parts).length, 21);
  assert.equal(sdf.parts.U1.device, '80C51');
  assert.equal(sdf.parts.RP1.value, '10k');
  assert.equal(sdf.parts.SW0.value, 'BUTTON 0');
  assert.equal(Object.keys(sdf.nets).length, 40);
  assert.deepEqual(sdf.nets.P00, ['LED1.A', 'RP2.R1', 'U1.P0.0/AD0']);
  assert.deepEqual(sdf.nets.P20.sort(), ['RP1.R1', 'SW0.1', 'SW1.1', 'SW2.1', 'SW3.1', 'U1.P2.0/A8', 'U3.A']);
  // Real wire net carries a synthetic name in SDF; terminals (GT/PT/PR) are dropped.
  assert.ok(Object.values(sdf.nets).some((pins) => pins.includes('U3.Y') && pins.includes('U1.P3.2/$INT0$')));
  assert.ok(!Object.values(sdf.nets).some((pins) => pins.some((pin) => pin.startsWith('P00.'))));
  assert.throws(() => parseSdfNetlist('not a netlist'), /SDF/);
});

test('compareNetlists 对真实 SDF 子集判定通过（含导线网络与电源轨）', () => {
  const actual = parseSdfNetlist(fs.readFileSync(SAMPLE_SDF, 'utf8'));
  const expected = {
    parts: Object.entries(actual.parts).map(([ref, p]) => ({ ref, device: p.device })),
    nets: [
      { name: 'P00', style: 'label', pins: ['U1.P0.0/AD0', 'LED1.A', 'RP2.R1'] },
      { name: 'P20', style: 'label', pins: ['U1.P2.0/A8', 'RP1.R1', 'U3.A', 'SW0.1', 'SW1.1', 'SW2.1', 'SW3.1'] },
      { name: 'INT0', style: 'wire', pins: ['U3.Y', 'U1.P3.2/$INT0$'] },
    ],
    terminals: [
      { kind: 'power', name: 'VCC', pin: 'RP2.C' },
      { kind: 'power', name: 'VCC', pin: 'RP1.C' },
      { kind: 'power', name: 'VCC', pin: 'U1.VCC' },
      { kind: 'ground', name: 'GND', pin: 'LED1.COM' },
      { kind: 'ground', name: 'GND', pin: 'U1.GND' },
    ],
  };
  const result = compareNetlists(expected, actual);
  assert.equal(result.ok, true, JSON.stringify(result.failures));
  assert.equal(result.summary.partsExpected, 21);
  assert.equal(result.summary.netsExpected, 5);
  assert.equal(result.summary.netsMatched, 5);
  // Hidden power pins (U3.VSS / U3.VDD) are not owned by any design net and must not fail.
  assert.deepEqual(result.parts.missing, []);
  assert.deepEqual(result.parts.unexpected, []);
});

test('compareNetlists 检出短路/并网、开路拆分、缺引脚与缺器件', () => {
  const actual = {
    parts: { R1: { device: 'RES', value: '1k' }, R2: { device: 'RES', value: '1k' } },
    nets: { N1: ['R1.1', 'R2.1', 'R1.2'], N2: ['R2.2'] },
  };
  const expected = {
    parts: [{ ref: 'R1', device: 'RES' }, { ref: 'R2', device: 'RES' }],
    nets: [
      { name: 'N1', pins: ['R1.1', 'R2.1'] },
      { name: 'N2', pins: ['R1.2', 'R2.2'] },
    ],
  };
  const shorted = compareNetlists(expected, actual);
  assert.equal(shorted.ok, false);
  const n1 = shorted.nets.find((n) => n.name === 'N1');
  assert.equal(n1.reason, 'short');
  assert.deepEqual(n1.extraConnections, ['R1.2']);
  const n2 = shorted.nets.find((n) => n.name === 'N2');
  assert.equal(n2.reason, 'open');
  assert.equal(n2.splitAcross.length, 2);

  const openActual = {
    parts: actual.parts,
    nets: { N1: ['R1.1'], X: ['R2.1'], N2: ['R1.2', 'R2.2'] },
  };
  const open = compareNetlists(expected, openActual);
  assert.equal(open.ok, false);
  assert.equal(open.nets.find((n) => n.name === 'N1').reason, 'open');

  const missingPinActual = {
    parts: actual.parts,
    nets: { N1: ['R1.1', 'R2.1'], N2: ['R1.2'] },
  };
  const missing = compareNetlists(expected, missingPinActual);
  assert.equal(missing.ok, false);
  assert.deepEqual(missing.nets.find((n) => n.name === 'N2').missingPins, ['R2.2']);

  const missingPartActual = { parts: { R1: { device: 'RES' } }, nets: { N1: ['R1.1'], N2: ['R1.2'] } };
  const noPart = compareNetlists(expected, missingPartActual);
  assert.equal(noPart.ok, false);
  assert.deepEqual(noPart.parts.missing, ['R2']);
  assert.deepEqual(noPart.parts.unexpected, []);
});

test('validateDesign 离线校验 RC 夹具并拒绝非法设计', () => {
  const r = validateDesign({ design: RC_DESIGN });
  assert.equal(r.ok, true);
  assert.equal(r.stats.parts, 2);
  assert.equal(r.stats.nets, 2);
  assert.deepEqual(r.devices, ['RES', 'CAP']);

  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-schem-'));
  try {
    const bad = path.join(dir, 'bad.json');
    fs.writeFileSync(bad, JSON.stringify({
      schema: 'proteus811.design.v1',
      parts: [{ ref: 'R1', device: 'RES' }],
      nets: [{ name: 'LONE', pins: ['R1.1'], style: 'wire' }],
    }));
    assert.throws(() => validateDesign({ design: bad }), /at least two pins|DesignError/i);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('buildSchematic 离线生成真实 RC 工程并通过 expect 解析引脚', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-schem-'));
  try {
    const out = path.join(dir, 'rc.pdsprj');
    let report;
    try {
      report = buildSchematic({ design: RC_DESIGN, out });
    } catch (err) {
      if (skipIfNoEnvironment(t, err)) return;
      throw err;
    }
    assert.equal(report.ok, true);
    assert.equal(report.counts.parts, 2);
    assert.equal(report.counts.nets, 2);
    assert.equal(report.routing.ok, true);
    assert.equal(fs.statSync(out).size > 1000, true);
    const head = fs.readFileSync(out).subarray(0, 4);
    assert.deepEqual([...head], [0x50, 0x4b, 0x03, 0x04]);

    const expected = expectSchematicNetlist({ design: RC_DESIGN });
    assert.equal(expected.parts.length, 2);
    const outNet = expected.nets.find((n) => n.name === 'OUT');
    assert.equal(outNet.style, 'wire');
    assert.deepEqual(outNet.pins.slice().sort(), ['C1.1', 'R1.2']);
    const ret = expected.nets.find((n) => n.name === 'RET');
    assert.deepEqual(ret.pins.slice().sort(), ['C1.2', 'R1.1']);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('exportSchematicDesign 离线反解生成的工程并能重新 build（可逆）', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-export-'));
  try {
    const built = path.join(dir, 'rc.pdsprj');
    try {
      buildSchematic({ design: RC_DESIGN, out: built });
    } catch (err) {
      if (skipIfNoEnvironment(t, err)) return;
      throw err;
    }
    const designOut = path.join(dir, 'rc-export.json');
    const exported = exportSchematicDesign({ project: built, out: designOut });
    assert.equal(exported.ok, true);
    assert.equal(exported.output, path.resolve(designOut));
    assert.equal(exported.stats.parts, 2);
    assert.equal(exported.stats.nets, 2);
    assert.equal(exported.stats.terminals, 0);
    assert.equal(exported.stats.pins, 4);
    assert.equal(exported.stats.unconnected_pins, 0);
    assert.deepEqual(exported.design.parts.map((p) => p.ref).sort(), ['C1', 'R1']);
    assert.equal(exported.design.parts.find((p) => p.ref === 'C1').library, 'DEVICE');
    const ret = exported.design.nets.find((n) => n.name === 'RET');
    assert.equal(ret.style, 'label');
    assert.deepEqual(ret.pins.slice().sort(), ['C1.2', 'R1.1']);
    const wireNet = exported.design.nets.find((n) => n.name !== 'RET');
    assert.equal(wireNet.style, 'auto');
    assert.deepEqual(wireNet.pins.slice().sort(), ['C1.1', 'R1.2']);
    assert.equal(exported.layout.parts.length, 2);
    assert.ok(exported.layout.parts.every((p) => Number.isFinite(p.x) && Number.isFinite(p.y)));

    // The exported design validates and compiles back into a real project.
    const validated = validateDesign({ design: designOut });
    assert.equal(validated.stats.parts, 2);
    const rebuilt = path.join(dir, 'rc-rebuilt.pdsprj');
    const rebuiltReport = buildSchematic({ design: designOut, out: rebuilt });
    assert.equal(rebuiltReport.ok, true);
    assert.equal(rebuiltReport.counts.parts, 2);
    assert.equal(rebuiltReport.counts.nets, 2);
    assert.deepEqual([...fs.readFileSync(rebuilt).subarray(0, 4)], [0x50, 0x4b, 0x03, 0x04]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('exportSchematicDesign 对无法解码的工程抛出 code/fallback=image，CLI 同样显式输出', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-export-bad-'));
  try {
    const bad = path.join(dir, 'not-decodable.pdsprj');
    fs.writeFileSync(bad, 'not a real proteus project', 'utf8');
    let caught = null;
    try {
      exportSchematicDesign({ project: bad });
    } catch (err) {
      caught = err;
    }
    assert.ok(caught, 'expected exportSchematicDesign to throw');
    assert.equal(caught.code, 'PROJECT_UNREADABLE');
    assert.equal(caught.fallback, 'image');
    assert.match(caught.fallbackHint, /图片|截图/);

    const cli = spawnSync(process.execPath, [CLI_PATH, 'export-design', bad, '--json'], { encoding: 'utf8', windowsHide: true });
    assert.equal(cli.status, 1);
    const payload = JSON.parse(cli.stderr.trim());
    assert.equal(payload.ok, false);
    assert.equal(payload.code, 'PROJECT_UNREADABLE');
    assert.equal(payload.fallback, 'image');
    assert.match(payload.fallbackHint, /图片|截图/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('CLI build / design validate / library 输出可读且遵守退出码', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-schem-cli-'));
  try {
    const out = path.join(dir, 'rc.pdsprj');
    const build = spawnSync(process.execPath, [CLI_PATH, 'build', RC_DESIGN, '-o', out], { encoding: 'utf8', windowsHide: true });
    if (build.status !== 0) {
      const errMsg = build.stderr.trim();
      if (/未找到 Python|No installed Proteus/.test(errMsg)) return t.skip(errMsg);
      assert.fail(`build failed: ${errMsg}`);
    }
    assert.match(build.stdout, /\[build\]/);
    assert.match(build.stdout, /器件 2 \| 网络 2/);
    assert.equal(fs.existsSync(out), true);

    const jsonOut = path.join(dir, 'rc2.pdsprj');
    const buildJson = spawnSync(process.execPath, [CLI_PATH, 'build', RC_DESIGN, '-o', jsonOut, '--json'], { encoding: 'utf8', windowsHide: true });
    assert.equal(buildJson.status, 0, buildJson.stderr);
    const parsed = JSON.parse(buildJson.stdout);
    assert.equal(parsed.ok, true);
    assert.equal(parsed.counts.parts, 2);

    const validate = spawnSync(process.execPath, [CLI_PATH, 'design', 'validate', RC_DESIGN, '--json'], { encoding: 'utf8', windowsHide: true });
    assert.equal(validate.status, 0, validate.stderr);
    assert.equal(JSON.parse(validate.stdout).stats.parts, 2);

    const pins = spawnSync(process.execPath, [CLI_PATH, 'library', 'pins', 'BUTTON', '--library', 'ACTIVE'], { encoding: 'utf8', windowsHide: true });
    if (pins.status === 0) {
      assert.match(pins.stdout, /\[library\] BUTTON/);
    } else {
      assert.match(pins.stderr, /Proteus|LIBRARY|Python/);
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
