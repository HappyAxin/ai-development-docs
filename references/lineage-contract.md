# 血缘与业务映射：前置契约、确定性捕获、强制校验

改动涉及 SQL 时（新增或修改导出字段、报表指标、过滤条件、表字段），字段来源和业务口径不能靠回忆或阅读来写。按下面三段走完，开发日志里的映射表才是核对过的。

## 1. 三段式流程

| 阶段 | 做什么 | 留下的东西 |
|---|---|---|
| 执行前 | 写 `data-contract.json`：声明每个输出字段的业务口径、物理来源、转换规则，以及行范围和关联条件 | 任务目录下的契约；轨迹里一行 |
| 执行中 | SQL 每改一次，就运行 `lineage_check.py check`：解析实际存在的 SQL，与契约逐项比对 | 每次运行的轨迹行（通过或几项未通过） |
| 收尾 | 循环：按清单补全，再运行，直到通过；补不了的标为 `KNOWN_GAP` | `render` 生成的三张表，贴进开发日志 |

契约写在改 SQL 之前。写契约时会发现口径没定、字段来源不清，这些要在动手前解决，而不是事后解释。

## 2. 契约的写法

`data-contract.json` 放在任务目录下（与 `02-开发日志.md` 同级），从 `assets/templates/数据契约模板.json` 起草。

```json
{
  "schema": 1,
  "task": "REQ-402",
  "statements": [{"file": "sql/monthly_order_export.sql", "index": 1, "purpose": "月度订单导出"}],
  "required": ["order_no", "paid_amount", "item_count", "sales_owner_name"],
  "mappings": [
    {"target": "order_no", "business": "订单号", "sources": ["orders.order_no"], "rule": "原样输出",
     "evidence": "tests/test_export.py::test_existing_columns_keep_their_order"},
    {"target": "paid_amount", "business": "实付金额 = 实付 − 已退款", "sources": ["orders.payable_amount", "orders.refund_amount"],
     "rule": "相减后保留两位小数", "evidence": "tests/test_export.py::test_paid_amount_is_payable_minus_refund"},
    {"target": "item_count", "business": "商品件数合计，没有明细为 0", "sources": ["order_item.quantity"],
     "rule": "按订单汇总明细件数，缺省为 0", "evidence": "KNOWN_GAP"}
  ],
  "filters": [
    {"business": "只导出时间范围内创建的订单", "sources": ["orders.created_at"]},
    {"business": "只导出未删除、且状态为已支付、已发货或已完成的订单", "sources": ["orders.is_deleted", "orders.status"]},
    {"business": "订单按客户关联", "sources": ["customer.id", "orders.customer_id"]},
    {"business": "明细汇总按订单关联", "sources": ["order_item.order_id", "orders.id"]}
  ],
  "gaps": [
    {"item": "sales_owner_name", "reason": "CRM 库视图 crm.v_sales_owner 不在本仓库，表结构和测试数据都没有",
     "impact": "导出没有客户经理列", "owner": "负责人"},
    {"item": "evidence:item_count", "reason": "没有找到覆盖“无明细订单输出 0”的测试",
     "impact": "该行为没有测试保护", "owner": "负责人"}
  ]
}
```

| 部分 | 含义 | 要点 |
|---|---|---|
| `statements` | 契约覆盖的 SQL 语句 | `file` 相对仓库根目录；`.sql`、Python、Java 等文件用 `index`（文件里第几条语句，从 1 起），MyBatis mapper 用语句的 `id`；`purpose` 一句话说明 |
| `required` | 需求要求出现的字段 | 逐个对照需求写，每个字段要么有映射，要么有 `KNOWN_GAP` |
| `mappings` | 每个输出字段一行 | `target` 是 SQL 里的输出列名（别名）；`sources` 是这个值的物理来源 |
| `filters` | 行范围和关联条件 | 过滤条件用到的列、关联键，按业务含义分行 |
| `gaps` | 补不了的事 | `item` 指向一项未完成的事，原因、影响、负责人都要写 |

写契约时的三条规则：

- **来源写物理的表.列，不写 SQL 里的别名。** 写 `orders.payable_amount`，不写 `o.payable_amount`；写 `order_item.quantity`，不写子查询的别名 `i.quantity_sum`。别名指向哪张表、子查询从哪里取数，正是要核对的内容。
- **取值来源和行范围分开声明。** `sources` 只写这个值从哪里来。只决定“取哪些行”的列（过滤条件、关联键）写进 `filters`。例如等级名称来自 `customer_level.name`，而关联用的 `orders.level_code_snapshot` 属于行范围。
- **声明多条语句时，每条映射和行范围都写 `"statement"`**，取值是那条语句的 `key`（没有 `key` 时是 `id`，或 `文件#index`）。只声明一条语句时可以省略。

## 3. 命令

脚本只依赖 Python 标准库。`DIR` 是任务目录，路径写脚本和目录的完整路径。

