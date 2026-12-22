# proteus-bridge

驱动本机 **Proteus 8 Professional 8.11（Build 30052）** 做离线检查与仿真自动化的零依赖工具：**CLI + MCP 双入口**。

- 不移动鼠标、不注入键盘、不切换焦点；仿真在**独立隐藏桌面**的私有 `PDS.EXE` 进程里跑，只操作工程副本。
- 需要：Node 22+、Python 3.10+（仅标准库）、Proteus 8.11（默认路径 `E:\qrs\software\Proteus 8 Professional\BIN\PDS.EXE`，可用 `PROTEUS_EXE` 或 `--exe` 覆盖）。

## CLI

```powershell
# 离线读工程（不启动 Proteus）：元数据 / 固件工程 / MCU / 时钟 / 固件路径
node src/cli.mjs inspect <file.pdsprj> [--json]

# 闭环：隔离实例打开副本 → (可选 ADI 绑固件) → 跑仿真 N 秒 → 读 Simulation Log / 导 SDF 网表 / 截图 → 停止 → 退出
node src/cli.mjs auto <file.pdsprj> --seconds 3 --log --netlist out.sdf --screenshot out.png [--json]
node src/cli.mjs auto <file.pdsprj> --seconds 0 --netlist out.sdf     # 只开工程 + 导网表
node src/cli.mjs auto <file.pdsprj> --firmware app.hex --mcu U1 --seconds 2 --log --netlist out.sdf   # 绑固件并仿真

# 以 stdio 启动 MCP 服务器（等价于 node src/mcp.mjs）
node src/cli.mjs mcp

# 实验性：仅支持单文件 XML 工程文本，真实 .pdsprj(ZIP) 一律拒绝
node src/cli.mjs bind --project legacy.xml --hex app.hex [--dry-run]
```

`auto` 参数：

| 参数 | 说明 |
|---|---|
| `--seconds N` | 仿真运行的**墙钟**秒数；`0` = 不启动仿真 |
| `--log` | 读取原生 Simulation Log 文本（需 `seconds > 0`） |
| `--netlist out.sdf` | 导出原生 SDF 网表到 `out.sdf`（返回器件数/网络数/字节数） |
| `--screenshot out.png` | 主窗口 PNG（隔离桌面下仅界面框架，原理图画布通常空白） |
| `--firmware app.hex` | 经 `Tool/ASCII Data Import Tool` 把固件写入副本中 `<mcu>.PROGRAM`（支持 hex/ubf/omf/elf/cof/bin/cdb），`--netlist` 时会回读网表校验 |
| `--mcu U1` | 配合 `--firmware` 的 MCU 位号（默认 `U1`） |
| `--workdir dir` | 工程副本目录（默认系统临时目录新建） |
| `--exe PDS.EXE` | 覆盖 Proteus 路径；环境变量 `PROTEUS_PYTHON` 可指定 Python |

退出码：`0` 成功；`1` 失败（stderr 为 `{"error": "..."}` 或 stdout 结果里 `ok:false` + `errors[]`）。

## MCP 服务器

```json
{
  "mcpServers": {
    "proteus-bridge": {
      "command": "node",
      "args": ["D:/program/proteus-bridge/src/mcp.mjs"],
      "env": { "PROTEUS_PYTHON": "D:/Python312/python.exe" }
    }
  }
}
```

协议：stdio 换行分隔 JSON-RPC 2.0（支持 `initialize` / `tools/list` / `tools/call` / `ping`；协议版本 2025-06-18 / 2025-03-26 / 2024-11-05）。

工具：

| 工具 | 作用 |
|---|---|
| `proteus_inspect { project }` | 离线摘要：标题/作者、固件工程（源文件/产物）、MCU（元件名/器件/时钟/固件路径）、warning |
| `proteus_run { project, seconds?, firmware?, mcu?, log?, netlist?, screenshot?, workdir?, exe? }` | 完整闭环：返回 `menus`（原生命令 id）、`firmware{ref,property,path,applied,in_netlist}`、`simulation`（是否启动/停止/墙钟时长）、`log.lines[]`、`netlist{parts,nets,bytes}`、`screenshot`、`errors[]`、`exit_code` |

闭环用法示例：`proteus_inspect` 看工程 → `proteus_run(seconds=3, log=true, netlist="out.sdf")` 拿仿真日志与网表 → 按结果改电路/固件 → 再 `proteus_inspect` / `proteus_run` 验证。

## 实现要点（Proteus 8.11 Build 30052 实测）

- 在独立工作线程：`CreateDesktopW` + `SetThreadDesktop` → `CreateProcessW`（`lpDesktop=新桌面`、`wShowWindow=0`）启动 `PDS.EXE <工程副本>`；用户桌面、焦点、键鼠完全不受影响。
- 原生菜单经 `GetMenu` 枚举（139 项），`PostMessage(hwnd, WM_COMMAND, id, 0)` 触发：
  `Debug/Run Simulation`=560、`Stop VSM Debugging`=566、`Pause`=565、`Tool/Netlist Compiler`=59、`File/Exit Application`=315、`Debug/1. Simulation Log`=624。
- Simulation Log 是 `Simulation Log` 子窗内的 `SysListView32`；用 `LVM_GETITEMCOUNT` + 远程缓冲的 `LVM_GETITEMTEXTW` 读取行（PDS.EXE 为 32 位，`LVITEMW` 布局 `mask,iItem,iSubItem,iState,iStateMask,pszText,cchTextMax,iImage,lParam,iIndent`）。
- Netlist Compiler 对话框按控件 id 驱动：512/1025/1537/2049/2560/1，结果窗 Save As=144，保存框 Edit=1148/OK=1；Proteus 会给文件名自动加 `.TXT`，导出后改名并校验首行 `ISIS SCHEMATIC DESCRIPTION FORMAT`。
- 退出时若 20 s 未退出：关闭可见对话框 → `WM_CLOSE` → 最后才 `TerminateProcess` 并记 warning。

## 已知限制

- 只验证了 Proteus 8.11 Build 30052 + 自带 `LCD1602.pdsprj` 等样例；其它版本菜单/控件 id 可能不同。
- 仿真按**墙钟**跑；暂停/单步/定时断点在 8.11 的语义未做验证。
- 隔离桌面下截图抓不到原理图画布（窗口框架/工具栏可以）。
- 真实 `.pdsprj`（ZIP，内含二进制 `ROOT.DSN`）仍只读；`bind` 只对实验性单文件 XML 生效。
- 仿真日志只包含 Proteus 写到日志窗的行（模型版本、加载固件/网表等），不含 MCU 变量或 LCD 画面。

## 测试

```powershell
npm test   # 27 个用例：ZIP/XML/DSN 解析、CLI 防呆、驱动参数、MCP 协议；不启动 Proteus
```
