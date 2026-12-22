import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import zlib from 'node:zlib';
import { spawnSync, execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { isZipBuffer, readZipEntries } from '../src/zip-reader.mjs';
import {
  parseProjectMetadataXml,
  parseFirmwareIndexXml,
  parseFirmwareProjectXml,
  scanDsnPropertyBlocks,
  isProgramFileValue,
  isClockValue,
  inspectPdsprjFile,
  bindHexToProjectXml,
} from '../src/pdsprj-bridge.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const CLI_PATH = path.resolve(__dirname, '..', 'src', 'cli.mjs');

// ---------- 测试工具：最小 ZIP 构造器（stored / deflate） ----------
let CRC_TABLE = null;
function crc32(buf) {
  if (!CRC_TABLE) {
    CRC_TABLE = new Uint32Array(256);
    for (let n = 0; n < 256; n++) {
      let c = n;
      for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      CRC_TABLE[n] = c >>> 0;
    }
  }
  let crc = 0xffffffff;
  for (const b of buf) crc = CRC_TABLE[(crc ^ b) & 0xff] ^ (crc >>> 8);
  return (crc ^ 0xffffffff) >>> 0;
}

function buildZip(entries, { deflate = false } = {}) {
  const chunks = [];
  const central = [];
  let offset = 0;
  for (const entry of entries) {
    const nameBuf = Buffer.from(entry.name, 'utf8');
    const data = Buffer.isBuffer(entry.data) ? entry.data : Buffer.from(entry.data, 'utf8');
    const method = entry.method ?? (deflate ? 8 : 0);
    const payload = method === 8 ? zlib.deflateRawSync(data) : data;
    const crc = crc32(data);
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4);
    local.writeUInt16LE(method, 8);
    local.writeUInt32LE(crc, 14);
    local.writeUInt32LE(payload.length, 18);
    local.writeUInt32LE(data.length, 22);
    local.writeUInt16LE(nameBuf.length, 26);
    chunks.push(local, nameBuf, payload);

    const cd = Buffer.alloc(46);
    cd.writeUInt32LE(0x02014b50, 0);
    cd.writeUInt16LE(20, 4);
    cd.writeUInt16LE(20, 6);
    cd.writeUInt16LE(method, 10);
    cd.writeUInt32LE(crc, 16);
    cd.writeUInt32LE(payload.length, 20);
    cd.writeUInt32LE(data.length, 24);
    cd.writeUInt16LE(nameBuf.length, 28);
    cd.writeUInt32LE(offset, 42);
    central.push(cd, nameBuf);
    offset += local.length + nameBuf.length + payload.length;
  }
  const cdBuf = Buffer.concat(central);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(cdBuf.length, 12);
  eocd.writeUInt32LE(offset, 16);
  return Buffer.concat([...chunks, cdBuf, eocd]);
}

// ---------- 真实形态的样例素材 ----------
const PROJECT_XML = `<?xml version='1.0' encoding='UTF-8' standalone='yes'?>
<PROJECT TITLE="LCD1602 &amp; 8051" DOCNO="D-1" AUTHOR="Tester" REV="B">
 <TIMESTAMP RELEASE="802" MODIFIED="1406890829" FILEVER="805" CREATED="1340290348"/>
 <DESCRIPTION>
  <TEXT>Demo &lt;with&gt; description</TEXT>
  <KEYWORDS>
   <STRING>ADC/DAC</STRING>
   <STRING>RS232 Comms</STRING>
  </KEYWORDS>
 </DESCRIPTION>
 <SCRIPTS>
  <STRING>PWRRAILS.DAT</STRING>
  <STRING>REQUIRES.DAT</STRING>
 </SCRIPTS>
</PROJECT>`;

const FIRMWARE_XML = `<?xml version='1.0' encoding='UTF-8' standalone='yes'?>
<FIRMWARE FAMILY="8051" COMPILER="IAR for 8051 (C)" TYPE="AT89C51">
 <PROJECTS>
  <STRING>AT89C51</STRING>
 </PROJECTS>
</FIRMWARE>`;

