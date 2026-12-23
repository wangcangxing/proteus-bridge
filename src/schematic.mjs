/**
 * Schematic compiler bridge: design JSON -> placed & routed .pdsprj, plus a
 * verification pass against the native SDF netlist exported from Proteus.
 *
 * The offline compiler is vendored under `schematic/` (MIT, see its README);
 * Python only builds/reads files and never launches Proteus. The verification
 * step reuses `autoRun` (isolated hidden desktop, project copy) so the user's
 * desktop, focus and original project stay untouched.
 */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { autoRun, lastJsonLine, resolvePython } from './driver.mjs';
import { isZipBuffer } from './zip-reader.mjs';

const SCHEMATIC_SCRIPT = fileURLToPath(new URL('../driver/proteus_schematic.py', import.meta.url));

function runSchematic(args, { timeout = 240000, python } = {}) {
  const py = python ? [python] : resolvePython();
  if (!py) {
    throw new Error('未找到 Python 3.10+；请安装或在环境变量 PROTEUS_PYTHON 中指定解释器路径');
  }
  const r = spawnSync(py[0], [...py.slice(1), SCHEMATIC_SCRIPT, ...args], {
    encoding: 'utf8',
    windowsHide: true,
    timeout,
  });
  if (r.error) throw new Error(`启动原理图编译器失败: ${r.error.message}`);
  const parsed = lastJsonLine(r.stdout);
  if (r.status !== 0 || !parsed || parsed.ok !== true) {
    const detail = parsed?.error || String(r.stderr || '').trim() || `exit ${r.status}`;
    const error = new Error(detail);
    if (parsed && typeof parsed === 'object') {
      if (parsed.code) error.code = parsed.code;
      if (parsed.fallback) error.fallback = parsed.fallback;
      if (parsed.fallbackHint) error.fallbackHint = parsed.fallbackHint;
    }
    throw error;
  }
  return parsed;
}

function requireFile(filePath, label) {
  if (!filePath) throw new Error(`${label} 路径不能为空`);
  if (!fs.existsSync(filePath)) throw new Error(`${label}不存在: ${filePath}`);
  if (!fs.statSync(filePath).isFile()) throw new Error(`${label}不是文件: ${filePath}`);
}

export function validateDesign({ design, exe, python } = {}) {
  requireFile(design, '设计文件');
  const args = ['validate', design];
  if (exe) args.push('--exe', exe);
  return runSchematic(args, { python });
}

export function librarySearch({ query = '', limit = 40, exe, python } = {}) {
  const args = ['library', '--search', String(query)];
  if (limit !== undefined && limit !== null) args.push('--limit', String(limit));
  if (exe) args.push('--exe', exe);
  return runSchematic(args, { python });
}

export function libraryPins({ device, library, exe, python } = {}) {
  if (!device) throw new Error('需要提供器件名 device');
  const args = ['library', '--pins', device];
  if (library) args.push('--library', library);
  if (exe) args.push('--exe', exe);
  return runSchematic(args, { python });
}

export function buildSchematic({
  design,
  out,
  template,
  labelFallback = true,
  title,
  exe,
  python,
} = {}) {
  requireFile(design, '设计文件');
  const target = out || design.replace(/\.json$/i, '') + '.pdsprj';
  if (target === design) throw new Error('输出路径不能与设计文件相同');
  const args = ['build', design, '--out', target];
  if (template) {
    requireFile(template, '模板工程');
    args.push('--template', template);
  }
  if (!labelFallback) args.push('--no-label-fallback');
  if (title) args.push('--title', title);
  if (exe) args.push('--exe', exe);
  const report = runSchematic(args, { python });
  const warnings = [...(report.warnings || []), ...reservedNetWarnings(report.nets || [])];
  return { ...report, ok: true, output: path.resolve(report.output || target), warnings };
}

/**
 * Proteus' Netlist Compiler exports a garbage file when a plain label/wire net
 * is named after a reserved power rail (GND / VCC / VDD / VSS): the engine sees
 * a power name without a power terminal. Surface a warning at build time so the
 * caller can rename the net (e.g. RET) or use a power/ground terminal instead.
 */
