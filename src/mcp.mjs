#!/usr/bin/env node
/**
 * proteus-bridge MCP server (stdio, newline-delimited JSON-RPC 2.0, zero deps).
 *
 * Tools:
 *   proteus_inspect : read a .pdsprj offline (metadata, firmware projects, MCUs, clock)
 *   proteus_run     : closed loop on an isolated hidden Proteus 8.11 instance —
 *                     copy project -> optionally run simulation for N seconds ->
 *                     read Simulation Log / export SDF netlist / screenshot -> stop -> exit
 *   proteus_build   : compile a design JSON (parts/nets/terminals) into a real
 *                     .pdsprj offline — auto placement + A* routing
 *   proteus_export_design : reverse-convert an existing .pdsprj back to design
 *                     JSON offline; on an unsupported sheet returns
 *                     fallback="image" + fallbackHint (switch to image reading)
 *   proteus_verify  : open a built project in an isolated Proteus, export its
 *                     native SDF netlist and compare connectivity with the design
 *   proteus_design_validate : offline design validation
 *   proteus_library : search installed device catalogues / read real pin names
 *
 * Everything runs on a private desktop and a copied project; the user's desktop,
 * focus, mouse/keyboard and the original project file are never touched.
 */
import fs from 'node:fs';
import readline from 'node:readline';
import { pathToFileURL } from 'node:url';
import { inspectPdsprjFile } from './pdsprj-bridge.mjs';
import { autoRun } from './driver.mjs';
import {
  buildSchematic,
  exportSchematicDesign,
  libraryPins,
  librarySearch,
  validateDesign,
  verifySchematic,
} from './schematic.mjs';

