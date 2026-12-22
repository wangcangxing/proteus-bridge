#!/usr/bin/env node
/**
 * proteus-bridge MCP server (stdio, newline-delimited JSON-RPC 2.0, zero deps).
 *
 * Tools:
 *   proteus_inspect : read a .pdsprj offline (metadata, firmware projects, MCUs, clock)
 *   proteus_run     : closed loop on an isolated hidden Proteus 8.11 instance —
 *                     copy project -> optionally run simulation for N seconds ->
 *                     read Simulation Log / export SDF netlist / screenshot -> stop -> exit
 *
 * Everything runs on a private desktop and a copied project; the user's desktop,
 * focus, mouse/keyboard and the original project file are never touched.
 */
import fs from 'node:fs';
import readline from 'node:readline';
import { pathToFileURL } from 'node:url';
import { inspectPdsprjFile } from './pdsprj-bridge.mjs';
import { autoRun } from './driver.mjs';

export const SERVER_INFO = { name: 'proteus-bridge', version: '0.5.0' };
const PROTOCOL_VERSIONS = ['2025-06-18', '2025-03-26', '2024-11-05'];
const INSTRUCTIONS = [
  'proteus-bridge 驱动本机 Proteus 8.11（E:\\qrs\\software\\Proteus 8 Professional\\BIN\\PDS.EXE）。',
  '推荐流程：先 proteus_inspect 看工程（MCU/时钟/固件/固件工程），再 proteus_run 跑仿真并取日志/网表/截图，按结果决定下一步。',
  'proteus_run 只在工程副本上操作、独立隐藏桌面运行，不会碰用户桌面与原始工程。',
].join('');

const TOOLS = [
  {
    name: 'proteus_inspect',
    description: '离线读取 Proteus .pdsprj（ZIP）工程：标题/作者等元数据、FIRMWARE.XML 与 FIRMWARE/*.XML 固件工程、ROOT.DSN 里的 MCU 列表（元件名/器件/时钟/固件路径）。不启动 Proteus、不修改文件。',
    inputSchema: {
      type: 'object',
      properties: { project: { type: 'string', description: '工程文件路径 (.pdsprj)' } },
      required: ['project'],
    },
  },
  {
    name: 'proteus_run',
    description: '在隔离隐藏桌面启动私有 Proteus 8.11 实例，对工程副本执行闭环：打开 → 可选经 ADI 绑定固件（firmware/mcu）→ 可选运行仿真 N 秒（墙钟）→ 读取原生 Simulation Log / 导出原生 SDF 网表 / 截主窗口图 → 停止仿真 → 退出并清理。不碰用户桌面、焦点、键鼠与原工程；返回菜单 id、仿真状态、固件绑定回读、日志行、网表器件/网络统计等。',
    inputSchema: {
      type: 'object',
      properties: {
        project: { type: 'string', description: '源工程路径 (.pdsprj)，只读，操作的是它的副本' },
        seconds: { type: 'number', description: '仿真运行的墙钟秒数；0 或不传表示不启动仿真（只打开工程，可导网表/截图）', default: 0 },
        firmware: { type: 'string', description: '可选：把该固件（hex/ubf/omf/elf/cof/bin/cdb）经 ASCII Data Import 写入工程副本的 MCU.PROGRAM 属性，不修改原工程' },
        mcu: { type: 'string', description: '配合 firmware 使用的 MCU 位号，默认 U1' },
        log: { type: 'boolean', description: '读取 Simulation Log 文本（需 seconds > 0；默认在 seconds > 0 时为 true）' },
        netlist: { type: 'string', description: '若提供，则导出原生 SDF 网表到该路径（.sdf）' },
        screenshot: { type: 'string', description: '若提供，则保存主窗口 PNG 到该路径（隔离桌面下原理图画布通常空白，仅界面框架）' },
        workdir: { type: 'string', description: '可选：工程副本的工作目录（默认系统临时目录下新目录）' },
        exe: { type: 'string', description: '可选：PDS.EXE 路径（默认环境变量 PROTEUS_EXE 或本机安装路径）' },
      },
      required: ['project'],
    },
  },
];

export function summarizeInspect(info) {
  return {
    ok: true,
    file: info.filePath,
    format: info.format,
    bytes: info.bytes,
    entries: info.entries,
    project: info.project
      ? {
          title: info.project.title,
          author: info.project.author,
          rev: info.project.rev,
          description: info.project.description,
          keywords: info.project.keywords,
        }
      : null,
    firmwareIndex: info.firmwareIndex
      ? {
          family: info.firmwareIndex.family,
          type: info.firmwareIndex.type,
          compiler: info.firmwareIndex.compiler,
          projects: info.firmwareIndex.projects,
        }
      : null,
    firmwareProjects: (info.firmwareProjects || []).map((fp) => ({
      name: fp.name,
      compiler: fp.compiler,
      controller: fp.controller,
      activeConfiguration: fp.activeConfiguration,
      sources: (fp.files || []).filter((f) => !f.firmware).map((f) => f.name),
      outputs: (fp.files || []).filter((f) => f.firmware).map((f) => f.name),
    })),
    clock: info.clock,
    programFile: info.programFile,
    mcus: (info.mcus || []).map((m) => ({
      component: m.component,
      device: m.device,
      family: m.family,
      modDll: m.modDll,
      clock: m.clock,
      clockKey: m.clockKey,
      program: m.program,
      offset: m.offset,
    })),
    warnings: info.warnings || [],
  };
}

