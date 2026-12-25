<!-- 中文对照稿，与 DEV-POST-EN.md 逐节对应。正式提交只发英文稿（英文才评奖）。
     无令牌不发帖；真实 Sentry 事件 PYTHON-1/PYTHON-2 已回读、4 张本地证据图已落盘（标注非 UI 截图）。 -->

# 我的赏金管线 agent 说「全绿」，它的 traces 里却藏着 6 个它从没汇报的静默失败

*本文投稿 Sentry Agent Tracing Challenge。*

## 我做了什么（What I Built）

我跑一条小赏金管线：agent 扫挑战板、建作品、回报状态。这条管线里
贵的失败从来不是崩溃，而是**静默失败**——运行报绿，实际上什么都没落地：

1. 任务标着 `submitted`，背后没有任何证据（无 gate-check 通过、无
   复检文件、无平台回读）。
2. 截止时间没带时区，被默默按 UTC 算——对 PST 截止就是 8 小时误差。
3. 来源 API 返回 503，被吞成空列表，汇报成「今天没有新赏金」。
4. 同一份 brief 每轮重复总结，token 白烧。

所以我建了 **PipelineSilentFailureAuditor**：唯一职责是审计「已经声称
做完」的工作。它扫三个管线来源、核每个声称完成的任务的证据、解析每个
截止、总结每份 brief。然后我用 Sentry Agent Tracing 在同一队列上追踪
两个版本：

- **v1 天真版**——信状态字段、吞工具错误、假设 UTC、无总结缓存。
- **v2 修复版**——证据闸、拒绝猜时区、错误上浮+重试一次、内容哈希
  总结缓存。

队列是合成 fixture（9 个任务、名字全虚构），形状镜像上面的真实失败
模式，含一个首扫必挂的来源。透明说明：本版「模型」是确定性本地
planner（`mock-planner-v1`），token 数是按文本长度估算，不是托管 LLM
账单。追踪形状（`invoke_agent` → `chat`/`execute_tool` 兄弟 span、
conversation ID、token 与工具属性）与托管模型一致。

## 演示（Demo）

运行记录（同一队列两版；真实 Sentry 事件 PYTHON-1、PYTHON-2 已在 UI 回读，4 张本地证据图已落盘）：

```text
$ python3 agent/pipeline_auditor.py --mode both
[v1] verdict: ALL GREEN (naive: status fields trusted)
[v1] tasks=6 tool_calls=15 broken=1 model_calls=7 tokens_in=146 tokens_out=147 wasted=45 caught=0 missed=3
[v2] verdict: 6 silent failures caught
[v2] tasks=9 tool_calls=22 broken=1 model_calls=8 tokens_in=166 tokens_out=169 wasted=0 caught=6 missed=0
```

自己复现：

```bash
pip install -r agent/requirements.txt
read -rsp 'Sentry DSN (hidden): ' SENTRY_DSN && echo && export SENTRY_DSN SENTRY_ENV=challenge  # DSN 绝不打进 shell 历史
python3 agent/pipeline_auditor.py --mode both; unset SENTRY_DSN SENTRY_ENV
python3 -m unittest discover -s tests -v
```

不设 `SENTRY_DSN` 时同一代码走本地捕获 transport，把 span envelope
原样写到 `traces/`——适合 CI，也绝不冒充数据已到 Sentry。

## 代码（Code）

整个 agent 一个文件
`agent/pipeline_auditor.py`（999 行）：工具、v1/v2 循环、手动
Sentry 埋点。fixture 在 `agent/fixture_queue.json`，测试在
`tests/`（61 个，stdlib unittest，含畸形输入用例：
未知时区、坏截止、非 dict 证据、状态同义词躲证据门、重复/带空格
source 双计或静默扫空）。

## 我如何用 Sentry 追踪（How I Traced My Agent with Sentry）

手动埋点，`sentry-sdk` 3.1.0——agent 是纯 Python 循环，没有框架
adapter 可借：

