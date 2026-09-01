# Waveform Debug MCP Server — 设计文档

> 版本：1.0
> 日期：2026-09-01
> 目标：为 Agent 提供有状态、结构化、高性能的 VCD/FSDB 波形调试能力



***

## 1. 背景与问题

### 1.1 现有实现的痛点

原有 `debug_waveform.py` 是一个纯 CLI 脚本，在 Agent 场景下存在以下问题：



| 问题                        | 影响                                                                         |
| ------------------------- | -------------------------------------------------------------------------- |
| **无状态，每次全量 parse**        | 大 VCD 文件（几百 MB\~GB 级）parse 需数十秒，Agent 每次调用都重新 parse，体验极差后放弃使用              |
| **CLI 参数组合复杂**            | `--watch` 同时承担快照、时间窗口、时间序列、自由追踪四种模式，靠 `--time` 有无 `-` 区分，Agent 易拼错         |
| **输出混合人类文本与 JSON**        | 非 `--json` 模式全是格式化 print，Agent 需正则解析；`--json` 模式下诊断日志也输出到 stdout 污染 JSON 流 |
| **信号发现靠硬编码 DEBUG\_HINTS** | 换项目即匹配不到，Agent 看到大量 "signal not found" 产生困惑                                |
| **缺少事务级抽象**               | Agent 调试流水线最需要 "第 N 笔 valid transaction 的输入输出比对"，现有只给原始信号变化列表              |
| **缺少波形可视化**               | 纯数值列表不直观，Agent 无法快速判断时序关系                                                  |
| **不支持 FSDB**              | 实际项目中 FSDB（Verdi 生态）比 VCD 更常见                                              |

### 1.2 设计目标



1. **有状态**：parse 一次，会话内复用，支持多轮交互式查询

2. **结构化**：输入输出全 JSON，日志走 stderr，Agent 无需解析文本

3. **高性能**：大文件缓存、二进制查找、按需查询

4. **事务级**：自动提取 valid-ready transaction，支持输入输出比对

5. **可视化**：ASCII 波形渲染，Agent 可直接 "看" 时序

6. **多格式**：VCD 原生解析，FSDB 通过 `fsdb2vcd` 自动转换

7. **可复用**：核心逻辑独立成库，同时暴露 MCP Server 和 CLI 两种接口



***

## 2. 架构设计

### 2.1 总体架构



```
┌─────────────────────────────────────────────────────────┐

│                     Agent / Host                          │

│  (Claude Desktop / Cursor / 自研 Agent / 豆包)          │

└──────────────────────┬──────────────────────────────────┘

&#x20;                      │ JSON-RPC 2.0 (stdio)

&#x20;                      ▼

┌─────────────────────────────────────────────────────────┐

│              waveform\_mcp.py (MCP Server)                │

│  - 工具注册与 schema 自动生成                              │

│  - 会话管理（单例 WaveformSession）                       │

│  - 输入校验与错误标准化                                    │

└──────────────────────┬──────────────────────────────────┘

&#x20;                      │ Python import

&#x20;                      ▼

┌─────────────────────────────────────────────────────────┐

│            waveform\_core.py (核心库)                      │

│  ┌───────────────────────────────────────────────────┐  │

│  │  WaveformSession (有状态会话)                       │  │

│  │  - VCD 解析器（增量、缓存）                          │  │

│  │  - FSDB 转换器（fsdb2vcd）                          │  │

│  │  - 信号索引（精确/后缀/正则）                        │  │

│  │  - 时间查询（二分查找、沿检测）                       │  │

│  │  - 事务分析（valid-ready transaction 提取）         │  │

│  │  - ASCII 波形渲染器                                  │  │

│  │  - 期望值比对与协议检查                              │  │

│  │  - Pickle 缓存持久化                                 │  │

│  └───────────────────────────────────────────────────┘  │

└──────────────────────┬──────────────────────────────────┘

&#x20;                      │ Python import

&#x20;                      ▼

┌─────────────────────────────────────────────────────────┐

│           debug\_waveform.py (CLI，重构后)                 │

│  - 保持原有 CLI 接口不变                                   │

│  - 内部调用 WaveformSession                                │

│  - 供人手动调试使用                                        │

└─────────────────────────────────────────────────────────┘
```