export async function callTool(name, args = {}) {
  if (name === 'proteus_inspect') {
    if (!args || typeof args.project !== 'string' || !args.project) {
      throw new Error('proteus_inspect 需要参数 project（.pdsprj 路径）');
    }
    return summarizeInspect(inspectPdsprjFile(args.project));
  }
  if (name === 'proteus_run') {
    if (!args || typeof args.project !== 'string' || !args.project) {
      throw new Error('proteus_run 需要参数 project（.pdsprj 路径）');
    }
    const seconds = args.seconds === undefined ? 0 : Number(args.seconds);
    if (!Number.isFinite(seconds) || seconds < 0) throw new Error('seconds 必须是非负数字');
    const wantLog = args.log === undefined ? seconds > 0 : Boolean(args.log);
    return autoRun({
      project: args.project,
      seconds,
      log: wantLog,
      netlist: args.netlist || undefined,
      screenshot: args.screenshot || undefined,
      firmware: args.firmware || undefined,
      mcu: args.mcu || undefined,
      workdir: args.workdir || undefined,
      exe: args.exe || undefined,
    });
  }
  throw new Error(`未知工具: ${name}`);
}

function rpcError(id, code, message) {
  return { jsonrpc: '2.0', id: id ?? null, error: { code, message } };
}

export async function handleMessage(msg) {
  if (!msg || typeof msg !== 'object' || msg.jsonrpc !== '2.0') {
    return rpcError(msg?.id, -32600, 'Invalid Request');
  }
  const { id, method, params } = msg;
  const isNotification = id === undefined || id === null;

  if (method === 'notifications/initialized' || method === 'notifications/cancelled' || method === 'notifications/roots/list_changed') {
    return null;
  }
  if (method === 'initialize') {
    const requested = params?.protocolVersion;
    const protocolVersion = PROTOCOL_VERSIONS.includes(requested) ? requested : PROTOCOL_VERSIONS[0];
    return {
      jsonrpc: '2.0',
      id,
      result: {
        protocolVersion,
        capabilities: { tools: { listChanged: false } },
        serverInfo: SERVER_INFO,
        instructions: INSTRUCTIONS,
      },
    };
  }
  if (method === 'ping') {
    return isNotification ? null : { jsonrpc: '2.0', id, result: {} };
  }
  if (method === 'tools/list') {
    return { jsonrpc: '2.0', id, result: { tools: TOOLS } };
  }
  if (method === 'tools/call') {
    const name = params?.name;
    const args = params?.arguments || {};
    try {
      const result = await callTool(name, args);
      return {
        jsonrpc: '2.0',
        id,
        result: { content: [{ type: 'text', text: JSON.stringify(result, null, 2) }], isError: false },
      };
    } catch (err) {
      return {
        jsonrpc: '2.0',
        id,
        result: { content: [{ type: 'text', text: `错误: ${err?.message || String(err)}` }], isError: true },
      };
    }
  }
  if (isNotification) return null;
  return rpcError(id, -32601, `Method not found: ${method}`);
}

export function startServer({ input = process.stdin, output = process.stdout } = {}) {
  const write = (obj) => output.write(`${JSON.stringify(obj)}\n`);
  const rl = readline.createInterface({ input, crlfDelay: Infinity });
  let chain = Promise.resolve();
  rl.on('line', (line) => {
    const text = line.trim();
    if (!text) return;
    let msg;
    try {
      msg = JSON.parse(text);
    } catch {
      write(rpcError(null, -32700, 'Parse error'));
      return;
    }
    chain = chain.then(async () => {
      try {
        const res = await handleMessage(msg);
        if (res) write(res);
      } catch (err) {
        if (msg?.id !== undefined && msg?.id !== null) write(rpcError(msg.id, -32603, err?.message || String(err)));
      }
    });
  });
  return rl;
}

function isMain() {
  try {
    if (!process.argv[1]) return false;
    return fs.realpathSync(process.argv[1]).toLowerCase() === fs.realpathSync(new URL(import.meta.url)).toLowerCase();
  } catch {
    return import.meta.url === pathToFileURL(process.argv[1] || '').href;
  }
}

if (isMain()) {
  startServer();
}
