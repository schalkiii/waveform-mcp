# waveform-debug

让 agent 在命令行里直接问仿真波形问题：某个信号在 3.2us 是什么值、这笔 AXI 写突发到底走了几拍、两个 dump 从哪一刻开始不一样。

仓库里是三个东西，共用同一套查询代码：

- `wf.py` —— 命令行入口，零安装，`python3 wf.py <命令> <波形>` 就能用
- `skills/waveform-debug/` —— 给 agent 读的 Skill，说明什么时候该用哪条命令（**主要交付形态**）
- `src/waveform_mcp/server.py` —— 可选的 MCP 前端，只给会调 MCP 工具的客户端用

## 为什么是 CLI + Skill，而不是 MCP

MCP 适合"agent 只有工具调用能力"的客户端，代价是每个工具都要写 schema、要维护服务进程、要装 `mcp` 包。在内网 Unix 上，agent 本来就能执行命令，一条 `python3 wf.py ...` 比一次 JSON-RPC 往返更直接，也不占端口、不需要常驻。

所以优先级是：CLI 是唯一接口，Skill 教 agent 用它，MCP 是想接 IDE 时再加的一层包装。三者行为一致——MCP 的每个工具都直接调 CLI 用的同一个 `WaveformSession`。

## 两个解析后端

| 格式 | 后端 | 依赖 | 说明 |
|---|---|---|---|
| FSDB | `npi` | 本机装了 Verdi，`$VERDI_HOME/share/NPI/python` 下有 `pynpi` | 直读数据库，不转 VCD、不占额外 license；信号按需读取，打开大文件几乎不花时间 |
| VCD | `vcd` | 无，纯 Python 标准库 | Windows 上没有 Verdi 时的兜底；22MB / 671 信号的 dump 约 1.2 秒解析完 |

`wf.py doctor` 会告诉你这台机器实际能用哪个后端；`--backend vcd|npi` 可以强制指定。有 NPI 但没有 `fsdb2vcd` 时也能读 `.fsdb`，只是会多一次转换和落盘。

## 安装

不需要 `pip install`，把仓库拷过去就能跑。Python 3.8+。

```bash
git clone https://github.com/schalkiii/waveform-mcp.git ~/tools/waveform-mcp
python3 ~/tools/waveform-mcp/wf.py doctor
```

想省掉路径，做个软链：

```bash
ln -s ~/tools/waveform-mcp/bin/wf ~/bin/wf    # 之后直接 wf doctor
```

内网机器不能 `git clone` 的话，直接 `scp -r` 整个目录过去即可，没有构建步骤。

### 确认 FSDB 能读

```bash
python3 wf.py doctor
```

关键两行：

```json
"npi":  {"available": true}
"vcd":  {"available": true}
```

`npi.available` 为 false 时，检查 `echo $VERDI_HOME` 是否已设置、`ls $VERDI_HOME/share/NPI/python/pynpi` 是否存在。不同 Verdi 版本的 pynpi 函数名可能不一样，`python3 wf.py doctor --dump-api` 会把本机实际的 API 面打印出来，按它对齐适配器即可（`src/waveform_mcp/backends/npi.py` 里所有 NPI 调用都集中在一处）。

## 用法

命令形式统一是 `wf.py <命令> <波形文件> [参数]`，默认输出 JSON，加 `--text` 给人看。

```bash
V=sim/axi2mem_tb.fsdb

python3 wf.py info         $V                       # 信号数、时间范围、timescale
python3 wf.py signals      $V --match wvalid        # 按短名找信号，自动带出层级全名
python3 wf.py value        $V --signal wdata --at 3.2us
python3 wf.py value        $V --signal wstate --all # 完整变化序列
python3 wf.py watch        $V --signal wvalid wready wdata --window 3.0us 3.4us
python3 wf.py edges        $V --signal clk --edge rising --limit 5
python3 wf.py transactions $V --valid wvalid --ready wready --data wdata --burst
python3 wf.py axi          $V --channel write       # AW+W+B 关联，按阶段拆延迟
python3 wf.py protocol     $V --channel write       # 协议违规
python3 wf.py clock        $V --signal clk
python3 wf.py activity     $V --top 10              # 最活跃信号 + 从没变过的信号
python3 wf.py ascii        $V --signal clk wvalid --from 3.0us --to 3.4us
python3 wf.py diff         $V --other golden.fsdb   # 两个 dump 首个分歧
```

