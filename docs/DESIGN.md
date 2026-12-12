# waveform-debug 设计文档

> 版本：3.0
> 日期：2026-12-13
> 仓库：https://github.com/schalkiii/waveform-mcp
> 一句话：让 agent 用一条命令问到波形的答案，而不是拿到一堆原始跳变。

***

## 1. 从 v1.2 到 v3.0 走了三步

| 版本 | 形态 | 为什么改 |
|---|---|---|
| v1.2 | 32 个 MCP 工具 + 纯 Python 解析 + fsdb2vcd 转换 | 工具太多、FSDB 要转格式、误报 15489 条 |
| v2.0 | 13 个 CLI 子命令 + Skill 优先、MCP 可选 | 换后端（FSDB 直读 NPI）、砍工具、误报降到 0 |
| v3.0 | 只有一个 Skill 目录，代码就在里面，没有 MCP | 用户实际只要"skill 里能调用的脚本"，MCP 是多余的一层 |

v2.0 之后的两条实测推着改 v3.0：

| 实测 | 数字 | 结论 |
|---|---|---|
| 该 MCP 前端只有自己会用 | 无外部调用方 | 删掉，省掉 schema 维护、服务进程、`mcp` 依赖 |
| pickle 缓存命中 0.76 秒，冷解析 0.8–1.4 秒 | 缓存几乎不提速 | 缓存的价值不在"跳过解析"，而在"数据存得紧凑、读回得快" |

第二条直接导致 v3.0 换存储结构，见第 6 节。

***

## 2. 使用场景决定接口

agent 拿着波形要回答的问题只有几类，接口按问题设计，不按库函数设计：

| 问题 | 命令 | 返回的关键字段 |
|---|---|---|
| 这台机器能读什么 | `doctor` | `backends.vcd/npi.available` |
| 波形多大、时间到哪 | `info` | `signal_count`、`max_time_ns`、`timescale` |
| 这个短名对应哪个层级 | `signals --match` | 排序后的 `name`、`width` |
| 这一刻这几个信号是什么值 | `value --at` | `bin/hex/dec` |
| 这个信号什么时候变过 | `value --all` | 变化序列 |
| 这段时间几个信号怎么联动 | `watch --window` | 逐事件、`triggered_by` |
| 时钟沿在哪 | `edges` | `time_ns`、`from->to` |
| 这笔握手的起止、数据和等待 | `transactions` | `start/end`、`data`、`stalls` |
| 哪里出现了 X/Z | `x` | 进入/退出时刻、退出后的值 |
| 状态机走了哪条路 | `fsm` | `state`、`entry_time`、`dwell` |
| 这笔 AXI 传输慢在哪一段 | `axi` | `latency_aw_to_w`、`w_burst`、`wlast_to_b` |
| 有没有违例 | `protocol` | `type`、`time_ns`、`description` |
| 时钟频率、占空比、门控 | `clock` | `period_ns`、`duty_cycle_pct`、`gated_periods` |
| 哪些信号从没动过 | `activity` | `dead_signals`、`most_active` |
| 两个 dump 从哪开始不一样 | `diff` | 首个分歧时刻与两侧取值 |

`ascii` 是唯一的"图"，因为它能直接进对话正文，不需要外部查看器。

**泛用优先**：`x`、`fsm`、`transactions`（`--req/--ack`）、`diff` 只认信号和时间，不认协议，任何设计都能用。`axi`、`protocol` 是 AXI 专用加速器，它们存在只是为了让常见总线少几步手工拼装，不是其他命令的前提。

***

## 3. 架构

```
        ┌──────────────────────────────────────────┐
        │ skills/waveform-debug/SKILL.md            │  agent 先读这层，决定调哪条命令
        │ references/methodology.md + commands.md   │
        └──────────────────┬───────────────────────┘
                           │
        ┌──────────────────▼───────────────────────┐
        │ scripts/wf.py → cli.py  15 个子命令        │  JSON 默认，--text 给人看
        └──────────────────┬───────────────────────┘
                           │
        ┌──────────────────▼───────────────────────┐
        │ core.py     WaveformSession               │  查询、事务、AXI、协议、时钟、diff
        │ analysis.py 泛用视图：X、状态机、等待、burst │  不认协议、不认命名
        │ store.py    SignalChanges 并列数组          │  每个信号三个数组 + 值表
        └──────────────────┬───────────────────────┘
                           │
        ┌──────────────────┴───────────────────────┐
        │ backends/                                 │
        │   npi.py  ── pynpi ──▶ FSDB（惰性）        │
        │   vcd.py  ── stdlib ─▶ VCD（全量）         │
        └──────────────────────────────────────────┘
```

