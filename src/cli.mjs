#!/usr/bin/env node
import fs from 'node:fs';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import { inspectPdsprjFile, bindHexToProjectXml } from './pdsprj-bridge.mjs';
import { isZipBuffer } from './zip-reader.mjs';
import { autoRun } from './driver.mjs';
import {
  buildSchematic,
  exportSchematicDesign,
  libraryPins,
  librarySearch,
  validateDesign,
  verifySchematic,
} from './schematic.mjs';

function printHelp() {
  console.log(`proteus-bridge CLI

用法:
  node src/cli.mjs inspect <file.pdsprj> [--json]
      读取真实 Proteus 工程（.pdsprj = ZIP 容器）：
      工程元数据（PROJECT.XML）、固件工程（FIRMWARE.XML / FIRMWARE/*.XML）、
      芯片时钟与固件路径（启发式扫描二进制 ROOT.DSN 的属性块）。

  node src/cli.mjs bind --project <file.xml> --hex <path> [--dry-run] [--json]
      [实验性] 仅支持单文件 XML 工程文本，会在写入前自动备份为 <file>.bak。
      真实 .pdsprj（ZIP）会被拒绝，不会修改任何文件。

  node src/cli.mjs auto <file.pdsprj> [--firmware <hex>] [--mcu <ref>] [--seconds <N>] [--log] [--netlist <out.sdf>] [--screenshot <out.png>] [--workdir <dir>] [--exe <PDS.EXE>] [--json]
      在独立隐藏桌面启动私有 Proteus 8.11 进程（复制工程副本，不碰用户桌面/键鼠/已开实例），
      通过原生菜单命令启动/停止仿真；--firmware 通过 ASCII Data Import 把固件写入副本的
      <ref>.PROGRAM（--mcu 默认 U1，不改原工程）；--log 读取原生 Simulation Log 行（需 --seconds > 0）；
      --netlist 导出原生 SDF 网表（器件数/网络数）；--screenshot 截主窗口（隔离桌面下原理图画布通常空白）。
      --seconds 为墙钟运行秒数（0 = 不启动仿真）。可用环境变量 PROTEUS_EXE 指定 PDS.EXE，
      PROTEUS_PYTHON 指定 Python 3.10+ 解释器。

  node src/cli.mjs build <design.json> [-o out.pdsprj] [--template <in.pdsprj>] [--no-label-fallback] [--title <T>] [--exe <PDS.EXE>] [--json]
      离线编译电路设计 JSON（schema proteus811.design.v1：parts / nets / terminals）：
      自动摆放器件（按真实符号外框）、A* 自动布线（导线/干线/标签），字节级写入真实 .pdsprj。
      不启动 Proteus、不修改安装目录；输出包含逐网络报告（策略/长度/原因）。

  node src/cli.mjs export-design <project.pdsprj> [-o design.json] [--via-proteus] [--workdir <dir>] [--exe <PDS.EXE>] [--json]
      逆向读取原理图：默认离线把可完整解码的 .pdsprj 转成设计 JSON（parts / nets / terminals / layout），
      不启动 Proteus、不改工程文件。离线读不出来时返回 code=PROJECT_UNREADABLE、fallback=image 与
      fallbackHint（提示改用原理图截图/图片理解）。
      加 --via-proteus 时，仅在离线不可解码后改用隔离隐藏桌面的 Proteus 打开工程副本导出原生 SDF 网表，
      转成仅含连通性的设计 JSON（无坐标 layout=null、无器件库信息，需要时按 warning 补 library）；
      若 SDF 后备也失败，仍返回 fallback=image 与同一 fallbackHint（另带 sdfError 说明后备失败原因）。

  node src/cli.mjs verify <out.pdsprj> --design <design.json> [--template <in.pdsprj>] [--workdir <dir>] [--exe <PDS.EXE>] [--json]
      用真实 Proteus 校验生成工程：隔离实例打开副本并导出原生 SDF 网表，
      与设计逻辑网表（器件引脚名经安装库解析）按连通性逐网络比对，返回 parts/nets 差异与失败原因。

  node src/cli.mjs design validate <design.json> [--json]
      离线校验设计 JSON（未知器件位号、孤立引脚、一脚多网等）。

  node src/cli.mjs library search <query> [--limit <N>] [--json]
  node src/cli.mjs library pins <device> [--library <NAME>] [--json]
      查询本机 Proteus 器件库（器件名/库名，或真实引脚名列表，写设计前先确认引脚）。

  node src/cli.mjs mcp
      以 stdio 启动 MCP 服务器（等价于 node src/mcp.mjs），提供 proteus_inspect / proteus_run /
      proteus_build / proteus_verify / proteus_export_design / proteus_design_validate / proteus_library 工具。
`);
}

