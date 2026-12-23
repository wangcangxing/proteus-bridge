import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import {
  designFromSdfNetlist,
  exportSchematicDesign,
  parseSdfNetlist,
} from '../src/schematic.mjs';
import { handleMessage } from '../src/mcp.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const CLI_PATH = path.resolve(__dirname, '..', 'src', 'cli.mjs');
const SAMPLE_SDF = path.join(__dirname, 'fixtures', 'keypad-expected.sdf');
const REAL_SAMPLE = process.env.PROTEUS_SAMPLES_DIR
  ? path.join(process.env.PROTEUS_SAMPLES_DIR, 'VSM for 8051', '8051 with LCD1602 LCD controller', 'LCD1602.pdsprj')
  : 'E:\\qrs\\software\\Proteus 8 Professional\\DATA\\SAMPLES\\VSM for 8051\\8051 with LCD1602 LCD controller\\LCD1602.pdsprj';
const REF_PATTERN = /^[A-Z][A-Z0-9_]*[0-9][A-Z0-9_]*$/;
const POWER_NAMES = new Set(['GND', 'VCC', 'VDD', 'VSS', 'VEE']);

function makeBadProject(dir, name = 'not-decodable.pdsprj') {
  const file = path.join(dir, name);
  fs.writeFileSync(file, 'not a real proteus project', 'utf8');
  return file;
}

function skipIfNoPython(t, err) {
  if (/未找到 Python|No installed Proteus/.test(err?.message || '')) {
    t.skip(err.message);
    return true;
  }
  return false;
}

