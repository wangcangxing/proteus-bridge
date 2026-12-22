import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { resolvePython, lastJsonLine } from '../src/driver.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const CLI_PATH = path.resolve(__dirname, '..', 'src', 'cli.mjs');
const DRIVER_PATH = path.resolve(__dirname, '..', 'driver', 'proteus_driver.py');

test('lastJsonLine 从混合输出里取最后一个 JSON 对象', () => {
  const out = 'warning: xxx\n{"ok":false,"error":"a"}\n{"ok":true,"n":1}\n';
  assert.deepEqual(lastJsonLine(out), { ok: true, n: 1 });
  assert.equal(lastJsonLine('no json here'), null);
});

test('resolvePython 能找到 Python 3.10+ 或明确返回 null', (t) => {
  const py = resolvePython();
  if (!py) return t.skip('环境中没有 Python 3.10+');
  assert.ok(Array.isArray(py) && py.length >= 1);
  const r = spawnSync(py[0], [...py.slice(1), '--version'], { encoding: 'utf8', windowsHide: true });
  assert.equal(r.status, 0);
});

test('driver --help 可用且列出 auto 子命令', (t) => {
  const py = resolvePython();
  if (!py) return t.skip('环境中没有 Python 3.10+');
  const r = spawnSync(py[0], [...py.slice(1), DRIVER_PATH, '--help'], { encoding: 'utf8', windowsHide: true });
  assert.equal(r.status, 0, r.stderr);
  assert.match(r.stdout, /auto/);
});

test('CLI auto 拒绝非 ZIP 工程且不启动 Proteus', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-driver-'));
  const fake = path.join(dir, 'fake.pdsprj');
  fs.writeFileSync(fake, '<xml>not a zip</xml>');
  const r = spawnSync(process.execPath, [CLI_PATH, 'auto', fake, '--json'], { encoding: 'utf8', windowsHide: true });
  assert.equal(r.status, 1);
  const err = JSON.parse(r.stderr.trim().split(/\r?\n/).pop());
  assert.match(err.error, /不是有效的 \.pdsprj/);
});

test('CLI auto --firmware 缺文件/坏扩展名在启动 Proteus 前就报错', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-driver-'));
  const fake = path.join(dir, 'fake.pdsprj');
  fs.writeFileSync(fake, Buffer.concat([Buffer.from([0x50, 0x4b, 0x03, 0x04]), Buffer.alloc(30)]));
  const missing = spawnSync(process.execPath, [CLI_PATH, 'auto', fake, '--firmware', path.join(dir, 'nope.hex')], { encoding: 'utf8', windowsHide: true });
  assert.equal(missing.status, 1);
  assert.match(JSON.parse(missing.stderr.trim().split(/\r?\n/).pop()).error, /固件文件不存在/);
  const bad = path.join(dir, 'fw.txt');
  fs.writeFileSync(bad, 'x');
  const badExt = spawnSync(process.execPath, [CLI_PATH, 'auto', fake, '--firmware', bad], { encoding: 'utf8', windowsHide: true });
  assert.equal(badExt.status, 1);
  assert.match(JSON.parse(badExt.stderr.trim().split(/\r?\n/).pop()).error, /不支持的固件扩展名/);
});

test('driver 层拒绝非 ZIP 工程（早于任何 Proteus 调用）', (t) => {
  const py = resolvePython();
  if (!py) return t.skip('环境中没有 Python 3.10+');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pb-driver-'));
  const fake = path.join(dir, 'fake.pdsprj');
  fs.writeFileSync(fake, 'not a zip');
  const r = spawnSync(py[0], [...py.slice(1), DRIVER_PATH, 'auto', fake, '--seconds', '0'], { encoding: 'utf8', windowsHide: true });
  assert.equal(r.status, 1);
  const parsed = lastJsonLine(r.stdout);
  assert.ok(parsed && parsed.ok === false);
  assert.match(parsed.error, /not a \.pdsprj project/);
});