const FIRMWARE_PROJECT_XML = `<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<PROJECT IID="1" BUILDPATH="K:/PRODEV/TEMP/80C51" VERSION="805" NAME="AT89C51" CONFIGURATION="Debug">
 <FILES ATTACH="1">
  <FILE ATTACH="1" GROUP="Source Files" NAME="AT89C51/LCD1602.C"/>
  <FILE ATTACH="1" GROUP="Source Files" NAME="AT89C51/lnk51ew.xcl"/>
  <FILE ATTACH="1" GROUP="Firmware Files" NAME="AT89C51/Debug/Debug.ubf" FIRMWARE="1"/>
 </FILES>
 <CONFIGURATION CRC="3f400ae6" TARGET="Debug" COMPILER="IAR for 8051 (C)" NAME="Debug">
  <CONTROLLER FAMILY="8051" TYPE="AT89C51"/>
  <FILE TOOL="LD" NAME="AT89C51/Debug/Debug.ubf">
   <FILE TOOL="CC" NAME="AT89C51/Debug/LCD1602.obj">
    <FILE NAME="AT89C51/LCD1602.C"/>
   </FILE>
  </FILE>
  <OPTION DEFAULT="1" TOOL="CC" NAME="CODE"/>
 </CONFIGURATION>
 <CONFIGURATION CRC="ea47ddc2" TARGET="Release" COMPILER="IAR for 8051 (C)" NAME="Release">
  <CONTROLLER FAMILY="8051" TYPE="AT89C51"/>
  <FILE TOOL="LD" NAME="AT89C51/Release/Debug.ubf"/>
 </CONFIGURATION>
</PROJECT>`;

const BLOCK_8051 = '{PRIMITIVE=DIGITAL}\n{PACKAGE=DIL40}\n{TRACE_DEFAULT=1}\n{MODDLL=MCS8051.DLL}\n{ITFMOD=AT89}\n{ROM=4096}\n{IRAM=256}\n{PROGRAM=C:\\Temp\\abc\\AT89C51\\Debug\\Debug.ubf}\n{CLOCK=12000000}\n{DBG_TRACE=0}\n';
const BLOCK_AVR = '{PACKAGE=DIL20}\n{PRIMITIVE=DIGITAL,ATTINY2313}\n{MODDLL=AVR2.DLL}\n{ITFMOD=AVR}\n{PROGRAM=C:\\Users\\a b\\VSM Studio\\Debug.elf}\n{TRACE_DEFAULT=1}\n{CKSEL=4}\n';
const BLOCK_LCD = '{PRIMITIVE=DIGITAL,LCD}\n{MODDLL=LCDALPHA}\n{NUMCOLS=16}\n{CLOCK=250kHz}\n';
const BLOCK_LOGIC = '{MODFILE=74XX241.MDF}\n{ITFMOD=TTLHC}\n{PACKAGE=DIL20}\n';
const BLOCK_SERVO = '{MODDLL=ROTOR}\n{PRIMITIVE=DIGITAL,HSERVO}\n{ITFMOD=NMOS}\n{RPM=60}\n';
const BLOCK_EXPANDER = '{PACKAGE=DIL28}\n{MODFILE=MCP23016}\n{ITFMOD=PIC}\n{CLOCK=4MHz}\n{TRACE=1}\n';
const BLOCK_TEMPLATE = '{PRIMITIVE=DIGITAL}\n{PACKAGE=DIL40}\n{MODDLL=MCS8051.DLL}\n{ITFMOD=AT89}\n{ROM=4096}\n{CLOCK=12MHz}\n';

/** 模拟真实 DSN：模板块直接出现（无 PROPERTIES 标记），真实元件块前置标记 + 4 字节 + uint32 长度 + 可选前导换行 */
function makeDsn() {
  const parts = [Buffer.from('ISIS SCHEMATIC FILE\x1a\x00\x00', 'latin1')];
  const tpl = Buffer.from(BLOCK_TEMPLATE, 'latin1');
  parts.push(tpl);
  const encode = (s) => {
    const bytes = Buffer.from(s, 'latin1');
    const head = Buffer.alloc(8);
    head.writeUInt32LE(bytes.length, 4);
    return Buffer.concat([Buffer.from('PROPERTIES\x00', 'latin1'), head, bytes]);
  };
  const compId = (name) => Buffer.concat([
    Buffer.from('COMPONENT ID\u0000\u0000\u0000\u0000\u0000', 'latin1'),
    Buffer.from([0xff, name.length]),
    Buffer.from(name, 'latin1'),
  ]);
  const components = [
    ['AT89C51', BLOCK_8051],
    ['ATTINY2313', BLOCK_AVR],
    ['LCD1', BLOCK_LCD],
    ['U2', BLOCK_LOGIC],
    ['SERVO1', BLOCK_SERVO],
    ['U3', BLOCK_EXPANDER],
  ];
  for (const [name, text] of components) {
    parts.push(compId(name), encode(text));
    parts.push(Buffer.from([0, 1, 2, 3, 4, 255, 0, 0]));
  }
  // 一个以大量换行开头的块（真实 pid_controller 样例的形态）
  parts.push(compId('U4'), encode(`\n\n\n\n{PACKAGE=DIL08}\n{ITFMOD=AVR}\n{MODDLL=AVR2.DLL}\n{PROGRAM=demo.hex}\n`));
  return Buffer.concat(parts);
}

