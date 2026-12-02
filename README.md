# AI Development Docs

> 为 AI 辅助开发保留可维护、可追溯、可验证的过程文档。

`ai-development-docs` 是一个可同时用于 Codex 和 Claude 的 Agent Skill。它会根据开发任务的规模与风险，指导 AI 边做边写需求分析、技术方案、开发里程碑、AI 开发记录（过程轨迹、关键决策、经验提炼）、验证证据和交付总结，避免代码完成后无人知道“为什么这样改、AI 到底做了什么、如何验证”。

## 适用场景

- 新增用户功能或业务能力
- 修复非简单缺陷或线上问题
- 重构核心模块
- 调整接口、数据结构或服务边界
- 进行架构迁移、兼容改造或分阶段发布
- 审查代码变更是否缺少配套过程文档
- 工作已经做完或做到一半，需要根据笔记和记忆补写过程文档
- AI 任务失败、中断或被放弃，需要留下“试过什么”的记录
- 团队或合规要求 AI 过程记录防篡改、可校验（审计等级 L2 / L3）

这个 Skill 不要求为每个小改动创建一套大而全的文档。它会按风险分级，小任务可以把必要信息合并在一个文件中。

## 核心能力

- 检查并延续项目已有的 `docs/` 目录和命名规范
- 根据任务风险选择最小但完整的文档集合
- 边做边记**过程轨迹**：按时间顺序记录每一步，失败、重试、未执行和未采集项优先于成功项
- 记录**关键决策**：选了什么、备选是什么、为什么没选、置信度、决策人和重估条件
- 每件事只记一处：轨迹回答“做了什么”，决策回答“为什么”，验证记录只写每一项的最终状态
- 提炼经验并指向证据；经用户同意后晋升为 `CLAUDE.md`、skills 或开发规范里的规则
- 用不超过 10 行的摘要控制回注上下文的体积
- 改动涉及 SQL 时，血缘和业务映射走三段式：执行前写数据契约，执行中由脚本解析实际 SQL 并比对，收尾按完整性清单循环补全，补不了的标为 `KNOWN_GAP`
- 子 Agent 只向主 Agent 汇报；缺失的观测（未执行、未采集）本身也记为一行
- 区分计划、实际完成、未验证和遗留事项
- 记录 AI 参与范围及人工审阅结果
- 要求测试、构建和人工验证具有真实证据
- 记录需求、设计与最终实现之间的偏差
- 在涉及架构变化时补充 ADR、迁移、兼容、观测和回滚信息
- 按需提供带 SHA-256 哈希链的审计日志和可独立校验的证据胶囊
- 记录出问题时自动降级，绝不拖垮开发任务本身
- 避免保存内部思维链、完整聊天记录和敏感数据

## 文档分级

| 任务级别 | 典型情况 | 最小文档集合 |
|---|---|---|
| 小型修改 | 局部、低风险、无契约或数据变化 | 一份 AI 开发记录，包含范围、变更、验证和风险 |
| 标准功能 | 新增用户可见能力或跨多个文件、模块 | 需求分析、AI 开发记录、验证记录 |
| 重大功能 | 核心业务、高风险、跨系统或分阶段交付 | 需求分析、技术方案、里程碑、开发记录、验证记录、交付总结 |
| 架构变更 | 服务边界、公共接口、数据归属或部署拓扑变化 | 重大功能文档，加 ADR、迁移、兼容、观测和回滚说明 |

若项目已有明确规范，Skill 会优先遵守项目规范，不会擅自重组整个 `docs/` 目录。

## 记录模型与记录时机

一次任务是一条 Trace，按阶段（分析 / 设计 / 实现 / 验证 / 交付）组织，每个阶段下记三样东西：

| 维度 | 回答的问题 | 落在哪里 |
|---|---|---|
| 过程轨迹 | AI 实际做了什么，结果如何 | 开发日志的轨迹表，一行一件事 |
| 决策依据 | 为什么这样做 | 开发日志的决策表，一条决策对应轨迹里的一行 |
| 结果与工件 | 产出了什么，如何证明 | 文件变更、验证记录、交付状态、基线提交与结果提交 |

