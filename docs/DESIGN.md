# Waveform MCP — 设计文档

> 版本：1.2
> 日期：2026-09-01
> 目标：为 Agent 提供有状态、结构化、高性能的 VCD/FSDB 波形调试能力
> 工具数：32（v1.0: 17 → v1.1: 25 → v1.2: 32）
> 仓库：
>
> [https://github.com/schalkiii/waveform-mcp](https://github.com/schalkiii/waveform-mcp)



***

## 1. 背景与问题

### 1.1 原有实现的痛点

原有 `debug_waveform.py` 是一个纯 CLI 脚本，在 Agent 场景下存在以下问题：



| 问题                 | 影响                                             |
| ------------------ | ---------------------------------------------- |
| **无状态，每次全量 parse** | 大 VCD 文件 parse 需数十秒，Agent 每次调用都重新 parse        |
| **CLI 参数组合复杂**     | `--watch` 同时承担多种模式，靠参数有无区分，Agent 易拼错           |
| **输出混合人类文本与 JSON** | 非 `--json` 模式全是格式化 print，Agent 需正则解析           |
| **信号发现靠硬编码**       | 换项目即匹配不到，Agent 看到大量 "signal not found"         |
| **缺少事务级抽象**        | Agent 最需要 "第 N 笔 transaction 的输入输出比对"，现有只给原始变化 |
| **缺少波形可视化**        | 纯数值列表不直观，无法快速判断时序关系                            |
| **不支持 FSDB**       | 实际项目中 FSDB（Verdi 生态）比 VCD 更常见                  |

### 1.2 设计目标



1. **有状态**：parse 一次，会话内复用，支持多轮交互式查询

2. **结构化**：输入输出全 JSON，日志走 stderr，Agent 无需解析文本

3. **高性能**：大文件缓存、二分查找、按需查询、内存优化

4. **事务级**：自动提取 valid-ready transaction，支持 burst 聚合与统计

5. **可视化**：ASCII 波形渲染，Agent 可直接 "看" 时序

6. **多格式**：VCD 原生解析，FSDB 通过 `fsdb2vcd` 自动转换

7. **可复用**：核心逻辑独立成库，同时暴露 MCP Server 和 CLI 两种接口

8. **多会话**：支持同时加载多个波形（golden vs actual），跨会话对比

9. **易用性**：时间参数支持人类可读字符串，信号支持用户别名



***

## 2. 架构设计

### 2.1 总体架构



```
┌─────────────────────────────────────────────────────────┐

│                     Agent / Host                          │

│  (Claude Desktop / Cursor / 自研 Agent / 豆包)          │

└──────────────────────┬──────────────────────────────────┘

&#x20;                      │ JSON-RPC 2.0 (stdio, newline-delimited)

&#x20;                      ▼

┌─────────────────────────────────────────────────────────┐

│              waveform\_mcp.py (MCP Server, v1.1)          │

│  - 25 个 @server.tool 注册与 schema 自动生成              │

│  - 多会话管理（session\_id → WaveformSession 字典）        │

│  - 用户别名管理（set\_alias / list\_aliases / remove\_alias）│

│  - 输入校验与错误标准化                                    │

└──────────────────────┬──────────────────────────────────┘

&#x20;                      │ Python import

&#x20;                      ▼

┌─────────────────────────────────────────────────────────┐

│            waveform\_core.py (核心库, 零 MCP 依赖)         │

│  ┌───────────────────────────────────────────────────┐  │

│  │  WaveformSession (有状态会话)                       │  │

│  │  - VCD 流式解析器（预编译正则, 增量索引）            │  │

│  │  - FSDB 转换器（fsdb2vcd 自动检测）                 │  │

│  │  - 信号索引（5级 ranked 匹配 + base-name 索引）     │  │

│  │  - 解析缓存（alias cache, 2160x 加速）             │  │

│  │  - 用户别名（\_user\_aliases, 最高优先级）            │  │

│  │  - 时间查询（二分查找, 沿检测, 时间字符串解析）      │  │

│  │  - 事务分析（valid-ready 提取, registered-ready 修正）│  │

│  │  - AXI burst 聚合（wlast 分组, 吞吐/gap 统计）     │  │

│  │  - ASCII 波形渲染器（线性扫描, 刻度防碰撞）          │  │

│  │  - 期望值比对与协议检查                              │  │

│  │  - Pickle 缓存持久化（schema 版本号, 自动失效）     │  │

│  │  - SignalChange \_\_slots\_\_（省 27% 峰值内存）       │  │

│  └───────────────────────────────────────────────────┘  │

└──────────────────────┬──────────────────────────────────┘

&#x20;                      │ Python import

&#x20;                      ▼

┌─────────────────────────────────────────────────────────┐

│           debug\_waveform.py (CLI，向后兼容)               │

│  - 保持原有 CLI 接口不变                                   │

│  - 内部调用 WaveformSession                                │

│  - 供人手动调试使用                                        │

└─────────────────────────────────────────────────────────┘
```

### 2.2 设计原则



1. **核心逻辑与传输层分离**：`src/waveform_mcp/core.py` 不依赖 MCP，可独立测试和复用

2. **多会话注册表**：MCP Server 维护 `session_id → WaveformSession` 字典，支持同时加载多个波形；无 session\_id 时使用 active session

3. **惰性解析**：VCD 全量流式 parse，值变化建立有序列表，查询时二分查找

4. **缓存持久化**：parse 结果 pickle 到 `.waveform_cache/`，含 schema 版本号；版本不匹配自动重解析

5. **错误标准化**：所有工具返回统一错误结构 `{"error": {"code": "...", "message": "..."}}`

6. **时间内部统一 ps**：API 接受 int (ps) 或时间字符串 ("100ns"/"1.5us")，输出 ns

7. **边沿语义集中**：`classify_edge(prev, cur)` 唯一权威，rising = non-1→1（含 z/x→1）



***

## 3. 核心库 API 设计（waveform\_core.py）

### 3.1 WaveformSession 类



```
class WaveformSession:

&#x20;   """有状态波形调试会话。parse 一次，多次查询复用。"""

&#x20;   def \_\_init\_\_(self, path: str, cache\_dir: str = None,

&#x20;                use\_cache: bool = True, fsdb2vcd\_path: str = None):

&#x20;       """加载波形文件（VCD 或 FSDB），自动 parse 并建立索引。"""

&#x20;   # --- 基本信息 ---

&#x20;   def info(self) -> dict

&#x20;   def list\_modules(self) -> list\[str]

&#x20;   def list\_signals(self, module: str = None, pattern: str = None) -> list\[dict]

&#x20;   # --- 信号搜索与别名 ---

&#x20;   def search\_signals(self, pattern: str, match\_mode: str = "auto",

&#x20;                      exclude\_constants: bool = False) -> list\[str]

&#x20;   def resolve\_signal(self, name: str) -> str | None  # 5级 ranked + alias cache + user alias

&#x20;   def set\_alias(self, alias: str, signal\_name: str) -> dict

&#x20;   def list\_aliases(self) -> dict\[str, str]

&#x20;   def remove\_alias(self, alias: str) -> dict

&#x20;   # --- 时间查询（time 参数接受 int ps 或 "100ns"/"1.5us"）---

&#x20;   def snapshot(self, time, signals: list\[str]) -> dict

&#x20;   def watch\_signals(self, signals: list\[str], trigger: str = None,

&#x20;                     time\_window = None, max\_events: int = 10,

&#x20;                     trigger\_on: str = "first") -> list\[dict]

&#x20;   def next\_edge(self, signal: str, from\_time, edge: str = "rising") -> dict | None

&#x20;   def prev\_edge(self, signal: str, from\_time, edge: str = "rising") -> dict | None

&#x20;   def find\_edges(self, signal: str, edge: str = "both", max\_n: int = 100) -> list\[dict]

&#x20;   # --- 事务级分析 ---

&#x20;   def find\_transactions(self, valid\_signal: str, data\_signals: list\[str],

&#x20;                         ready\_signal: str = None, max\_n: int = 10) -> list\[dict]

&#x20;   def analyze\_axi\_channel(self, channel\_prefix: str, max\_n: int = 100) -> dict

&#x20;   def aggregate\_bursts(self, w\_transactions: list\[dict]) -> list\[dict]

&#x20;   def transaction\_stats(self, transactions: list\[dict],

&#x20;                         bytes\_field: str = None) -> dict

&#x20;   def compare\_transaction\_fields(self, transactions: list\[dict],

&#x20;                                  expected\_field: str, actual\_field: str) -> list\[dict]

&#x20;   # --- 可视化（线性扫描渲染）---

&#x20;   def render\_ascii(self, signals: list\[str], time\_start, time\_end,

&#x20;                    width: int = 80) -> str

&#x20;   # --- 校验与检查 ---

&#x20;   def check\_signal\_value(self, signal: str, expected\_value: str, at\_time) -> dict

&#x20;   def find\_signal\_mismatch(self, signal\_a: str, signal\_b: str,

&#x20;                             time\_window = None) -> list\[dict]

&#x20;   def check\_protocol\_compliance(self, valid\_signal: str,

&#x20;                                  ready\_signal: str) -> list\[dict]

&#x20;   # --- 缓存管理 ---

&#x20;   def save\_cache(self) -> str

&#x20;   def clear\_cache(self) -> None

&#x20;   def unload(self) -> None
```

### 3.2 数据结构



```
@dataclass(slots=True)

class SignalChange:

&#x20;   """单个信号值变化。slots=True 移除 \_\_dict\_\_，峰值内存省 27%。"""

&#x20;   time: int      # ps

&#x20;   value: str     # 二进制字符串（含 x/z）

@dataclass

class Transaction:

&#x20;   """一笔 valid-ready transaction。registered-ready 模式下 end\_time = ready 握手时刻。"""

&#x20;   index: int              # 第几笔（从 0 开始）

&#x20;   start\_time: int         # valid 拉高时间 (ps)

&#x20;   end\_time: int           # ready 握手时间（无 ready 时为 valid 拉低时间）

&#x20;   duration: int           # transaction 持续时间 (ps)

&#x20;   data: dict\[str, dict]   # {signal\_name: {bin, hex, dec}}

&#x20;   complete: bool          # ready 是否响应（无 ready 时恒为 True）

@dataclass

class Burst:

&#x20;   """AXI 写突发，由多笔 W beat 按 wlast 聚合。"""

&#x20;   index: int

&#x20;   start\_time: int

&#x20;   end\_time: int

&#x20;   beat\_count: int

&#x20;   bytes: int              # sum of wstrb 1-bits

&#x20;   data\_values: list\[str]

&#x20;   complete: bool           # 最后一拍 wlast=1

@dataclass

class EdgeEvent:

&#x20;   time: int

&#x20;   edge: str               # "rising" | "falling"

&#x20;   from\_value: str

&#x20;   to\_value: str
```

### 3.3 VCD 解析优化

相比原有实现的改进：



1. **流式解析**：逐行迭代，支持超大文件

2. **预编译正则**：`_VECTOR_CHANGE_RE`、`_REAL_CHANGE_RE`、`_TIMESCALE_RE` 等在模块顶部编译一次，避免每次 re.match 的缓存查找

3. **信号变化预索引**：parse 时为每个信号建立 `time -> value` 的有序列表，查询时二分查找

4. **模块层级提取**：从 `$scope` 栈提取完整模块路径，支持按模块浏览

5. **多 bit 向量值解析**：正确处理 `b1010 id` 格式，包括含 x/z 的向量

6. **timescale 统一**：所有时间内部统一为 ps，输出时按需转换

7. **冗余分支合并**：单比特值变化的 "0id"/"0 id"/ 其他格式三分支结果相同，合并为统一处理

### 3.4 FSDB 支持方案

FSDB 是 Synopsys Verdi 专有格式，无开源解析库。采用两级方案：

**方案 A（默认，零依赖）**：调用 Verdi 自带的 `fsdb2vcd` 命令行工具转换为临时 VCD，再走 VCD 解析流程。



```
fsdb2vcd -i waveform.fsdb -o /tmp/waveform.vcd -nocopyright
```



* 优点：零开发成本，兼容性好

* 缺点：需要 Verdi 环境，转换耗时，临时文件占空间

**方案 B（高级，可选，v1.3 规划）**：通过 Verdi TCL/Python API 直接查询，不转换文件。

实现时自动检测：文件扩展名 `.fsdb` → 尝试方案 A；`fsdb2vcd` 不可用 → 报错提示用户安装 Verdi 或手动转换。

### 3.5 缓存机制



* **格式**：`(CACHE_SCHEMA_VERSION, ParsedVCD)` 元组，当前版本 = 2

* **文件名**：`{base}_{md5(path:mtime:size)[:12]}.pkl`

* **目录**：波形文件同级 `.waveform_cache/`，或 `cache_dir` 参数指定

* **失效策略**：schema 版本不匹配 → 自动重解析并覆盖缓存；文件 mtime/size 变化 → 哈希不同自动失效

* **v1.0→v1.1 升级**：SignalChange 加了 `__slots__`，旧缓存反序列化会失败，被 try/except 捕获后回退重解析

### 3.6 性能数据（22MB VCD, 671 信号，1.67M changes, 475us）



| 指标                      | v1.0    | v1.1     | 提升    |
| ----------------------- | ------- | -------- | ----- |
| Clean parse             | 2.15s   | 2.04s    | 5%    |
| 峰值内存                    | 236.8MB | 173.2MB  | 27%   |
| resolve\_signal（无缓存）    | 1.46ms  | —        | —     |
| resolve\_signal（有缓存）    | —       | 0.0007ms | 2160x |
| snapshot (6 信号)         | 8.52ms  | 0.056ms  | 152x  |
| ASCII 渲染 (4 信号 x 200 列) | —       | 12.5ms   | 线性扫描  |



***

## 4. MCP Server 设计（waveform\_mcp.py）

### 4.1 传输协议



* **协议**：MCP 2.x JSON-RPC 2.0 over stdio

* **帧格式**：**换行分隔 JSON**（非 Content-Length 帧）——MCP 2.x 标准

* **Server 类**：`mcp.server.mcpserver.MCPServer`（非 FastMCP）

* **工具注册**：`@server.tool()` 装饰器，参数类型注解自动生成 JSON Schema

### 4.2 工具清单（25 个，v1.1）

#### 1. 会话管理（7）



| 工具                                                 | 描述                            |
| -------------------------------------------------- | ----------------------------- |
| `load_waveform(path, use_cache=true, session_id?)` | 加载 VCD/FSDB，session\_id 用于多波形 |
| `get_waveform_info(session_id?)`                   | 信号数、模块数、最大时间、timescale        |
| `unload_waveform()`                                | 卸载所有会话，释放内存                   |
| `list_sessions()`                                  | 列出所有已加载会话和 active session     |
| `switch_session(session_id)`                       | 切换 active session             |
| `close_session(session_id?)`                       | 关闭指定会话，释放内存                   |

#### 2. 信号浏览与别名（6）



| 工具                                                                                 | 描述                           |
| ---------------------------------------------------------------------------------- | ---------------------------- |
| `set_alias(alias, signal_name, session_id?)`                                       | 定义短别名，可在任何信号名位置使用            |
| `list_aliases(session_id?)`                                                        | 列出所有用户别名                     |
| `remove_alias(alias, session_id?)`                                                 | 删除用户别名                       |
| `list_modules(session_id?)`                                                        | 列出所有模块层级路径                   |
| `list_signals(module?, pattern?, session_id?)`                                     | 列出信号，可按模块 / 名称过滤             |
| `search_signals(pattern, match_mode="auto", exclude_constants=false, session_id?)` | 5 级 ranked 搜索，支持 `[31:0]` 后缀 |

#### 3. 时间查询（6）



| 工具                                                                                               | 描述                                                      |
| ------------------------------------------------------------------------------------------------ | ------------------------------------------------------- |
| `snapshot(time, signals, session_id?)`                                                           | 指定时刻信号值（bin/hex/dec），time 支持 "100ns"                    |
| `watch_signals(signals, trigger?, time_window?, max_events=10, trigger_on="first", session_id?)` | 跟踪信号变化，trigger\_on="any" 时任一信号变化都触发，含 `triggered_by` 字段 |
| `next_edge(signal, from_time, edge="rising", session_id?)`                                       | 查找下一个上升 / 下降沿                                           |
| `prev_edge(signal, from_time, edge="rising", session_id?)`                                       | 查找上一个上升 / 下降沿                                           |
| `find_edges(signal, edge="both", max_n=100, session_id?)`                                        | 查找所有沿                                                   |

#### 4. 事务分析（5）



| 工具                                                                                                       | 描述                                                                           |
| -------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| `find_transactions(valid_signal, data_signals, ready_signal?, max_n=10, session_id?)`                    | 提取 valid-ready transaction，registered-ready 结束时间正确                           |
| `analyze_axi_channel(channel_prefix, max_n=100, session_id?)`                                            | 一键 AXI 通道分析：自动检测信号、提取事务、wlast 聚合 burst、统计吞吐 /gap/duration                    |
| `get_transaction_stats(valid_signal, data_signals, ready_signal?, max_n=100, bytes_field?, session_id?)` | 跨事务统计：count、duration min/avg/max、gap min/avg/max、total bytes、throughput Mbps |
| `compare_transaction_fields(transactions, expected_field, actual_field)`                                 | 跨事务比对两个字段，找不匹配                                                               |
| `check_protocol_compliance(valid_signal, ready_signal, session_id?)`                                     | valid-ready 握手协议违规检测                                                         |

#### 5. 可视化（1）



| 工具                                                                            | 描述                             |
| ----------------------------------------------------------------------------- | ------------------------------ |
| `render_ascii_waveform(signals, time_start, time_end, width=80, session_id?)` | ASCII 时序图，线性扫描渲染，刻度防碰撞 + 右边界标注 |

#### 6. 校验（2）



| 工具                                                                    | 描述                       |
| --------------------------------------------------------------------- | ------------------------ |
| `check_signal_value(signal, expected_value, at_time, session_id?)`    | 检查信号是否等于期望值（bin/hex/dec） |
| `find_signal_mismatch(signal_a, signal_b, time_window?, session_id?)` | 找两个信号值不同的时刻              |

### 4.3 多会话设计



* **数据结构**：`_sessions: Dict[str, WaveformSession]` + `_active_session_id: Optional[str]`

* **加载**：`load_waveform(session_id="golden")` 在字典中创建 / 替换该会话，并设为 active

* **查询**：所有工具接受可选 `session_id`，为 None 时使用 active session

* **切换**：`switch_session("actual")` 改变 active，不卸载任何会话

* **关闭**：`close_session("golden")` 卸载并删除，若关闭的是 active 则自动切换到下一个

* **向后兼容**：不传 session\_id 时行为与 v1.0 单会话完全一致

### 4.4 错误处理



* 所有工具调用包裹在 `_safe_call()` 中，捕获异常返回 `{"error": {"code": "<ExceptionType>", "message": "..."}}`

* 信号未找到：`snapshot` 等工具在结果中返回 `{"error": "signal 'X' not found"}`；`find_transactions` 等 raise ValueError 被 `_safe_call` 捕获

* 无会话：`_require_session()` raise RuntimeError，被 `_safe_call` 捕获



***

## 5. CLI 设计（debug\_waveform.py）

保持原有 CLI 接口向后兼容，内部调用 WaveformSession：



```
python debug\_waveform.py --vcd waveform.vcd --list-signals

python debug\_waveform.py --vcd waveform.vcd --watch result --time 95000

python debug\_waveform.py --vcd waveform.vcd --transactions valid\_out --data result --ready ready\_in

python debug\_waveform.py --vcd waveform.vcd --ascii clk,valid --start 0 --end 100000

python debug\_waveform.py --vcd waveform.vcd --cache          # 启用 pickle 缓存
```



***

## 6. 验证清单

### 6.1 测试套件（4 个，全绿）



| 测试套件                    | 用例数  | 覆盖范围                                                                                  | 状态     |
| ----------------------- | ---- | ------------------------------------------------------------------------------------- | ------ |
| `tests/test_core.py`    | 12+  | 核心库：parse、snapshot、watch、edge、transaction、burst 聚合、AXI write/read 关联、协议检查、时钟分析、活跃度、ASCII、cache | ✅ PASS |
| `tests/test_server.py`  | 8    | MCP stdio 通信：initialize、tools/list (32)、load、snapshot、watch、transaction、render、unload | ✅ PASS |
| `tests/test_e2e.py`     | 15 步 | 端到端 Agent 工作流：load→search→snapshot→watch→edge→transaction→compare→render→check→unload | ✅ PASS |
| `tests/test_real_vcd.py`| 10   | 真实 22MB axi2mem VCD：parse 性能、信号数、搜索、snapshot、transaction、AXI 关联、时钟、ASCII | ✅ PASS |

### 6.2 真实波形验证



* **文件**：`axi2mem_tb.vcd`（22.41MB，671 信号，66 模块，475us，Icarus Verilog 生成）

* **验证项**：


  * Clean parse 2.04s，峰值内存 173MB ✅

  * 信号搜索首位正确（wdata→wdata \[31:0]，rst→rst\_n）✅

  * registered-ready 事务完成时间正确（构造用例 end=300/dur=200）✅

  * AXI W 通道 burst 聚合正确（5-beat burst，20 bytes，wstrb=0xF）✅

  * 吞吐计算正确（36.1 Mbps）✅

  * ASCII 渲染刻度无重复、右边界标注 ✅

  * 时间字符串 "100ns" 与 int 100000 结果一致 ✅

  * 用户别名 set\_alias→snapshot via alias→remove\_alias ✅

  * watch trigger\_on="any" 捕获双信号变化，triggered\_by 正确 ✅

  * 多会话 load (session\_id="a") + load (session\_id="b") + switch\_session ✅

### 6.3 MCP Inspector 验证



* `mcp dev src/waveform_mcp/server.py` 成功启动，web UI 可访问

* 32 个工具全部列出，参数 schema 正确生成

* stdio JSON-RPC 换行分隔格式验证通过

### 6.4 已知限制



* FSDB 支持依赖 Verdi `fsdb2vcd`，无 Verdi 环境时不可用

* AXI 事务关联使用时间接近性配对，不支持乱序 ID 匹配（AXI ID 字段匹配需 v1.3）

* SHM 格式不支持（v1.3 规划）



***

## 7. 版本历史

### v1.2（2026-09-01）

AXI 事务关联 + 协议检查 + 时钟/活跃度分析 + 双波形 diff + src 目录结构整理：

| #   | 增强                                                                | 类型   |
| --- | ----------------------------------------------------------------- | ---- |
| V1  | analyze\_axi\_write（AW+W+B 关联，时间接近性配对，延迟分解）              | 功能   |
| V2  | analyze\_axi\_read（AR+R 关联，rlast 聚合 burst）                         | 功能   |
| V3  | check\_axi\_protocol（数据稳定性 / BVALID 顺序 / 零宽度脉冲）              | 功能   |
| V4  | analyze\_clock（自动检测时钟，周期/频率/占空比/抖动/门控）                 | 功能   |
| V5  | signal\_activity\_stats（变化率排名，死信号检测）                           | 功能   |
| V6  | value\_diff\_between\_times（两时刻间信号变化 diff）                        | 功能   |
| V7  | compare\_waveforms（双会话信号级 diff，base-name 匹配）                     | 功能   |
| V8  | 项目目录结构整理为 src/ + tests/ + docs/ + examples/（标准 Python 包布局）  | 工程   |
| V9  | 修复 AXI 写传输配对错位（从顺序配对改为时间接近性配对）                      | Bug  |
| V10 | 修复协议检查数据稳定性误报（只在 VALID=1 且 READY=0 时检查，不包括连续已接受 beat） | Bug  |

工具数：25 → 32

### v1.1（2026-09-01）

13 项增强 + Agent 使用反馈合并：



| #   | 增强                                                                | 类型   |
| --- | ----------------------------------------------------------------- | ---- |
| P1  | 信号解析缓存 + base-name 索引（resolve 2160x）                              | 性能   |
| P2  | 修复 watch\_signals count 恒为 0                                      | Bug  |
| P3  | 修复 registered-ready 事务完成时间（end=ready 握手时刻）                        | Bug  |
| P4  | SignalChange `__slots__`（峰值内存省 27%）                               | 性能   |
| P5  | 时间参数支持单位字符串（"100ns"/"1.5us"）                                      | 易用性  |
| P6  | pyproject.toml 打包元数据（core 零依赖，mcp optional extra）                 | 工程   |
| P7  | 边沿判断集中到 classify\_edge ()，统一 4 处语义                                | 代码质量 |
| P8  | parse 正则预编译 + 合并冗余分支（parse 5% 加速）                                 | 性能   |
| P9  | ASCII 渲染线性扫描（替代逐列二分）                                              | 性能   |
| P10 | pickle 缓存 schema 版本号（自动失效旧缓存）                                     | 健壮性  |
| P11 | ASCII 刻度防碰撞 + 右边界标注                                               | 易用性  |
| P12 | analyze\_axi\_channel（burst 聚合）+ get\_transaction\_stats（吞吐 /gap） | 功能   |
| P13 | 多会话（25 工具）+ signal aliases + watch trigger\_on="any"              | 功能   |

工具数：17 → 25

### v1.0（2026-09-01）

初始版本：17 工具，VCD + FSDB，AXI transaction 分析，ASCII 渲染，protocol check，pickle 缓存。



***

## 8. 路线图

### v1.3（规划中）

* SHM/FSDB 原生读取器（避免 fsdb2vcd 转换）
* 时间标记 / 书签（用户可标记关键时间点，支持命名和跳转）
* FSM 状态机提取（从波形中识别状态机状态序列）
* 事务导出为 CSV/JSON（analyze_axi_write/read 结果可导出）
* 信号值变化 diff（两个时刻之间哪些信号变了，已在 v1.2 实现 value_diff_between_times）

### v1.4（规划中）

* GUI 波形查看器集成（Web 端交互式波形渲染）
* 远程波形服务器模式（HTTP/SSE 传输，支持团队协作）
* 协作标注（多人在同一波形上添加注释和标记）
* 性能计数器面板（带宽、利用率、延迟统计的实时仪表盘）

### v1.3（规划中）



* SHM/FSDB 原生读取（避免 fsdb2vcd 转换）

* 信号值变化 diff（两个时刻之间哪些信号变了）

* 时间标记书签（bookmark 管理）

* 事务间隔 / 吞吐直方图可视化