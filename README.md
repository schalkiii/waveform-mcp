# waveform-debug

让 agent 在命令行里直接问仿真波形问题：某个信号在 3.2us 是什么值、这笔握手卡了多久、X 从哪一拍开始、状态机走了哪条路、两个 dump 从哪一刻起不一样。

整个仓库就是一个 Skill：**把 `skills/waveform-debug` 目录拷到哪台机器都能跑**，不需要 `pip install`，不需要装 `mcp`，不需要常驻进程。Python 3.8+，VCD 只用标准库，FSDB 走 Verdi 自带的 `pynpi`。

## 目录

```
skills/waveform-debug/
  SKILL.md                什么时候该用哪条命令（agent 先读这个）
  references/
    methodology.md        故障类型 → 命令的排查方法，含典型路径
    commands.md           15 个子命令的每个参数和输出字段
  scripts/
    wf.py                 入口：python3 wf.py <命令> <波形>
    waveform_debug/
      cli.py              15 个子命令，默认 JSON，--text 给人看
      core.py             WaveformSession：解析、取值、边沿、事务、AXI、协议、时钟、diff
      analysis.py         泛用分析：X 区间、状态机序列、握手等待、burst 统计
      store.py            每个信号的变化用并列数组存，打开快、占内存小
      model.py            FSDB 信号的按需读取
      backends/vcd.py     纯标准库 VCD 解析
      backends/npi.py     pynpi 适配器（所有 NPI 调用集中在这里）
wf.py                     仓库根的转发壳，`python3 wf.py ...` 在仓库根也能用
tests/                    六套测试 + 假 pynpi + 性能基准
docs/DESIGN.md            设计与实测数据
```

## 安装

```bash
git clone https://github.com/schalkiii/waveform-mcp.git ~/tools/waveform-debug
python3 ~/tools/waveform-debug/skills/waveform-debug/scripts/wf.py doctor
```

内网机器不能 clone 的话，`scp -r skills/waveform-debug` 过去就行，目录自包含。挂成 Skill 就是把 `waveform-debug` 整个目录放进 agent 的 skills 目录（`~/.claude/skills/`、`~/.agents/skills/`，或各运行时自己的位置）。

## 两个解析后端

| 格式 | 后端 | 依赖 | 说明 |
|---|---|---|---|
| FSDB | `npi` | 本机装了 Verdi，`$VERDI_HOME/share/NPI/python` 下有 `pynpi` | 直读数据库，不转 VCD、不占额外 license；信号按需读取 |
| VCD | `vcd` | 无，纯标准库 | Windows 上没有 Verdi 时的兜底；22MB / 671 信号 / 167 万变化约 1.2 秒解析完 |

`wf.py doctor` 告诉你这台机器实际能用哪个后端，`--backend vcd|npi` 可以强制指定。`npi.available` 为 false 时查 `echo $VERDI_HOME`、`ls $VERDI_HOME/share/NPI/python/pynpi`；不同 Verdi 版本函数名有差异，`wf.py doctor --dump-api` 会打印本机实际的 API 面，按它对齐适配器。

## 用法

形式统一是 `wf.py <命令> <波形文件> [参数]`，默认输出 JSON，加 `--text` 给人看。

```bash
V=sim/axi2mem_tb.fsdb

python3 wf.py info         $V                       # 信号数、时间范围、timescale
python3 wf.py signals      $V --match wvalid        # 按短名找信号，自动带出层级全名
python3 wf.py value        $V --signal wdata --at 3.2us
python3 wf.py value        $V --signal wstate --all # 完整变化序列
python3 wf.py watch        $V --signal wvalid wready wdata --window 3.0us 3.4us
python3 wf.py edges        $V --signal clk --edge rising --limit 5
python3 wf.py transactions $V --req wvalid --ack wready --data wdata --burst
python3 wf.py x            $V --all                 # 全信号扫 X/Z，按首次出现排序
python3 wf.py x            $V --signal wdata        # 单信号 X 区间：何时进、何时出、出到什么值
python3 wf.py fsm          $V --signal ctrl_state   # 状态序列：状态、进入时刻、停留时长
python3 wf.py axi          $V --channel write       # AW+W+B 关联，按阶段拆延迟
python3 wf.py protocol     $V --channel write       # 协议违规
python3 wf.py clock        $V --signal clk
python3 wf.py activity     $V --top 10              # 最活跃信号 + 从没变过的信号
python3 wf.py ascii        $V --signal clk wvalid --from 3.0us --to 3.4us
python3 wf.py diff         $V --other golden.fsdb   # 两个 dump 首个分歧
```