记录跟着工作走，而不是事后凭记忆补：命令失败时在重试**之前**记，做出决策和被用户纠正时立即记，常规步骤在里程碑结束时合并记。事后回忆丢掉的恰恰是失败的那次尝试、被否决的方案和用户的纠正。

## 记录等级

| 等级 | 适用场景 | 产出 |
|---|---|---|
| L1 记录（默认） | 所有在范围内的修改 | Markdown 文档，用基线提交和结果提交关联代码 |
| L2 审计 | 需要证明记录写完后没有被改过 | L1 + `trace.ndjson`（逐条事件，SHA-256 哈希链）+ `evidence/`，表格由脚本生成 |
| L3 胶囊 | 记录要脱离本仓库被独立校验和复核 | L2 + `manifest.json` 封存任务目录内全部文件 |

L2、L3 需要显式开启：在对话里提出，或在项目的 `CLAUDE.md`、`AGENTS.md`、`docs/README.md` 里写一行“AI 过程记录等级：L2”。没有写明时一律用 L1。做法见 [`references/audit-tiers.md`](references/audit-tiers.md)。

## 血缘与业务映射

改动涉及 SQL 时（新增或修改导出字段、报表指标、过滤条件、表字段），字段来源和业务口径不靠回忆或阅读来写，而是三段式：

| 阶段 | 做什么 |
|---|---|
| 执行前 | 在任务目录写 `data-contract.json`，声明每个输出字段的业务口径、物理来源（表.列）和转换规则，以及行范围、关联条件 |
| 执行中 | SQL 每改一次就运行 `lineage_check.py check`：脚本解析实际存在的 SQL，与契约逐项比对 |
| 收尾 | 按完整性清单循环补全直到通过；补不了的显式标为 `KNOWN_GAP`，写明原因、影响、负责人；用 `lineage_check.py render` 生成开发日志里的映射表 |

```bash
python <Skill 目录>/scripts/lineage_check.py check  <任务目录> --base <基线提交>
python <Skill 目录>/scripts/lineage_check.py render <任务目录>
python <Skill 目录>/scripts/lineage_check.py show   <SQL 文件或 MyBatis mapper>
```

契约的写法、清单的 14 项和解析器的边界见 [`references/lineage-contract.md`](references/lineage-contract.md)。

## 仓库结构

```text
ai-development-docs/
├─ SKILL.md
├─ agents/
│  └─ openai.yaml
├─ references/
│  ├─ document-standard.md
│  ├─ audit-tiers.md
│  └─ lineage-contract.md
├─ scripts/
│  ├─ trace_log.py
│  ├─ lineage_check.py
│  └─ test_*.py
└─ assets/
   └─ templates/
      ├─ 需求分析模板.md
      ├─ 技术方案模板.md
      ├─ AI开发记录模板.md
      ├─ 测试验证模板.md
      ├─ 功能交付总结模板.md
      └─ 数据契约模板.json
```

- `SKILL.md`：触发条件、执行流程、记录内容和证据要求。
- `references/document-standard.md`：完整的 AI 辅助开发过程文档规范。
- `references/audit-tiers.md`：L2 审计、L3 胶囊的做法，以及哈希能证明和不能证明的事。
- `references/lineage-contract.md`：血缘与业务映射的三段式做法、数据契约的写法和完整性清单。
- `scripts/lineage_check.py`：解析实际 SQL，与数据契约比对并输出完整性清单；只依赖 Python 标准库。
- `scripts/trace_log.py`：L2/L3 用的哈希链事件日志工具，只依赖 Python 标准库（按 3.8 及以上语法编写，目前只在 3.14 上运行过）。
- `assets/templates/`：可直接复制或由 AI 按任务调整的 Markdown 模板。
- `agents/openai.yaml`：Codex 的显示与默认提示配置；Claude 会忽略该文件。

