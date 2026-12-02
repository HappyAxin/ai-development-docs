# 审计等级：L2 审计与 L3 胶囊

L1 是默认等级，做法见 [document-standard.md](document-standard.md)。本文只讲 L2 和 L3：什么时候用、怎样用 `scripts/trace_log.py`、哈希能证明什么和不能证明什么。

## 1. 何时使用

| 等级 | 什么时候用 | 多出来的东西 |
|---|---|---|
| L2 审计 | 需要证明“记录写完之后没有被改过” | `trace.ndjson`（逐条事件，SHA-256 哈希链）、`evidence/`；轨迹表和决策表由脚本生成 |
| L3 胶囊 | 一次任务的记录要脱离本仓库，被独立校验、对比和复核 | 在 L2 之上，任务目录里的全部文件封进 `manifest.json` |

两者都要显式开启：用户提出，或项目规则里写明“AI 过程记录等级：L2”（或 L3）。没有写明就用 L1，不要自行升级。

胶囊能脱离本仓库被复核：校验用 `verify`；对比两次运行，看两份 `manifest.json` 和各自的轨迹表；重放按轨迹里的命令和 `evidence/` 下的输出进行，只重放没有副作用的命令。

```text
docs/ai-process/REQ-001-功能名称/
├─ 00-任务说明.md … 04-交付总结.md   与 L1 相同
├─ 02-开发日志.md                    “过程轨迹”“关键决策”两张表由脚本生成
├─ trace.ndjson                      事件轨迹，只追加
├─ evidence/                         命令输出、截图等证据文件
└─ manifest.json                     封存清单（仅 L3）
```

## 2. 事件模型

`trace.ndjson` 每行一个 JSON 对象。第 0 行是起始事件（`type` 为 `start`），带 `id`、`title` 和 `base_commit`。之后每行是一个事件：

| 字段 | 含义 | 何时出现 |
|---|---|---|
| `seq` | 行号，从 1 起，也是这一行在轨迹表里的编号 | 总是 |
| `ts` | 写入时间（UTC） | 总是 |
| `span` | 阶段：分析 / 设计 / 实现 / 验证 / 交付 | 总是 |
| `type` | `exec` / `file-write` / `api-call` / `decision` / `human-override` / `sub-agent` / `missing` | 总是 |
| `summary` | 一行说清发生了什么，上限 400 字符 | 总是 |
| `outcome` | `ok` / `fail` / `partial` / `skipped` / `missing` | 总是；决策事件固定为 `ok`，展示时不计成败 |
| `actor` | `ai` / `human` / `sub-agent` / `tool` | 总是；`human-override` 默认 `human`，`sub-agent` 默认 `sub-agent`，其余默认 `ai` |
| `error` | 失败了什么、为什么 | `fail` 必填 |
| `reason` | 为什么没做或没观测到 | `skipped`、`missing` 必填 |
| `target` | 涉及的文件、命令对象或端点 | 可选 |
| `evidence` | 证据文件相对任务目录的路径 | 可选 |
| `ref` | 关联的轨迹行号，如 `#2` | 可选 |
| `data` | 附加字段对象 | 决策事件必填 |
| `prev` | 上一行的 `hash` | 起始事件为 `null` |
| `hash` | `sha256:` 加上 `prev`、换行、本行规范化 JSON 的 SHA-256 | 总是 |

决策事件的 `data` 必须有 `rejected`（备选方案与否决原因），并尽量写全 `criteria`（依据）、`confidence`（置信度）、`by`（决策人）、`revisit`（重估条件）。这五项正好是“关键决策”表的五列。

示例（哈希值有省略）：

```text
{"base_commit":"f5584ca…","hash":"sha256:299e852…","id":"FIX-017","prev":null,"seq":0,"title":"折扣金额四舍五入缺陷","ts":"2026-12-01T02:55:00.364+00:00","type":"start"}
{"actor":"ai","error":"4/7 失败：2.675 -> 2.67、10.1*0.85 -> 8.58","evidence":"evidence/unit-before.log","hash":"sha256:d974f4e…","outcome":"fail","prev":"sha256:299e852…","seq":1,"span":"验证","summary":"python -m unittest discover -s tests -v（修复前）","ts":"2026-12-01T02:55:00.738+00:00","type":"exec"}
{"actor":"ai","data":{"by":"AI","confidence":"高","criteria":"README 的 FIN-4 规则要求 HALF UP","rejected":{"Decimal(float)":"保留二进制误差，10.1 变成 10.0999…","乘积加小量再 round()":"会把略低于半分位的值也进位"},"revisit":"入参类型改为 Decimal 时"},"hash":"sha256:d4da9ed…","outcome":"ok","prev":"sha256:d974f4e…","seq":2,"span":"设计","summary":"入参按十进制字符串转换后用 ROUND_HALF_UP 量化","ts":"2026-12-01T02:55:01.123+00:00","type":"decision"}
```

