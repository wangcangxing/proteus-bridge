import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { handleMessage, summarizeInspect } from '../src/mcp.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const MCP_PATH = path.resolve(__dirname, '..', 'src', 'mcp.mjs');
const SAMPLE = process.env.PROTEUS_SAMPLES_DIR
  ? path.join(process.env.PROTEUS_SAMPLES_DIR, 'VSM for 8051', '8051 with LCD1602 LCD controller', 'LCD1602.pdsprj')
  : 'E:\\qrs\\software\\Proteus 8 Professional\\DATA\\SAMPLES\\VSM for 8051\\8051 with LCD1602 LCD controller\\LCD1602.pdsprj';

test('MCP initialize 返回协议版本与 serverInfo', async () => {
  const res = await handleMessage({ jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 't', version: '0' } } });
  assert.equal(res.id, 1);
  assert.equal(res.result.protocolVersion, '2025-06-18');
  assert.equal(res.result.serverInfo.name, 'proteus-bridge');
  assert.ok(res.result.capabilities.tools);
  assert.equal(await handleMessage({ jsonrpc: '2.0', method: 'notifications/initialized' }), null);
});

test('MCP tools/list 提供 proteus_inspect 与 proteus_run', async () => {
  const res = await handleMessage({ jsonrpc: '2.0', id: 2, method: 'tools/list' });
  const names = res.result.tools.map((t) => t.name).sort();
  assert.deepEqual(names, ['proteus_inspect', 'proteus_run']);
  for (const tool of res.result.tools) {
    assert.equal(tool.inputSchema.type, 'object');
    assert.ok(tool.inputSchema.required.includes('project'));
    assert.ok(tool.description.length > 10);
  }
  const run = res.result.tools.find((t) => t.name === 'proteus_run');
  assert.ok(run.inputSchema.properties.firmware);
  assert.ok(run.inputSchema.properties.mcu);
});

test('MCP tools/call proteus_inspect 读取真实样例', async (t) => {
  if (!fs.existsSync(SAMPLE)) return t.skip('本机没有 Proteus 样例');
  const res = await handleMessage({ jsonrpc: '2.0', id: 3, method: 'tools/call', params: { name: 'proteus_inspect', arguments: { project: SAMPLE } } });
  assert.equal(res.result.isError, false);
  const payload = JSON.parse(res.result.content[0].text);
  assert.equal(payload.ok, true);
  assert.ok(payload.bytes > 1000);
  assert.ok(payload.mcus.length >= 1);
  assert.equal(payload.mcus[0].component, 'AT89C51');
  assert.equal(payload.mcus[0].clock, '12000000');
  assert.ok(!('properties' in payload.mcus[0]), 'trimmed summary should not carry full property bag');
});

test('MCP tools/call 未知工具/缺参数返回 isError', async () => {
  const r1 = await handleMessage({ jsonrpc: '2.0', id: 4, method: 'tools/call', params: { name: 'nope', arguments: {} } });
  assert.equal(r1.result.isError, true);
  const r2 = await handleMessage({ jsonrpc: '2.0', id: 5, method: 'tools/call', params: { name: 'proteus_run', arguments: {} } });
  assert.equal(r2.result.isError, true);
  assert.match(r2.result.content[0].text, /project/);
});

test('MCP 未知方法与坏 JSON 的 JSON-RPC 错误', async () => {
  const r = await handleMessage({ jsonrpc: '2.0', id: 9, method: 'nope/nope' });
  assert.equal(r.error.code, -32601);
  const bad = await handleMessage({ id: 10, method: 'ping' });
  assert.equal(bad.error.code, -32600);
});

test('MCP stdio 子进程握手与 tools/list', () => {
  const lines = [
    JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: '2024-11-05', capabilities: {}, clientInfo: { name: 't', version: '0' } } }),
    JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }),
    JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/list' }),
  ].join('\n') + '\n';
  const r = spawnSync(process.execPath, [MCP_PATH], { input: lines, encoding: 'utf8', timeout: 15000, windowsHide: true });
  assert.equal(r.status, 0, r.stderr);
  const msgs = r.stdout.trim().split(/\r?\n/).filter(Boolean).map((l) => JSON.parse(l));
  assert.equal(msgs.length, 2);
  assert.equal(msgs[0].id, 1);
  assert.equal(msgs[0].result.protocolVersion, '2024-11-05');
  assert.equal(msgs[1].id, 2);
  assert.equal(msgs[1].result.tools.length, 2);
});

test('summarizeInspect 裁剪属性大字段', () => {
  const s = summarizeInspect({
    filePath: 'x.pdsprj', format: 'pdsprj-zip', bytes: 10, entries: 3,
    project: { title: 'T', author: null, rev: null, description: 'D', keywords: [] },
    firmwareIndex: null, firmwareProjects: [], clock: null, programFile: null,
    mcus: [{ component: 'U1', device: 'X', family: 'F', modDll: 'D', clock: null, clockKey: null, program: null, offset: 5, properties: { BIG: 'x'.repeat(999) } }],
    warnings: [],
  });
  assert.equal(s.mcus[0].component, 'U1');
  assert.equal(JSON.stringify(s).includes('BIG'), false);
});