test('designFromSdfNetlist 把 keypad SDF 夹具转成连通性设计（21 器件 / 安全网络 / 电源端子）', () => {
  const text = fs.readFileSync(SAMPLE_SDF, 'utf8');
  const result = designFromSdfNetlist(text);
  const { design, stats, warnings, skippedNets } = result;

  assert.equal(design.schema, 'proteus811.design.v1');
  assert.equal(design.title, '80C51 4x4 keypad and 7-segment display');
  assert.equal(design.units, 'grid');

  // Parts: all 21 SDF parts survive with ref/device/value only.
  assert.equal(design.parts.length, 21);
  assert.ok(design.parts.every((p) => REF_PATTERN.test(p.ref)));
  assert.ok(design.parts.every((p) => !('library' in p)));
  assert.deepEqual(Object.keys(design.parts[0]).sort(), ['device', 'ref', 'value']);
  assert.deepEqual(design.parts.find((p) => p.ref === 'U1'), { ref: 'U1', device: '80C51', value: '80C51' });
  assert.deepEqual(design.parts.find((p) => p.ref === 'RP1'), { ref: 'RP1', device: 'RESPACK-8', value: '10k' });
  assert.deepEqual(design.parts.find((p) => p.ref === 'SW15'), { ref: 'SW15', device: 'BUTTON', value: 'BUTTON F' });
  assert.deepEqual(design.parts.find((p) => p.ref === 'LED1'), { ref: 'LED1', device: '7SEG-COM-ANODE', value: '7SEG-COM-ANODE' });

  // Nets: 16 named label nets + 1 physical wire net (#00032 -> style auto).
  assert.equal(design.nets.length, 17);
  assert.equal(stats.net_styles.label, 16);
  assert.equal(stats.net_styles.auto, 1);
  assert.equal(new Set(design.nets.map((n) => n.name)).size, design.nets.length);
  for (const net of design.nets) {
    assert.ok(net.pins.length >= 2, `net ${net.name} has fewer than 2 pins`);
    assert.ok(!POWER_NAMES.has(net.name.toUpperCase()), `reserved power name leaked as net: ${net.name}`);
    if (net.style === 'label') assert.ok(net.name && !net.name.startsWith('#'));
  }
  const wire = design.nets.find((n) => n.name === '#00032');
  assert.ok(wire);
  assert.equal(wire.style, 'auto');
  assert.deepEqual([...wire.pins].sort(), ['U1.P3.2/$INT0$', 'U3.Y']);
  const p00 = design.nets.find((n) => n.name === 'P00');
  assert.equal(p00.style, 'label');
  assert.deepEqual([...p00.pins].sort(), ['LED1.A', 'RP2.R1', 'U1.P0.0/AD0']);
  const p20 = design.nets.find((n) => n.name === 'P20');
  assert.equal(p20.pins.length, 7);
  assert.ok(p20.pins.includes('U3.A') && p20.pins.includes('U1.P2.0/A8') && p20.pins.includes('SW0.1'));

  // Reserved power rails become terminals, never label nets.
  assert.equal(design.terminals.length, 7);
  const gnd = design.terminals.filter((t) => t.kind === 'ground');
  assert.equal(gnd.length, 3);
  assert.ok(gnd.every((t) => t.name === 'GND'));
  assert.deepEqual(gnd.map((t) => t.pin).sort(), ['LED1.COM', 'U1.GND', 'U3.VSS']);
  const power = design.terminals.filter((t) => t.kind === 'power');
  assert.equal(power.length, 4);
  assert.ok(power.every((t) => t.name === 'VCC'));
  assert.deepEqual(power.map((t) => t.pin).sort(), ['RP1.C', 'RP2.C', 'U1.VCC', 'U3.VDD']);
  // A pin belongs to exactly one net or terminal.
  const allPins = [
    ...design.nets.flatMap((n) => n.pins),
    ...design.terminals.map((t) => t.pin),
  ];
  assert.equal(new Set(allPins).size, allPins.length);

  // Single-pin physical stub nets are skipped and reported.
  assert.equal(skippedNets.length, 21);
  assert.ok(skippedNets.every((n) => n.reason === 'single-pin' && n.pins.length === 1));
  assert.ok(skippedNets.some((n) => n.name === '#00000' && n.pins[0] === 'U1.XTAL2'));
  assert.equal(stats.parts, 21);
  assert.equal(stats.nets, 17);
  assert.equal(stats.terminals, 7);
  assert.equal(stats.pins, design.nets.reduce((sum, n) => sum + n.pins.length, 0));
  assert.equal(stats.native_nets, 19);
  assert.equal(stats.unconnected_pins, 21);
  assert.equal(stats.skipped_nets, 21);
  assert.equal(stats.multi_pin_nets, design.nets.filter((n) => n.pins.length > 2).length);

  // Warnings explain power conversion, missing library and missing layout.
  assert.ok(warnings.some((w) => /保留电源名/.test(w) && /GND/.test(w)));
  assert.ok(warnings.some((w) => /VCC\/VDD/.test(w) && /power/.test(w)));
  assert.ok(warnings.some((w) => /library/.test(w) && /坐标/.test(w)));

  // parseSdfNetlist output can be passed directly; explicit title wins.
  const parsed = parseSdfNetlist(text);
  const fromParsed = designFromSdfNetlist(parsed, { title: '自定义标题' });
  assert.equal(fromParsed.design.title, '自定义标题');
  assert.deepEqual(fromParsed.design.parts, design.parts);
  assert.deepEqual(fromParsed.design.nets, design.nets);
  assert.deepEqual(fromParsed.design.terminals, design.terminals);
  assert.deepEqual(fromParsed.stats, stats);
  const noTitle = designFromSdfNetlist(parsed);
  assert.equal(noTitle.design.title, null);
});