```bash
python <Skill 目录>/scripts/lineage_check.py check DIR --base <基线提交>
python <Skill 目录>/scripts/lineage_check.py render DIR
python <Skill 目录>/scripts/lineage_check.py show <SQL 文件> [--id 语句id | --index 序号]
```

| 命令 | 作用 | 退出码 |
|---|---|---|
| `check` | 解析契约声明的 SQL，逐项比对，输出完整性清单 | 0 通过；1 有未通过项；2 契约格式有误 |
| `render` | 输出开发日志用的三张表：字段映射、行范围与关联条件、`KNOWN_GAP` | 0；2 契约格式有误 |
| `show` | 打印解析器从一条语句里提取到的表、输出列及其来源、行范围，用来排查未通过项 | 0；2 文件或语句不存在 |

`--base` 是开工时的基线提交（也可以写进契约的 `base_commit`）。给了基线，`check` 会确认相对基线改动过的、含 SQL 的文件都被契约覆盖。

## 4. 完整性清单

`check` 逐项输出下面的清单。`render` 生成的表里，“核对”一列只会有两种结果：`已核对`，或 `KNOWN_GAP`。

1. 契约声明的语句都已存在
2. 语句都能解析
3. 需求字段都有映射或 `KNOWN_GAP`
4. 每条映射的目标都是实际输出列
5. 每条映射声明的来源都被该输出用到
6. 输出用到的来源都已声明
7. 没有无法解析的引用，或已标 `KNOWN_GAP`
8. 实际输出列都有映射或 `KNOWN_GAP`
9. 语句引用的表都已声明
10. 行范围与关联条件已声明，且与 SQL 一致
11. 每条映射都有业务口径和转换规则，或已标 `KNOWN_GAP`
12. 每条映射都有验证证据，或已标 `KNOWN_GAP`
13. 改动的 SQL 文件都在契约范围内（没有基线时不核对）
14. 每个 `KNOWN_GAP` 都对应一项未完成的事

未通过时，清单会写明是哪个字段、哪一列。处理方式有三种，按顺序考虑：改 SQL（实现与声明不符）、改契约（声明写错了）、补证据；都做不到，才标 `KNOWN_GAP`。

## 5. KNOWN_GAP

`KNOWN_GAP` 是“这一项确认补不了”的显式标记，不是待办，也不是“待确认”。

- **需求字段没有实现**：在 `gaps` 里写一条，`item` 是字段名。
- **映射的某一格补不了**：把那一格写成 `KNOWN_GAP`（例如 `"evidence": "KNOWN_GAP"`），并在 `gaps` 里加一条，`item` 写成 `evidence:字段名`。
- **解析器无法归属的引用**：把 `check` 输出里的标签原样抄进 `item`，例如 `STAR:*`、`UNQUALIFIED:status@filters`、`UNRESOLVED_INCLUDE:com.example.CommonMapper.scope`。

每条 `KNOWN_GAP` 必须写全原因、影响、负责人。没有对应未完成项的条目会被判为未通过：事情已经补上，就删掉它。

## 6. 回填已完成的工作

工作已经做完才补文档时，顺序不变，只是契约的来源是笔记和记忆：

1. 先按笔记写出契约，不看代码。
2. 对已提交的 SQL 运行 `check`。
3. 清单指出的每一处不一致，都是记忆与代码的出入。以代码为准更正契约，并把每处更正记成轨迹里的一行——这正是凭回忆写会写错的地方。

## 7. 解析器能做什么

- 支持的语句：`SELECT`（含 `WITH`、子查询、派生表、`UNION`）、`INSERT … SELECT`、`INSERT … SET`、`UPDATE … SET`、`DELETE`、`CREATE TABLE … AS SELECT`。
- SQL 的来源：`.sql` 文件、MyBatis mapper XML（`<include>` 在本文件内的会展开，动态标签的所有分支都算在内）、Python 字符串、Java 等语言里的字符串字面量。
- 解析不了的不猜，全部报出来：`SELECT *`、没限定表别名且无法归属的列、`${}` 拼接的表名、表值函数、跨文件的 `<include>`、不认识的语法。

两个需要知道的边界：

- **没限定表别名的列**：只有正好对应一个已声明来源、且这个来源没有被别的显式引用占用时，才按声明归属，并在“核对”一列注明“n 列按声明归属”。在 SQL 里写全 `别名.列` 才算完整核对。
- **脚本没有表结构**，核对的是“契约与 SQL 是否一致”，不是“SQL 与数据库是否一致”。业务口径本身是否正确，靠 `evidence` 指向的测试和人工评审。

## 8. 脚本用不了的时候

没有 Python，或语句用了解析器不认识的写法时：对着 SQL 手写开发日志里的三张表，把核对不了的每一行都标成 `KNOWN_GAP`，并在最终回复里说明“没有做机械核对”。不要安装软件，不要让记录问题拖住主任务。