function makePdsprj() {
  return buildZip(
    [
      { name: 'PROJECT.XML', data: PROJECT_XML },
      { name: 'FIRMWARE.XML', data: FIRMWARE_XML },
      { name: 'FIRMWARE/AT89C51.XML', data: FIRMWARE_PROJECT_XML },
      { name: 'ROOT.DSN', data: makeDsn(), method: 8 },
      { name: 'ROOT.CDB', data: Buffer.alloc(64, 7) },
      { name: 'SCRIPTS/PWRRAILS.DAT', data: 'x' },
    ],
    { deflate: true }
  );
}

// ---------- zip-reader ----------
test('readZipEntries: 读取 stored + deflate 条目，跳过目录，非 ZIP 报错', () => {
  const zip = buildZip(
    [
      { name: 'dir/', data: '', method: 0 },
      { name: 'a/stored.txt', data: 'hello', method: 0 },
      { name: 'a/deflated.bin', data: Buffer.from([0, 1, 2, 3, 250, 251, 252]), method: 8 },
    ],
    { deflate: true }
  );
  assert.equal(isZipBuffer(zip), true);
  const entries = readZipEntries(zip);
  assert.deepEqual(entries.map((e) => e.name), ['a/stored.txt', 'a/deflated.bin']);
  assert.equal(entries[0].data.toString('utf8'), 'hello');
  assert.equal(entries[0].method, 0);
  assert.deepEqual([...entries[1].data], [0, 1, 2, 3, 250, 251, 252]);
  assert.equal(entries[1].method, 8);
  assert.equal(isZipBuffer(Buffer.from('not zip')), false);
  assert.throws(() => readZipEntries(Buffer.from('PK\x03\x04broken')), /ZIP/);
});

// ---------- XML 解析 ----------
test('parseProjectMetadataXml: 读取真实 PROJECT.XML 元数据并解码实体', () => {
  const meta = parseProjectMetadataXml(PROJECT_XML);
  assert.equal(meta.title, 'LCD1602 & 8051');
  assert.equal(meta.docno, 'D-1');
  assert.equal(meta.author, 'Tester');
  assert.equal(meta.rev, 'B');
  assert.equal(meta.description, 'Demo <with> description');
  assert.deepEqual(meta.keywords, ['ADC/DAC', 'RS232 Comms']);
  assert.deepEqual(meta.scripts, ['PWRRAILS.DAT', 'REQUIRES.DAT']);
  assert.equal(meta.timestamp.RELEASE, '802');
  assert.throws(() => parseProjectMetadataXml('<OTHER/>'), /PROJECT\.XML/);
});

test('parseFirmwareIndexXml / parseFirmwareProjectXml: 读取固件索引与固件工程', () => {
  const idx = parseFirmwareIndexXml(FIRMWARE_XML);
  assert.deepEqual(idx, { family: '8051', compiler: 'IAR for 8051 (C)', type: 'AT89C51', projects: ['AT89C51'] });

  const fp = parseFirmwareProjectXml(FIRMWARE_PROJECT_XML);
  assert.equal(fp.name, 'AT89C51');
  assert.equal(fp.version, '805');
  assert.equal(fp.activeConfiguration, 'Debug');
  assert.equal(fp.compiler, 'IAR for 8051 (C)');
  assert.deepEqual(fp.controller, { family: '8051', type: 'AT89C51' });
  assert.equal(fp.configurations.length, 2);
  assert.equal(fp.configurations[0].output, 'AT89C51/Debug/Debug.ubf');
  assert.equal(fp.configurations[1].name, 'Release');
  assert.deepEqual(fp.files, [
    { name: 'AT89C51/LCD1602.C', group: 'Source Files', firmware: false },
    { name: 'AT89C51/lnk51ew.xcl', group: 'Source Files', firmware: false },
    { name: 'AT89C51/Debug/Debug.ubf', group: 'Firmware Files', firmware: true },
  ]);
});

