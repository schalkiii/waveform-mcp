# waveform-debug 设计文档

> 版本：2.0
> 日期：2026-12-13
> 仓库：https://github.com/schalkiii/waveform-mcp
> 一句话：让 agent 用一条命令问到波形的答案，而不是拿到一堆原始跳变。

***

## 1. 为什么重做 v1.2

v1.2 是"32 个 MCP 工具 + 纯 Python VCD 解析 + fsdb2vcd 转换"。三条实测结论推翻了它：

| 实测 | 数字 | 结论 |
|---|---|---|
| 本项目解析 22.41MB / 671 信号 / 167 万变化的 VCD | 1.18–1.43 秒（首次冷盘 12.5 秒），峰值 173MB | 解析层不是瓶颈，但也不值得继续优化 |
| Rust `waveform-mcp`（wellen）读同一文件 | 打开 0.11 秒，全信号列表 0.109 秒，峰值 64.5MB | 解析层已被现成工具全面超越 |
| FSDB 走 `fsdb2vcd` 再解析 | 多一次落盘 + 全量转换 | 有 Verdi 却不用 NPI 是浪费 |

所以 v2.0 做三件事：**换后端**（FSDB 直读 NPI，VCD 保留纯标准库兜底）、**砍工具**（32 → 13 个子命令 / 15 个 MCP 工具）、**换形态**（从 MCP Server 改成 Skill + 零安装 CLI，MCP 降级为可选）。

理由：用户实际用在研发内网 Unix 上，机器有 Verdi 和 pynpi，agent 本来就能执行命令。一份 CLI 加一份说明，比让 agent 走 JSON-RPC 更直接，也不用维护常驻进程和 `mcp` 依赖。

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
| 这笔握手的起止和数据 | `transactions` | `start/end/duration`、`data` |
| 这笔 AXI 传输慢在哪一段 | `axi` | `latency_aw_to_w`、`w_burst`、`wlast_to_b` |
| 有没有违例 | `protocol` | `type`、`time_ns`、`description` |
| 时钟频率、占空比、门控 | `clock` | `period_ns`、`duty_cycle_pct`、`gated_periods` |
| 哪些信号从没动过 | `activity` | `dead_signals`、`most_active` |
| 两个 dump 从哪开始不一样 | `diff` | 每个信号的首个分歧时刻与两侧取值 |

`ascii` 是唯一的"图"，因为它能直接进对话正文，不需要外部查看器。

***

## 3. 架构

```
            ┌──────────────────────────────┐
            │  skills/waveform-debug       │  agent 读这一层决定调哪条命令
            └──────────────┬───────────────┘
                           │
        ┌──────────────────▼──────────────────┐
        │ wf.py / cli.py   13 个子命令         │  JSON 默认，--text 给人看
        └──────────────────┬──────────────────┘
                           │
        ┌──────────────────▼──────────────────┐        ┌────────────────────┐
        │ core.py  WaveformSession            │◀───────│ server.py          │
        │ 查询、事务、AXI、协议、时钟、diff     │        │ 可选 MCP 前端 15 工具│
        └──────────────────┬──────────────────┘        └────────────────────┘
                           │
        ┌──────────────────┴──────────────────┐
        │ backends/                           │
        │   npi.py  ── pynpi ──▶ FSDB（惰性）  │
        │   vcd.py  ── stdlib ─▶ VCD（全量）   │
        └─────────────────────────────────────┘
```

三个前端共用 `WaveformSession`，所以 CLI、MCP、Skill 里写的命令不会出现行为漂移。

### 3.1 后端契约

`ParsedVCD.signals` 是一个 Mapping。VCD 后端给普通 dict（解析时已全量物化），NPI 后端给 `SignalStore`（按需读取并缓存）。

这条契约带来一个必须守住的规则：**计数未知时返回 `None`，绝不能当 0**。v1.2 用 `len(signals[name])` 判断常量信号，在惰性后端下会把没读过的活信号全判成常量，`activity` 的 dead 列表直接错。

`change_count` / `_is_constant` 因此改成可返回 `None` 的三态判断。

### 3.2 NPI 适配器的难点

- **导入**：pynpi 不在 PyPI，位于 `$VERDI_HOME/share/NPI/python`，`import_npi()` 自动追加该路径。
- **时间单位**：`scale_unit` 返回 `ns` / `1ns` / 数字码，`_resolve_ps_per_unit()` 用正则容错，解析不出按 ns 处理。
- **时间换算顺序**：先转 ps 再四舍五入。曾因 `int(0.4)` 把 0.4ns 变成 0，整份波形的时间轴塌到 0，连带事务、时钟周期、上升沿全部错位。同理查询窗口要用浮点除法，整数除法会把末尾一段截掉（1150ps // 1000 = 1ns，最后 150ps 读不到）。
- **信号发现**：没有可靠的"全信号列表"接口时，用 `top_scope` + `sig_iter`/`scope_iter` 广度遍历，再由扁平名反推模块层级。
- **版本差异**：不同 Verdi 发布版的 Python API 名字不同。适配器所有 NPI 调用集中一处，`doctor --dump-api` 输出本机实际 API 面，按它调整。

### 3.3 假 pynpi

