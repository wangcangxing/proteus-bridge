import fs from 'node:fs';
import { isZipBuffer, readZipEntries } from './zip-reader.mjs';

/**
 * 解码 XML 文本中的命名实体与数字字符引用。
 * @param {string} text
 * @returns {string}
 */
function decodeXml(text) {
  return String(text).replace(/&(#x[0-9a-fA-F]+|#\d+|amp|lt|gt|quot|apos);/g, (m, ent) => {
    if (ent === 'amp') return '&';
    if (ent === 'lt') return '<';
    if (ent === 'gt') return '>';
    if (ent === 'quot') return '"';
    if (ent === 'apos') return "'";
    const code = ent[1] === 'x' || ent[1] === 'X' ? parseInt(ent.slice(2), 16) : parseInt(ent.slice(1), 10);
    return Number.isFinite(code) && code >= 0 && code <= 0x10ffff ? String.fromCodePoint(code) : m;
  });
}

/** 引号感知地查找开始标签，返回属性文本（属性值里出现未转义的 `>` 时也不会截断） */
function findOpenTag(text, tagName) {
  const m = new RegExp(`<${tagName}\\b`, 'i').exec(text);
  if (!m) return null;
  const start = m.index + m[0].length;
  let quote = null;
  for (let i = start; i < text.length; i++) {
    const ch = text[i];
    if (quote) {
      if (ch === quote) quote = null;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === '>') {
      return { attrsText: text.slice(start, i), end: i + 1 };
    }
  }
  return null;
}