// ---------- DSN 属性块扫描 ----------
test('scanDsnPropertyBlocks: 只接受 PROPERTIES 标记后的块，忽略器件模板块并兼容前导换行', () => {
  const blocks = scanDsnPropertyBlocks(makeDsn());
  assert.equal(blocks.length, 7);
  assert.equal(blocks[0].properties.MODDLL, 'MCS8051.DLL');
  assert.equal(blocks[0].properties.PROGRAM, 'C:\\Temp\\abc\\AT89C51\\Debug\\Debug.ubf');
  assert.equal(blocks[0].properties.CLOCK, '12000000');
  const last = blocks[blocks.length - 1];
  assert.equal(last.properties.PROGRAM, 'demo.hex');
  // 模板块里的 CLOCK=12MHz 不应出现在任何块中
  assert.equal(blocks.some((b) => b.properties.CLOCK === '12MHz'), false);
});

test('isProgramFileValue / isClockValue: 区分真实值、带引号路径、占位符与属性表定义', () => {
  assert.equal(isProgramFileValue('C:\\Temp\\x\\Debug.ubf'), true);
  assert.equal(isProgramFileValue('"C:\\Users\\a b\\VSM Studio\\Debug.pyz"'), true);
  assert.equal(isProgramFileValue('demo.elf'), true);
  assert.equal(isProgramFileValue('ADC.HEX'), true);
  assert.equal(isProgramFileValue('Debug.obj'), true);
  assert.equal(isProgramFileValue('<PROGRAM>'), false);
  assert.equal(isProgramFileValue('"Program File",FILENAME,FALSE,,Program Files/*.HEX'), false);
  assert.equal(isProgramFileValue(''), false);

  assert.equal(isClockValue('12000000'), true);
  assert.equal(isClockValue('1MHz'), true);
  assert.equal(isClockValue('250kHz'), true);
  assert.equal(isClockValue('"Clock Frequency",FLOAT,PNZ'), false);
});