test('designFromSdfNetlist 过滤非法/重复位号与缺器件名，空值回退 device', () => {
  const { design, stats, warnings } = designFromSdfNetlist({
    parts: [
      { ref: 'R1', device: 'RES', value: '' },
      { ref: 'R1', device: 'RES', value: '2k' },
      { ref: '1R', device: 'RES', value: '1k' },
      { ref: 'R-2', device: 'RES', value: '1k' },
      { ref: 'r3', device: 'RES', value: '1k' },
      { ref: 'C2', device: 'CAP', value: ' 1u ' },
      { ref: 'U3', device: '   ', value: 'x' },
      { ref: 'RP10', device: 'RESPACK-8', value: '10k' },
    ],
    nets: {},
  });
  assert.deepEqual(design.parts, [
    { ref: 'R1', device: 'RES', value: 'RES' },
    { ref: 'C2', device: 'CAP', value: '1u' },
    { ref: 'RP10', device: 'RESPACK-8', value: '10k' },
  ]);
  assert.equal(stats.parts, 3);
  assert.equal(stats.nets, 0);
  assert.ok(warnings.some((w) => /"R1".*重复/.test(w)));
  assert.ok(warnings.some((w) => /"1R".*已跳过/.test(w)));
  assert.ok(warnings.some((w) => /"R-2".*已跳过/.test(w)));
  assert.ok(warnings.some((w) => /"r3".*已跳过/.test(w)));
  assert.ok(warnings.some((w) => /U3.*缺少器件名/.test(w)));
  assert.throws(() => designFromSdfNetlist(null), /SDF/);
});

test('designFromSdfNetlist 处理合成网名、空网名、单脚/无效引脚、一脚多网与重复网络名', () => {
  const result = designFromSdfNetlist({
    parts: {
      R1: { device: 'RES', value: '1k' },
      R2: { device: 'RES', value: '1k' },
      R3: { device: 'RES', value: '1k' },
      R4: { device: 'RES', value: '1k' },
    },
    nets: {
      '#00010': ['R1.1', 'R2.1', 'R1.1'],
      SIG: ['R2.2', 'R3.1'],
      SINGLE: ['R3.2'],
      GHOST: ['R4.1', 'X9.1'],
      BADFMT: ['R4.2', 'badformat', '.nopin', 'R4'],
      CONFLICT: ['R1.1', 'R4.2', 'R3.2'],
      gnd: ['R4.3', 'R3.3'],
      '': ['R4.4', 'R3.4'],
      'VCC/VDD': ['R1.2', 'R2.2'],
    },
  });
  const { design, stats, warnings, skippedNets } = result;

  assert.deepEqual(design.nets, [
    { name: '#00010', pins: ['R1.1', 'R2.1'], style: 'auto' },
    { name: 'SIG', pins: ['R2.2', 'R3.1'], style: 'label' },
    { name: 'CONFLICT', pins: ['R4.2', 'R3.2'], style: 'label' },
    { name: 'N1', pins: ['R4.4', 'R3.4'], style: 'auto' },
  ]);
  assert.deepEqual(design.terminals, [
    { kind: 'ground', name: 'GND', pin: 'R4.3' },
    { kind: 'ground', name: 'GND', pin: 'R3.3' },
    { kind: 'power', name: 'VCC', pin: 'R1.2' },
  ]);
  // SINGLE / GHOST / BADFMT leave one candidate pin; VCC/VDD keeps one surviving pin as a terminal.
  assert.deepEqual(
    skippedNets.map((n) => [n.name, n.reason, n.pins]),
    [
      ['SINGLE', 'single-pin', ['R3.2']],
      ['GHOST', 'single-pin', ['R4.1']],
      ['BADFMT', 'single-pin', ['R4.2']],
    ],
  );
  assert.equal(stats.parts, 4);
  assert.equal(stats.nets, 4);
  assert.equal(stats.terminals, 3);
  assert.equal(stats.pins, 8);
  assert.equal(stats.unconnected_pins, 1); // only R4.1 stays unclaimed; R3.2/R4.2 are later claimed by CONFLICT
  assert.ok(warnings.some((w) => /格式非法/.test(w) && /badformat/.test(w)));
  assert.ok(warnings.some((w) => /未知或已过滤的器件 X9/.test(w)));
  assert.ok(warnings.some((w) => /引脚 R1\.1 同时出现在/.test(w)));
  assert.ok(warnings.some((w) => /"gnd".*ground 端子（GND）/.test(w)));
  assert.ok(warnings.some((w) => /"VCC\/VDD".*power 端子（VCC）/.test(w)));
  const allPins = [
    ...design.nets.flatMap((n) => n.pins),
    ...design.terminals.map((t) => t.pin),
  ];
  assert.equal(new Set(allPins).size, allPins.length);

  // Duplicate label net name: first wins, second skipped with a warning.
  const dup = designFromSdfNetlist({
    parts: [{ ref: 'R1', device: 'RES' }, { ref: 'R2', device: 'RES' }, { ref: 'R3', device: 'RES' }, { ref: 'R4', device: 'RES' }],
    nets: [
      { name: 'SIG', pins: ['R1.1', 'R2.1'] },
      { name: 'SIG', pins: ['R3.1', 'R4.1'] },
    ],
  });
  assert.deepEqual(dup.design.nets, [{ name: 'SIG', pins: ['R1.1', 'R2.1'], style: 'label' }]);
  assert.deepEqual(dup.skippedNets.map((n) => [n.name, n.reason]), [['SIG', 'duplicate-name']]);
  assert.equal(dup.stats.unconnected_pins, 2);
  assert.ok(dup.warnings.some((w) => /网络名 "SIG" 重复/.test(w)));
  assert.ok(dup.warnings.some((w) => /library/.test(w)));
});