时间参数三种写法都认：`3200`（皮秒）、`3200ps`、`3.2us`。

`ascii` 的输出可以直接贴进对话：

```
                    0.3ns           0.4ns            0.5ns       0.6ns
tb.dut.clk           /‾‾‾‾‾‾‾‾\_______/‾‾‾‾‾‾‾\________/‾‾‾‾‾‾‾\_______
tb.dut.valid_out     _________________/‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾‾\_______________
```

完整参数说明见 `skills/waveform-debug/references/commands.md`。

## 挂成 Skill

把 `skills/waveform-debug` 整个目录拷到 agent 的 skills 目录即可，常见位置：

- `~/.claude/skills/waveform-debug/`
- `~/.agents/skills/waveform-debug/`
- 各运行时自己的 `skills/` 目录

Skill 正文只写"什么时候用、先跑哪条"，不写死路径；agent 通过 `wf doctor` 自己确认环境。仓库路径可以用环境变量固定，免得每次都写全路径：

```bash
export WAVEFORM_MCP_HOME=~/tools/waveform-mcp
```

## 挂成 MCP（可选）

只在客户端不会执行命令、只会调 MCP 工具时才需要。需要 `pip install "mcp>=2.0"`（已验证 2.3.0）。

Claude Desktop / Cursor / Cline 的配置都是同一段：

```json
{
  "mcpServers": {
    "waveform-debug": {
      "command": "python3",
      "args": ["/home/you/tools/waveform-mcp/src/waveform_mcp/server.py"]
    }
  }
}
```

Windows 上把 `python3` 换成 `python`，路径换成 `D:\\workspace\\waveform_mcp\\src\\waveform_mcp\\server.py`。

15 个工具：`load_waveform`、`close_session`、`check_environment`、`waveform_info`、`list_signals`、`read_values`、`watch_signals`、`find_edges`、`find_transactions`、`analyze_axi`、`check_protocol`、`analyze_clock`、`signal_activity`、`render_ascii_wave`、`diff_waveforms`。和 CLI 的 13 个子命令一一对应，多出来的两个是会话管理。

## 测试

```bash
cd waveform_mcp
python3 tests/test_core.py            # 解析与查询
python3 tests/test_backends.py        # npi 适配器 vs VCD 后端，用假 pynpi 对比
python3 tests/test_protocol_checks.py # 协议检查的正面与反面用例
python3 tests/test_e2e.py             # CLI 全流程
python3 tests/test_e2e.py --real      # 附带 22MB 真实 dump 冒烟
python3 tests/test_server.py          # 可选 MCP 前端
```

`test_backends.py` 用 `tests/fake_pynpi/` 里的假 `pynpi` 包，在没有 Verdi 的机器上也能验证适配器的时间换算和取值逻辑（把同一份 VCD 当 FSDB 喂进去，两边结果必须逐项一致）。

## 已知边界

- FSDB 走 `pynpi`，不同 Verdi 版本的 Python API 有差异，适配器是运行时探测 + 明确报错，不猜。
- `find_transactions` 以 `valid` 上升沿为一笔事务。AXI 合法突发会持续拉高 `valid` 多拍，这种情况用 `--burst` 按 `wlast` 合并，`beat_count` / `bytes` 由合并结果给出。
- 协议检查只覆盖几条硬规则（数据在停顿期间稳定、响应不早于 WLAST、零宽 valid 脉冲），不是完整的 AXI 断言库，定位到可疑点后仍建议用 Verdi 复核。
- 需要图形化看波形、总线解码、追 X 传播链，用 Verdi 或直接写 `pynpi` 脚本，本项目不替代它们。

## 目录

```
wf.py                    零安装入口
bin/wf                   shell 软链启动器
src/waveform_mcp/
  core.py                WaveformSession：所有查询逻辑
  model.py               SignalStore：FSDB 信号的按需读取
  backends/vcd.py        VCD 解析 + fsdb2vcd 兜底
  backends/npi.py        pynpi 适配器
  cli.py                 13 个子命令
  server.py              可选 MCP 前端（15 个工具）
skills/waveform-debug/   Skill（SKILL.md + references/commands.md）
docs/DESIGN.md           设计与后续规划
tests/                   五套测试 + 假 pynpi
```

## License

MIT