## 3. 命令

脚本只用 Python 标准库，不需要安装任何东西；按 3.8 及以上的语法编写，目前只在 3.14 上运行过。`DIR` 是任务目录。每次调用都写脚本的完整路径，不要依赖上一次调用留下的 shell 变量。

```bash
python <Skill 目录>/scripts/trace_log.py init DIR --id REQ-001 --title "功能名称"
python <Skill 目录>/scripts/trace_log.py append DIR --type exec --span 验证 --summary "python -m unittest discover -s tests -v" --outcome fail --error "4 个失败：2.675 -> 2.67" --evidence "evidence/unit-before.log"
python <Skill 目录>/scripts/trace_log.py append DIR --type decision --span 设计 --summary "按十进制字符串转换入参" --data '{"rejected": {"Decimal(float)": "保留二进制误差"}, "criteria": "FIN-4 要求 HALF UP", "confidence": "高", "by": "AI", "revisit": "入参改为 Decimal 时"}'
python <Skill 目录>/scripts/trace_log.py append DIR --type human-override --span 设计 --summary "林舟否决 Redis 限流，改用进程内计数"
python <Skill 目录>/scripts/trace_log.py append DIR --type sub-agent --span 验证 --summary "评审子 Agent：采纳复合索引 (status, created_at)，否决异步化"
python <Skill 目录>/scripts/trace_log.py append DIR --type missing --span 验证 --summary "Token 用量" --reason "运行环境未提供"
python <Skill 目录>/scripts/trace_log.py render DIR
python <Skill 目录>/scripts/trace_log.py summary DIR [--max-chars 3000]
python <Skill 目录>/scripts/trace_log.py seal DIR [--update]
python <Skill 目录>/scripts/trace_log.py verify DIR
```

| 命令 | 作用 |
|---|---|
| `init` | 写入起始事件，记录当前提交作为基线。可省略，第一次 `append` 会自动开始 |
| `append` | 追加一个事件并打印它。类型、阶段、摘要必填；失败必须带 `--error`，未执行和未采集必须带 `--reason`，决策必须带 `--data` 里的 `rejected` |
| `render` | 输出“过程轨迹”表和“关键决策”表（没有决策时只有前一张） |
| `summary` | 输出有长度上限的摘要：先是失败、部分完成、未执行、未采集，再是决策，最后是最近 10 条 |
| `seal` | L3：生成 `manifest.json`，记录轨迹头哈希和目录内每个文件的 SHA-256。已存在时要加 `--update`；仓库可能转换换行符时给出警告 |
| `verify` | 校验哈希链；有清单时一并校验清单。退出码：0 完整，1 损坏，2 用法错误 |

JSON 引号在当前 shell 里不好转义时，改用 `--stdin`，命令行上的参数会覆盖 JSON 里的同名字段：

```bash
python <Skill 目录>/scripts/trace_log.py append DIR --stdin <<'JSON'
{"type": "decision", "span": "设计", "summary": "按十进制字符串转换入参",
 "data": {"rejected": {"Decimal(float)": "保留二进制误差"}, "criteria": "FIN-4 要求 HALF UP", "confidence": "高", "by": "AI", "revisit": "入参改为 Decimal 时"}}
JSON
```

## 4. 做法

