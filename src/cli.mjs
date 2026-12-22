#!/usr/bin/env node
import fs from 'node:fs';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import { inspectPdsprjFile, bindHexToProjectXml } from './pdsprj-bridge.mjs';
import { isZipBuffer } from './zip-reader.mjs';
import { autoRun } from './driver.mjs';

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

  node src/cli.mjs mcp
      以 stdio 启动 MCP 服务器（等价于 node src/mcp.mjs），提供 proteus_inspect / proteus_run 工具。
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
  console.error(JSON.stringify({ error: err.message }));
  process.exit(1);
}
