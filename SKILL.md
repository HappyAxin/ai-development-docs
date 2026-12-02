---
name: ai-development-docs
description: Use when adding features, fixing non-trivial defects, refactoring important code, changing architecture, or reviewing development work that needs traceable requirements, design, milestones, AI participation, verification evidence, and delivery records under docs. Also use when AI-assisted work fails or is aborted without a usable result, when a record of finished AI work has to be backfilled from notes or memory, or when tamper-evident audit records of AI work are requested.
---
# AI Development Docs

## Purpose

A maintainer must be able to tell what the AI actually did, why it chose as it did, and how the result was verified. Write the record while working, not afterwards from memory: the failed attempt, the rejected option and the user's correction are clear now and cannot be recovered later. Record actions, conclusions and evidence — never hidden reasoning or raw transcripts.

## What a Record Holds

One task is one Trace, split into phases (阶段): 分析 / 设计 / 实现 / 验证 / 交付. Each fact has exactly one home:

| Part | Answers | Where it lives |
|---|---|---|
| 摘要 Summary | Where things stand | First 10 lines of the development log; the only part re-read by default |
| 过程轨迹 Trajectory | What happened, in order | One row per event in the development log |
| 关键决策 Decisions | Why this option; what else was considered | One row per decision, numbered by its trajectory row |
| Outcome and artifacts | What was produced; final state of each check | File changes, verification record, delivery status |
| 数据流与关键逻辑 Data flow and key logic | How data moves through the change; what must stay true | Development log: for SQL, tables generated from the data contract; otherwise a few lines of confirmed logic |
| 经验提炼 Lessons | What is worth reusing | Lesson rows that cite trajectory or decision numbers |

The verification record holds only each check's final state and points to trajectory rows. Failed attempts and retries appear in the trajectory and nowhere else. The same holds across documents: once a requirement analysis exists it owns the goals, scope and acceptance criteria, and the development log points to them in a line or two.

## Workflow

1. **Inspect** the repository's `docs/` layout, naming, contribution rules and issue/PR conventions. Preserve them unless the user asks to reorganize.
2. **Classify** the change with [references/document-standard.md](references/document-standard.md): small, standard, major or architectural.
3. **Before changing code**, create the development log from `assets/templates/AI开发记录模板.md` with the base commit (`git rev-parse HEAD`) and the summary. Goals, scope, acceptance criteria and assumptions go into it too, or into the requirement analysis when your class requires one. Create the other required documents and label unknowns as assumptions or open questions. When the change touches SQL, write the data contract now (see "Lineage and Business Mapping").
4. **While working**, append trajectory rows as events happen:
   - Immediately, before retrying: any failure, error, timeout or incomplete result.
   - Immediately: each decision (one trajectory row plus one decision row), each user veto or correction, each sub-agent return.
   - At each milestone: routine steps, merged into one row.
5. **Before claiming completion**, set each verification's final state (通过 / 失败 / 未执行 / 不适用) and list changed files, confirmed data flow when the change moves data, known issues, remaining risks, rollback, the result commit or PR, and lessons. Refresh the summary and set a status that matches the evidence.
6. **Deliver documents with the code**, in the same task, commit or PR. If a check could not be run, record `未执行` with its reason and do not present the item as complete.

**Backfilling finished work.** When the work is already done and the record is written from notes or memory, keep the same shape: rebuild the trajectory in the order things happened, failures and human overrides included, and say at the top that the record was written afterwards. Do not invent times, outputs or retries. Where the source is silent, add a `missing` row naming what is absent.

## Trajectory Rows

One row per event, in the order it happened:

| # | 阶段 | 类型 | 动作 | 结果 | 备注（错误、原因、证据、关联） |
|---|---|---|---|---|---|
| 1 | 验证 | exec | `python -m unittest discover -s tests -v` (before fix) | 失败 | 4/7 failed: 2.675 → 2.67, 10.1×0.85 → 8.58; `evidence/unit-before.log` |
| 2 | 设计 | decision | Convert inputs from decimal strings, quantize with `ROUND_HALF_UP` | — | 详见关键决策表 |
| 3 | 实现 | exec | `Decimal(float)` variant | 失败 | 10.1 became 10.0999…, still 8.58; retried, see #4 |
| 4 | 实现 | file-write | `invoice_calc/pricing.py`: rewrite `net_amount` | 成功 | see #3 |
| 5 | 验证 | exec | `python -m unittest discover -s tests -v` | 成功 | 7/7, exit 0 |
| 6 | 验证 | exec | `python -m unittest discover -s tests_integration -v` | 未执行 | `No module named 'psycopg2'`; owner: task owner |
| 7 | 验证 | missing | Token usage | 未采集 | Runtime does not report it |