`tests/fake_pynpi/pynpi/` 是一个最小替身：`npisys.init/end`、`waveform.open/close`、`sig_hdl_value_between`、`scale_unit`、`min/max_time`、`top_scope`、`sig_by_name`，数据来自一份 VCD。

这样在没有 Verdi 的 Windows 机器上，NPI 适配器也能被完整验证：同一份数据分别走两个后端，快照、边沿、事务窗口、时钟统计必须逐项相等。这比"上机再看"早发现问题——上面两个时间 bug 都是这个测试逼出来的。

***

## 4. 协议检查：误报比漏报更贵

agent 会把 `severity: error` 当成结论写进汇报，所以一条误报的代价是整份结论作废。

v2.0 修掉两条会批量误报的规则：

| 规则 | 旧实现 | 问题 | 现实现 |
|---|---|---|---|
| 数据稳定 | VALID=1 且 READY=0 期间任何数据变化都算违例 | 拍与 VALID 同时刻变化的数据属于这一拍本身，合法 | 只算严格落在停顿区间内的变化（`stall_start < t < stall_end`） |
| 响应顺序 | 第 i 个 B 对应第 i 个 WLAST 拍（两个列表各截断到 100 条） | 突发交错时按序号配对必然错配 | 保持不变量：任意时刻 B 握手数 ≤ 已完成 WLAST 拍数 |

真实 `axi2mem_tb.vcd` 上的效果：write 通道 15489 条"违例"降到 0。同时 `tests/test_protocol_checks.py` 用四个合成 dump 钉住行为——合法的停顿、失败的数据变化、握手沿上的数据变化、B 早于 WLAST，各自必须分别得到 0 / 1 / 0 / 1 条。**只降低误报不降低检出力**，这是这条规则的底线。

***

## 5. 事务与突发

`find_transactions` 以 `valid` 上升沿为一笔事务，结束时间在给了 `ready` 时取握手时刻，否则取 `valid` 拉低时刻。

AXI 的合法突发会把 `valid` 连续拉高多拍，此时"每上升沿一笔"等于"每个突发一笔"。`--burst` 按 `last` 拍切分，给出 `beat_count`、`bytes`、`data_values`，未闭合的尾段标 `complete: false` 并附 `note` 说明可能是 dump 里没有 WLAST 或 WLAST 没被判为 1。

`bytes` 优先按 `strb` 的置位数累加；没有 strobe 时按 `数据位宽/8 × 拍数` 估算。曾因把捕获字段硬编码成 `last`/`strb`/`data` 而拿不到值（实际键是 `wlast`/`wstrb`/`wdata`），字节数恒为 0，现按叶名后缀匹配。

***

## 6. 性能

| 操作 | 22.41MB VCD，671 信号，167 万变化 |
|---|---|
| 解析（含缓存写入） | 0.8–1.4 秒 |
| 命中 pickle 缓存 | 0.76 秒（总量小时提速有限，小文件才是缓存的主场） |
| 单信号快照 | 亚毫秒 |
| 全信号列表 | 亚毫秒 |
| `activity`（遍历全部变化） | 约 1 秒 |
| 峰值内存 | 173MB |

FSDB 后端不缓存、不转换：打开只枚举 scope，取数按信号惰性进行，所以 `info` / `signals` / `activity` 的成本与文件大小基本无关，代价是每个新信号的首次读取要走一次 NPI 查询。

***

## 7. 验证清单

| 项 | 状态 |
|---|---|
| 合成 VCD（8 信号 / 1150ps）核心查询 | 通过 |
| 真实 VCD（22.41MB / 671 信号 / 475us） | 通过 |
| npi 适配器与 vcd 后端逐项一致（假 pynpi） | 通过（15 项） |
| 协议检查正反用例 | 通过（4 例） |
| CLI 13 子命令端到端 | 通过（12 项，含错误路径） |
| MCP 15 工具 stdio | 通过（10 项） |
| 真实 Verdi 机器上的 pynpi | **未验证**，首次上机跑 `doctor --dump-api` 与 `test_backends.py` |
| 内网 FSDB 打开耗时 | **未测**，决定是否需要常驻守护进程 |

***

## 8. 路线

- **v2.1**：FSDB 单次调用开销实测；若打开成本高，加一个透明守护进程（同一 CLI 前置 socket，不改命令）。
- **v2.2**：FSM 状态提取、事务导出 CSV/JSON、时间书签。
- **不做**：GUI 波形查看器、X 传播链追踪——这两个用 Verdi / pynpi 更合适，本项目负责把它们之前的问题筛掉。

***

## 9. 与其它方案的分工

| 场景 | 用什么 |
|---|---|
| 日常问答：值、边沿、事务、违例、时钟、diff | 本项目（`wf.py` 或 Skill） |
| 与 Verdi GUI 结论对齐、追 X 根因 | `pynpi` 脚本或 Verdi |
| 需要 FST 支持、37 工具全家桶（腾讯 wave-mcp） | 那套需要 pylibfst，只有 Linux x86_64 wheel，适合 WSL 里跑 |
| 需要极强的纯解析性能 | Rust `waveform-mcp`（wellen），Windows 原生，8 个命令 |

本项目不复刻以上工具已做好的解析层，只在"AXI / 协议语义"这一层提供它们没有的东西。