只有一层前端（CLI），所以不存在"CLI 和 MCP 行为不一致"这类问题。

### 3.1 后端契约

`ParsedVCD.signals` 是一个 Mapping，值是 `SignalChanges`。VCD 后端解析时全量填满，NPI 后端给 `SignalStore`（按需读取并缓存）。

必须守住的规则：**计数未知时返回 `None`，绝不能当 0**。v1.2 用 `len(signals[name])` 判断常量信号，在惰性后端下会把没读过的活信号全判成常量，`activity` 的 dead 列表直接错。`change_count` / `_is_constant` 因此改成可返回 `None` 的三态判断。

### 3.2 NPI 适配器的难点

- **导入**：pynpi 不在 PyPI，位于 `$VERDI_HOME/share/NPI/python`，`import_npi()` 自动追加该路径。
- **时间单位**：`scale_unit` 返回 `ns` / `1ns` / 数字码，`_resolve_ps_per_unit()` 用正则容错，解析不出按 ns 处理。
- **时间换算顺序**：先转 ps 再四舍五入。曾因 `int(0.4)` 把 0.4ns 变成 0，整份波形的时间轴塌到 0，连带事务、时钟周期、上升沿全部错位。同理查询窗口要用浮点除法，整数除法会把末尾一段截掉（1150ps // 1000 = 1ns，最后 150ps 读不到）。
- **信号发现**：没有可靠的"全信号列表"接口时，用 `top_scope` + `sig_iter`/`scope_iter` 广度遍历，再由扁平名反推模块层级。
- **版本差异**：不同 Verdi 发布版的 Python API 名字不同。适配器所有 NPI 调用集中一处，`doctor --dump-api` 输出本机实际 API 面，按它调整。

### 3.3 假 pynpi

`tests/fake_pynpi/pynpi/` 是一个最小替身：`npisys.init/end`、`waveform.open/close`、`sig_hdl_value_between`、`scale_unit`、`min/max_time`、`top_scope`、`sig_by_name`，数据来自一份 VCD。

这样在没有 Verdi 的 Windows 机器上，NPI 适配器也能被完整验证：同一份数据分别走两个后端，快照、边沿、事务窗口、时钟统计必须逐项相等。上面两个时间 bug 都是这个测试逼出来的。

***

## 4. 协议检查：误报比漏报更贵

agent 会把 `severity: error` 当成结论写进汇报，所以一条误报的代价是整份结论作废。v2.0 修掉两条会批量误报的规则：

| 规则 | 旧实现 | 问题 | 现实现 |
|---|---|---|---|
| 数据稳定 | VALID=1 且 READY=0 期间任何数据变化都算违例 | 拍与 VALID 同时刻变化的数据属于这一拍本身，合法 | 只算严格落在停顿区间内的变化（`stall_start < t < stall_end`） |
| 响应顺序 | 第 i 个 B 对应第 i 个 WLAST 拍 | 突发交错时按序号配对必然错配 | 保持不变量：任意时刻 B 握手数 ≤ 已完成 WLAST 拍数 |

真实 `axi2mem_tb.vcd` 上的效果：write 通道 15489 条"违例"降到 0。`tests/test_protocol_checks.py` 用四个合成 dump 钉住行为——合法的停顿、失败的数据变化、握手沿上的数据变化、B 早于 WLAST，分别得到 0 / 1 / 0 / 1 条。**只降低误报不降低检出力**，这是底线。

***

## 5. 泛用分析层

`analysis.py` 只做"任何设计都成立"的事，因此可以脱离 AXI 使用：

| 函数 | 回答的问题 | 关键处理 |
|---|---|---|
| `x_regions` | 这个信号什么时候是 X/Z，从哪个值进去、出到什么值 | 尾部未闭合区间 `resolved_to: null`，表示到 dump 末尾仍是 X |
| `x_scan` | 全 dump 哪些信号出现过 X，谁最先 | 按首次出现时间排序；干净的信号只做一次线性读，不建对象 |
| `fsm_sequence` | 状态寄存器走了哪些状态、每个停多久 | 相邻同值折叠；宽度 ≤8 打十进制，否则十六进制；默认跳过 `x`（复位值不该算一个状态），`--ignore ''` 可保留 |
| `stall_windows` | 请求拉起但没被接走的区间 | 起点=req 高且 ack 非 1，终点=ack 上升或 req 落下；不需要知道谁是 valid 谁是 ready |
| `handshake_beats` | 握手拍数 + 等待窗口 + 捕获数据 | `transactions` 与 `stall_windows` 的组合视图 |
| `burst_stats` | burst 的拍数分布和总字节 | 统计单位是 burst，不是 beat |
| `toggling_signals` | 哪些信号真的动过（区分线网与常量/参数） | 变化数 >1 才算 |