- **类型**: `exec` (command), `file-write`, `api-call` (external call with side effects), `decision`, `human-override`, `sub-agent`, `missing` (something that should have been observed but was not — its absence is recorded, never skipped silently).
- **动作**: the command itself, or which files changed and how.
- **结果**: exactly one of 成功 / 失败 / 部分完成 / 未执行 / 未采集; `—` for decisions. 失败 states the error and cause; 未执行 and 未采集 state the reason.
- **备注**: a few key words, the time when it is known, an evidence path, or `见 #N` for a retry or correction. Long output goes into a file under `evidence/`.
- A failure followed by a retry is two rows. Failures are never omitted, merged or rewritten as successes.

## Decision Rows

Record every choice a maintainer could question: approach, interface shape, new dependency, compatibility, response to a user correction.

| # | 决策 | 备选与否决原因 | 依据 | 置信度 | 决策人 | 重估条件 |
|---|---|---|---|---|---|---|
| 2 | Convert inputs from decimal strings, quantize with `ROUND_HALF_UP` | `Decimal(float)`: keeps the binary error; adding a small amount before `round()`: also rounds up values just below the half cent | README rule FIN-4 requires HALF UP | 高 | AI | Inputs become `Decimal` |

The choice in one sentence; every alternative considered and why each lost (name who vetoed it); the constraint, data or principle behind it; confidence 高 / 中 / 低, and when it is 中 or 低 what evidence is missing; who decided; and the condition under which to revisit. These are summaries of conclusions and grounds, not internal reasoning.

## Evidence, AI Participation and Sub-agents

- `通过` needs the command, its scope and its output. Anything not run is `未执行` with its reason, impact, follow-up and owner. A generated document is not evidence that a test ran.
- Record the AI tool and model. Record token usage and duration only when the runtime reports them; otherwise write `未采集`, never an estimate.
- Sub-agents report back to you and you write the record. Ask each one for files changed, verification commands with results, failures and retries, and unverified items.
- Record who reviewed, vetoed or corrected what; write `未审阅` when nobody has.
- Never record passwords, tokens, connection strings, production data, or prompts and logs containing them.

## Required Output by Change Class

| Class | Required records |
|---|---|
| Small fix/change | One development log containing scope, trajectory, decisions, verification and remaining risks |
| Standard feature | Requirement analysis, development log, verification record |
| Major/high-risk feature | Requirement analysis, technical design, milestones, development log, verification, delivery summary |
| Architecture/interface/data ownership change | Major set plus ADR-style decision record, migration, compatibility, observability, and rollback |

Read and start from only the templates your class needs in `assets/templates/`, plus [references/document-standard.md](references/document-standard.md) when a rule is unclear and [references/lineage-contract.md](references/lineage-contract.md) when the change touches SQL. Nothing else in the skill directory needs reading. Delete sections that have nothing to record; do not create empty documents to satisfy the matrix. When a verification record exists, it is the only place verification results live — delete the development log's 验证记录 section and point to it.

## Record Tiers

| Tier | Use when | Adds |
|---|---|---|
| L1 记录 (default) | Always | Markdown records tied to the code by base commit and result commit/PR |
| L2 审计 | The user or a project rule asks for tamper-evident history | `trace.ndjson` (SHA-256 hash chain) and `evidence/`; tables generated by `scripts/trace_log.py` |
| L3 胶囊 | The record must be verifiable outside the repository | L2 plus `manifest.json` sealing every file in the task directory |

L2 and L3 are opt-in. Only when one of them is requested, follow [references/audit-tiers.md](references/audit-tiers.md) and use `scripts/trace_log.py`.

## Lineage and Business Mapping

This applies whenever the change adds or modifies SQL: an export field, a report metric, a filter, a stored column. A description of such a mapping cannot be checked, so it is declared, parsed and checked instead of written from memory or by reading.

