import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const DRIVER_SCRIPT = fileURLToPath(new URL('../driver/proteus_driver.py', import.meta.url));

/** Find a usable Python 3 interpreter: PROTEUS_PYTHON wins, then usual names. */
export function resolvePython() {
  const candidates = [];
  if (process.env.PROTEUS_PYTHON) candidates.push([process.env.PROTEUS_PYTHON]);
  candidates.push(['python'], ['python3'], ['py', '-3']);
  for (const cmd of candidates) {
    const probe = spawnSync(cmd[0], [...cmd.slice(1), '-c', 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'], {
      encoding: 'utf8', windowsHide: true, timeout: 8000,
    });
    if (probe.status === 0) return cmd;
  }
  return null;
}

export function lastJsonLine(stdout) {
  const lines = String(stdout || '').trim().split(/\r?\n/).filter(Boolean);
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const line = lines[i].trim();
    if (!line.startsWith('{')) continue;
    try { return JSON.parse(line); } catch { /* keep looking upwards */ }
  }
  return null;
}

/**
 * Run a project copy in an isolated hidden Proteus instance (own desktop,
 * own PID), optionally running the simulation for `seconds` of wall time,
 * reading the Simulation Log, exporting the native SDF netlist and capturing
 * a UI screenshot. Never touches the user's desktop focus, mouse or keyboard,
 * and never opens the original project in place.
 */
export function autoRun({ project, seconds = 0, netlist, log = false, screenshot, firmware, mcu, workdir, exe, python } = {}) {
  const py = python ? [python] : resolvePython();
  if (!py) {
    throw new Error('未找到 Python 3.10+；请安装或在环境变量 PROTEUS_PYTHON 中指定解释器路径');
  }
  const args = [...py.slice(1), DRIVER_SCRIPT, 'auto', project, '--seconds', String(seconds)];
  if (netlist) args.push('--netlist', netlist);
  if (log) args.push('--log');
  if (screenshot) args.push('--screenshot', screenshot);
  if (firmware) args.push('--firmware', firmware);
  if (mcu) args.push('--mcu', mcu);
  if (workdir) args.push('--workdir', workdir);
  if (exe) args.push('--exe', exe);
  const r = spawnSync(py[0], args, {
    encoding: 'utf8',
    windowsHide: true,
    timeout: Math.max(120, Number(seconds || 0) + 120) * 1000,
  });
  const parsed = lastJsonLine(r.stdout);
  if (r.error) throw new Error(`启动自动化驱动失败: ${r.error.message}`);
  if (r.status !== 0 || !parsed || parsed.ok !== true) {
    const detail = parsed?.error || parsed?.errors?.join('; ') || String(r.stderr || '').trim() || `exit ${r.status}`;
    throw new Error(detail);
  }
  return parsed;
}