const RESERVED_POWER_NETS = new Set(['GND', 'VCC', 'VDD', 'VSS', 'VEE']);

function reservedNetWarnings(nets) {
  const warnings = [];
  for (const net of nets) {
    const name = String(net.name || '').trim();
    if (!name || net.style === 'none') continue;
    if (RESERVED_POWER_NETS.has(name.toUpperCase())) {
      warnings.push(
        `网络 "${name}" 使用了 Proteus 保留电源名且以 ${net.style} 方式连接：Netlist Compiler 可能导出失败；`
        + '请改用 terminals 的 power/ground，或改名为 RET / N_GND 等非保留名',
      );
    }
  }
  return warnings;
}

/**
 * Offline reverse conversion: existing .pdsprj -> proteus811.design.v1.
 * Only projects the vendored codec can fully account for are accepted; an
 * unreadable project throws an Error carrying `code` / `fallback` / `fallbackHint`
 * so the caller can explicitly switch to image understanding.
 */
export function exportSchematicDesign({ project, out, python } = {}) {
  const clean = String(project ?? '').trim();
  if (!clean) {
    const error = new Error('需要提供工程文件路径（.pdsprj）');
    error.code = 'INVALID_INPUT';
    throw error;
  }
  if (!fs.existsSync(clean)) {
    const error = new Error(`工程文件不存在: ${clean}`);
    error.code = 'PROJECT_NOT_FOUND';
    throw error;
  }
  if (!fs.statSync(clean).isFile()) {
    const error = new Error(`工程路径不是文件: ${clean}`);
    error.code = 'PROJECT_NOT_FOUND';
    throw error;
  }
  const args = ['export-design', clean];
  if (out) args.push('--out', out);
  const report = runSchematic(args, { python });
  return {
    ...report,
    ok: true,
    project: path.resolve(clean),
    ...(report.output ? { output: path.resolve(report.output) } : {}),
  };
}

export function expectSchematicNetlist({ design, template, exe, python } = {}) {
  requireFile(design, '设计文件');
  const args = ['expect', design];
  if (template) {
    requireFile(template, '模板工程');
    args.push('--template', template);
  }
  if (exe) args.push('--exe', exe);
  return runSchematic(args, { python });
}

/** Minimal quote-aware CSV split (Proteus SDF quotes values containing commas). */
function splitCsv(line) {
  const fields = [];
  let current = '';
  let inQuotes = false;
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (inQuotes) {
      if (ch === '"') {
        if (line[i + 1] === '"') {
          current += '"';
          i += 1;
        } else {
          inQuotes = false;
        }
      } else {
        current += ch;
      }
    } else if (ch === '"') {
      inQuotes = true;
    } else if (ch === ',') {
      fields.push(current);
      current = '';
    } else {
      current += ch;
    }
  }
  fields.push(current);
  return fields;
}

/**
 * Parse a native Proteus SDF netlist (`ISIS SCHEMATIC DESCRIPTION FORMAT`).
 * Returns `{ parts: {ref: {device, value}}, nets: {name: [ "REF.PIN", ... ]} }`.
 * Terminal rows (power/ground/label pins) are dropped: only rows whose
 * reference exists in *PARTLIST are kept, so comparison is about parts.
 */