1. **Before the SQL is written**, create `data-contract.json` in the task directory from `assets/templates/数据契约模板.json`: one mapping per output field with its business meaning and its physical `table.column` sources, the row scope and join keys as `filters`, the fields the requirement asks for as `required`, and the SQL statements covered. Record it as a trajectory row. Shape and a worked example: [references/lineage-contract.md](references/lineage-contract.md).
2. **Whenever the SQL changes**, run `python <skill directory>/scripts/lineage_check.py check <task directory> --base <base commit>`. It parses the SQL that exists and diffs it against the contract. Record each run in the trajectory, then fix what it lists — the SQL, the contract or the missing evidence — and run it again.
3. **Before delivery**, loop until the checklist passes. What cannot be completed is marked `KNOWN_GAP` with its reason, impact and owner: a required field that is not implemented, a reference the parser cannot resolve, evidence that does not exist. Paste the output of `lineage_check.py render <task directory>` into the development log; those tables are generated, never typed.

- A source is where a value comes from. A column that only decides which rows are taken — a filter or a join key — is declared under `filters`.
- Sources name the physical table, not an alias: `orders.payable_amount`, not `o.payable_amount`.
- Backfilling: write the contract from the notes first, then run `check` against the committed SQL. Where they disagree the SQL wins; record each correction as a trajectory row.
- If the script cannot run, write the three tables by hand against the SQL, mark every row you could not verify as `KNOWN_GAP`, and say in the final reply that the mechanical check was not done.

## Lessons and Promotion

At delivery, fill 经验提炼 with what this task taught: 有效做法, 踩坑, 候选规则. Each lesson cites the trajectory or decision row that proves it. A lesson without evidence is not written, and "test more" is not a lesson. Check whether `CLAUDE.md`, `AGENTS.md`, `.claude/skills/` or the development guidelines already contain it, and say where.

Promoting a lesson into one of those files changes every later AI run. Propose first — the exact text, the target file and the evidence rows — and write only after the user agrees.

## Keeping Context Small

Records are read back when resuming, after context compaction, or when briefing a sub-agent, and a full history crowds out the task itself.

- Read the summary (10 lines at most) by default; open only the specific trajectory or decision rows you need.
- Give a sub-agent the summary plus the few rows its task needs, not the whole record.
- If the context is about to be compacted or the work continues in another session, update the summary first: it is all you will have afterwards.

## When Recording Fails

Recording must never break the task.

- If a file cannot be written, a template is missing or the script fails: drop one tier (L3 → L2 → L1). If even L1 is impossible, put the record content in your final reply. Either way, state which records were not written to disk.
- Never rerun a side-effecting command (deploy, migrate, send, write to an external system) to obtain evidence, and never commit just to obtain a commit hash. Record `未提交（工作区改动）` or `未采集` instead.
- Work that failed, was interrupted or was abandoned still gets a record: status `已中止`, and a trajectory showing what was tried.

## Common Mistakes

| Excuse or mistake | Reality |
|---|---|
| "I'll write the record when the task is done." | Written from memory, it keeps the successes and loses the failed attempts, rejected options and user corrections. |
| "It was only a typo; I fixed it right away." | A failure plus a retry is two rows. The next maintainer needs to know the path was tried. |
| "Tests pass; lint and integration tests need not be mentioned." | Anything not run is `未执行`, with its reason and an owner. |
| "The user wants it short, so I'll drop the failures and the lessons." | Cut routine rows and prose. Never cut failures, decisions, human overrides, unexecuted items or lessons. |
| "Context is nearly full; I'll record after compaction." | That is when the record matters most. Update the summary first. |
| "I'll commit so the record has a result commit." | Record `未提交（工作区改动）`. Commit only when the user asks. |
| "I'll paste the transcript so nothing is lost." | The trajectory and decision tables are the record. Transcripts and hidden reasoning are not saved. |
| Writing `测试通过` without command, scope or result | Not evidence. Write the command, the scope and the output. |
| "Status: 已完成 — the open items are minor." | With a key item unverified the status is `待验证` or `部分完成`. |
| "This lesson is good; I'll add it to CLAUDE.md now." | Propose it first. Write only after the user agrees. |
| Tidying an established `docs/` tree on your own initiative | Preserve the layout, naming and PR conventions unless asked to reorganize. |

## Red Flags

- A long task whose trajectory contains only 成功 rows.
- Verification results that appear in two files.
- A failure told in the verification record that is missing from the trajectory.
- Summary counts that do not match the tables.
- A lineage table whose sources are SQL aliases (`o.amount`) instead of physical tables, or a field-to-table mapping told in prose.
- A field the requirement asks for that is missing from the mapping and from the `KNOWN_GAP` table.
- A delivery status more optimistic than the unverified items allow.