脚本自带测试，在仓库根目录运行：

```bash
python -m unittest discover -s scripts -p "test_*.py" -v
```

## 安装

### Codex

安装为个人 Skill：

```bash
git clone https://github.com/HappyAxin/ai-development-docs.git ~/.codex/skills/ai-development-docs
```

Windows PowerShell：

```powershell
git clone https://github.com/HappyAxin/ai-development-docs.git "$env:USERPROFILE\.codex\skills\ai-development-docs"
```

安装后可以显式调用：

```text
使用 $ai-development-docs 为这个新增功能创建并持续维护过程文档。
```

也可以直接描述新增功能、复杂缺陷、核心重构或架构变更，Codex 会根据 Skill 的描述自动判断是否使用。

### Claude Code

安装为个人 Skill：

```bash
git clone https://github.com/HappyAxin/ai-development-docs.git ~/.claude/skills/ai-development-docs
```

仅在一个项目中使用时，也可以放到项目根目录：

```text
.claude/skills/ai-development-docs/
```

Claude Code 会发现其中的 `SKILL.md`，并在任务匹配时按需加载。

### Claude.ai

1. 在 GitHub 仓库中选择 **Code → Download ZIP**。
2. 在 Claude.ai 的自定义 Skills 设置中上传 ZIP。
3. 确认自定义 Skill 已启用。

自定义 Skills 的可用范围取决于 Claude.ai 当前套餐和代码执行设置。

### Claude API

可以把本仓库打包成 ZIP，通过 Anthropic Skills API 上传到工作区，然后在请求的 `container.skills` 中引用对应 Skill。通过 API 使用 Agent Skills 时，需要同时启用代码执行工具。

官方文档：

