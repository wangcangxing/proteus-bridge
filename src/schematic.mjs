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

/** Best-effort removal of a private temp dir; a still-exiting hidden Proteus
 * process may hold a handle for a moment, which must never mask the real result. */
function cleanupTempDir(dir) {
  try {
    fs.rmSync(dir, { recursive: true, force: true, maxRetries: 8, retryDelay: 250 });
  } catch {
    // Leave the stale temp directory rather than turning a completed result into an error.
  }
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

const SDF_EXPORT_IMAGE_FALLBACK_HINT =
  '该 .pdsprj 无法离线解码为原理图结构。请转向图片理解：在 Proteus 中打开工程并截取原理图，'
  + '把截图粘贴/拖入聊天，由模型直接看图分析。';

/**
 * Offline reverse conversion: existing .pdsprj -> proteus811.design.v1.
 * Only projects the vendored codec can fully account for are accepted; an
 * unreadable project throws an Error carrying `code` / `fallback` / `fallbackHint`
 * so the caller can explicitly switch to image understanding.
 *
 * With `viaProteus: true`, an unreadable project is retried by exporting its
 * native SDF netlist from an isolated hidden Proteus instance and converting
 * connectivity only (`source: 'sdf-netlist'`, `layout: null`). The image
 * fallback (same error fields) stays the final safety net when that also fails.
 */
export function exportSchematicDesign({ project, out, viaProteus, exe, workdir, python } = {}) {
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
  let report;
  try {
    report = runSchematic(args, { python });
  } catch (offlineErr) {
    const unreadable = offlineErr?.fallback === 'image' || offlineErr?.code === 'PROJECT_UNREADABLE';
    if (viaProteus !== true || !unreadable) throw offlineErr;
    return exportDesignViaSdfNetlist({ project: clean, out, exe, workdir, python, offlineErr });
  }
  return {
    ...report,
    ok: true,
    source: 'project',
    project: path.resolve(clean),
    ...(report.output ? { output: path.resolve(report.output) } : {}),
  };
}

function exportDesignViaSdfNetlist({ project, out, exe, workdir, python, offlineErr }) {
  const fallbackHint = offlineErr?.fallbackHint || SDF_EXPORT_IMAGE_FALLBACK_HINT;
  const fail = (sdfErr) => {
    const reason = sdfErr?.message || String(sdfErr);
    const error = new Error(
      `离线解码失败（${offlineErr?.message || offlineErr}）；SDF 网表后备也失败（${reason}）。${fallbackHint}`,
    );
    error.code = offlineErr?.code || 'PROJECT_UNREADABLE';
    error.fallback = 'image';
    error.fallbackHint = fallbackHint;
    error.sdfError = reason;
    throw error;
  };
  const resolvedProject = path.resolve(project);
  if (out && path.resolve(out) === resolvedProject) {
    const error = new Error('输出路径不能与工程文件相同');
    error.code = 'INVALID_INPUT';
    throw error;
  }
  // Fail fast on files Proteus cannot open instead of launching it: verifySchematic
  // uses the same ZIP-header precheck for .pdsprj containers.
  let head;
  try {
    head = Buffer.alloc(4);
    const fd = fs.openSync(project, 'r');
    try {
      fs.readSync(fd, head, 0, 4, 0);
    } finally {
      fs.closeSync(fd);
    }
  } catch (err) {
    return fail(err);
  }
  if (!isZipBuffer(head)) {
    return fail(new Error('不是有效的 .pdsprj 工程（缺少 ZIP 头 PK\\x03\\x04）'));
  }

  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-sdf-export-'));
  try {
    const sdfPath = path.join(tempDir, 'export.sdf');
    try {
      autoRun({
        project,
        seconds: 0,
        netlist: sdfPath,
        workdir: workdir || path.join(tempDir, 'work'),
        exe,
        python,
      });
    } catch (err) {
      return fail(err);
    }
    if (!fs.existsSync(sdfPath)) return fail(new Error('Proteus 未导出 SDF 网表'));
    let text;
    try {
      text = fs.readFileSync(sdfPath, 'utf8');
    } catch (err) {
      return fail(err);
    }
    let converted;
    try {
      converted = designFromSdfNetlist(text, {
        title: path.basename(project, path.extname(project)),
      });
    } catch (err) {
      return fail(err);
    }
    const { design, stats, warnings } = converted;
    let output;
    if (out) {
      output = path.resolve(out);
      fs.mkdirSync(path.dirname(output), { recursive: true });
      const tmpPath = `${output}.${process.pid}.tmp`;
      fs.writeFileSync(tmpPath, `${JSON.stringify(design, null, 2)}\n`, 'utf8');
      try {
        fs.renameSync(tmpPath, output);
      } catch (err) {
        try { fs.rmSync(tmpPath, { force: true }); } catch { /* 清理临时文件失败不掩盖原错误 */ }
        throw err;
      }
    }
    return {
      ok: true,
      source: 'sdf-netlist',
      project: resolvedProject,
      design,
      stats,
      layout: null,
      warnings,
      ...(output ? { output } : {}),
    };
  } finally {
    cleanupTempDir(tempDir);
  }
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

const DESIGN_REF_PATTERN = /^[A-Z][A-Z0-9_]*[0-9][A-Z0-9_]*$/;

function sdfTitleFromText(text) {
  const match = /^Design:\s*(.*?)\s*$/mi.exec(String(text || ''));
  const value = match?.[1]?.trim() || '';
  return value && value.toUpperCase() !== '<NONE>' ? value : null;
}

/**
 * Classify an SDF net name that stands for a Proteus power rail.
 * The native Netlist Compiler merges aliases of one supply rail into a slash
 * name such as `VCC/VDD`, so every token must be a reserved power name.
 */
function sdfPowerNetInfo(name) {
  const raw = String(name ?? '').trim();
  if (!raw) return null;
  const tokens = raw.split('/').map((part) => part.trim().toUpperCase()).filter(Boolean);
  if (!tokens.length || !tokens.every((token) => RESERVED_POWER_NETS.has(token))) return null;
  const primary = tokens[0];
  return {
    kind: primary === 'GND' ? 'ground' : 'power',
    name: primary,
    aliases: tokens.length > 1 ? tokens : null,
  };
}

function normalizeSdfParts(rawParts, warnings) {
  const entries = [];
  if (Array.isArray(rawParts)) {
    for (const item of rawParts) {
      if (Array.isArray(item)) entries.push({ ref: item[0], device: item[1], value: item[2] });
      else if (item && typeof item === 'object') entries.push({ ref: item.ref, device: item.device, value: item.value });
    }
  } else if (rawParts && typeof rawParts === 'object') {
    for (const [ref, info] of Object.entries(rawParts)) {
      entries.push({ ref, device: info?.device, value: info?.value });
    }
  }
  const parts = [];
  const byRef = new Map();
  for (const entry of entries) {
    const ref = String(entry.ref ?? '').trim();
    if (!DESIGN_REF_PATTERN.test(ref)) {
      warnings.push(`器件位号 "${ref}" 不符合设计 schema 规则（字母开头且包含数字，如 U1/R10），已跳过`);
      continue;
    }
    if (byRef.has(ref)) {
      warnings.push(`器件位号 "${ref}" 重复出现，已保留首次定义并忽略后续定义`);
      continue;
    }
    const device = String(entry.device ?? '').trim();
    if (!device) {
      warnings.push(`器件 ${ref} 缺少器件名（device），已跳过`);
      continue;
    }
    const value = String(entry.value ?? '').trim();
    const part = { ref, device, value: value || device };
    parts.push(part);
    byRef.set(ref, part);
  }
  return { parts, byRef };
}

function normalizeSdfNets(rawNets) {
  const entries = [];
  if (Array.isArray(rawNets)) {
    for (const item of rawNets) {
      if (Array.isArray(item)) entries.push({ name: item[0], pins: item[1] });
      else if (item && typeof item === 'object') entries.push({ name: item.name, pins: item.pins });
    }
  } else if (rawNets && typeof rawNets === 'object') {
    for (const [name, pins] of Object.entries(rawNets)) entries.push({ name, pins });
  }
  return entries.map((entry) => {
    let pinList = entry.pins;
    if (pinList instanceof Set) pinList = [...pinList];
    if (!Array.isArray(pinList)) pinList = pinList == null ? [] : [pinList];
    return { name: String(entry.name ?? '').trim(), pins: pinList };
  });
}

/**
 * Convert a native SDF netlist (raw text or `parseSdfNetlist` output) into a
 * connectivity-only `proteus811.design.v1` design.
 *
 * Rules:
 *  - parts keep `{ref, device, value}` (value falls back to device); refs that
 *    violate the design schema or duplicate an earlier ref are dropped with a
 *    warning. SDF carries no `library`, so a warning tells the caller to resolve
 *    ambiguous device names before rebuilding.
 *  - nets with fewer than two valid pins are skipped and listed in `skippedNets`.
 *  - synthetic wire names (`#00032`) become `style: "auto"` nets; ordinary named
 *    nets become `style: "label"`.
 *  - Proteus reserved power names (GND/VCC/VDD/VSS/VEE, including merged rails
 *    like `VCC/VDD`) are never emitted as label nets: every pin becomes a
 *    `ground` (GND) or `power` terminal for that rail.
 *  - a pin can belong to only one net/terminal; later conflicts are dropped
 *    with a warning so the result always passes design validation.
 */
export function designFromSdfNetlist(sdf, { title } = {}) {
  let source = sdf;
  let extractedTitle = null;
  if (typeof sdf === 'string') {
    extractedTitle = sdfTitleFromText(sdf);
    source = parseSdfNetlist(sdf);
  } else if (!sdf || typeof sdf !== 'object') {
    throw new Error('designFromSdfNetlist 需要 SDF 文本或 parseSdfNetlist 的解析结果');
  }

  const warnings = [];
  const { parts, byRef } = normalizeSdfParts(source.parts, warnings);
  const rawNets = normalizeSdfNets(source.nets);
  const reservedNames = new Set();
  for (const net of rawNets) if (net.name) reservedNames.add(net.name);
  const usedNames = new Set();
  let generatedCounter = 0;
  const nextGeneratedName = () => {
    let candidate;
    do {
      generatedCounter += 1;
      candidate = `N${generatedCounter}`;
    } while (reservedNames.has(candidate) || usedNames.has(candidate));
    return candidate;
  };

  const nets = [];
  const terminals = [];
  const skippedNets = [];
  const pinOwner = new Map();
  let physicalNets = 0;

  for (const rawNet of rawNets) {
    const rawName = rawNet.name;
    const candidates = [];
    const seenInNet = new Set();
    for (const rawPin of rawNet.pins) {
      const pinText = Array.isArray(rawPin) && rawPin.length >= 2
        ? `${rawPin[0]}.${rawPin[1]}`
        : String(rawPin ?? '').trim();
      const dot = pinText.indexOf('.');
      const ref = dot > 0 ? pinText.slice(0, dot) : '';
      const pin = dot > 0 ? pinText.slice(dot + 1) : '';
      if (!ref || !pin) {
        warnings.push(`网络 "${rawName || '(未命名)'}": 引脚 "${pinText}" 格式非法（应为 REF.PIN），已忽略`);
        continue;
      }
      if (!byRef.has(ref)) {
        warnings.push(`网络 "${rawName || '(未命名)'}": 引脚 "${pinText}" 指向未知或已过滤的器件 ${ref}，已忽略`);
        continue;
      }
      const canonical = `${ref}.${pin}`;
      if (seenInNet.has(canonical)) continue;
      seenInNet.add(canonical);
      candidates.push(canonical);
    }
    if (!candidates.length) {
      skippedNets.push({ name: rawName || '(未命名)', pins: [], reason: 'empty' });
      continue;
    }

    const power = sdfPowerNetInfo(rawName);
    if (power) {
      const added = [];
      for (const pin of candidates) {
        if (pinOwner.has(pin)) {
          warnings.push(`引脚 ${pin} 已归属 ${pinOwner.get(pin)}，电源网络 "${rawName}" 中已忽略`);
          continue;
        }
        pinOwner.set(pin, `电源端子 ${power.name}`);
        terminals.push({ kind: power.kind, name: power.name, pin });
        added.push(pin);
      }
      if (!added.length) {
        skippedNets.push({ name: rawName, pins: [], reason: 'empty' });
        continue;
      }
      if (added.length >= 2) physicalNets += 1;
      const aliasNote = power.aliases ? `（${power.aliases.join('/')} 视为同一电源轨，统一用 ${power.name}）` : '';
      warnings.push(
        `网络 "${rawName}" 是 Proteus 保留电源名，已转换为 ${added.length} 个 `
        + `${power.kind === 'ground' ? 'ground' : 'power'} 端子（${power.name}）${aliasNote}，未输出为 label 网络`,
      );
      continue;
    }

    const kept = [];
    for (const pin of candidates) {
      if (pinOwner.has(pin)) {
        warnings.push(`引脚 ${pin} 同时出现在 ${pinOwner.get(pin)} 与网络 "${rawName || '(未命名)'}"，已从后者移除`);
        continue;
      }
      kept.push(pin);
    }
    if (kept.length < 2) {
      skippedNets.push({
        name: rawName || '(未命名)',
        pins: kept,
        reason: kept.length === 0 ? 'empty' : 'single-pin',
      });
      continue;
    }
    physicalNets += 1;

    const synthetic = !rawName || rawName.startsWith('#');
    let netName;
    let style;
    if (synthetic) {
      netName = rawName && !usedNames.has(rawName) ? rawName : nextGeneratedName();
      style = 'auto';
    } else {
      if (usedNames.has(rawName)) {
        warnings.push(`网络名 "${rawName}" 重复出现，已跳过后出现的网络（引脚 ${kept.join(', ')}）`);
        skippedNets.push({ name: rawName, pins: kept, reason: 'duplicate-name' });
        continue;
      }
      netName = rawName;
      style = 'label';
    }
    usedNames.add(netName);
    for (const pin of kept) pinOwner.set(pin, `网络 "${netName}"`);
    nets.push({ name: netName, pins: kept, style });
  }

  warnings.push(
    'SDF 网表只包含器件名/参数与连通性，不含原理图坐标和器件库（library）信息；重建时会自动摆放，'
    + '若器件名在多个库中存在歧义，需先用 proteus_library 查询并手动补 library',
  );

  const design = {
    schema: 'proteus811.design.v1',
    title: title ?? extractedTitle ?? null,
    units: 'grid',
    parts,
    nets,
    terminals,
  };
  const stats = {
    parts: parts.length,
    nets: nets.length,
    terminals: terminals.length,
    pins: nets.reduce((sum, net) => sum + net.pins.length, 0),
    unconnected_pins: skippedNets.reduce(
      (sum, net) => sum + net.pins.filter((pin) => !pinOwner.has(pin)).length,
      0,
    ),
    multi_pin_nets: nets.filter((net) => net.pins.length > 2).length,
    native_nets: physicalNets,
    net_styles: {
      label: nets.filter((net) => net.style === 'label').length,
      auto: nets.filter((net) => net.style === 'auto').length,
    },
    skipped_nets: skippedNets.length,
  };
  return { design, stats, warnings, skippedNets };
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
    cleanupTempDir(tempDir);
  }
}