export function parseSdfNetlist(text) {
  const lines = String(text || '').replace(/^\uFEFF/, '').split(/\r?\n/);
  if (!/^ISIS SCHEMATIC DESCRIPTION FORMAT/.test(lines[0] || '')) {
    throw new Error('不是 Proteus SDF 网表（缺少 ISIS SCHEMATIC DESCRIPTION FORMAT 头）');
  }
  const parts = {};
  const nets = {};
  let section = null;
  let currentNet = null;
  for (const raw of lines) {
    const line = raw.trim();
    if (!line) continue;
    if (line.startsWith('*')) {
      const upper = line.toUpperCase();
      if (upper.startsWith('*PARTLIST')) section = 'parts';
      else if (upper.startsWith('*NETLIST')) section = 'nets';
      else section = null;
      currentNet = null;
      continue;
    }
    const fields = splitCsv(line);
    if (section === 'parts') {
      const ref = fields[0];
      if (ref) parts[ref] = { device: fields[1] || '', value: fields[2] || '' };
      continue;
    }
    if (section !== 'nets') continue;
    if (fields.length >= 2 && /^\d+$/.test(fields[1])) {
      currentNet = fields[0];
      if (!nets[currentNet]) nets[currentNet] = new Set();
      continue;
    }
    if (currentNet && fields.length >= 3 && parts[fields[0]]) {
      nets[currentNet].add(`${fields[0]}.${fields[2]}`);
    }
  }
  const outNets = {};
  for (const [name, set] of Object.entries(nets)) outNets[name] = [...set].sort();
  return { parts, nets: outNets };
}

/**
 * Compare the expected logical connectivity (design resolved against real
 * symbol pins) with the SDF netlist Proteus exported from the built project.
 *
 * Matching is by connectivity, not by net name: real wires get synthetic names
 * (`#00032`) in SDF. A design net is satisfied when all its pins land in one
 * SDF net and that net holds no pins owned by another design net. SDF pins not
 * claimed by any design group (e.g. hidden power pins) are ignored.
 */
export function compareNetlists(expected, actual) {
  const expectedParts = new Map((expected.parts || []).map((p) => [p.ref, p]));
  const actualParts = new Map(Object.entries(actual.parts || {}));

  const missingParts = [...expectedParts.keys()].filter((ref) => !actualParts.has(ref)).sort();
  const unexpectedParts = [...actualParts.keys()].filter((ref) => !expectedParts.has(ref)).sort();
  const deviceMismatches = [];
  for (const [ref, exp] of expectedParts) {
    const act = actualParts.get(ref);
    if (!act) continue;
    if (String(act.device || '').toUpperCase() !== String(exp.device || '').toUpperCase()) {
      deviceMismatches.push({ ref, expected: exp.device, actual: act.device });
    }
  }

  const groups = [];
  for (const net of expected.nets || []) {
    groups.push({ name: net.name || '', style: net.style || 'auto', pins: new Set(net.pins) });
  }
  // Power/ground/port terminals join pins across the sheet without appearing
  // in the design's `nets` list; group them the same way Proteus will.
  const railGroups = new Map();
  for (const terminal of expected.terminals || []) {
    if (!terminal || terminal.kind === 'label') continue;
    const key = `${terminal.kind}:${terminal.name}`;
    if (!railGroups.has(key)) railGroups.set(key, { name: terminal.name, style: `terminal:${terminal.kind}`, pins: new Set() });
    railGroups.get(key).pins.add(terminal.pin);
  }
  for (const group of railGroups.values()) groups.push(group);

  const owner = new Map();
  groups.forEach((group, index) => {
    for (const pin of group.pins) {
      if (!owner.has(pin)) owner.set(pin, index);
    }
  });

  const actualNets = Object.entries(actual.nets || {}).map(([name, pins]) => ({ name, pins: new Set(pins) }));
  const pinToNets = new Map();
  for (const net of actualNets) {
    for (const pin of net.pins) {
      if (!pinToNets.has(pin)) pinToNets.set(pin, []);
      pinToNets.get(pin).push(net.name);
    }
  }

  const netResults = [];
  let pinsExpected = 0;
  let pinsMatched = 0;
  for (let index = 0; index < groups.length; index += 1) {
    const group = groups[index];
    const pins = [...group.pins].sort();
    pinsExpected += pins.length;
    const missingPins = pins.filter((pin) => !pinToNets.has(pin));
    const touched = new Set();
    for (const pin of pins) for (const netName of pinToNets.get(pin) || []) touched.add(netName);
    const entry = {
      name: group.name,
      style: group.style,
      pins,
      sdfNets: [...touched].sort(),
      ok: false,
      missingPins,
      splitAcross: [],
      extraConnections: [],
    };
    if (missingPins.length === 0) {
      if (touched.size > 1) {
        entry.reason = 'open';
        entry.splitAcross = [...touched].sort().map((netName) => ({
          net: netName,
          pins: pins.filter((pin) => (pinToNets.get(pin) || []).includes(netName)),
        }));
      } else if (touched.size === 1) {
        const netName = [...touched][0];
        const actualNet = actualNets.find((n) => n.name === netName);
        const extras = [...actualNet.pins]
          .filter((pin) => owner.has(pin) && owner.get(pin) !== index)
          .sort();
        entry.extraConnections = extras;
        if (extras.length === 0) {
          entry.ok = true;
          pinsMatched += pins.length;
        } else {
          entry.reason = 'short';
        }
      }
    } else {
      entry.reason = 'missing-pins';
    }
    netResults.push(entry);
  }

  const netsMatched = netResults.filter((n) => n.ok).length;
  const failures = netResults.filter((n) => !n.ok).map((n) => ({
    net: n.name,
    reason: n.reason,
    missingPins: n.missingPins,
    splitAcross: n.splitAcross,
    extraConnections: n.extraConnections,
  }));

  const ok = missingParts.length === 0
    && unexpectedParts.length === 0
    && failures.length === 0;

  return {
    ok,
    summary: {
      partsExpected: expectedParts.size,
      partsFound: actualParts.size,
      netsExpected: groups.length,
      netsMatched,
      pinsExpected,
      pinsMatched,
    },
    parts: { missing: missingParts, unexpected: unexpectedParts, deviceMismatches },
    nets: netResults,
    failures,
  };
}