test('exportSchematicDesign 未开 viaProteus 时离线失败保持原错误字段不变', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-sdf-exp-'));
  try {
    const bad = makeBadProject(dir);
    for (const viaProteus of [undefined, false]) {
      let caught = null;
      try {
        exportSchematicDesign({ project: bad, viaProteus });
      } catch (err) {
        caught = err;
      }
      if (caught && !caught.code && skipIfNoPython(t, caught)) return;
      assert.ok(caught, 'expected exportSchematicDesign to throw');
      assert.equal(caught.code, 'PROJECT_UNREADABLE');
      assert.equal(caught.fallback, 'image');
      assert.match(caught.fallbackHint, /图片|截图/);
      assert.equal(caught.sdfError, undefined);
      assert.doesNotMatch(caught.message, /SDF 网表后备/);
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('exportSchematicDesign viaProteus=true：非 ZIP 工程快速失败并保留图片兜底文案与 sdfError', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-sdf-exp-'));
  try {
    const bad = makeBadProject(dir);
    const out = path.join(dir, 'design.json');
    let caught = null;
    try {
      exportSchematicDesign({ project: bad, out, viaProteus: true });
    } catch (err) {
      caught = err;
    }
    if (caught && !caught.code && skipIfNoPython(t, caught)) return;
    assert.ok(caught, 'expected exportSchematicDesign to throw');
    assert.equal(caught.code, 'PROJECT_UNREADABLE');
    assert.equal(caught.fallback, 'image');
    assert.match(caught.fallbackHint, /图片|截图/);
    assert.match(caught.message, /离线解码失败/);
    assert.match(caught.message, /SDF 网表后备也失败/);
    assert.match(caught.sdfError, /ZIP 头/);
    assert.match(caught.message, /ZIP 头/);
    assert.equal(fs.existsSync(out), false, 'failed export must not write output');

    // Missing project is not an "unreadable" error: never falls back to Proteus/SDF.
    let missing = null;
    try {
      exportSchematicDesign({ project: path.join(dir, 'missing.pdsprj'), viaProteus: true });
    } catch (err) {
      missing = err;
    }
    assert.equal(missing.code, 'PROJECT_NOT_FOUND');
    assert.equal(missing.fallback, undefined);
    assert.equal(missing.sdfError, undefined);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('CLI export-design --via-proteus 透传选项并输出 sdfError；--help 说明两步逻辑', (t) => {
  const help = spawnSync(process.execPath, [CLI_PATH, '--help'], { encoding: 'utf8', windowsHide: true });
  assert.equal(help.status, 0);
  assert.match(help.stdout, /--via-proteus/);
  assert.match(help.stdout, /SDF/);
  assert.match(help.stdout, /fallback=image/);

  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-sdf-cli-'));
  try {
    const bad = makeBadProject(dir);
    const out = path.join(dir, 'design.json');
    const cli = spawnSync(
      process.execPath,
      [CLI_PATH, 'export-design', bad, '--via-proteus', '-o', out, '--json'],
      { encoding: 'utf8', windowsHide: true },
    );
    assert.equal(cli.status, 1);
    const payload = JSON.parse(cli.stderr.trim());
    if (!payload.code && /Python/.test(payload.error || '')) return t.skip(payload.error);
    assert.equal(payload.ok, false);
    assert.equal(payload.code, 'PROJECT_UNREADABLE');
    assert.equal(payload.fallback, 'image');
    assert.match(payload.fallbackHint, /图片|截图/);
    assert.match(payload.sdfError, /ZIP 头/);
    assert.match(payload.error, /SDF 网表后备也失败/);
    assert.equal(fs.existsSync(out), false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('MCP proteus_export_design 暴露 via_proteus，并在后备失败时透传 sdfError', async (t) => {
  const list = await handleMessage({ jsonrpc: '2.0', id: 1, method: 'tools/list' });
  const tool = list.result.tools.find((item) => item.name === 'proteus_export_design');
  assert.ok(tool);
  assert.ok(tool.inputSchema.properties.out);
  assert.ok(tool.inputSchema.properties.via_proteus);
  assert.equal(tool.inputSchema.properties.via_proteus.type, 'boolean');
  assert.match(tool.description, /via_proteus/);
  assert.match(tool.description, /fallback="image"/);
  assert.match(tool.description, /离线/);
  assert.deepEqual(tool.inputSchema.required, ['project']);

  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-sdf-mcp-'));
  try {
    const bad = makeBadProject(dir);
    const out = path.join(dir, 'design.json');
    const res = await handleMessage({
      jsonrpc: '2.0',
      id: 2,
      method: 'tools/call',
      params: {
        name: 'proteus_export_design',
        arguments: { project: bad, out, via_proteus: true },
      },
    });
    assert.equal(res.result.isError, true);
    const payload = JSON.parse(res.result.content[0].text);
    if (!payload.code && /Python/.test(payload.error || '')) return t.skip(payload.error);
    assert.equal(payload.ok, false);
    assert.equal(payload.code, 'PROJECT_UNREADABLE');
    assert.equal(payload.fallback, 'image');
    assert.match(payload.fallbackHint, /图片|截图/);
    assert.match(payload.sdfError, /ZIP 头/);
    assert.equal(fs.existsSync(out), false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test(
  '真实 Proteus SDF 后备端到端（默认跳过，需 PROTEUS_RUN_SDF_INTEGRATION=1）',
  { timeout: 180000 },
  (t) => {
    if (process.env.PROTEUS_RUN_SDF_INTEGRATION !== '1') {
      return t.skip('默认不启动真实 Proteus；设置 PROTEUS_RUN_SDF_INTEGRATION=1 启用');
    }
    if (!fs.existsSync(REAL_SAMPLE)) return t.skip('本机没有 Proteus 样例工程');
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-sdf-real-'));
    try {
      // LCD1602 样例不在离线解码器支持范围内时才会走 SDF 后备；离线能解码则得到 source=project。
      const out = path.join(dir, 'design.json');
      let result;
      try {
        result = exportSchematicDesign({ project: REAL_SAMPLE, out, viaProteus: true });
      } catch (err) {
        if (!err.code && skipIfNoPython(t, err)) return;
        // If the SDF fallback itself fails only because Proteus is not installed, skip;
        // any other failure is a real failure.
        if (/No installed Proteus|PDS\.EXE not found|No such project/.test(err.message)) return t.skip(err.message);
        throw err;
      }
      assert.equal(result.ok, true);
      assert.ok(result.source === 'project' || result.source === 'sdf-netlist');
      assert.ok(result.stats.parts >= 1);
      assert.equal(result.output, path.resolve(out));
      assert.equal(fs.existsSync(out), true);
      const saved = JSON.parse(fs.readFileSync(out, 'utf8'));
      assert.equal(saved.schema, 'proteus811.design.v1');
      assert.equal(saved.parts.length, result.design.parts.length);
      if (result.source === 'sdf-netlist') {
        assert.equal(result.layout, null);
        assert.ok(result.warnings.some((w) => /library/.test(w)));
      } else {
        assert.ok(result.layout);
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  },
);