- **只有主 Agent 写轨迹。** 子 Agent 不写；派发时要求它返回改动文件、验证命令及结果、失败与重试、未验证项，由主 Agent 汇总成一条 `sub-agent` 事件。
- **时机与 L1 相同。** 失败、决策、人工干预、子 Agent 返回在发生时立即追加；常规步骤在里程碑结束时合并追加。
- **先落盘，再记事件。** 完整输出先存进 `evidence/`，再用 `--evidence` 引用；事件里的结果以命令的真实退出码为准，经管道转存时注意不要拿到 `tee` 的退出码。
- **两张表由脚本生成。** 交付前运行 `render`，把第一张表粘贴进开发日志的“过程轨迹”，第二张粘贴进“关键决策”，不手改。开发日志的其余小节仍按 L1 手写。
- **只追加，不改写。** 事件写错了，追加一条新事件并用 `--ref #N` 指向原行，不编辑也不删除已有行。
- **写入前脱敏。** 轨迹只追加，写进去的密码、连接串没法悄无声息地删掉。一旦写入：立即吊销该凭据，重建轨迹，并在记录里说明。
- **轨迹损坏时保持现场。** `append` 拒绝写入损坏的轨迹时，运行 `verify` 看断在哪一行，不要修复或重建哈希；在开发日志和最终回复里报告，之后的事件改记在 Markdown 轨迹表里。
- **最后封存。** 目录里所有文件都定稿后再 `seal`。之后任何改动都会让 `verify` 失败，需要 `seal --update` 重新封存并重新公布头哈希。
- **让 git 不转换换行符。** 清单里的哈希针对文件的原始字节。提交胶囊之前，在仓库的 `.gitattributes` 里为任务目录关闭换行符转换；`seal` 发现缺少这条规则时会给出建议，形如 `docs/ai-process/REQ-001-功能名称/** -text`。规则要先于胶囊提交，已经被转换过的文件要还原后重新封存，否则换一台机器检出就会报“changed file”。
- **写出校验结果。** 把 `verify` 的输出和轨迹头哈希（`seal` 的输出或 `manifest.json` 的 `trace_head`）填进交付总结的“过程记录完整性”，并写进 PR 或工单。
- **回注用 `summary`。** 续做或恢复上下文时读它的输出，不整份读入 `trace.ndjson`。

## 5. 哈希能证明什么，不能证明什么

能证明：

- 保留下来的历史里，任何一行被编辑、删除或调换位置，`verify` 都会发现。
- L3 封存之后，任务目录里的文件没有被修改、删除或增加。

不能证明：

- **尾部没有被截掉（仅 L2）。** 没有清单时，删掉最后几行，剩下的链仍然有效。所以要把头哈希公布到轨迹之外（PR、工单、提交说明）；头哈希对不上，就说明轨迹被截断或被改动。L3 的清单记录了 `trace_head`，封存之后再截断会被 `verify` 发现，但清单本身同样要靠外部公布的头哈希来锚定。
- **整条轨迹是真的。** 哈希链没有签名，有人可以从头伪造一条新的链。外部公布的头哈希只能防“事后修改”，防不了“一开始就是假的”。需要不可否认性时，把头哈希提交到可信时间戳或签名服务，这超出本 Skill 的范围。
- **事件确实发生过。** 哈希只保证“写下来之后没变”，不保证写的是真的。事件由 Agent 自述，真实性靠证据文件和人工审阅。
- **时间是真实的。** `ts` 取自本机时钟。

## 6. 与 OpenTelemetry 的对应

本 Skill 不做埋点。Agent、模型、工具调用的自动采集属于运行环境或应用框架；这里只保证事件模型能和它对应，方便把文档里的轨迹和真正的遥测数据放在一起查。

| 本文档的概念 | OpenTelemetry GenAI 语义约定 |
|---|---|
| Trace 任务 | trace；`gen_ai.conversation.id` |
| Span 阶段 | Agent Span：`gen_ai.operation.name` 取 `invoke_agent`、`create_agent`、`plan` |
| 模型调用 | 模型 Span：`gen_ai.request.model`、`gen_ai.usage.input_tokens`、`gen_ai.usage.output_tokens`、`gen_ai.response.finish_reasons` |
| `exec`、`file-write`、`api-call` | 工具 Span |
| Step 轨迹行 | Span 或 Span 事件 |

这部分约定还在演进，GenAI 条目已从主语义约定仓库迁到 `open-telemetry/semantic-conventions-genai`，属性名以所用版本为准。项目已有埋点时，可在开发日志的元数据里加一行“关联 Trace ID”，用来对照。

## 7. 脚本用不了的时候

没有 Python、脚本报错或目录不可写时，退回 L1：轨迹和决策照常用 Markdown 表格手写，记录等级写 L1，并在最终回复里明确说明“要求的是 L2/L3，实际只做到 L1”。不要安装软件，不要让记录问题拖住主任务。