### 2.2 设计原则



1. **核心逻辑与传输层分离**：`waveform_core.py` 不依赖 MCP，可独立测试和复用

2. **有状态单例**：MCP Server 进程内只维护一个 `WaveformSession`，`load_waveform` 后所有工具复用

3. **惰性解析**：VCD 头部（信号定义）立即 parse，值变化按需索引；大文件支持后台预解析

4. **缓存持久化**：parse 结果可 pickle 到 `.cache` 文件，下次加载直接反序列化，跳过 parse

5. **错误标准化**：所有工具返回统一错误结构 `{"error": {"code": "...", "message": "..."}}`



***

## 3. 核心库 API 设计（waveform\_core.py）

### 3.1 WaveformSession 类



```
class WaveformSession:

&#x20;   """有状态波形调试会话。parse 一次，多次查询复用。"""

&#x20;   def \_\_init\_\_(self, path: str, cache\_dir: str = ".waveform\_cache"):

&#x20;       """加载波形文件（VCD 或 FSDB），自动 parse 并建立索引。"""

&#x20;   # --- 基本信息 ---

&#x20;   def info(self) -> dict

&#x20;   def list\_modules(self) -> list\[str]

&#x20;   def list\_signals(self, module: str = None, pattern: str = None) -> list\[dict]

&#x20;   # --- 信号搜索 ---

&#x20;   def search\_signals(self, pattern: str, match\_mode: str = "auto") -> list\[str]

&#x20;   def resolve\_signal(self, name: str) -> str | None

&#x20;   # --- 时间查询 ---

&#x20;   def snapshot(self, time\_ps: int, signals: list\[str]) -> dict

&#x20;   def watch\_signals(self, signals: list\[str], trigger: str = None,

&#x20;                     time\_window: tuple = None, max\_events: int = 10) -> list\[dict]

&#x20;   def next\_edge(self, signal: str, from\_time: int, edge: str = "rising") -> dict | None

&#x20;   def prev\_edge(self, signal: str, from\_time: int, edge: str = "rising") -> dict | None

&#x20;   def find\_edges(self, signal: str, edge: str = "both", max\_n: int = 100) -> list\[dict]

&#x20;   # --- 事务级分析 ---

&#x20;   def find\_transactions(self, valid\_signal: str, data\_signals: list\[str],

&#x20;                         ready\_signal: str = None, max\_n: int = 10) -> list\[dict]

&#x20;   def compare\_transactions(self, transactions: list\[dict],

&#x20;                            expected\_field: str, actual\_field: str) -> list\[dict]

&#x20;   # --- 可视化 ---

&#x20;   def render\_ascii(self, signals: list\[str], time\_start: int,

&#x20;                    time\_end: int, width: int = 80) -> str

&#x20;   # --- 校验与检查 ---

&#x20;   def check\_signal(self, signal: str, expected\_value: str, at\_time: int) -> dict

&#x20;   def find\_mismatch(self, signal\_a: str, signal\_b: str,

&#x20;                     time\_window: tuple = None) -> list\[dict]

&#x20;   def check\_valid\_ready\_protocol(self, valid\_signal: str,

&#x20;                                   ready\_signal: str) -> list\[dict]

&#x20;   # --- 缓存管理 ---

&#x20;   def save\_cache(self) -> str

&#x20;   def clear\_cache(self) -> None

&#x20;   def unload(self) -> None
```

### 3.2 数据结构



```
@dataclass

class SignalChange:

&#x20;   time: int

&#x20;   value: str

@dataclass

class Transaction:

&#x20;   """一笔 valid-ready transaction。"""

&#x20;   index: int              # 第几笔（从 0 开始）

&#x20;   start\_time: int         # valid 拉高时间

&#x20;   end\_time: int           # ready 响应时间（若有 ready）

&#x20;   duration: int           # transaction 持续时间

&#x20;   data: dict\[str, dict]   # {signal\_name: {bin, hex, dec}}

&#x20;   complete: bool          # ready 是否响应（无 ready 时恒为 True）

@dataclass

class EdgeEvent:

&#x20;   time: int

&#x20;   edge: str               # "rising" | "falling"

&#x20;   from\_value: str

&#x20;   to\_value: str
```