- [Agent Skills 概览](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/overview)
- [使用 Skills API](https://platform.claude.com/docs/en/build-with-claude/skills-guide)

## 快速使用

### 新增功能

```text
使用 ai-development-docs 为“批量导出订单”建立过程文档。
先完成需求分析和技术方案，再制定开发里程碑；开发过程中持续更新 AI 开发记录，完成后补充验证和交付总结。
```

### 小型修改

```text
使用 ai-development-docs 记录“用户列表增加状态筛选”这个改动。
这是小型任务，尽量合并为一个文件，但必须包含范围、实际变更、验证证据和残余风险。
```

### 架构变更

```text
使用 ai-development-docs 为“通知模块拆分为独立服务”建立完整文档。
需要包括 ADR、迁移步骤、兼容策略、可观测性、回滚方案和分阶段里程碑。
```

### 检查已有变更

```text
使用 ai-development-docs 检查当前代码变更缺少哪些需求、设计、验证或交付记录，并补齐必要文档。
```

### 补写已完成工作的文档

```text
使用 ai-development-docs 根据下面的笔记和记忆，补写 REQ-231 的过程文档。
过程轨迹要按时间顺序写全，失败、被否决的方案和人工纠正都不能漏。
```

### 任务失败或中止

```text
使用 ai-development-docs 记录这次迁移尝试：做到哪一步、试过什么、为什么停。
状态写“已中止”，不要写成“开发中”。
```

### 审计等级

在对话里提出：

```text
这次用 ai-development-docs，过程记录按 L2 审计等级做，交付前给出校验结果和轨迹头哈希。
```

或在项目规则里长期开启：在 `CLAUDE.md` 或 `AGENTS.md` 里加一行“AI 过程记录等级：L2”。

## 推荐输出结构

没有现有项目规范时，可以采用：

```text
docs/
├─ README.md
├─ EVOLUTION.md
├─ 01-总体规划/
├─ 02-需求管理/
├─ 03-架构设计/
├─ 04-详细设计/
├─ 05-开发规范/
├─ 06-测试与质量/
├─ 07-部署运维/
├─ 08-会议与讨论/
├─ 09-亮点总结/
└─ ai-process/
   └─ REQ-001-功能名称/
      ├─ 00-任务说明.md
      ├─ 01-技术方案.md
      ├─ 02-开发日志.md
      ├─ 03-验证记录.md
      ├─ 04-交付总结.md
      ├─ trace.ndjson      L2/L3：事件轨迹
      ├─ evidence/         命令输出、截图等证据文件
      └─ manifest.json     L3：封存清单
```

目录只是默认建议。已有项目应延续现有结构，避免为了套模板进行无关整理。

## 模板说明

| 模板 | 用途 |
|---|---|
| `需求分析模板.md` | 记录背景、目标、范围、业务规则、验收标准和待确认事项 |
| `技术方案模板.md` | 记录现状、总体设计、详细设计、方案权衡、风险、里程碑和验证方案 |
| `AI开发记录模板.md` | 每个任务必建。摘要、过程轨迹、关键决策、数据流与关键逻辑、AI 参与、文件变更、经验提炼和当前交付状态 |
| `测试验证模板.md` | 只记录每一项验证的最终状态；验收验证、自动化命令、人工验证、失败或未执行项目 |
| `功能交付总结模板.md` | 汇总已交付内容、验证结论、过程记录完整性、经验提炼、部署回滚、残余风险和维护入口 |
| `数据契约模板.json` | 改动涉及 SQL 时使用：声明每个输出字段的业务口径、物理来源、转换规则，以及行范围、关联条件和补不了的缺口 |

## 文档原则

### 应该记录

- 需求背景、范围和可检查的验收标准
- 过程轨迹：按时间顺序的实际步骤，包括每一次失败、重试、未执行和未采集
- 关键决策：选了什么、备选是什么、为什么没选、依据、置信度、决策人和重估条件
- 已经确认的数据流与关键逻辑：数据从哪里来、经过哪些处理、落到哪里
- 改动涉及 SQL 时的字段级血缘：每个输出字段的物理来源（表.列）、行范围与关联条件，以及补不了的 `KNOWN_GAP`
- 实际修改的文件和影响范围
- AI 参与了哪些工作，哪些内容经过人工调整或拒绝
- 实际执行的测试命令、环境、结果和证据
- 已知问题、残余风险、回滚方式和后续负责人
- 值得复用的经验，以及支撑它的轨迹或决策编号

### 不应该记录

- AI 的内部思维链
- 未经整理的完整聊天记录
- 密码、Token、连接串和生产环境凭证
- 未脱敏的生产数据或日志
- 没有实际执行却被写成“已经通过”的测试
- 为了满足目录形式而创建的空文档

## 完成标准

只有满足以下条件，任务文档才能标记为“已完成”：

- 验收标准逐项有结论
- 实际变更可以追溯到文件、提交或 PR
- 所声称的测试和验证具有真实证据
- 过程轨迹覆盖了全部失败、重试和未执行项
- 需求、设计和实现之间的偏差已经说明
- 遗留问题与残余风险具有明确状态
- 需要跟进的事项有负责人
- 经验提炼已填写，或确认没有可提炼的经验
- 文档与代码在同一任务、提交或 PR 中同步更新

存在关键未验证项时，应标记为“待验证”或“部分完成”，不能提前宣称完成。任务失败、中断或被放弃时标记为“已中止”。

## 更新

如果通过 Git 克隆安装，可以这样更新：

```bash
git -C ~/.codex/skills/ai-development-docs pull
```

Claude Code 用户将路径替换为：

```bash
git -C ~/.claude/skills/ai-development-docs pull
```

## 贡献

欢迎通过 Issue 或 Pull Request 提交：

- 更清晰的触发条件和任务分级建议
- 新的通用过程文档模板
- 针对真实项目验证过的改进
- Codex、Claude Code 或 Claude API 的兼容性修正

提交改动时，请说明适用场景、预期行为和验证方式，避免加入只适用于单个项目的强制规则。