时间参数三种写法都认：`3200`（皮秒）、`3200ps`、`3.2us`。

`transactions` 的 `--req/--ack` 和 `--valid/--ready` 是同一组参数的两个名字，两套叫法都行；给了 ack 就会额外输出 `stalls`（请求拉起但没被接走的区间）和最长等待。

`ascii` 的输出可以直接贴进对话：

```
                    0.3ns           0.4ns            0.5ns       0.6ns
tb.dut.clk           /‾‾‾‾‾‾‾‾\_______/‾‾‾‾‾‾‾\________/‾‾‾‾‾‾‾\_______
tb.dut.valid_out     _________________/‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾\_______________
```

完整参数见 `skills/waveform-debug/references/commands.md`，排查方法见 `references/methodology.md`。

## 速度

同一个 22.41MB / 671 信号 / 167 万变化的 VCD（Verdi 的 dump 通常更大，但规律一样）：

| 操作 | 时间 |
|---|---|
| 首次打开（解析 + 写缓存） | 1.2 秒 |
| 再次打开（命中缓存，放在 dump 旁边的 `.waveform_cache`） | 0.07 秒 |
| `x --all` 全信号扫 X | 0.2 秒 |
| 单信号快照 / 边沿 / 时钟统计 / activity | 毫秒级 |
| 常驻内存 | 53MB |

缓存的键是「绝对路径 + 修改时间 + 大小」，dump 一改就自动重解析。`--no-cache` 可以跳过缓存，缓存格式变了会自己作废，不用手工删。

## 测试

```bash
python3 tests/test_core.py             # 解析与查询
python3 tests/test_backends.py         # npi 适配器 vs vcd 后端（假 pynpi 逐项对比，15 项）
python3 tests/test_protocol_checks.py  # 协议检查的正面与反面用例
python3 tests/test_analysis.py         # X 区间、状态机、握手等待
python3 tests/test_e2e.py [--real]     # CLI 全流程，--real 加 22MB 真实 dump
python3 tests/test_real_vcd.py <dump>  # 真实文件上的正确性与耗时
python3 tests/bench.py [<dump>]        # 性能基准，输出解析/缓存/查询各项中位数
```

`test_backends.py` 用 `tests/fake_pynpi/` 里的假 `pynpi` 包，没有 Verdi 的机器也能验证适配器的时间换算和取值逻辑：同一份 VCD 当 FSDB 喂进去，两边结果必须逐项一致。

## 已知边界

- FSDB 走 `pynpi`，不同 Verdi 版本的 Python API 有差异，适配器是运行时探测 + 明确报错，不猜。真实 Verdi 机器上第一次跑请先 `doctor --dump-api`。
- `find_transactions` 以请求信号上升沿为一笔事务。合法突发会持续拉高请求信号多拍，这种情况用 `--burst` 按最后一拍合并，`beat_count` / `bytes` 由合并结果给出。
- 协议检查只覆盖几条硬规则（数据在停顿期间稳定、响应不早于最后一拍、零宽 valid 脉冲），不是完整的 AXI 断言库，定位到可疑点后仍建议用 Verdi 复核。
- `axi` 是 AXI 专用加速器，其余命令（`x`、`fsm`、`transactions`、`diff` …）不依赖它，任何设计都能用。
- 需要图形化看波形、总线解码、X 传播链逐级溯源，用 Verdi 或直接写 `pynpi` 脚本。

## License

MIT