### 3.3 VCD 解析优化

相比原有实现的改进：



1. **流式解析**：不再 `readlines()` 全量读入内存，改为逐行迭代，支持超大文件

2. **信号变化预索引**：parse 时为每个信号建立 `time -> value` 的有序列表，查询时二分查找

3. **模块层级提取**：从 `$scope` 栈提取完整模块路径，支持按模块浏览

4. **多 bit 向量值解析**：正确处理 `b1010 id` 格式，包括含 x/z 的向量

5. **timescale 统一**：所有时间内部统一为 ps，输出时按需转换

### 3.4 FSDB 支持方案

FSDB 是 Synopsys Verdi 专有格式，无开源解析库。采用两级方案：

**方案 A（默认，零依赖）**：调用 Verdi 自带的 `fsdb2vcd` 命令行工具转换为临时 VCD，再走 VCD 解析流程。



```
fsdb2vcd -i waveform.fsdb -o /tmp/waveform.vcd -nocopyright
```



* 优点：零开发成本，兼容性好

* 缺点：需要 Verdi 环境，转换耗时，临时文件占空间

**方案 B（高级，可选）**：通过 Verdi TCL/Python API 直接查询，不转换文件。



* 优点：性能好，支持 FSDB 特有功能

* 缺点：需要 Verdi license，开发复杂，环境依赖重

实现时自动检测：文件扩展名 `.fsdb` → 尝试方案 A；`fsdb2vcd` 不可用 → 报错提示用户安装 Verdi 或手动转换。



***

## 4. MCP Server 工具清单（waveform\_mcp.py）

### 4.1 会话管理



| 工具名                 | 描述                         | 参数                                   |
| ------------------- | -------------------------- | ------------------------------------ |
| `load_waveform`     | 加载 VCD/FSDB 波形文件，parse 后缓存 | `path: str`（必填），`cache: bool = True` |
| `get_waveform_info` | 获取当前加载波形的基本信息              | 无                                    |
| `unload_waveform`   | 卸载当前波形，释放内存                | 无                                    |

### 4.2 信号浏览与搜索



| 工具名              | 描述               | 参数                                            |
| ---------------- | ---------------- | --------------------------------------------- |
| `list_modules`   | 列出波形中的所有模块层级     | 无                                             |
| `list_signals`   | 列出信号，可按模块 / 模式过滤 | `module: str = None`，`pattern: str = None`    |
| `search_signals` | 用正则 / 关键词搜索信号    | `pattern: str`（必填），`match_mode: str = "auto"` |

### 4.3 时间查询



| 工具名             | 描述                             | 参数                                                                                                |
| --------------- | ------------------------------ | ------------------------------------------------------------------------------------------------- |
| `snapshot`      | 在指定时间点获取信号值（自动 bin/hex/dec 转换） | `time_ps: int`（必填），`signals: list[str]`（必填）                                                       |
| `watch_signals` | 时间序列追踪，支持 trigger 边沿和时间窗口      | `signals: list[str]`，`trigger: str = None`，`time_window: list[int] = None`，`max_events: int = 10` |
| `next_edge`     | 从指定时间找下一个上升 / 下降沿              | `signal: str`（必填），`from_time: int`（必填），`edge: str = "rising"`                                     |
| `prev_edge`     | 从指定时间找上一个上升 / 下降沿              | `signal: str`（必填），`from_time: int`（必填），`edge: str = "rising"`                                     |
| `find_edges`    | 找出信号所有上升 / 下降沿                 | `signal: str`（必填），`edge: str = "both"`，`max_n: int = 100`                                         |

### 4.4 事务级分析