function output(asJson, data, textFormatter) {
  if (asJson) {
    console.log(JSON.stringify(data, null, 2));
  } else {
    textFormatter(data);
  }
}

function formatInspect(r) {
  const lines = [];
  lines.push(`工程: ${r.filePath} (${r.format}, ${r.bytes} 字节)`);
  if (r.project) {
    const meta = [r.project.title || '(无标题)'];
    if (r.project.author) meta.push(`作者: ${r.project.author}`);
    lines.push(`标题: ${meta.join(' | ')}`);
    if (r.project.description) lines.push(`描述: ${r.project.description}`);
  }
  if (r.firmwareIndex) {
    const fi = r.firmwareIndex;
    if (fi.family || fi.type || fi.compiler || fi.projects.length) {
      lines.push(`固件索引: family=${fi.family || '-'} type=${fi.type || '-'} compiler=${fi.compiler || '-'} projects=[${fi.projects.join(', ')}]`);
    }
  }
  for (const fp of r.firmwareProjects || []) {
    const ctrl = fp.controller ? `${fp.controller.family || '?'}/${fp.controller.type || '?'}` : '?';
    lines.push(`固件工程: ${fp.name || '?'} (${ctrl}${fp.compiler ? `, ${fp.compiler}` : ''}${fp.activeConfiguration ? `, 配置 ${fp.activeConfiguration}` : ''})`);
    const sources = (fp.files || []).filter((f) => !f.firmware).map((f) => f.name);
    const bins = (fp.files || []).filter((f) => f.firmware).map((f) => f.name);
    if (sources.length) lines.push(`  源文件: ${sources.join(', ')}`);
    if (bins.length) lines.push(`  构建产物: ${bins.join(', ')}`);
  }
  lines.push(`时钟: ${r.clock || '未找到'} | 固件: ${r.programFile || '未绑定'}`);
  for (const m of r.mcus || []) {
    const names = [m.component, m.device && m.device !== m.component ? m.device : null].filter(Boolean);
    const label = [names.join(' / '), m.family && `family=${m.family}`, m.modDll && `dll=${m.modDll}`].filter(Boolean).join(' ') || 'MCU';
    lines.push(`  - ${label} @0x${m.offset.toString(16)} (clock=${m.clock || '-'}${m.clockKey ? `[${m.clockKey}]` : ''}, program=${m.program || '-'})`);
  }
  if (!r.mcus?.length) lines.push('  (ROOT.DSN 中未识别到 MCU 属性块)');
  for (const w of r.warnings || []) lines.push(`  ! ${w}`);
  console.log(lines.join('\n'));
}

