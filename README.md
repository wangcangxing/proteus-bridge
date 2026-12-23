# proteus-bridge

> 当前版本 **v0.7.0**（[Releases](https://github.com/wangcangxing/proteus-bridge/releases/tag/v0.7.0)）。零第三方依赖，下载 `proteus-bridge-0.7.0.zip` 解压后直接按下方命令运行即可。

驱动本机 **Proteus 8 Professional 8.11（Build 30052）** 做离线检查、原理图生成与仿真自动化的零依赖工具：**CLI + MCP 双入口**。

- 不移动鼠标、不注入键盘、不切换焦点；仿真/校验在**独立隐藏桌面**的私有 `PDS.EXE` 进程里跑，只操作工程副本。
- 自动摆放 + 自动连线走**离线文件编译**（设计 JSON → 布局/布线 → 字节级写 `.pdsprj`），不启动 Proteus；只有最终 `verify` 才开 Proteus 导出网表比对。
- 需要：Node 22+、Python 3.10+（仅标准库）、Proteus 8.11（默认路径 `E:\qrs\software\Proteus 8 Professional\BIN\PDS.EXE`，可用 `PROTEUS_EXE` 或 `--exe` 覆盖）。

## CLI

```powershell
# 离线读工程（不启动 Proteus）：元数据 / 固件工程 / MCU / 时钟 / 固件路径
node src/cli.mjs inspect <file.pdsprj> [--json]

# 闭环：隔离实例打开副本 → (可选 ADI 绑固件) → 跑仿真 N 秒 → 读 Simulation Log / 导 SDF 网表 / 截图 → 停止 → 退出
node src/cli.mjs auto <file.pdsprj> --seconds 3 --log --netlist out.sdf --screenshot out.png [--json]
node src/cli.mjs auto <file.pdsprj> --seconds 0 --netlist out.sdf     # 只开工程 + 导网表
node src/cli.mjs auto <file.pdsprj> --firmware app.hex --mcu U1 --seconds 2 --log --netlist out.sdf   # 绑固件并仿真

# 自动摆放 + 自动连线：设计 JSON → 真实 .pdsprj（离线），再用真实 Proteus 校验连通性
node src/cli.mjs build design.json -o out.pdsprj [--template in.pdsprj] [--no-label-fallback] [--title T] [--json]
node src/cli.mjs verify out.pdsprj --design design.json [--json]

# 逆向读取已有工程：.pdsprj → 设计 JSON（离线；读不出来时显式返回 fallback=image）
node src/cli.mjs export-design in.pdsprj [-o design.json] [--via-proteus] [--json]

# 写设计前辅助（读本机器件库，不启动 Proteus）
node src/cli.mjs library search 80C51 [--limit 20]
node src/cli.mjs library pins BUTTON [--library ACTIVE]
node src/cli.mjs design validate design.json [--json]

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

退出码：`0` 成功；`1` 失败（stderr 为 `{"error": "..."}` 或 stdout 结果里 `ok:false` + `errors[]`；`verify` 不通过时 stdout 仍是完整报告且退出码为 1）。

## 自动摆放与自动连线（原理图编译）

写一个电路设计 JSON（`schema: "proteus811.design.v1"`），只声明“有哪些器件、怎么连”，**不要写坐标**：

```json
{
  "schema": "proteus811.design.v1",
  "title": "RC low-pass",
  "units": "grid",
  "parts": [
    {"ref": "R1", "device": "RES", "value": "2.2k", "library": "DEVICE"},
    {"ref": "C1", "device": "CAP", "value": "100n", "library": "DEVICE"}
  ],
  "nets": [
    {"name": "OUT", "pins": ["R1.2", "C1.1"], "style": "wire"},
    {"name": "RET", "pins": ["C1.2", "R1.1"], "style": "label"}
  ]
}
```

- **摆放**：布局器从安装库测量符号真实外框（线/矩形/圆/贝塞尔 + 引脚根部与端点），按连通性与引脚朝向布局，不重叠压字；`at` 仅在位置本身是需求时才写（如固定 MCU）。
- **连线**：A* 在 0.1" 栅格搜索，代价 `步数 × 8192 + 拐弯数`（先最短、再最直），引脚出线方向为硬约束。`style`：`auto`（默认）/ `wire`（必须真导线，画不出即失败）/ `trunk`（干线+分支）/ `label`（同名网络标签合并）/ `none`（只声明连接）。
- `terminals` 支持 `power` / `ground` / `label` / `input` / `output` / `bidir`，例如把 `U1.VCC` 接到 `VCC` 电源端子。
- 设计里的引脚名可写符号全名（`P0.0/AD0`、`P3.2/$INT0$`）或保守别名（`P2.0`、`INT0`）；动笔前用 `library pins` 查真实引脚名。
- `build` 输出逐网络报告：每条网络用了 `wire`/`trunk`/`label`/`none` 哪种策略、长度、拐弯数、原因；`verify` 用真实 Proteus 导出 SDF 网表，与设计的逻辑网表（引脚名经安装库解析）按**连通性**比对，报出缺器件、缺引脚、开路（拆到多个网络）与短路/并网（多出其他网络的引脚）。
- 器件查找：同名器件存在于多个目录库时用 part 的 `library` 字段指定（如 `RES` 在 `DEVICE` 与 `DEVIEEE` 都有，必须写 `"library": "DEVICE"`）。

> ⚠️ **保留网络名坑**：`GND` / `VCC` / `VDD` / `VSS` / `VEE` 不要用作普通 `label`/`wire` 网络名。实测 Proteus 8.11 的 Netlist Compiler 遇到名为 `GND`/`VCC` 的标签网络时会导出损坏文件（SDF 头缺失）。要接地/接电源请用 `terminals` 的 `power`/`ground`，或把网络改名为 `RET` / `N_GND`。`build` 会对这类网络给出 warning，`verify` 报错时会附带提示。

## 逆向读取工程（export-design）

- **离线直接读工程**（默认，不启动 Proteus）：把可解码的 `.pdsprj` 转回 `proteus811.design.v1` 设计 JSON：`parts`（器件/位号/值）、`nets`（标签网络保留原名 + `style:"label"`，纯导线网络用 `N1..` 合成名 + `style:"auto"`）、`terminals`（电源/地/端口/线标端子）；未连接引脚只计入 `stats.unconnected_pins`。返回 `source:"project"`、`design`、`stats`、`layout`（原始坐标/旋转/镜像，仅供参考，不参与重排）与 `warnings`；`-o` 才写设计 JSON，不修改原工程。
- **多段器件与扩展实体**：支持 Proteus 多段器件（如 `U25:A` / `U25:B` / `U25:C` / `U25:D` 共享属性记录、段号 0..255、位号 `:A` 后缀），以及部分器件携带的不透明实体扩展块（`U19/U5/U4` 的 31/9/256 字节 blob，重建时原样保留）；线标落在单引脚导线上的情况会折叠为同名网络/标签端子。标准图形模板、中文注释框、探针等非电气 annotation 会被识别并跳过（不影响电气连接，重建时不保留）。
- **可重建性细节**：
  - 同名多库器件自动补 `library`：优先与源工程内嵌器件定义**逐字节一致**的库（如用户工程里的 `DIODE` 匹配 `DISPLAY`，而不是无模型参数的通用 `DEVICE` 版本），找不到匹配再回退 `DEVICE` 等规范库。
  - 保留电源名（`GND` / `VCC` / `VDD` / `VSS` / `VEE`，含 `VCC/VDD` 合并轨）的线标网络会转换成逐引脚的 `power` / `ground` 端子，而不是输出为 label 网络——避免 Proteus Netlist Compiler 遇到保留名标签时写出损坏文件。
  - 导入模拟原语的属性文本若包含嵌套模型参数块（`{` 行），按原生“隐藏属性 + 独立属性体”布局写回实例，避免 Proteus 打开时报 `Device '' used but not in library`。
- **`--via-proteus`（真实 Proteus SDF 后备）**：仅当离线解码失败（`code:"PROJECT_UNREADABLE"` / `fallback:"image"`）且显式传 `--via-proteus` 时，才会在隔离隐藏桌面的 Proteus 中打开工程副本（`seconds:0` 不跑仿真），导出原生 SDF 网表并转成**仅连通性** design JSON：`source:"sdf-netlist"`、`layout:null`；器件只保留 `ref/device/value`（无 `library`，多库歧义需补）、`#` 开头的导线网络用 `style:"auto"`、命名网络用 `style:"label"`、保留电源名转 `power`/`ground` 端子、单引脚网络跳过并计数；`warnings` 会提示 SDF 来源与局限。若 SDF 后备也失败，仍返回 `fallback:"image"` 与同一 `fallbackHint`（另带 `sdfError`）。
- **读不出来时显式转向图片理解**：未开 `--via-proteus` 且解码失败时退出码 1，错误 JSON 为 `{ ok:false, code:"PROJECT_UNREADABLE", fallback:"image", fallbackHint:"...请转向图片理解：在 Proteus 中打开工程并截取原理图，把截图粘贴/拖入聊天..." }`；文件不存在则是 `PROJECT_NOT_FOUND`（不指向图片）。
- **实测覆盖**：
  - 可逆工程：RC 2 器件/2 网络；keypad 21 器件/17 网络/5 端子。
  - 复杂真实工程（蓝桥杯单片机仿真原理图，含 `U25:A..D` 74HC02 ×4、`U19` DS1302 扩展记录等）：离线反解 41 器件 / 56 网络 / 88 端子 / 163 引脚；`design validate` 通过；重新 `build` 成功（41 器件/56 网络，无保留名 warning）；再用真实 Proteus `verify` 通过（**41/41 器件、58/58 网络组、207/207 引脚**，0 失败）。
  - 仍不支持离线反解的图页（如 Proteus 自带 `LCD1602.pdsprj`：`Overlapping recognized object records`）：可走 `--via-proteus` 得到 10 器件/15 网络/11 端子/42 引脚，或走图片理解。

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
| `proteus_library { action: "search"\|"pins", query?, device?, library?, limit? }` | 查本机 Proteus 器件库：搜索器件名/库名，或读真实引脚名 |
| `proteus_design_validate { design }` | 离线校验设计 JSON（未知位号、孤立引脚、一脚多网等） |
| `proteus_build { design, out?, template?, title?, label_fallback?, exe? }` | 设计 JSON → `.pdsprj`（自动摆放 + 自动布线），返回逐网络报告与坐标 |
| `proteus_export_design { project, out?, via_proteus? }` | 离线逆向读取已有 `.pdsprj` → `design` + `stats` + `layout`（`source:"project"`）；离线不可解码且 `via_proteus:true` 时用隔离 Proteus 导 SDF → 仅连通性 `design` + `stats`、`layout:null`、`source:"sdf-netlist"`；仍失败返回 `ok:false, code:"PROJECT_UNREADABLE", fallback:"image", fallbackHint`（可带 `sdfError`，转向图片理解） |
| `proteus_verify { project, design, template?, workdir?, exe? }` | 真实 Proteus 导网表 → 与设计按连通性比对，返回 `comparison{summary,parts,nets,failures}` |

典型 AI 流程：

- 画新电路：`proteus_library(search/pins)` 确认器件与引脚 → 写设计 JSON → `proteus_design_validate` → `proteus_build` → `proteus_verify` → 需要仿真的话 `proteus_run(seconds>0, log=true, netlist=...)`。
- 读已有工程：`proteus_export_design(project)` → 成功则拿到 `design`（改 JSON 后再 `proteus_design_validate` / `proteus_build` / `proteus_verify`）；若返回 `fallback:"image"`，可先用 `via_proteus:true` 取 SDF 仅连通性网表，仍不行则显式停止猜测并改为**图片理解**（请用户提供 Proteus 原理图截图，直接看图分析）。

## 实现要点（Proteus 8.11 Build 30052 实测）

- 在独立工作线程：`CreateDesktopW` + `SetThreadDesktop` → `CreateProcessW`（`lpDesktop=新桌面`、`wShowWindow=0`）启动 `PDS.EXE <工程副本>`；用户桌面、焦点、键鼠完全不受影响。
- 原生菜单经 `GetMenu` 枚举（139 项），`PostMessage(hwnd, WM_COMMAND, id, 0)` 触发：
  `Debug/Run Simulation`=560、`Stop VSM Debugging`=566、`Pause`=565、`Tool/Netlist Compiler`=59、`File/Exit Application`=315、`Debug/1. Simulation Log`=624。
- Simulation Log 是 `Simulation Log` 子窗内的 `SysListView32`；用 `LVM_GETITEMCOUNT` + 远程缓冲的 `LVM_GETITEMTEXTW` 读取行（PDS.EXE 为 32 位，`LVITEMW` 布局 `mask,iItem,iSubItem,iState,iStateMask,pszText,cchTextMax,iImage,lParam,iIndent`）。
- Netlist Compiler 对话框按控件 id 驱动：作用域选 **File(s)**(513)、Logical(1025)、Whole Design(1537)、Flatten(2049)、SDF(2560)、OK(1)，随后在保存框 Edit(1148)/OK(1) 填路径，Proteus 直接写出 `.SDF`（自动补扩展名）。早期版本走 Viewer(512) 结果窗的 Save As(144)，实测在极小电路上会偶发写出未初始化缓冲（430 字节乱码 `.TXT`），已弃用该路径。
- 退出时若 20 s 未退出：关闭可见对话框 → `WM_CLOSE` → 最后才 `TerminateProcess` 并记 warning。
- 原理图编译核心 vendoring 自 MIT 项目 `zgxaxdd/proteus-811-automation`（commit `2053589b`），并在 vendored 文件上做了多段器件/扩展实体/线标/属性布局等本地补丁（改动清单见 `schematic/README.md`）；胶水在 `driver/proteus_schematic.py`（build / export-design / expect / validate / library）与 `src/schematic.mjs`（SDF 解析、连通性比对、反向导出、verify 编排）。
- `verify` 的比对不看网络名（真实导线在 SDF 里是 `#00032` 这类合成名），而是按连通闭包：每条设计网络的引脚必须全部落在同一个 SDF 网络里，且该 SDF 网络不得混入属于其他设计网络的引脚；电源/地端子按 `kind:name` 合成一组；SDF 中不属于任何设计网络的隐藏电源引脚（如 `U3.VSS`）忽略。

## 已知限制

- 只验证了 Proteus 8.11 Build 30052 + 自带 `LCD1602.pdsprj` 等样例；其它版本菜单/控件 id 可能不同（8.16 未验证）。
- 仿真按**墙钟**跑；暂停/单步/定时断点在 8.11 的语义未做验证。
- 隔离桌面下截图抓不到原理图画布（窗口框架/工具栏可以）。
- 自动摆放/连线只能**生成新工程**，不能往已有工程里增量加器件；只能用本机 Proteus 器件库中已有的器件与模型。
- 真实 `.pdsprj`（ZIP，内含二进制 `ROOT.DSN`）的通用原地编辑仍只读；`bind` 只对实验性单文件 XML 生效。
- `export-design` 离线只支持 vendored 解码器能完整还原的图页：已支持多段器件（`U25:A..D`）和实体扩展 blob，但非电气 annotation（图形模板 0x08/0x22/0x30、中文注释框、探针）会被忽略且重建不保留；重建把多段器件按独立部件（`U25:A..D`）编译而非单个 CDB 多段实体，布局会重新自动摆放；无引脚悬空线标忽略。遇到解码器不支持的布局（如 LCD1602 样例的 `Overlapping recognized object records`）时，用 `--via-proteus` 取仅连通性 SDF 网表或走图片理解，不能保证无损还原任意 Proteus 合同的坐标/模型/固件绑定。
- 仿真日志只包含 Proteus 写到日志窗的行（模型版本、加载固件/网表等），不含 MCU 变量或 LCD 画面。

## 测试

```powershell
npm test   # 48 个用例：ZIP/XML/DSN 解析、CLI 防呆、驱动参数、MCP 协议、设计校验、离线 build、逆向 export-design（多段器件/回退）、SDF 后备转换、SDF 解析与连通性比对；默认不启动 Proteus（真实 Proteus SDF 集成用例按环境变量开启，否则 skip）
```