***

## 6. 存储与性能

### 6.1 为什么换存储

v2.0 每个变化是一个 `SignalChange` 对象，167 万个变化就是 167 万个对象：解析时创建它们、缓存时 pickle 它们、打开时反序列化它们，三处都在付同一笔钱。实测缓存命中只比重新解析快一点点，因为缓存的大头正好是重建这些对象。

v3.0 改成并列数组（`store.py`）：

```
每个信号：
  times    array('q')   int64 皮秒时间
  codes    array('I')   uint32 值编号
  values   list[str]    该信号出现过的所有不同值（通常 2–5 个）
```

对象只在有人真的读某一拍时才现造（`__getitem__` / `__iter__`），所以打开 dump 不再创建任何对象，缓存反序列化成了两次 memcpy。

### 6.2 实测（22.41MB VCD / 671 信号 / 167 万变化 / 475us）

| 操作 | v2.0 | v3.0 | 变化 |
|---|---|---|---|
| 首次打开（解析） | 2.05 秒 | 1.24 秒 | 1.7x |
| 再次打开（命中缓存） | 0.97 秒 | 0.067 秒 | 14x |
| `x --all` 全信号扫 X | 3.41 秒 | 0.23 秒 | 15x |
| 单信号变化序列（clk，4.7 万条） | 0.20 秒 | 0.17 秒 | — |
| 常驻内存 | 173MB | 53MB | 3.2x |
| 缓存文件 | — | 26.5MB | — |

解析本身还快了 1.7 倍，靠的是两件事：`$enddefinitions` 之后走 body 快路径（不再逐行穿过整条 header 的 `startswith` 链），以及不再造对象。

`x --all` 的 15 倍来自两个改动：干净的信号只读值表就跳过（`has_unknown()` 看几个不同值，不看 167 万条变化），脏信号才逐条走区间。

基准脚本 `tests/bench.py` 输出解析、缓存、快照、变化序列、activity、X 扫描的中位数，用来做改前改后对比。

FSDB 后端不缓存、不转换：打开只枚举 scope，取数按信号惰性进行，所以 `info` / `signals` / `activity` 的成本与文件大小基本无关。

***

## 7. 验证清单

| 项 | 状态 |
|---|---|
| 合成 VCD（8 信号 / 1150ps）核心查询 | 通过 |
| 真实 VCD（22.41MB / 671 信号 / 475us） | 通过 |
| npi 适配器与 vcd 后端逐项一致（假 pynpi） | 通过（15 项） |
| 协议检查正反用例 | 通过（4 例） |
| 泛用分析（X 区间、X 排序、状态序列、握手等待） | 通过 |
| CLI 15 子命令端到端 | 通过（含错误路径） |
| 真实 Verdi 机器上的 pynpi | **未验证**，首次上机跑 `doctor --dump-api` 与 `test_backends.py` |
| 内网 FSDB 打开耗时 | **未测**，决定是否需要常驻守护进程 |

***

## 8. 路线

- **v3.1**：`fsm` 支持从状态表映射状态名；事务导出 CSV/JSON；时间书签。
- **v3.2**：FSDB 单次调用开销实测；若打开成本高，加一个透明守护进程（同一 CLI 前置 socket，不改命令）。
- **不做**：GUI 波形查看器、X 传播链逐级追踪——这两个用 Verdi / pynpi 更合适，本项目负责把它们之前的问题筛掉。

***

## 9. 与其它方案的分工

| 场景 | 用什么 |
|---|---|
| 日常问答：值、边沿、事务、X、状态机、违例、时钟、diff | 本项目（Skill 里的 `wf.py`） |
| 与 Verdi GUI 结论对齐、追 X 根因 | `pynpi` 脚本或 Verdi |
| 需要 FST 支持、37 工具全家桶（腾讯 wave-mcp） | 那套需要 pylibfst，只有 Linux x86_64 wheel，适合 WSL 里跑 |
| 需要极强的纯解析性能 | Rust `waveform-mcp`（wellen），Windows 原生，8 个命令 |

本项目不复刻以上工具已做好的解析层，只在"把波形问题缩成时间 + 信号 + 原因"这一层提供它们没有的东西。