```python
sentry_sdk.init(dsn=os.environ["SENTRY_DSN"], traces_sample_rate=1.0, environment="challenge")  # 真文件另有送达追踪 transport
sentry_sdk.new_trace()  # 每轮审计一条 trace，v1/v2 永不合并
sentry_sdk.get_current_scope().set_conversation_id(f"pipeline-audit-{mode}")

with start_span(name=f"invoke_agent {AGENT_NAME}", attributes={
    "sentry.op": "gen_ai.invoke_agent",
    "gen_ai.operation.name": "invoke_agent",
    "gen_ai.agent.name": AGENT_NAME,
    "gen_ai.conversation.id": conversation_id,
    "audit.mode": mode,
}) as root:
    # 每次模型调用：chat mock-planner-v1        (gen_ai.chat)
    # 每次工具调用：execute_tool scan_queue     (gen_ai.execute_tool)
    ...
    root.set_attribute("audit.silent_failures_caught", caught)
    root.set_attribute("audit.silent_failures_missed", missed)
```

三个关键决定：

- **模型与工具 span 是兄弟**，同挂 `invoke_agent` 下，模型延迟不含
  工具执行、反之亦然。
- **工具参数与结果上 span**（`gen_ai.tool.call.arguments` /
  `gen_ai.tool.call.result`），含证据三件套
  `{gate_check_pass, recheck_file, platform_readback}` 与截止解析结果。
  这让静默失败*可见*，而不只是可数。
- **判定上根 span**（`audit.verdict`、caught/missed 数、运行总量与
  最终 `gen_ai.output.messages`），Agents 列表里「ALL GREEN」就挨着
  一条含 error 工具 span 的 trace。这个矛盾就是本投稿的全部要点。
- **error span 带原因**。失败的 `scan_queue` span 在重抛前写
  `error.type` 与 `sentry.status.message`（503 原文），瀑布图看到的
  是原因不只是红条。每个工具 span 带 `gen_ai.tool.description` 与
  唯一 `gen_ai.tool.call.id`；每个 `chat` span 带
  `gen_ai.response.model`、`gen_ai.usage.total_tokens` 与 finish
  reasons；根 span 带 system instructions、工具定义与输入消息，
  Conversation 视图能完整回放整轮审计。

证据图见下方 Traces and Screenshots 节（真实事件 PYTHON-1/PYTHON-2 已在 UI 回读；图为标注清楚的本地渲染，非 UI 截图）。

## Traces 显示了什么（What the Traces Showed）

同一队列、同一 fixture、两条 trace。本地捕获预览数字
（本地捕获与 Sentry 回读一致）：

| 指标 | v1 天真版 | v2 修复版 |
| --- | ---: | ---: |
| 实际看到的任务 | 6/9 | 9/9 |
| 工具调用 | 15 | 22 |
| 坏工具调用 | 1 | 1 |
| 模型调用 | 7 | 8 |
| token 入/出（估算） | 146 / 147 | 166 / 169 |
| 浪费 token（重复总结） | 45 | 0 |
| 抓住的静默失败 | 0 | 6 |
| 漏掉的静默失败（可见部分） | 3 | 0 |
| 汇报判定 | **ALL GREEN** | 抓住 6 个 |
| 根 span 延迟 / 模型成本（本地） | 21.4 ms（约 20 ms）/ $0.00 USD | 20.2 ms（约 20 ms）/ $0.00 USD |

延迟由 `traces/captured-spans.json` 两条 `invoke_agent` 根 segment 的 end-start 实测（v1 21.4 ms、v2 20.2 ms；本地 mock，非托管 LLM 延迟）。

### 1. 报绿的运行里藏着一条 error span

v1 的 trace 里有一条状态 `error` 的 `execute_tool scan_queue`
（`board_api` 第 1 次尝试，模拟 503）。agent 抓住异常、转成空列表、
汇报全绿。agent 自己的输出只字未提宕机——但 span 留住了 error 状态、
参数和来源名。9 个任务里 3 个在那个死来源后面，含另外两个 v1 根本
没见到的静默失败。**trace 知道，agent 没说。**

### 2.「已提交」是声称，不是证据

`check_evidence` span 显示 T-02 声称 `submitted`，证据三件套全
`false`。v1 信状态字段直接过。v2 证据闸标记任何证据三件套不全的
`submitted`/`done`——抓住 T-02、T-04（缺回读）、T-05（缺 gate-check）。