| 工具名                          | 描述                                      | 参数                                                                                                 |
| ---------------------------- | --------------------------------------- | -------------------------------------------------------------------------------------------------- |
| `find_transactions`          | 找到 valid 拉高的每一笔 transaction，提取 data 信号值 | `valid_signal: str`（必填），`data_signals: list[str]`（必填），`ready_signal: str = None`，`max_n: int = 10` |
| `compare_transaction_fields` | 在 transaction 列表中比对两个字段，找出不匹配           | `transactions: list[dict]`（必填），`expected_field: str`（必填），`actual_field: str`（必填）                   |

### 4.5 可视化



| 工具名                     | 描述                      | 参数                                                                                   |
| ----------------------- | ----------------------- | ------------------------------------------------------------------------------------ |
| `render_ascii_waveform` | 渲染 ASCII 波形图，在对话中直接展示时序 | `signals: list[str]`（必填），`time_start: int`（必填），`time_end: int`（必填），`width: int = 80` |

### 4.6 校验与检查



| 工具名                          | 描述                                        | 参数                                                                      |
| ---------------------------- | ----------------------------------------- | ----------------------------------------------------------------------- |
| `check_signal_value`         | 检查信号在指定时间是否等于期望值                          | `signal: str`（必填），`expected_value: str`（必填），`at_time: int`（必填）          |
| `find_signal_mismatch`       | 找出两个信号在时间窗口内值不一致的时间点                      | `signal_a: str`（必填），`signal_b: str`（必填），`time_window: list[int] = None` |
| `check_valid_ready_protocol` | 检查 valid-ready 协议违规（valid 拉低前 ready 未响应等） | `valid_signal: str`（必填），`ready_signal: str`（必填）                         |

### 4.7 工具调用示例（Agent 典型调试流程）



```
1\. load\_waveform(path="/path/to/waveform.fsdb")

&#x20;  → 返回信号总数、最大时间、模块列表

2\. search\_signals(pattern="valid|result|mode")

&#x20;  → 返回匹配的信号完整路径列表

3\. find\_transactions(valid\_signal="tb.dut.valid\_out",

&#x20;                    data\_signals=\["tb.dut.result", "tb.dut.mode"],

&#x20;                    ready\_signal="tb.dut.ready\_in",

&#x20;                    max\_n=5)

&#x20;  → 返回前 5 笔 transaction 的数据

4\. snapshot(time\_ps=95000, signals=\["tb.dut.result", "tb.dut.mode"])

&#x20;  → 返回指定时间点的信号值

5\. render\_ascii\_waveform(signals=\["tb.dut.valid\_out", "tb.dut.ready\_in", "tb.dut.result"],

&#x20;                        time\_start=90000, time\_end=100000, width=100)

&#x20;  → 返回 ASCII 波形图

6\. next\_edge(signal="tb.dut.valid\_out", from\_time=95000, edge="rising")

&#x20;  → 返回下一个 valid 上升沿的时间
```



***

## 5. CLI 重构方案（debug\_waveform.py）

### 5.1 重构原则



1. **接口不变**：保持原有所有 CLI 参数和输出格式，不破坏现有使用习惯

2. **内部替换**：所有核心逻辑改为调用 `WaveformSession`，不重复实现

3. **人用优化**：CLI 面向人类用户，保留彩色输出、格式化表格等

4. **缓存支持**：新增 `--cache` 参数，启用 pickle 缓存加速大文件加载

### 5.2 新增 CLI 参数



| 参数                  | 描述                              |
| ------------------- | ------------------------------- |
| `--cache`           | 启用 parse 结果缓存（pickle），大文件二次加载秒开 |
| `--no-cache`        | 禁用缓存，强制重新 parse                 |
| `--fsdb2vcd <path>` | 指定 fsdb2vcd 工具路径（默认从 PATH 查找）   |



***

## 6. 部署与使用

### 6.1 环境依赖



```
Python >= 3.10

mcp >= 2.0（MCP Server 用，CLI 不需要）
```

可选依赖：



* Verdi（含 `fsdb2vcd`）— 仅 FSDB 文件需要

### 6.2 MCP Server 配置

**Claude Desktop**（`claude_desktop_config.json`）：



