# wf.py 命令参考

用法：`python3 <skill>/scripts/wf.py <命令> <波形文件> [参数]`。
默认输出 JSON；`--text` 输出给人看的文本。通用参数：

- `--backend {auto,vcd,npi}` 强制后端（默认按扩展名和可用性自动选）
- `--no-cache` 跳过 VCD 解析缓存
- `--text` 人类可读输出

失败时向 stderr 打印一行 JSON（`{"error": ..., "detail": ...}`）并以退出码 2 结束，
不会抛 traceback。

## doctor

`wf doctor [--dump-api] [--sample FILE] [--text]`

| 字段 | 含义 |
|---|---|
| `backends.vcd.available` | 恒为 true（纯标准库） |
| `backends.npi.available` | pynpi 可导入，即本机能直读 FSDB |
| `backends.npi.fsdb2vcd` | FSDB→VCD 兜底转换器路径，没有则为 null |
| `npi_api` | 加 `--dump-api` 时打印本机实际 pynpi API 面 |
| `sample` | 加 `--sample` 时附带一次打开耗时与信号数 |

## info

`wf info <file>`

`signal_count`、`module_count`、`max_time_ps`、`max_time_ns`、`timescale`、
`source_format`、`backend`、`materialized_signals`（FSDB 惰性读取，已读信号数）、`modules`。

## signals

`wf signals <file> [--match 片段] [--mode {auto,exact,suffix,contains,regex}] [--module 作用域] [--limit N] [--keep-constants]`

不给 `--match` 时列出信号；给了就按相关度排序，默认过滤常量和参数。
返回 `{"count", "returned", "signals":[{"name","width"}]}`。`--limit 0` 表示全部。

## value

`wf value <file> --signal 名 [名 ...] [--at 时刻 ...] [--all] [--limit N]`

- 默认：按 `--at` 给时刻快照（省略时取仿真结束时刻）
- `--all`：给出每个信号的完整变化序列
- 时刻写法：`950ps`、`1.15ns`、`3.2us`、`-50ps`，裸整数按皮秒

快照形状：`{"time_ps","time_ns","signals":{"<名>":{"bin","hex","dec","value"}}}`。
名字写错时该条目变成 `{"error": "signal '...' not found"}`，不影响其它信号。

## watch

`wf watch <file> --signal 名 [名 ...] [--trigger 名] [--window START END] [--trigger-on {first,any}] [--max N]`

三种模式：

1. `--trigger sig`：`sig` 每个上升沿一个事件，其它信号在该时刻采样
2. 无 trigger + `--trigger-on first`（默认）：只在第一个信号变化时出事件
3. 无 trigger + `--trigger-on any`：任一信号变化都出事件

`--window` 限定绝对时间范围，也接受 `100ns-300ns`。
返回 `{"count","events":[{"time_ps","time_ns","signals":{...},"triggered_by"}]}`，
`count` 就是返回的事件数，`triggered_by` 标明这次是哪个信号触发的。

## edges

`wf edges <file> --signal 名 [--edge {both,rising,falling}] [--from 时刻] [--to 时刻] [--window START END] [--scan N] [--limit N]`

`--scan` 是扫描的变化数上限。返回 `{"signal","count","edges":[{"time_ps","time_ns","edge","from_value","to_value"}]}`。

## transactions

`wf transactions <file> --req 名 --ack 名 [--data 名 ...] [--max N] [--burst]`

`--valid`/`--ready` 是 `--req`/`--ack` 的同义写法，信号名没有任何协议含义，
任何"请求/接受"对都可以喂进来。

每笔事务给 `start_time_ps`、`end_time_ps`、`duration_ns`、`data`（完成时刻采样的值）、
`complete`。`--burst` 追加：

- `bursts`：按 last 拍合并，含 `beat_count`、`bytes`、`data_values`；未闭合的尾段
  带 `complete:false` 和 `note`