### 3. 缺时区就是 8 小时的谎

T-03、T-05 的截止没带时区。v1 的 `parse_deadline` span 结果显示
`assumed_tz: "UTC"`——一次静默猜测。对 PST 截止，这个猜测把死线挪
8 小时，且方向是让你迟到。v2 拒绝猜：span 带
`error.type: AmbiguousDeadline`，任务标记待人工。

### 4. 重复 brief 静默烧 token

三个任务 brief 文本完全相同。v1 总结了三遍（本小 fixture 浪费
45 token；重要的是模式不是数字）。v2 按内容哈希缓存总结，重复件
零模型调用——在 trace 里表现为*缺失*的 `chat` span，这种「缺席」
只有靠追踪才能确认。

### v2 的改法

- 证据闸：`submitted`/`done` 须 gate-check 通过+复检文件+平台回读
  三件齐，缺一标记。
- 无时区不猜：模糊截止上浮，永不假设。
- 工具错误是发现、不是空列表；重试一次，再不行升级。
- 总结按内容哈希缓存；重复件永不进模型。

## Traces 与截图（Traces and Screenshots）

证据图（4 张本地渲染，均标注非 Sentry UI 截图；真实事件 PYTHON-1/PYTHON-2 已在 live UI 回读）：
1. Agents 总览——两轮运行、每轮 token 与工具调用。
2. v1 trace 瀑布——ALL GREEN 根 span，内含 error 的 `scan_queue`。
3. v2 trace 瀑布——重试、证据标记、`AmbiguousDeadline`。
4. Conversation 视图——`pipeline-audit-v1` 对 `pipeline-audit-v2`。

本地预览（离线渲染捕获的 span envelope，**不是** Sentry UI）：
`screenshots/local-trace-waterfall.svg`——2 条 trace 共 54 span
（2 `invoke_agent`、15 `chat`、37 `execute_tool`、2 条 error）。

## Bonus

- **Conversations**：每轮设 conversation ID
  （`pipeline-audit-v1`/`pipeline-audit-v2`），两轮审计在 Conversation
  视图并排回放。
- **坏工具调用**：每轮 1 次（`scan_queue` → `board_api` 503）。v1
  吞掉、汇报不可见；v2 上浮、重试、救回 3 个任务。
- **浪费 token**：v1 重复 brief 总结浪费 45，v2 内容哈希缓存后为 0。

### 审计器自己也有一个静默失败

提交前加固时，我给审计器喂了畸形队列行——未知时区（`Mars/Olympus`）、
解析不了的截止、证据存成字符串 `"yes"`。两个版本全崩。一行坏数据
杀掉整轮审计、连报告都没有，正是这个 agent 要抓的失败类型，而我自己
的代码就有。修法：截止解析永不抛错（缺失/未知时区是发现、IANA 名走
`zoneinfo` 让夏令时归 tz 数据库管而不是靠猜）、畸形证据算无证据、
缺失字段降级为 `unknown` 而不是 `KeyError`。后一轮又查到更安静的
同类躲门：`completed`/`finished`/`submitted.` 躲过证据门、source
重复列双计发现、source 名带空格静默扫空、`+08:00` 这类显式偏移被
误报未知时区。这些也都成了测试，上面的
v1/v2 数字没动——fixture 从来不是难点，没计划到的行才是。

## 局限（Limitations）

- 模型是确定性本地 planner，token 数是估算，trace 里没有真实模型
  延迟与工具选择行为。接托管模型改的是 `chat` span，不是审计逻辑。
- 队列是合成 fixture。失败*形状*是真的，数字（抓住 6 个、浪费 45
  token）是 fixture 尺度，不是生产测量。
- 时区缩写用固定偏移（这里 `CST` 指中国标准时间——一个同时指美国
  中部时间的缩写本身就是值得标记的歧义）。IANA 名能完全避开。
- 重试策略故意最小化：上浮、重试一次、升级。生产版会退避并喊人。

我留下的教训：对汇报状态的 agent，危险的输出不是异常——是自信的
绿勾。追踪不只让我看到延迟和 token；它让我看到 agent 决定不告诉我
的那些确切 span。
