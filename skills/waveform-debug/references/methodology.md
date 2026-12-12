# 波形排查方法学

这份文档和具体设计无关：不管你在调 AXI、SPI、自定义流水线还是状态机，
故障都能归到下面几类之一。先分类，再选命令，比"打开波形到处看"快得多。

## 0. 先做三件事

```bash
python3 <skill>/scripts/wf.py doctor               # 后端可用性
python3 <skill>/scripts/wf.py info dump.fsdb       # 信号数、时间范围、timescale
python3 <skill>/scripts/wf.py signals dump.fsdb --match <关键词>
```

`info` 里的 `max_time_ns` 就是你后面所有时间的上界；`timescale` 决定了
"1 拍 = 多少 ns"。不先确认这两个数，后面写的时间点很容易差一个数量级。

## 1. 故障分类表

| 现象 | 优先命令 | 判断依据 |
|---|---|---|
| 某信号的值不对 | `value --at` + `value --all` | 值从哪一刻开始错、错之前最后一次正确值是什么 |
| 少了一笔传输 | `transactions --req --ack` | `beats` 少于预期；再看 `stalls` |
| 多了一笔传输 | `transactions` + `edges` | 有没有窄脉冲式的 valid |
| 卡住不动 | `watch --window`、`clock`、`activity` | 时钟是否还在跳、valid 是否一直高、ready 是否一直低 |
| 信号是 X/Z | `x`（单信号）或 `x --all` | X 从哪来、什么时候消失、消失时被谁覆盖 |
| 状态机走错 | `fsm` | 状态序列、每步停留时长、有没有非法跳转 |
| 两个版本行为不同 | `diff --other` | 每个信号的首个分歧时刻和两侧取值 |
| 不确定哪里出问题 | `activity --top` | 谁在动、谁从没动过（可能没接上） |

## 2. 典型路径

### 2.1 值不对

```bash
wf value dump.fsdb --signal rdata --all          # 整条变化序列
wf watch dump.fsdb --signal rdata rvalid rready --window 3.1us 3.3us
```

看 `--all` 的输出，找"第一个偏离预期的时刻"。然后以那个时刻为中心开一个
几百 ns 的窗口，把相关握手信号一起看。**不要一上来就截 10us 的窗口**，
ASCII 和事件列表都会糊掉。

### 2.2 手握手卡住

```bash
wf transactions dump.fsdb --req req --ack ack --max 5
wf clock dump.fsdb --signal clk
```

`transactions` 输出里的 `stalls`（`--text` 模式下会显示）给出每次等待的起止
时间。如果 `stall_count` 很大而 `beats` 很小，说明对端长期不接：
用 `clock` 确认时钟还在跑，再顺着 `ack` 往上找谁该拉高它。

### 2.3 X 传播

```bash
wf x dump.fsdb --all --max 20          # 谁最先出现 X
wf x dump.fsdb --signal <那个信号>      # X 区间和退出点
```

`x --all` 按"首次出现时间"排序，第一个出现的通常是源头，后面的是被感染的。
如果所有信号都在 0ns 就有 X，那是复位前的正常状态，看 `resolved` 字段
（什么时候被消掉）。

### 2.4 状态机

```bash
wf fsm dump.fsdb --signal ctrl_state
wf fsm dump.fsdb --signal ctrl_state --ignore ''    # 连 X 状态一起看
```

输出是 `state / entry_time / dwell`。关注三件事：有没有不该出现的状态、
某个状态的停留时间是否异常长（说明在等条件）、两次相同状态之间有没有
被别的状态打断（毛刺）。

### 2.5 两版对比

```bash
wf diff dump.fsdb --other golden.fsdb
wf diff dump.fsdb --from 1us --to 2us --signal rdata   # 同一份内部的时段对比
```

`diff --other` 只报每个信号的首个分歧点，所以第一个输出基本就是根因候选，
后面的多半是它的下游。

## 3. 时间与单位

- 内部一律皮秒；输入接受 `3200`（ps）、`3200ps`、`3.2us`、`-50ps`
- 输出同时给 `*_ps` 和 `*_ns`，向人汇报用 ns
- 窗口写作 `--window 3.0us 3.4us`，也接受 `3.0us-3.4us`

## 4. 什么时候该换工具

| 情况 | 换什么 |
|---|---|
| 要在波形上画框、看总线、比对两次仿真的波形形状 | Verdi GUI |
| 要追 X 的来源栈（哪个 always 块没赋值） | Verdi 的 X-trace 或 `pynpi` 脚本 |
| 要把事务导出成表格做统计 | 本工具先 `transactions` 存 JSON，再自己算 |
| 要断言级检查（覆盖所有 AXI 规则） | 仿真里的 SVA，不是 dump 后分析 |

本工具的定位是"在打开 GUI 之前把问题缩小到一个信号、一段时间"。

## 5. 汇报模板

```text
现象：rdata 在 3.21us 读到 0xDEAD0000，期望 0xDEADBEEF
证据：wf value --signal rdata --all → 3.21us 由 0xDEADBEEF 变为 0xDEAD0000
      同时 wstrb 在该拍为 0x3（只写低 16 位）
判断：写掩码导致高半字未更新
下一步：查 wstrb 生成逻辑（u_dut/u_write_ctrl）
```

给出时间、信号全路径、两侧取值、以及你判断的下一步——这四样齐了，
接手的人不用重看波形。