export const SERVER_INFO = { name: 'proteus-bridge', version: '0.7.0' };
const PROTOCOL_VERSIONS = ['2025-06-18', '2025-03-26', '2024-11-05'];
const INSTRUCTIONS = [
  'proteus-bridge 驱动本机 Proteus 8.11（E:\\qrs\\software\\Proteus 8 Professional\\BIN\\PDS.EXE）。',
  '画电路：proteus_library 查器件与真实引脚名 → 写设计 JSON（schema proteus811.design.v1）→ proteus_design_validate 校验 → proteus_build 生成 .pdsprj（自动摆放 + 自动布线）→ proteus_verify 用真实 Proteus 导网表按连通性比对。',
  '读已有工程：先用 proteus_export_design 离线把 .pdsprj 反解为设计 JSON（器件/网络/端子）；若返回 fallback="image"，说明该工程无法离线解码，可显式改传 via_proteus=true，让隔离 Proteus 导出原生 SDF 网表并转成仅含连通性的设计 JSON（无坐标/库）；若两者都失败仍返回 fallback="image"，此时必须改为图片理解（请用户提供 Proteus 原理图截图），不要猜测连接。',
  '看工程/仿真：proteus_inspect 看工程（MCU/时钟/固件/固件工程），proteus_run 跑仿真并取日志/网表/截图，按结果决定下一步。',
  'proteus_run、proteus_verify 与 via_proteus=true 的 export_design 只在工程副本上操作、独立隐藏桌面运行，不会碰用户桌面与原始工程；默认的 proteus_build/export_design/validate/library 完全离线，不启动 Proteus。',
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
  {
    name: 'proteus_build',
    description: '离线把电路设计 JSON（schema proteus811.design.v1：parts / nets / terminals）编译为真实 .pdsprj：按符号真实外框自动摆放器件、A* 迷宫布线（导线/干线/标签），字节级写工程。不启动 Proteus、不改安装目录。返回逐网络报告（策略/长度/拐弯/原因/坐标）与统计。',
    inputSchema: {
      type: 'object',
      properties: {
        design: { type: 'string', description: '设计 JSON 文件路径（schema proteus811.design.v1）' },
        out: { type: 'string', description: '输出 .pdsprj 路径（默认与设计同名 .pdsprj）' },
        template: { type: 'string', description: '可选：用作空白模板的 .pdsprj（默认取本机 Proteus 样例）' },
        title: { type: 'string', description: '可选：工程标题（默认取设计 title）' },
        label_fallback: { type: 'boolean', description: '自动布线失败时是否允许退化为网络标签，默认 true；false 则严格报错', default: true },
        exe: { type: 'string', description: '可选：PDS.EXE 路径（用于定位安装目录的 DATA/LIBRARY 与样例模板）' },
      },
      required: ['design'],
    },
  },
  {
    name: 'proteus_export_design',
    description: '逆向读取已有 .pdsprj 原理图，转成可构建的 design JSON（schema proteus811.design.v1，parts / nets / terminals）。默认优先离线解码并返回 layout 参考（器件坐标/旋转），不启动 Proteus、不改工程原文件。若离线不可解码（code=PROJECT_UNREADABLE / fallback=image），可传 via_proteus=true：在隔离隐藏桌面用 Proteus 打开工程副本导出原生 SDF 网表，再转成仅含连通性的设计 JSON（source="sdf-netlist"，layout=null，无坐标与器件库信息，按 warnings 可能需要补 library）。若两者都失败仍返回 fallback="image" 与 fallbackHint（可能附 sdfError），此时必须改走图片理解（请用户提供原理图截图后直接看图分析），不要猜测连接。',
    inputSchema: {
      type: 'object',
      properties: {
        project: { type: 'string', description: '已有工程路径 (.pdsprj)' },
        out: { type: 'string', description: '可选：把反解出的设计 JSON 写入该路径（默认只在返回值里返回）' },
        via_proteus: { type: 'boolean', description: '可选，默认 false：仅当离线不可解码时，改用隔离 Proteus 实例导出 SDF 网表并转为仅连通性设计（无坐标/库）；两者都失败仍返回 fallback="image"', default: false },
      },
      required: ['project'],
    },
  },
  {
    name: 'proteus_verify',
    description: '用真实 Proteus 校验生成工程：隔离隐藏桌面打开工程副本 → 导出原生 SDF 网表 → 与设计逻辑网表按连通性比对（器件数、逐网络引脚闭包、短路/开路）。原工程与用户桌面不受影响。',
    inputSchema: {
      type: 'object',
      properties: {
        project: { type: 'string', description: '待校验的 .pdsprj 路径' },
        design: { type: 'string', description: '生成该工程所用的设计 JSON 路径' },
        template: { type: 'string', description: '可选：设计解析模板（与 build 时一致）' },
        workdir: { type: 'string', description: '可选：Proteus 副本工作目录' },
        exe: { type: 'string', description: '可选：PDS.EXE 路径' },
      },
      required: ['project', 'design'],
    },
  },
  {
    name: 'proteus_design_validate',
    description: '离线校验设计 JSON（schema proteus811.design.v1）：未知器件位号、孤立引脚、一脚多网、重名网络等，不启动 Proteus。',
    inputSchema: {
      type: 'object',
      properties: {
        design: { type: 'string', description: '设计 JSON 文件路径' },
        exe: { type: 'string', description: '可选：PDS.EXE 路径（仅用于定位库）' },
      },
      required: ['design'],
    },
  },
  {
    name: 'proteus_library',
    description: '查询本机 Proteus 器件库：action=search 按关键词找器件（返回器件名与库名）；action=pins 读取器件真实引脚名（写设计前确认引脚名）。',
    inputSchema: {
      type: 'object',
      properties: {
        action: { type: 'string', enum: ['search', 'pins'], description: 'search 搜索器件；pins 查引脚' },
        query: { type: 'string', description: 'action=search 时的关键词' },
        device: { type: 'string', description: 'action=pins 时的器件名' },
        library: { type: 'string', description: '可选：action=pins 时指定库名（同名器件存在于多个库时）' },
        limit: { type: 'number', description: 'action=search 时最多返回条数，默认 40' },
        exe: { type: 'string', description: '可选：PDS.EXE 路径（仅用于定位库）' },
      },
      required: ['action'],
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
  if (name === 'proteus_build') {
    if (!args || typeof args.design !== 'string' || !args.design) {
      throw new Error('proteus_build 需要参数 design（设计 JSON 路径）');
    }
    return buildSchematic({
      design: args.design,
      out: args.out || undefined,
      template: args.template || undefined,
      labelFallback: args.label_fallback === undefined ? true : Boolean(args.label_fallback),
      title: args.title || undefined,
      exe: args.exe || undefined,
    });
  }
  if (name === 'proteus_export_design') {
    if (!args || typeof args.project !== 'string' || !args.project) {
      throw new Error('proteus_export_design 需要参数 project（.pdsprj 路径）');
    }
    return exportSchematicDesign({
      project: args.project,
      out: args.out || undefined,
      viaProteus: Boolean(args.via_proteus),
    });
  }
  if (name === 'proteus_verify') {
    if (!args || typeof args.project !== 'string' || !args.project) {
      throw new Error('proteus_verify 需要参数 project（.pdsprj 路径）');
    }
    if (typeof args.design !== 'string' || !args.design) {
      throw new Error('proteus_verify 需要参数 design（设计 JSON 路径）');
    }
    return verifySchematic({
      project: args.project,
      design: args.design,
      template: args.template || undefined,
      workdir: args.workdir || undefined,
      exe: args.exe || undefined,
    });
  }
  if (name === 'proteus_design_validate') {
    if (!args || typeof args.design !== 'string' || !args.design) {
      throw new Error('proteus_design_validate 需要参数 design（设计 JSON 路径）');
    }
    return validateDesign({ design: args.design, exe: args.exe || undefined });
  }
  if (name === 'proteus_library') {
    if (!args || (args.action !== 'search' && args.action !== 'pins')) {
      throw new Error('proteus_library 需要参数 action=search 或 action=pins');
    }
    if (args.action === 'search') {
      if (typeof args.query !== 'string' || !args.query) throw new Error('proteus_library search 需要参数 query');
      return librarySearch({
        query: args.query,
        limit: args.limit === undefined ? undefined : Number(args.limit),
        exe: args.exe || undefined,
      });
    }
    if (typeof args.device !== 'string' || !args.device) throw new Error('proteus_library pins 需要参数 device');
    return libraryPins({
      device: args.device,
      library: args.library || undefined,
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
      const extra = {};
      for (const key of ['code', 'fallback', 'fallbackHint', 'sdfError']) {
        if (err?.[key]) extra[key] = err[key];
      }
      const text = Object.keys(extra).length
        ? JSON.stringify({ ok: false, error: err?.message || String(err), ...extra }, null, 2)
        : `错误: ${err?.message || String(err)}`;
      return {
        jsonrpc: '2.0',
        id,
        result: { content: [{ type: 'text', text }], isError: true },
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