function main() {
  const rawArgs = process.argv.slice(2);
  const command = rawArgs[0];
  if (!command || command === '--help' || command === '-h') {
    printHelp();
    return;
  }

  const { values, positionals } = parseArgs({
    args: rawArgs.slice(1),
    options: {
      project: { type: 'string', short: 'p' },
      hex: { type: 'string' },
      out: { type: 'string', short: 'o' },
      template: { type: 'string' },
      'no-label-fallback': { type: 'boolean', default: false },
      'via-proteus': { type: 'boolean', default: false },
      title: { type: 'string' },
      design: { type: 'string' },
      library: { type: 'string' },
      limit: { type: 'string' },
      'dry-run': { type: 'boolean', default: false },
      json: { type: 'boolean', default: false },
      seconds: { type: 'string' },
      netlist: { type: 'string' },
      log: { type: 'boolean', default: false },
      screenshot: { type: 'string' },
      firmware: { type: 'string' },
      mcu: { type: 'string' },
      workdir: { type: 'string' },
      exe: { type: 'string' },
      help: { type: 'boolean', short: 'h', default: false },
    },
    allowPositionals: true,
  });

  if (values.help) {
    printHelp();
    return;
  }

  const asJson = Boolean(values.json);

  if (command === 'inspect') {
    const filePath = values.project || positionals[0];
    if (!filePath) throw new Error('inspect 需要提供工程文件路径');
    const info = inspectPdsprjFile(filePath);
    output(asJson, info, formatInspect);
    return;
  }

  if (command === 'bind') {
    const projectPath = values.project;
    const hexPath = values.hex;
    if (!projectPath || !hexPath) {
      throw new Error('bind 需要提供 --project <file> 与 --hex <path>');
    }
    if (!fs.existsSync(projectPath)) {
      throw new Error(`工程文件不存在: ${projectPath}`);
    }
    if (!fs.statSync(projectPath).isFile()) {
      throw new Error(`拒绝改写：目标不是文件: ${projectPath}`);
    }
    const raw = fs.readFileSync(projectPath);
    if (isZipBuffer(raw)) {
      throw new Error('拒绝改写：真实 .pdsprj 是 ZIP 容器（内含二进制 ROOT.DSN），bind 仅支持实验性单文件 XML 工程。未修改任何文件。');
    }
    const xmlText = raw.toString('utf8').replace(/^\uFEFF/, '');
    if (!xmlText.trimStart().startsWith('<')) {
      throw new Error('拒绝改写：目标既不是 ZIP 工程也不是 XML 工程文本，未修改任何文件。');
    }
    const updatedXml = bindHexToProjectXml(xmlText, hexPath);
    const dryRun = Boolean(values['dry-run']);
    let backupPath = null;
    if (!dryRun) {
      const tmpPath = `${projectPath}.${process.pid}.tmp`;
      const bakPath = `${projectPath}.bak`;
      fs.writeFileSync(tmpPath, updatedXml, 'utf8');
      const createdBackup = !fs.existsSync(bakPath);
      try {
        if (createdBackup) fs.copyFileSync(projectPath, bakPath);
        fs.renameSync(tmpPath, projectPath);
      } catch (err) {
        try { fs.rmSync(tmpPath, { force: true }); } catch { /* 清理临时文件失败不掩盖原错误 */ }
        if (createdBackup) {
          try { fs.rmSync(bakPath, { force: true }); } catch { /* 同上 */ }
        }
        throw err;
      }
      backupPath = bakPath;
    }
    output(
      asJson,
      { ok: true, dryRun, projectPath, hexPath, backupPath, bytes: Buffer.byteLength(updatedXml, 'utf8') },
      (r) => {
        console.log(`${r.dryRun ? '[dry-run] ' : ''}已将 ${r.hexPath} 绑定到 ${r.projectPath}`);
        if (r.backupPath) console.log(`原文件已备份到 ${r.backupPath}`);
      }
    );
    return;
  }

  if (command === 'auto') {
    const filePath = positionals[0] || values.project;
    if (!filePath) throw new Error('auto 需要提供工程文件路径（.pdsprj）');
    if (!fs.existsSync(filePath)) throw new Error(`工程文件不存在: ${filePath}`);
    if (!fs.statSync(filePath).isFile()) throw new Error(`不是文件: ${filePath}`);
    const head = Buffer.alloc(4);
    const fd = fs.openSync(filePath, 'r');
    try { fs.readSync(fd, head, 0, 4, 0); } finally { fs.closeSync(fd); }
    if (!isZipBuffer(head)) throw new Error('不是有效的 .pdsprj 工程（缺少 ZIP 头 PK\\x03\\x04）');
    const seconds = values.seconds === undefined ? 0 : Number(values.seconds);
    if (!Number.isFinite(seconds) || seconds < 0) throw new Error('--seconds 必须是非负数字');
    if (values.firmware) {
      if (!fs.existsSync(values.firmware)) throw new Error(`固件文件不存在: ${values.firmware}`);
      const st = fs.statSync(values.firmware);
      if (!st.isFile() || st.size === 0) throw new Error(`固件不是非空文件: ${values.firmware}`);
      if (!/\.(hex|ubf|omf|elf|cof|bin|cdb)$/i.test(values.firmware)) {
        throw new Error(`不支持的固件扩展名: ${values.firmware}（支持 hex/ubf/omf/elf/cof/bin/cdb）`);
      }
    }
    const r = autoRun({
      project: filePath,
      seconds,
      netlist: values.netlist,
      log: Boolean(values.log),
      screenshot: values.screenshot,
      firmware: values.firmware,
      mcu: values.mcu,
      workdir: values.workdir,
      exe: values.exe,
    });
    output(asJson, r, (res) => {
      const lines = [];
      lines.push(`[auto] 工程: ${res.project}`);
      lines.push(`  副本: ${res.copy} | 退出码: ${res.exit_code}`);
      const m = res.menus || {};
      lines.push(`  Proteus PID ${res.pid} | 菜单 ${m.menu_count} 项（Run=${m['Debug/Run Simulation']} Stop=${m['Debug/Stop VSM Debugging']} Netlist=${m['Tool/Netlist Compiler']} Exit=${m['File/Exit Application']}）`);
      if (res.firmware) {
        const fw = res.firmware;
        lines.push(`  固件: ${fw.applied ? '已绑定' : '绑定失败'} ${fw.ref}.${fw.property} = ${fw.path}${fw.in_netlist === true ? '（网表回读一致）' : fw.in_netlist === false ? '（网表回读不一致）' : ''}`);
      }
      if (res.simulation) {
        const s = res.simulation;
        lines.push(`  仿真: ${s.started ? `已启动，运行 ${s.ran_wall_seconds}s 墙钟，${s.stopped ? '已停止' : '未确认停止'}` : '未启动（--seconds 0）'}`);
      }
      if (res.log) {
        lines.push(`  日志: ${res.log.count} 行${res.log.note ? `（${res.log.note}）` : ''}`);
        for (const line of res.log.lines || []) lines.push(`    | ${line}`);
      }
      if (res.netlist) lines.push(`  网表: ${res.netlist.path}（${res.netlist.parts} 器件 / ${res.netlist.nets} 网络，${res.netlist.bytes} 字节）`);
      if (res.screenshot) lines.push(`  截图: ${res.screenshot.path}（${res.screenshot.width}x${res.screenshot.height}，${res.screenshot.bytes} 字节；隔离桌面下原理图画布可能空白）`);
      if (res.errors?.length) for (const e of res.errors) lines.push(`  ERROR: ${e}`);
      for (const w of res.warnings || []) lines.push(`  ! ${w}`);
      console.log(lines.join('\n'));
    });
    return;
  }

  if (command === 'build') {
    const designPath = positionals[0] || values.design;
    if (!designPath) throw new Error('build 需要提供设计文件路径（design.json）');
    const outPath = values.out || designPath.replace(/\.json$/i, '') + '.pdsprj';
    const r = buildSchematic({
      design: designPath,
      out: outPath,
      template: values.template,
      labelFallback: !values['no-label-fallback'],
      title: values.title,
      exe: values.exe,
    });
    output(asJson, r, (res) => {
      const c = res.counts || {};
      const styles = Object.entries(c.by_style || {}).map(([k, v]) => `${k} ${v}`).join(', ');
      const lines = [];
      lines.push(`[build] ${designPath} -> ${res.output}`);
      lines.push(`  器件 ${c.parts} | 网络 ${c.nets}（${styles || '无'}）| 端子 ${c.terminals} | 导线 ${c.wire_length_mm} mm`);
      if (res.routing) {
        const rt = res.routing;
        lines.push(`  布线: 导线 ${rt.wire ?? 0} / 干线 ${rt.trunk ?? 0} / 标签 ${rt.label ?? 0} / 未画 ${rt.none ?? 0}，失败 ${rt.failed ?? 0}，拐弯 ${rt.bends ?? 0}，耗时 ${rt.elapsed_s ?? '-'}s`);
      }
      for (const w of res.warnings || []) lines.push(`  ! ${w}`);
      console.log(lines.join('\n'));
    });
    return;
  }

  if (command === 'export-design') {
    const projectPath = positionals[0] || values.project;
    if (!projectPath) throw new Error('export-design 需要提供工程文件路径（.pdsprj）');
    const r = exportSchematicDesign({
      project: projectPath,
      out: values.out ? String(values.out) : undefined,
      viaProteus: Boolean(values['via-proteus']),
      exe: values.exe,
      workdir: values.workdir,
    });
    output(asJson, r, (res) => {
      const s = res.stats || {};
      const lines = [];
      if (res.source === 'sdf-netlist') {
        lines.push(`[export-design:sdf] ${res.project} -> design JSON（来源：隔离 Proteus 导出的 SDF 网表，仅连通性、无坐标）`);
        lines.push(`  器件 ${s.parts} | 网络 ${s.nets} | 端子 ${s.terminals} | 引脚 ${s.pins} | 未连接引脚 ${s.unconnected_pins} | 跳过网络 ${s.skipped_nets ?? 0}`);
      } else {
        lines.push(`[export-design] ${res.project} -> design JSON${res.source === 'project' ? '（离线解码）' : ''}`);
        lines.push(`  器件 ${s.parts} | 网络 ${s.nets} | 端子 ${s.terminals} | 引脚 ${s.pins} | 未连接引脚 ${s.unconnected_pins}`);
      }
      if (res.output) lines.push(`  输出: ${res.output}`);
      for (const w of res.warnings || []) lines.push(`  ! ${w}`);
      console.log(lines.join('\n'));
    });
    return;
  }

  if (command === 'verify') {
    const projectPath = positionals[0] || values.project;
    if (!projectPath) throw new Error('verify 需要提供工程文件路径（.pdsprj）');
    if (!values.design) throw new Error('verify 需要提供 --design <design.json>');
    const r = verifySchematic({
      project: projectPath,
      design: values.design,
      template: values.template,
      workdir: values.workdir,
      exe: values.exe,
    });
    output(asJson, r, (res) => {
      const s = res.comparison.summary;
      const lines = [];
      lines.push(`[verify] ${res.project}  vs  ${res.design}`);
      lines.push(`  ${res.ok ? 'PASS' : 'FAIL'} | 器件 ${s.partsFound}/${s.partsExpected} | 网络 ${s.netsMatched}/${s.netsExpected} | 引脚 ${s.pinsMatched}/${s.pinsExpected}`);
      lines.push(`  Proteus 网表: ${res.netlist.parts} 器件 / ${res.netlist.nets} 网络（SDF 原始网络数）`);
      if (res.comparison.parts.missing.length) lines.push(`  缺少器件: ${res.comparison.parts.missing.join(', ')}`);
      if (res.comparison.parts.unexpected.length) lines.push(`  多余器件: ${res.comparison.parts.unexpected.join(', ')}`);
      for (const m of res.comparison.parts.deviceMismatches) lines.push(`  器件不符: ${m.ref} 预期 ${m.expected} 实际 ${m.actual}`);
      for (const f of res.comparison.failures) {
        const why = f.reason === 'short' ? `短接/并网: ${f.extraConnections.join(', ')}`
          : f.reason === 'open' ? `被拆到多个网络: ${f.splitAcross.map((x) => x.net).join(', ')}`
          : `缺少引脚: ${f.missingPins.join(', ')}`;
        lines.push(`  ✗ 网络 ${f.net}: ${why}`);
      }
      console.log(lines.join('\n'));
    });
    if (!r.ok) process.exitCode = 1;
    return;
  }

  if (command === 'design') {
    const action = positionals[0];
    const designPath = positionals[1] || values.design;
    if (action !== 'validate') throw new Error('design 目前只支持 validate <design.json>');
    if (!designPath) throw new Error('design validate 需要提供设计文件路径');
    const r = validateDesign({ design: designPath, exe: values.exe });
    output(asJson, r, (res) => {
      console.log(`[design] ${res.stats.parts} 器件 / ${res.stats.nets} 网络 / ${res.stats.terminals} 端子 / ${res.stats.pins} 引脚`);
      console.log(`  器件: ${res.devices.join(', ')}`);
    });
    return;
  }

  if (command === 'library') {
    const action = positionals[0];
    const query = positionals[1];
    if (action === 'search') {
      if (!query) throw new Error('library search 需要提供查询词');
      const r = librarySearch({ query, limit: values.limit ? Number(values.limit) : undefined, exe: values.exe });
      output(asJson, r, (res) => {
        console.log(`[library] 匹配 ${res.count} 个器件`);
        for (const d of res.devices) console.log(`  ${d.name}  (${d.library})`);
      });
      return;
    }
    if (action === 'pins') {
      if (!query) throw new Error('library pins 需要提供器件名');
      const r = libraryPins({ device: query, library: values.library, exe: values.exe });
      output(asJson, r, (res) => {
        console.log(`[library] ${res.device} @ ${res.library}${res.description ? ` — ${res.description}` : ''}`);
        for (const p of res.pins) console.log(`  ${p.name}${p.number ? ` (#${p.number})` : ''}${p.direction ? ` ${p.direction}` : ''}`);
      });
      return;
    }
    throw new Error(`library 未知动作: ${action || '(空)'}（支持 search / pins）`);
  }

  if (command === 'mcp') {
    const serverPath = fileURLToPath(new URL('./mcp.mjs', import.meta.url));
    const child = spawn(process.execPath, [serverPath], { stdio: 'inherit' });
    const forward = (sig) => { try { child.kill(sig); } catch { /* ignore */ } };
    process.on('SIGINT', () => forward('SIGINT'));
    process.on('SIGTERM', () => forward('SIGTERM'));
    child.on('exit', (code) => process.exit(code ?? 0));
    return;
  }

  throw new Error(`未知命令: ${command}`);
}

try {
  main();
} catch (err) {
  const payload = { ok: false, error: err.message };
  for (const key of ['code', 'fallback', 'fallbackHint', 'sdfError']) {
    if (err?.[key]) payload[key] = err[key];
  }
  console.error(JSON.stringify(payload));
  process.exit(1);
}