```
{

&#x20; "mcpServers": {

&#x20;   "waveform-debugger": {

&#x20;     "command": "python",

&#x20;     "args": \["D:\\\workspace\\\dot\_product\_pipeline\\\tools\\\debug\\\waveform\_mcp.py"],

&#x20;     "env": {}

&#x20;   }

&#x20; }

}
```

**Cursor**（`.cursor/mcp.json`）：



```
{

&#x20; "mcpServers": {

&#x20;   "waveform-debugger": {

&#x20;     "command": "python",

&#x20;     "args": \["D:\\\workspace\\\dot\_product\_pipeline\\\tools\\\debug\\\waveform\_mcp.py"]

&#x20;   }

&#x20; }

}
```

**自研 Agent**：直接用 MCP Client SDK 连接 stdio 传输。

### 6.3 CLI 使用



```
\# 列出信号

python debug\_waveform.py --vcd waveform.vcd --list-signals

\# 快照

python debug\_waveform.py --vcd waveform.vcd --watch result mode --time 95000 --json

\# 事务分析（新增）

python debug\_waveform.py --vcd waveform.vcd --transactions valid\_out --data result mode --ready ready\_in -n 5

\# ASCII 波形（新增）

python debug\_waveform.py --vcd waveform.vcd --ascii valid\_out ready\_in result --time 90000-100000

\# FSDB 支持

python debug\_waveform.py --vcd waveform.fsdb --watch result --time 95000

\# 启用缓存

python debug\_waveform.py --vcd huge.vcd --cache --watch result --time 95000
```



***

## 7. 扩展规划

### 7.1 短期（v1.1）



* [ ] 多波形 diff：两个 VCD/FSDB 对比同一信号差异

* [ ] 信号分组 / 别名：用户定义 `DATA_BUS = [a, b, result]`，一次查询一组

* [ ] 增量 parse：大文件流式解析，先返回头部信息，后台继续 parse

* [ ] 协议检查扩展：APB/AXI 协议违规检测

### 7.2 中期（v1.2）



* [ ] Streamable-HTTP 传输：支持远程部署和 OAuth 鉴权

* [ ] 波形缩略图：生成 PNG 波形图（matplotlib），在支持图片的 Client 中展示

* [ ] 断言引擎：用户写简单表达式（如 `valid && !ready` 的持续时间 < 10 cycles），自动检查

* [ ] 覆盖率统计：信号翻转率、X 值传播范围、未初始化信号等

### 7.3 长期（v2.0）



* [ ] Verdi Python API 直接集成（方案 B），跳过 fsdb2vcd 转换

* [ ] 实时波形：连接仿真器，在仿真运行中实时查询信号值

* [ ] AI 辅助调试：集成 LLM，自动分析波形异常并给出根因假设

* [ ] Web UI：简单的浏览器端波形查看器，作为 MCP Server 的附加界面



***

## 8. 文件清单



| 文件                       | 用途                               | 依赖              |
| ------------------------ | -------------------------------- | --------------- |
| `waveform_core.py`       | 核心库：VCD/FSDB 解析、查询、事务分析、ASCII 渲染 | 无（纯标准库）         |
| `waveform_mcp.py`        | MCP Server：暴露 18 个工具给 Agent      | `mcp >= 2.0`    |
| `debug_waveform.py`      | CLI：人用命令行接口，重构后调用核心库             | `waveform_core` |
| `WAVEFORM_MCP_DESIGN.md` | 本文档                              | 无               |



***

## 9. 验证清单



* [ ] `waveform_core.py` 语法检查通过

* [ ] `waveform_mcp.py` 语法检查通过，MCP tools/list 能返回 18 个工具

* [ ] `debug_waveform.py` 原有功能回归测试通过

* [ ] VCD 文件 parse 正确，信号值与 GTKWave 对比一致

* [ ] FSDB 文件通过 fsdb2vcd 转换后 parse 正确

* [ ] find\_transactions 提取的 transaction 数据与手动核对一致

* [ ] render\_ascii 输出的波形形状与 GTKWave 视觉一致

* [ ] 缓存功能：二次加载时间 < 1 秒（对比首次 parse 时间）

* [ ] 错误处理：文件不存在、信号未找到、时间越界等均返回标准化错误