// ---------- inspect ----------
test('inspectPdsprjFile: 从真实形态 ZIP 提取元数据、固件工程与 MCU，排除外设与模板误判', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'proteus-test-'));
  try {
    const projPath = path.join(tmpDir, 'demo.pdsprj');
    fs.writeFileSync(projPath, makePdsprj());

    const info = inspectPdsprjFile(projPath);
    assert.equal(info.format, 'pdsprj-zip');
    assert.equal(info.project.title, 'LCD1602 & 8051');
    assert.equal(info.firmwareIndex.family, '8051');
    assert.equal(info.firmwareProjects.length, 1);
    assert.equal(info.firmwareProjects[0].name, 'AT89C51');
    // 仅 3 个真实 MCU 块：8051、ATTINY2313、前导换行的 AVR；LCD/74XX241/HSERVO/MCP23016/模板全部排除
    assert.equal(info.mcus.length, 3);
    assert.deepEqual(
      info.mcus.map((m) => [m.family, m.device]),
      [
        ['AT89', null],
        ['AVR', 'ATTINY2313'],
        ['AVR', null],
      ]
    );
    const mcu0 = info.mcus[0];
    assert.equal(mcu0.component, 'AT89C51');
    assert.equal(mcu0.clock, '12000000');
    assert.equal(mcu0.program, 'C:\\Temp\\abc\\AT89C51\\Debug\\Debug.ubf');
    assert.equal(info.mcus[1].component, 'ATTINY2313');
    assert.equal(info.mcus[1].device, 'ATTINY2313');
    assert.equal(info.mcus[1].program, 'C:\\Users\\a b\\VSM Studio\\Debug.elf');
    assert.equal(info.mcus[2].component, 'U4');
    assert.equal(info.clock, '12000000');
    assert.equal(info.programFile, 'C:\\Temp\\abc\\AT89C51\\Debug\\Debug.ubf');
    assert.deepEqual(info.warnings, []);

    // 非 ZIP 输入必须明确报错，而不是静默返回空结果
    const fakeXml = path.join(tmpDir, 'fake.pdsprj');
    fs.writeFileSync(fakeXml, '<PROJECT><COMPONENT/></PROJECT>', 'utf8');
    assert.throws(() => inspectPdsprjFile(fakeXml), /ZIP/);

    // 损坏的 ZIP 头部也报错
    const broken = path.join(tmpDir, 'broken.pdsprj');
    fs.writeFileSync(broken, Buffer.concat([Buffer.from('PK\x03\x04', 'latin1'), Buffer.alloc(40, 1)]));
    assert.throws(() => inspectPdsprjFile(broken), /ZIP/);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

// ---------- CLI ----------
test('CLI inspect --json / 文本输出可用', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'proteus-cli-'));
  try {
    const projPath = path.join(tmpDir, 'demo.pdsprj');
    fs.writeFileSync(projPath, makePdsprj());
    const jsonOut = execFileSync(process.execPath, [CLI_PATH, 'inspect', projPath, '--json'], { encoding: 'utf8', windowsHide: true });
    const parsed = JSON.parse(jsonOut);
    assert.equal(parsed.clock, '12000000');
    assert.equal(parsed.mcus.length, 3);

    const textOut = execFileSync(process.execPath, [CLI_PATH, 'inspect', projPath], { encoding: 'utf8', windowsHide: true });
    assert.match(textOut, /时钟: 12000000/);
    assert.match(textOut, /固件工程: AT89C51/);
    assert.match(textOut, /AT89C51 family=AT89/);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('CLI bind: 对 ZIP 工程 / 非 XML 文件拒绝写入且不改动原文件', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'proteus-bind-'));
  try {
    const zipPath = path.join(tmpDir, 'real.pdsprj');
    const original = makePdsprj();
    fs.writeFileSync(zipPath, original);
    const r1 = spawnSync(process.execPath, [CLI_PATH, 'bind', '--project', zipPath, '--hex', 'D:\\fw\\new.hex'], { encoding: 'utf8', windowsHide: true });
    assert.equal(r1.status, 1);
    assert.match(r1.stderr, /拒绝改写/);
    assert.equal(Buffer.compare(fs.readFileSync(zipPath), original), 0);
    assert.equal(fs.existsSync(`${zipPath}.bak`), false);

    const binPath = path.join(tmpDir, 'random.bin');
    fs.writeFileSync(binPath, Buffer.from([0x00, 0x01, 0x02, 0x03]));
    const r2 = spawnSync(process.execPath, [CLI_PATH, 'bind', '--project', binPath, '--hex', 'new.hex'], { encoding: 'utf8', windowsHide: true });
    assert.equal(r2.status, 1);
    assert.match(r2.stderr, /拒绝改写/);
    assert.deepEqual([...fs.readFileSync(binPath)], [0, 1, 2, 3]);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('CLI bind: 单文件 XML 仍可用（dry-run 不落盘；写入前生成 .bak 备份）', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'proteus-xml-'));
  try {
    const xmlPath = path.join(tmpDir, 'legacy.xml');
    const xml = `<PROJECT NAME="Blink"><COMPONENT REF="U1" NAME="AT89C51"><PROPERTY NAME="PROGRAM" VALUE="old.hex"/></COMPONENT></PROJECT>`;
    fs.writeFileSync(xmlPath, xml, 'utf8');

    const dry = execFileSync(process.execPath, [CLI_PATH, 'bind', '--project', xmlPath, '--hex', 'D:\\fw\\new.hex', '--dry-run', '--json'], { encoding: 'utf8', windowsHide: true });
    const dryJson = JSON.parse(dry);
    assert.equal(dryJson.ok, true);
    assert.equal(dryJson.dryRun, true);
    assert.equal(fs.readFileSync(xmlPath, 'utf8'), xml);

    const real = execFileSync(process.execPath, [CLI_PATH, 'bind', '--project', xmlPath, '--hex', 'D:\\fw\\new.hex', '--json'], { encoding: 'utf8', windowsHide: true });
    const realJson = JSON.parse(real);
    assert.equal(realJson.backupPath, `${xmlPath}.bak`);
    assert.equal(fs.readFileSync(`${xmlPath}.bak`, 'utf8'), xml);
    assert.equal(bindHexToProjectXml(xml, 'D:\\fw\\new.hex').includes('D:\\fw\\new.hex'), true);
    assert.throws(() => bindHexToProjectXml(xml, 'D:\\fw\\app.bin'), /\.hex/);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('bindHexToProjectXml: 路径含 $ 不被当替换模式；属性顺序颠倒也更新；注入路径同样安全', () => {
  const xml = `<PROJECT><COMPONENT REF="U1"><PROPERTY NAME="PROGRAM" VALUE="old.hex"/></COMPONENT></PROJECT>`;
  const out = bindHexToProjectXml(xml, 'D:\\$1\\$&\\app.hex');
  assert.match(out, /VALUE="D:\\\$1\\\$&amp;\\app\.hex"/);
  assert.equal((out.match(/<PROPERTY/g) || []).length, 1);

  const reversed = `<PROJECT><COMPONENT><PROPERTY VALUE="old.hex" NAME="PROGRAM" /></COMPONENT></PROJECT>`;
  const out2 = bindHexToProjectXml(reversed, 'D:\\fw\\new.hex');
  assert.match(out2, /VALUE="D:\\fw\\new\.hex"/);
  assert.equal((out2.match(/<PROPERTY/g) || []).length, 1);

  const inject = bindHexToProjectXml('<PROJECT><COMPONENT REF="U1"></COMPONENT></PROJECT>', 'D:\\$&\\x.hex');
  assert.match(inject, /<PROPERTY NAME="PROGRAM" VALUE="D:\\\$&amp;\\x\.hex"\/>/);
});

test('XML 解析健壮性：非法数字实体不抛错，属性值含 > 不截断', () => {
  const meta = parseProjectMetadataXml('<PROJECT TITLE="A > B" AUTHOR="Bob" DOCNO="&#x110000;"/>');
  assert.equal(meta.title, 'A > B');
  assert.equal(meta.author, 'Bob');
  assert.equal(meta.docno, '&#x110000;');
});

test('readZipEntries: CRC 校验失败与解压超限声明都会报错', () => {
  const zip = buildZip([{ name: 'a.txt', data: 'hello', method: 0 }]);
  const badCrc = Buffer.from(zip);
  badCrc[30 + 5] ^= 0xff;
  assert.throws(() => readZipEntries(badCrc), /CRC/);

  const huge = Buffer.from(zip);
  const centralOffset = 30 + 5 + 5;
  huge.writeUInt32LE(0x20000000, centralOffset + 24);
  assert.throws(() => readZipEntries(huge), /过大/);
});

test('inspectPdsprjFile: 可选 XML 损坏时降级为 warning，DSN 结果仍返回', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'proteus-broken-'));
  try {
    const p = path.join(tmpDir, 'brokenxml.pdsprj');
    fs.writeFileSync(p, buildZip([{ name: 'PROJECT.XML', data: '<BROKEN' }, { name: 'ROOT.DSN', data: makeDsn() }]));
    const info = inspectPdsprjFile(p);
    assert.equal(info.project, null);
    assert.equal(info.mcus.length, 3);
    assert.ok(info.warnings.some((w) => w.includes('PROJECT.XML 解析失败')));
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

// ---------- 本机真实样例（未安装 Proteus 时跳过） ----------
const SAMPLES_DIR = process.env.PROTEUS_SAMPLES_DIR || 'E:\\qrs\\software\\Proteus 8 Professional\\DATA\\SAMPLES';
const REAL_SAMPLE = path.join(SAMPLES_DIR, 'VSM for 8051', '8051 with LCD1602 LCD controller', 'LCD1602.pdsprj');

test('真实 Proteus 样例 LCD1602.pdsprj：读出时钟 12000000、固件路径与固件工程', (t) => {
  if (!fs.existsSync(REAL_SAMPLE)) {
    t.skip(`本机无样例: ${REAL_SAMPLE}`);
    return;
  }
  const info = inspectPdsprjFile(REAL_SAMPLE);
  assert.equal(info.format, 'pdsprj-zip');
  assert.equal(info.firmwareIndex.family, '8051');
  assert.equal(info.firmwareProjects[0].name, 'AT89C51');
  assert.equal(info.mcus.length, 1);
  assert.equal(info.mcus[0].component, 'AT89C51');
  assert.equal(info.mcus[0].family, 'AT89');
  assert.equal(info.mcus[0].clock, '12000000');
  assert.match(info.mcus[0].program, /Debug\.ubf$/);
  assert.equal(info.clock, '12000000');
  assert.match(info.programFile, /Debug\.ubf$/);
});