- `stats`：`count`、`complete_count`、`duration_{min,avg,max}_ns`、`gap_*_ns`、`total_time_ns`
- `burst_stats`：`beats_{min,avg,max}`、`bytes_total`、`bytes_avg`（统计单位是 burst）

给了 `--ack` 时另有两项：

- `stalls`：请求已拉起但没被接走的区间，`{start_time_ns, end_time_ns, wait_ns}`，
  结束条件是 ack 上升或请求撤下，先到者为准
- `stall_count`：等待窗口个数

最长等待和首个等待时刻也会出现在 `--text` 的文本输出里。

## x

`wf x <file> [--signal 名 ...] [--all] [--limit N] [--max N]`

- 给 `--signal`：列出这些信号的 X/Z 区间（起点、终点、持续、进入值、退出值）
- 给 `--all`（或不给 `--signal`）：扫描全部信号，按首次出现时间排序，
  返回 `{"scanned_signals","signals_with_x","hits":[...]}`

`--limit` 是每信号保留的区间数，`--max` 是 `--all` 时报告的信号数上限。
尾部未闭合的区间 `resolved_to` 为 null。

## fsm

`wf fsm <file> --signal 状态寄存器 [--limit N] [--ignore "x,..."]`

把状态寄存器当成标签序列：`{"signal","width","states_seen","transitions","sequence":[{"state","raw","entry_time_ns","dwell_ns"}]}`。
宽度 ≤ 8 位按十进制标签，更宽用十六进制；`--ignore` 里的标签直接跳过
（默认跳过 `x`，要看 X 状态传 `--ignore ''`）。

## axi

`wf axi <file> [--channel {write,read,all}] [--prefix PREFIX] [--max N]`

write 关联 AW → W 拍 → B，给出分段延迟：`latency_aw_to_w_ns`、`latency_w_burst_ns`、
`latency_wlast_to_b_ns`、`latency_total_ns`；read 关联 AR → R 拍。
`--prefix w` 可按信号前缀只分析单通道。这是 AXI 专用加速器，
其余命令都不依赖它。

## protocol

`wf protocol <file> [--channel {write,read}] [--valid 名 --ready 名] [--limit N]`

给 `--valid/--ready` 时检查任意握手：valid 拉高期间不许撤、数据在 ready 低时不许变。
不给时套 AXI 通道规则（数据稳定、响应不早于 WLAST、零宽 valid 脉冲）。
违规项含 `type`、`time_ps`、`time_ns`、`description`、`severity`。

## clock

`wf clock <file> [--signal 名]`

`period_ns`、`frequency_mhz`、`duty_cycle_pct`、`rising_edges`、`falling_edges`、
`gated_periods`（超过 1.5 个周期的空档，即门控或停摆）、`max_jitter_ns`。
不给 `--signal` 时自动挑翻转最快的时钟类信号。

## activity

`wf activity <file> [--module 作用域] [--top N]`

`total_signals`、`total_changes`、`avg_changes_per_signal`、`most_active`（含
`changes`、`changes_per_us`）、`dead_signals`（从未变化，可能没接或死逻辑）。
常量与参数会出现在 dead 列表里，属正常。

## ascii

`wf ascii <file> --signal 名 [名 ...] [--from 时刻] [--to 时刻] [--width N]`

返回 `{"from_ns","to_ns","drawing"}`。时间轴首尾刻度就是窗口边界，可直接贴进回复。

## diff

`wf diff <file> [--other 文件] [--signal 名 ...] [--from 时刻 --to 时刻] [--match 片段] [--limit N]`

- 给 `--other`：逐信号比较两份 dump，报每个信号的首个分歧（时刻与两侧取值）
- 不给 `--other`：同一份内部两个时刻之间，哪些信号变了

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 正常返回 |
| 2 | 参数或输入错误（文件不存在、信号不存在、时间格式不对、后端不可用） |