function parseAttrs(tagText) {
  const attrs = {};
  const attrRe = /([A-Za-z_][\w:.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
  for (const m of String(tagText).matchAll(attrRe)) {
    attrs[m[1].toUpperCase()] = decodeXml(m[2] ?? m[3] ?? '');
  }
  return attrs;
}

function stripBom(text) {
  return String(text).replace(/^\uFEFF/, '');
}

/**
 * 解析真实 .pdsprj 内的 PROJECT.XML（仅工程元数据：标题/作者/描述/关键词/脚本）。
 * 注意：真实工程的 PROJECT.XML 不包含元件、芯片时钟或固件路径，这些在 ROOT.DSN 里。
 * @param {string} xmlText
 * @returns {{ title: string, docno: string, author: string, rev: string, description: string, keywords: string[], scripts: string[], timestamp: Record<string, string> | null }}
 */
export function parseProjectMetadataXml(xmlText) {
  const text = stripBom(xmlText ?? '');
  if (!text.trim()) throw new Error('PROJECT.XML 内容为空');
  const root = findOpenTag(text, 'PROJECT');
  if (!root) throw new Error('不是有效的 PROJECT.XML（缺少 <PROJECT> 根标签）');
  const attrs = parseAttrs(root.attrsText);

  const descBlock = text.match(/<DESCRIPTION\b[^>]*>([\s\S]*?)<\/DESCRIPTION>/i);
  let description = '';
  if (descBlock) {
    const textTag = descBlock[1].match(/<TEXT\b[^>]*>([\s\S]*?)<\/TEXT>/i);
    description = textTag ? decodeXml(textTag[1].trim()) : '';
  }

  const collectStrings = (blockTag) => {
    const block = text.match(new RegExp(`<${blockTag}\\b[^>]*>([\\s\\S]*?)<\\/${blockTag}>`, 'i'));
    if (!block) return [];
    return [...block[1].matchAll(/<STRING\b[^>]*>([\s\S]*?)<\/STRING>/gi)].map((m) => decodeXml(m[1].trim())).filter(Boolean);
  };

  const tsTag = text.match(/<TIMESTAMP\b([^>]*)\/?>/i);
  return {
    title: attrs.TITLE || '',
    docno: attrs.DOCNO || '',
    author: attrs.AUTHOR || '',
    rev: attrs.REV || '',
    description,
    keywords: collectStrings('KEYWORDS'),
    scripts: collectStrings('SCRIPTS'),
    timestamp: tsTag ? parseAttrs(tsTag[1]) : null,
  };
}

/**
 * 解析 FIRMWARE.XML（固件索引：家族/编译器/型号 + 固件工程名列表）。
 * @param {string} xmlText
 * @returns {{ family: string, compiler: string, type: string, projects: string[] }}
 */
export function parseFirmwareIndexXml(xmlText) {
  const text = stripBom(xmlText ?? '');
  if (!text.trim()) throw new Error('FIRMWARE.XML 内容为空');
  const root = findOpenTag(text, 'FIRMWARE');
  if (!root) throw new Error('不是有效的 FIRMWARE.XML（缺少 <FIRMWARE> 根标签）');
  const attrs = parseAttrs(root.attrsText);
  const projectsBlock = text.match(/<PROJECTS\b[^>]*>([\s\S]*?)<\/PROJECTS>/i);
  const projects = projectsBlock
    ? [...projectsBlock[1].matchAll(/<STRING\b[^>]*>([\s\S]*?)<\/STRING>/gi)].map((m) => decodeXml(m[1].trim())).filter(Boolean)
    : [];
  return {
    family: attrs.FAMILY || '',
    compiler: attrs.COMPILER || '',
    type: attrs.TYPE || '',
    projects,
  };
}

/**
 * 解析 FIRMWARE/<工程名>.XML（固件工程：控制器、编译配置、源文件与构建产物）。
 * @param {string} xmlText
 * @returns {{ name: string, version: string, activeConfiguration: string, compiler: string, controller: { family: string, type: string } | null, configurations: Array<{ name: string, target: string, compiler: string, controller: { family: string, type: string } | null, output: string | null }>, files: Array<{ name: string, group: string, firmware: boolean }> }}
 */
export function parseFirmwareProjectXml(xmlText) {
  const text = stripBom(xmlText ?? '');
  if (!text.trim()) throw new Error('固件工程 XML 内容为空');
  const root = findOpenTag(text, 'PROJECT');
  if (!root) throw new Error('不是有效的固件工程 XML（缺少 <PROJECT> 根标签）');
  const rootAttrs = parseAttrs(root.attrsText);

  const files = [];
  const filesBlock = text.match(/<FILES\b[^>]*>([\s\S]*?)<\/FILES>/i);
  if (filesBlock) {
    for (const m of filesBlock[1].matchAll(/<FILE\b([^>]*?)\/>/gi)) {
      const a = parseAttrs(m[1]);
      if (!a.NAME) continue;
      files.push({
        name: a.NAME,
        group: a.GROUP || '',
        firmware: a.FIRMWARE === '1' || /^firmware files$/i.test(a.GROUP || ''),
      });
    }
  }

  const configurations = [];
  for (const m of text.matchAll(/<CONFIGURATION\b([^>]*)>([\s\S]*?)<\/CONFIGURATION>/gi)) {
    const a = parseAttrs(m[1]);
    const body = m[2];
    const ctrlTag = body.match(/<CONTROLLER\b([^>]*)\/?>/i);
    const ctrlAttrs = ctrlTag ? parseAttrs(ctrlTag[1]) : null;
    const outTag = body.match(/<FILE\b([^>]*\bTOOL\s*=\s*["']LD["'][^>]*)>/i);
    const outAttrs = outTag ? parseAttrs(outTag[1]) : null;
    configurations.push({
      name: a.NAME || a.TARGET || '',
      target: a.TARGET || '',
      compiler: a.COMPILER || '',
      controller: ctrlAttrs ? { family: ctrlAttrs.FAMILY || '', type: ctrlAttrs.TYPE || '' } : null,
      output: outAttrs?.NAME || null,
    });
  }

  const active = configurations.find((c) => c.name === rootAttrs.CONFIGURATION) || configurations[0] || null;
  const controller = active?.controller || configurations.find((c) => c.controller)?.controller || null;
  return {
    name: rootAttrs.NAME || '',
    version: rootAttrs.VERSION || '',
    activeConfiguration: rootAttrs.CONFIGURATION || '',
    compiler: active?.compiler || configurations.find((c) => c.compiler)?.compiler || '',
    controller,
    configurations,
    files,
  };
}

function looksLikeSchemaValue(value) {
  return /["*;]|FILENAME|Program File|HIDDEN|READONLY|TRACEMODE|KWDLIST|PNZ|TRUEFALSE/.test(value);
}

function realValue(value) {
  if (typeof value !== 'string') return null;
  const v = value.trim();
  if (!v || looksLikeSchemaValue(v)) return null;
  return v;
}

function asProgramFile(value) {
  const raw = typeof value === 'string' ? value.trim() : '';
  if (!raw) return null;
  const v = raw.startsWith('"') && raw.endsWith('"') && raw.length >= 2 ? raw.slice(1, -1).trim() : raw;
  if (!v || /[<>*;]/.test(v) || /FILENAME|Program File|HIDDEN|READONLY|TRACEMODE/i.test(v)) return null;
  return /\.(hex|ubf|omf|elf|cof|d90|d79|d39|axf|abs|bin|out|coff|s19|srec|pyz|exe|obj|cdb|bas|bs2)$/i.test(v) ? v : null;
}

/**
 * 固件路径判定：必须是带常见固件/可执行镜像扩展名的文件路径（允许被双引号包裹的带空格路径），
 * 且不是属性表定义或 `<PROGRAM>` 之类的未解析占位符。
 * @param {string} value
 * @returns {boolean}
 */
export function isProgramFileValue(value) {
  return asProgramFile(value) !== null;
}

/**
 * 时钟值判定：纯数字（Hz）或数字+单位（如 12MHz / 250kHz）。
 * @param {string} value
 * @returns {boolean}
 */
export function isClockValue(value) {
  const v = realValue(value);
  return Boolean(v && /^\d+(?:\.\d+)?\s*(?:[a-zA-Zµ]+)?$/.test(v));
}

const CLOCK_KEYS = ['CLOCK', 'CLOCKFREQ'];

/**
 * 扫描 ROOT.DSN（二进制）中的元件文本属性块：`{KEY=VALUE}` 连续行。
 * 真实 Proteus 工程里每个已放置元件的属性块紧跟在 `PROPERTIES\0` + 4 字节保留位 + uint32 长度前缀之后，
 * 块内可能以若干换行开头，例如：
 *   {PACKAGE=DIL40}\n{PRIMITIVE=DIGITAL}\n...\n{PROGRAM=C:\\...\\Debug.ubf}\n{CLOCK=12000000}\n
 * 没有该标记的 `{*COMPONENT}` 器件模板定义块不会被返回。
 * @param {Buffer|string} dsn
 * @returns {Array<{ offset: number, properties: Record<string, string> }>}
 */
export function scanDsnPropertyBlocks(dsn) {
  const buf = Buffer.isBuffer(dsn) ? dsn : Buffer.from(String(dsn ?? ''), 'latin1');
  if (!buf.length) return [];

  // 主路径：真实元件的属性块紧跟在 "PROPERTIES\0" + 4 字节 + uint32 长度前缀之后。
  // 这样可排除 DSN 里以 `{*COMPONENT}` 开头的器件模板定义块（同样含 CLOCK/ITFMOD）。
  const blocks = [];
  const marker = 'PROPERTIES\u0000';
  let idx = 0;
  while ((idx = buf.indexOf(marker, idx, 'latin1')) !== -1) {
    const p = idx + marker.length;
    if (p + 8 > buf.length) break;
    const len = buf.readUInt32LE(p + 4);
    const start = p + 8;
    if (len > 0 && start + len <= buf.length) {
      const rawText = buf.toString('latin1', start, start + len);
      const text = rawText.replace(/^\s+/, '');
      // 真实块可能以若干换行开头，但有效内容必须从 `{KEY=VALUE}` 开始，且不能混入二进制控制字符
      if (text.startsWith('{') && !/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/.test(text)) {
        const properties = {};
        let count = 0;
        for (const m of text.matchAll(/\{([A-Za-z_][A-Za-z0-9_]*)=([^{}\r\n]*)\}/g)) {
          properties[m[1]] = m[2];
          count++;
        }
        if (count) blocks.push({ offset: start + (rawText.length - text.length), properties });
      }
    }
    idx = p;
  }
  return blocks;
}

function pickMcuDevice(keys) {
  const primitive = realValue(keys.PRIMITIVE);
  if (primitive) {
    const generic = new Set(['DIGITAL', 'ANALOG', 'MIXED', 'LCD', 'MECHANICAL', 'DEBUG', 'DIGITAL,ANALOG']);
    const specific = primitive.split(',').map((s) => s.trim()).filter((p) => p && !generic.has(p.toUpperCase()) && !/^\d+$/.test(p));
    if (specific.length) return specific[0];
  }
  const modfile = realValue(keys.MODFILE);
  if (modfile) return modfile.replace(/\.[^.]+$/, '');
  return null;
}

const MCU_MARKER_KEYS = [
  'ROM', 'IRAM', 'XRAM', 'EEPROM', 'CFGWORD', 'CKSEL', 'CKDIV8', 'RSTDISBL', 'WDTON', 'RAMSIZE', 'ELF_DEBUG',
  'DISASM_BIN', 'CODEGEN', 'DBG_TRACE', 'DBG_FETCH', 'DBG_STOP', 'DBG_ECYCLE', 'DBG_RANDOM_PMEM', 'DBG_MEM_SIZE',
  'DBG_BIN_ENTRYPOINT', 'FMCLK', 'FSMCLK', 'FACLK',
];

/**
 * 从 DSN 属性块中筛选出 MCU/可编程器件块并提取时钟/固件绑定信息。
 * 判定：包含真实固件文件值（PROGRAM=<镜像路径>），或带有真实 ITFMOD 且具备可编程器件的特征键
 * （ROM/CFGWORD/CKSEL/DBG_* 等，或 BASIC Stamp 的 BSTAMP 模型）。
 * 只有 MODDLL/MODFILE/CLOCK/TRACE 的外设（LCD、HX711、MCP23016、8255、HSERVO 等）不会被误判为 MCU。
 */
const COMPONENT_ID_MARKER = 'COMPONENT ID\u0000';
const COMPONENT_ID_SEARCH_WINDOW = 1000;

/** 解析属性块前方最近的 COMPONENT ID 字段：`COMPONENT ID\0` + 4 字节 0 + 0xff + 1 字节长度 + 名称 */
function findComponentId(buf, blockOffset) {
  const pos = buf.lastIndexOf(COMPONENT_ID_MARKER, blockOffset, 'latin1');
  if (pos < 0 || blockOffset - pos > COMPONENT_ID_SEARCH_WINDOW) return null;
  const p = pos + COMPONENT_ID_MARKER.length;
  if (p + 6 > buf.length) return null;
  const len = buf[p + 5];
  if (!len || p + 6 + len > buf.length) return null;
  const name = buf.toString('latin1', p + 6, p + 6 + len);
  return /^[\x20-\x7e]+$/.test(name) ? name : null;
}

function extractMcus(blocks, buf) {
  const mcus = [];
  for (const { offset, properties: keys } of blocks) {
    const modDll = realValue(keys.MODDLL);
    const family = realValue(keys.ITFMOD);
    // BASIC Stamp 模型的固件字段是 SOURCE（.bs2 源码），而不是 PROGRAM
    const program = asProgramFile(keys.PROGRAM) || (/^BSTAMP/i.test(modDll || '') ? asProgramFile(keys.SOURCE) : null);
    const clockKey = CLOCK_KEYS.find((k) => isClockValue(keys[k])) || null;
    const clock = clockKey ? keys[clockKey].trim() : null;
    const hasMcuMarkers = MCU_MARKER_KEYS.some((k) => Boolean(realValue(keys[k]))) || /^BSTAMP/i.test(modDll || '');
    const isMcu = Boolean(program) || Boolean(family && hasMcuMarkers);
    if (!isMcu) continue;
    mcus.push({
      offset,
      component: findComponentId(buf, offset),
      device: pickMcuDevice(keys),
      family,
      modDll,
      clock,
      clockKey,
      program,
      properties: keys,
    });
  }
  return mcus;
}

function findEntry(byName, name) {
  return byName.get(name.toLowerCase()) || null;
}

/**
 * 检查真实 .pdsprj（ZIP 容器）并提取：工程元数据、固件工程信息、DSN 中的芯片/时钟/固件路径。
 * 非 ZIP 输入直接报错，不再把普通 XML 当作 Proteus 工程静默解析。
 * @param {string} filePath
 * @returns {object}
 */
export function inspectPdsprjFile(filePath) {
  if (!filePath || !fs.existsSync(filePath)) {
    throw new Error(`工程文件不存在: ${filePath || '(empty)'}`);
  }
  if (!fs.statSync(filePath).isFile()) {
    throw new Error(`不是文件: ${filePath}`);
  }
  const buf = fs.readFileSync(filePath);
  if (!isZipBuffer(buf)) {
    throw new Error(`不是有效的 .pdsprj 工程文件（应为 ZIP 容器，缺少 PK\\x03\\x04 文件头）: ${filePath}`);
  }
  const entries = readZipEntries(buf);
  const byName = new Map(entries.map((e) => [e.name.replaceAll('\\', '/').toLowerCase(), e]));
  const warnings = [];

  let project = null;
  const projectEntry = findEntry(byName, 'project.xml');
  if (projectEntry) {
    try {
      project = parseProjectMetadataXml(projectEntry.data.toString('utf8'));
    } catch (err) {
      warnings.push(`PROJECT.XML 解析失败: ${err.message}`);
    }
  } else {
    warnings.push('ZIP 内缺少 PROJECT.XML');
  }

  let firmwareIndex = null;
  const fwIndexEntry = findEntry(byName, 'firmware.xml');
  if (fwIndexEntry) {
    try {
      firmwareIndex = parseFirmwareIndexXml(fwIndexEntry.data.toString('utf8'));
    } catch (err) {
      warnings.push(`FIRMWARE.XML 解析失败: ${err.message}`);
    }
  }

  const firmwareProjects = [];
  for (const entry of entries) {
    const lower = entry.name.replaceAll('\\', '/').toLowerCase();
    if (/^firmware\/[^/]+\.xml$/.test(lower)) {
      try {
        firmwareProjects.push(parseFirmwareProjectXml(entry.data.toString('utf8')));
      } catch (err) {
        warnings.push(`固件工程 XML 解析失败 ${entry.name}: ${err.message}`);
      }
    }
  }

  let mcus = [];
  const dsnEntry = findEntry(byName, 'root.dsn');
  if (dsnEntry) {
    mcus = extractMcus(scanDsnPropertyBlocks(dsnEntry.data), dsnEntry.data);
    if (!mcus.length) warnings.push('ROOT.DSN 中未识别到 MCU 属性块（可能不含 MCU 或格式超出当前启发式规则）');
  } else {
    warnings.push('ZIP 内缺少 ROOT.DSN，无法读取芯片时钟/固件绑定');
  }

  const clock = mcus.find((m) => m.clock)?.clock || null;
  const programFile = mcus.find((m) => m.program)?.program || null;

  return {
    filePath,
    format: 'pdsprj-zip',
    bytes: buf.length,
    entries: entries.map((e) => e.name),
    project,
    firmwareIndex,
    firmwareProjects,
    mcus,
    clock,
    programFile,
    warnings,
  };
}

/**
 * [实验性] 将 .hex 固件路径注入/更新到单文件 XML 工程文本。
 * 真实 .pdsprj 是 ZIP 容器（内含二进制 ROOT.DSN），不能用本函数改写；CLI 的 bind 已拒绝 ZIP。
 * @param {string} xmlText
 * @param {string} hexPath
 * @returns {string}
 */
export function bindHexToProjectXml(xmlText, hexPath) {
  if (typeof xmlText !== 'string' || !xmlText.trim()) {
    throw new Error('XML 内容为空');
  }
  const cleanHex = String(hexPath || '').trim();
  if (!/\.hex$/i.test(cleanHex)) {
    throw new Error(`固件文件必须为 .hex 格式: ${cleanHex || '(empty)'}`);
  }
  const escaped = cleanHex.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;').replaceAll("'", '&apos;');

  // 用函数式 replacer，避免路径中的 `$1`/`$&`/`$$` 被 String.replace 当成替换模式展开
  let propReplaced = false;
  const withProp = xmlText.replace(/<PROPERTY\b[^>]*>/gi, (tag) => {
    if (propReplaced) return tag;
    if (!/\bNAME\s*=\s*(["'])(?:PROGRAM|HEX)\1/i.test(tag)) return tag;
    if (!/\bVALUE\s*=\s*(["'])[^"']*\1/i.test(tag)) return tag;
    propReplaced = true;
    return tag.replace(/(\bVALUE\s*=\s*)(["'])[^"']*\2/i, (m, prefix) => `${prefix}"${escaped}"`);
  });
  if (propReplaced) return withProp;

  const tagRe = /(<(PROGRAM|HEX)\b[^>]*>)[\s\S]*?(<\/\2>)/i;
  if (tagRe.test(xmlText)) {
    return xmlText.replace(tagRe, (m, open, tag, close) => `${open}${escaped}${close}`);
  }

  const injection = `<PROPERTY NAME="PROGRAM" VALUE="${escaped}"/>`;
  if (/<\/COMPONENT>/i.test(xmlText)) {
    return xmlText.replace(/<\/COMPONENT>/i, () => `  ${injection}\n</COMPONENT>`);
  }
  if (/<\/PROPERTIES>/i.test(xmlText)) {
    return xmlText.replace(/<\/PROPERTIES>/i, () => `  ${injection}\n</PROPERTIES>`);
  }
  if (/<\/PROJECT>/i.test(xmlText)) {
    return xmlText.replace(/<\/PROJECT>/i, () => `  ${injection}\n</PROJECT>`);
  }
  return `${xmlText.trimEnd()}\n${injection}\n`;
}