/**
 * Verify a built project with the real Proteus engine:
 *   1. resolve the design's logical netlist against installed symbol pins
 *      (in memory, no project written);
 *   2. open a copy of the project in an isolated hidden Proteus instance and
 *      export its native SDF netlist via the existing auto driver;
 *   3. compare connectivity.
 */
export function verifySchematic({ project, design, template, workdir, exe, python } = {}) {
  requireFile(project, '工程文件');
  requireFile(design, '设计文件');
  const head = Buffer.alloc(4);
  const fd = fs.openSync(project, 'r');
  try {
    fs.readSync(fd, head, 0, 4, 0);
  } finally {
    fs.closeSync(fd);
  }
  if (!isZipBuffer(head)) throw new Error('不是有效的 .pdsprj 工程（缺少 ZIP 头 PK\\x03\\x04）');

  const expected = expectSchematicNetlist({ design, template, exe, python });
  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-verify-'));
  try {
    const sdfPath = path.join(tempDir, 'verify.sdf');
    let auto;
    try {
      auto = autoRun({
        project,
        seconds: 0,
        netlist: sdfPath,
        workdir: workdir || path.join(tempDir, 'work'),
        exe,
        python,
      });
    } catch (err) {
      const reserved = reservedNetWarnings(expected.nets || []);
      if (reserved.length) {
        err.message = `${err.message}\n提示: ${reserved.join('；')}`;
      }
      throw err;
    }
    if (!fs.existsSync(sdfPath)) throw new Error('Proteus 未导出 SDF 网表');
    const sdf = parseSdfNetlist(fs.readFileSync(sdfPath, 'utf8'));
    const comparison = compareNetlists(expected, sdf);
    return {
      ok: comparison.ok,
      project: path.resolve(project),
      design: path.resolve(design),
      netlist: {
        parts: auto.netlist?.parts ?? Object.keys(sdf.parts).length,
        nets: auto.netlist?.nets ?? Object.keys(sdf.nets).length,
      },
      expected: {
        stats: expected.stats,
        parts: expected.parts.length,
        nets: (expected.nets || []).length,
        terminals: (expected.terminals || []).length,
      },
      comparison,
    };
  } finally {
    fs.rmSync(tempDir, { recursive: true, force: true });
  }
}
