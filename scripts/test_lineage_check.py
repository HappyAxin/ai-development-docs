"""Tests for lineage_check.py. Run from the skill root:  python -m unittest scripts.test_lineage_check -v"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import lineage_check as lc  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


@contextlib.contextmanager
def _swap_stdin(stream):
    original, sys.stdin = sys.stdin, stream
    try:
        yield
    finally:
        sys.stdin = original


def run(*argv):
    """Run the CLI in-process. Returns (exit_code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), _swap_stdin(io.StringIO("")):
        code = lc.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def lineage(sql):
    return lc.parse_statement(sql)


def sources(sql):
    statement = lineage(sql)
    assert statement.error is None, statement.error
    return {output.name: sorted(output.sources) for output in statement.outputs}


def labels(statement):
    return sorted(issue.label for issue in statement.issues)


MAPPER = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE mapper PUBLIC "-//mybatis.org//DTD Mapper 3.0//EN" "http://mybatis.org/dtd/mybatis-3-mapper.dtd">
<mapper namespace="demo.OrderMapper">
  <sql id="valid">
    o.is_deleted = 0
    <if test="statuses != null and statuses.size() &gt; 0">
      AND o.status IN
      <foreach item="s" collection="statuses" open="(" separator="," close=")">#{s}</foreach>
    </if>
  </sql>
  <select id="pick" resultType="map">
    SELECT o.id, <![CDATA[ o.amount > 0 AS ok ]]> FROM orders o
    WHERE <include refid="valid"/> AND <include refid="shared.Common.scope"/>
  </select>
  <select id="plain">SELECT 1 FROM dual</select>
</mapper>
"""


class TokenizerTests(unittest.TestCase):
    def kinds(self, sql):
        return [(token.kind, token.text) for token in lc.tokenize(sql)]

    def test_words_numbers_strings_and_operators(self):
        self.assertEqual(
            self.kinds("select a.b, 'it''s' from t where x >= 1.5e3"),
            [("word", "select"), ("word", "a"), ("op", "."), ("word", "b"), ("op", ","), ("str", "'it''s'"),
             ("word", "from"), ("word", "t"), ("word", "where"), ("word", "x"), ("op", ">="), ("num", "1.5e3")],
        )

    def test_comments_are_dropped_and_hash_is_not_a_comment(self):
        self.assertEqual(
            self.kinds("a, -- note ; here\n b /* block ; too */ , c # x"),
            [("word", "a"), ("op", ","), ("word", "b"), ("op", ","), ("word", "c"), ("op", "#"), ("word", "x")],
        )

    def test_quoted_identifiers_keep_their_name(self):
        self.assertEqual(self.kinds('"Order No" `t` [x]'), [("qident", "Order No"), ("qident", "t"), ("qident", "x")])

    def test_bind_parameters_of_common_dialects_are_normalised(self):
        found = self.kinds("? :start %s %(name)s $1 {start} {{start}} ${tableName}")
        self.assertEqual(found[:7], [("param", "?")] * 7)
        self.assertEqual(found[7], ("subst", "${tableName}"))

    def test_postgres_cast_is_not_a_bind_parameter(self):
        self.assertEqual(
            self.kinds("o.created_at::date"),
            [("word", "o"), ("op", "."), ("word", "created_at"), ("op", "::"), ("word", "date")],
        )


class ExtractionTests(unittest.TestCase):
    def test_sql_file_statements_are_split_on_semicolons_outside_strings(self):
        sql = "select a from t where note = 'a;b';\n-- comment ; here\nselect b from u;\n"
        found = lc.extract_statements("q.sql", sql)
        self.assertEqual([item.index for item in found], [1, 2])
        self.assertTrue(found[0].sql.startswith("select a from t"))
        self.assertTrue(found[1].sql.startswith("select b from u"))

    def test_mapper_statements_are_found_by_id_with_includes_and_tags_resolved(self):
        found = {item.id: item for item in lc.extract_statements("m.xml", MAPPER)}
        self.assertEqual(sorted(found), ["pick", "plain"])
        self.assertIn("o.is_deleted = 0", found["pick"].sql)
        self.assertIn("AND o.status IN ? ", found["pick"].sql)
        self.assertIn("o.amount > 0 AS ok", found["pick"].sql)
        self.assertNotIn("include", found["pick"].sql)
        self.assertEqual(found["plain"].notes, [])

    def test_cross_namespace_include_is_reported_not_guessed(self):
        found = {item.id: item for item in lc.extract_statements("m.xml", MAPPER)}
        self.assertIn("UNRESOLVED_INCLUDE:shared.Common.scope", found["pick"].notes)

    def test_mapper_with_entity_declarations_is_refused(self):
        with self.assertRaises(lc.UsageError):
            lc.extract_statements("bad.xml", '<!DOCTYPE mapper [<!ENTITY x "y">]><mapper><select id="a">SELECT 1</select></mapper>')

    def test_python_strings_become_statements_in_source_order(self):
        source = 'Q1 = "SELECT id FROM a"\nQ2 = ("SELECT b FROM c "\n      "WHERE x = %s")\nNOTE = "selective"\n'
        found = lc.extract_statements("dao.py", source)
        self.assertEqual([item.index for item in found], [1, 2])
        self.assertIn("WHERE", found[1].sql)

    def test_java_string_literals_and_text_blocks_become_statements(self):
        source = (
            '@Select("SELECT id FROM a")\n'
            'String q = """\n  SELECT b\n  FROM c\n  """;\n'
            'String n = "not sql"; // SELECT ignored FROM comment\n'
        )
        found = lc.extract_statements("M.java", source)
        self.assertEqual([item.index for item in found], [1, 2])
        self.assertIn("FROM c", found[1].sql)

    def test_files_without_sql_yield_no_statements(self):
        self.assertEqual(lc.extract_statements("README.md", "# SELECT nothing here\n"), [])
        self.assertEqual(lc.extract_statements("pom.xml", "<project><d>SELECT x</d></project>"), [])


class LineageTests(unittest.TestCase):
    def test_column_sources_follow_table_aliases(self):
        statement = lineage("SELECT o.order_no AS order_no, c.name AS customer_name FROM orders o "
                            "JOIN customer c ON c.id = o.customer_id")
        self.assertEqual(statement.outputs[0].sources, {("orders", "order_no")})
        self.assertEqual(statement.outputs[1].sources, {("customer", "name")})
        self.assertEqual(statement.tables, {"orders", "customer"})
        self.assertEqual(statement.aliases, {"o": "orders", "c": "customer"})
        self.assertEqual(statement.filter_sources, {("customer", "id"), ("orders", "customer_id")})

    def test_expressions_list_every_column_they_use(self):
        self.assertEqual(
            sources("SELECT ROUND(o.payable_amount - o.refund_amount, 2) AS settle_amount, "
                    "COALESCE(SUM(i.quantity), 0) AS item_qty FROM orders o "
                    "LEFT JOIN order_item i ON i.order_id = o.id"),
            {"settle_amount": [("orders", "payable_amount"), ("orders", "refund_amount")],
             "item_qty": [("order_item", "quantity")]},
        )

    def test_implicit_alias_and_unaliased_column(self):
        self.assertEqual(
            sources("SELECT o.province, o.status code FROM orders o"),
            {"province": [("orders", "province")], "code": [("orders", "status")]},
        )

    def test_unaliased_expression_is_flagged(self):
        statement = lineage("SELECT COUNT(*) FROM orders o")
        self.assertIsNone(statement.outputs[0].name)
        self.assertEqual(labels(statement), ["UNALIASED_OUTPUT:#1"])

    def test_bare_column_with_one_table_is_attributed(self):
        self.assertEqual(sources("SELECT order_no FROM orders"), {"order_no": [("orders", "order_no")]})

    def test_bare_column_between_several_tables_is_ambiguous(self):
        statement = lineage("SELECT status FROM orders o JOIN payment p ON p.order_id = id")
        self.assertEqual(statement.outputs[0].sources, set())
        self.assertEqual(labels(statement), ["UNQUALIFIED:id@filters", "UNQUALIFIED:status@status"])

    def test_select_star_is_flagged(self):
        self.assertEqual(labels(lineage("SELECT * FROM orders o")), ["STAR:*"])
        self.assertEqual(labels(lineage("SELECT o.*, c.name FROM orders o JOIN customer c ON c.id = o.customer_id")), ["STAR:o"])

    def test_derived_table_sources_are_followed(self):
        self.assertEqual(
            sources("SELECT COALESCE(agg.qty, 0) AS item_count FROM orders o LEFT JOIN (SELECT order_id, SUM(quantity) AS qty "
                    "FROM order_item GROUP BY order_id) agg ON agg.order_id = o.id"),
            {"item_count": [("order_item", "quantity")]},
        )

    def test_derived_table_with_an_explicit_column_list(self):
        self.assertEqual(
            sources("SELECT agg.qty FROM (SELECT customer_id, SUM(amount) FROM payment GROUP BY customer_id) agg(cid, qty)"),
            {"qty": [("payment", "amount")]},
        )

    def test_cte_sources_are_followed(self):
        self.assertEqual(
            sources("WITH t AS (SELECT customer_id, SUM(quantity) AS qty FROM order_item GROUP BY customer_id) "
                    "SELECT t.qty FROM t"),
            {"qty": [("order_item", "quantity")]},
        )

    def test_correlated_scalar_subquery_uses_outer_aliases(self):
        self.assertEqual(
            sources("SELECT (SELECT COALESCE(SUM(i.quantity), 0) FROM order_item i WHERE i.order_id = o.id) AS item_count "
                    "FROM orders o"),
            {"item_count": [("order_item", "order_id"), ("order_item", "quantity"), ("orders", "id")]},
        )

    def test_union_merges_outputs_by_position(self):
        self.assertEqual(
            sources("SELECT a.x AS n FROM a UNION ALL SELECT b.y FROM b ORDER BY n"),
            {"n": [("a", "x"), ("b", "y")]},
        )

    def test_insert_select_maps_target_columns_positionally(self):
        self.assertEqual(sources("INSERT INTO t (a, b) SELECT x, y FROM s"), {"a": [("s", "x")], "b": [("s", "y")]})

    def test_update_outputs_and_delete_tables(self):
        self.assertEqual(
            sources("UPDATE orders o SET amount = o.goods_amount - o.discount_amount, flag = 1 WHERE o.id = 5"),
            {"amount": [("orders", "discount_amount"), ("orders", "goods_amount")], "flag": []},
        )
        deleted = lineage("DELETE FROM orders WHERE is_deleted = 1")
        self.assertEqual((deleted.outputs, deleted.tables), ([], {"orders"}))
        self.assertEqual(deleted.filter_sources, {("orders", "is_deleted")})

    def test_where_subquery_tables_count_as_filters(self):
        statement = lineage("SELECT o.id FROM orders o WHERE EXISTS (SELECT 1 FROM blacklist b WHERE b.cid = o.customer_id)")
        self.assertEqual(statement.filter_sources, {("blacklist", "cid"), ("orders", "customer_id")})
        self.assertIn("blacklist", statement.tables)

    def test_having_is_a_filter_and_group_by_or_order_by_are_not(self):
        statement = lineage("SELECT o.status AS status, SUM(o.qty) AS total FROM orders o "
                            "GROUP BY o.status HAVING SUM(o.qty) > 10 ORDER BY o.created_at")
        self.assertEqual(statement.filter_sources, {("orders", "qty")})
        self.assertEqual(labels(statement), [])

    def test_group_by_and_order_by_may_use_output_aliases(self):
        statement = lineage("SELECT o.status AS status, COUNT(*) AS n FROM orders o "
                            "GROUP BY status HAVING n > 1 ORDER BY n")
        self.assertEqual(labels(statement), [])

    def test_keywords_and_type_names_are_not_columns(self):
        self.assertEqual(
            sources("SELECT CAST(o.a AS DECIMAL(10, 2)) AS a, CASE WHEN o.b > 0 THEN 1 ELSE 0 END AS flag, "
                    "CURRENT_DATE AS d, o.c::date AS c, DATE '2026-05-01' AS e FROM orders o "
                    "WHERE o.d BETWEEN CURRENT_DATE - INTERVAL '7' DAY AND CURRENT_DATE"),
            {"a": [("orders", "a")], "flag": [("orders", "b")], "d": [], "c": [("orders", "c")], "e": []},
        )

    def test_schema_qualified_and_quoted_names_are_normalised(self):
        self.assertEqual(sources('SELECT "O".`No` AS no FROM crm.v_sales_owner "O"'), {"no": [("crm.v_sales_owner", "no")]})

    def test_dynamic_table_name_from_mybatis_substitution_is_flagged(self):
        statement = lineage("SELECT id FROM ${tableName}")
        self.assertEqual((statement.tables, labels(statement)), (set(), ["DYNAMIC_TABLE"]))

    def test_unknown_alias_is_flagged(self):
        self.assertEqual(labels(lineage("SELECT x.a FROM orders o")), ["UNKNOWN_ALIAS:x@a"])

    def test_unparsed_statement_keeps_the_tables_it_can_see(self):
        statement = lineage("MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN UPDATE SET t.a = s.a")
        self.assertIsNotNone(statement.error)
        self.assertIn("UNPARSED", labels(statement))
        self.assertEqual(statement.tables, {"t", "s"})


QUERY = """SELECT o.order_no AS order_no,
       ROUND(o.payable_amount - o.refund_amount, 2) AS paid_amount,
       COALESCE(agg.qty, 0) AS item_count
FROM orders o
LEFT JOIN (SELECT order_id, SUM(quantity) AS qty FROM order_item GROUP BY order_id) agg ON agg.order_id = o.id
WHERE o.is_deleted = 0 AND o.status IN ('PAID', 'DONE');
"""


def mapping(target, business, sources, rule="原样输出", evidence=None):
    return {"target": target, "business": business, "sources": sources, "rule": rule,
            "evidence": evidence or "tests/test_export.py::test_" + target}


FILTERS = [
    {"business": "只导出未删除的订单", "sources": ["orders.is_deleted"]},
    {"business": "只导出已支付或已完成的订单", "sources": ["orders.status"]},
    {"business": "明细按订单关联", "sources": ["order_item.order_id", "orders.id"]},
]
GAP = {"item": "owner_name", "reason": "CRM 视图不在本仓库", "impact": "导出缺少客户经理列", "owner": "负责人"}


class ContractCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "proj")
        self.task = os.path.join(self.root, "docs", "ai-process", "REQ-1")
        os.makedirs(self.task)
        self.write("sql/q.sql", QUERY)
        if shutil.which("git"):                      # contract paths are relative to the repository root
            subprocess.run(["git", "init", "-q", self.root], check=True, capture_output=True)

    def write(self, relative, text):
        path = os.path.join(self.root, *relative.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        return path

    def contract(self, mappings=None, filters=None, gaps=None, required=None, statements=None, **extra):
        data = {
            "schema": 1,
            "task": "REQ-1",
            "statements": statements or [{"file": "sql/q.sql", "index": 1, "purpose": "订单导出"}],
            "required": ["order_no", "paid_amount", "item_count", "owner_name"] if required is None else required,
            "mappings": [mapping("order_no", "订单号", ["orders.order_no"]),
                         mapping("paid_amount", "实付金额", ["orders.payable_amount", "orders.refund_amount"], "实付减退款"),
                         mapping("item_count", "商品件数", ["order_item.quantity"], "明细求和")] if mappings is None else mappings,
            "filters": FILTERS if filters is None else filters,
            "gaps": [dict(GAP)] if gaps is None else gaps,
        }
        data.update(extra)
        with open(os.path.join(self.task, "data-contract.json"), "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        return data

    def check(self, *extra):
        return run("check", self.task, *extra)


class ContractDiffTests(ContractCase):
    def test_check_passes_when_the_declared_lineage_matches_the_sql(self):
        self.contract()
        code, out, err = self.check()
        self.assertEqual(code, 0, err or out)
        self.assertIn("owner_name", out)
        self.assertIn("KNOWN_GAP", out)
        self.assertNotIn("未通过", out)

    def test_a_declared_source_the_output_does_not_use_is_reported(self):
        self.contract(mappings=[mapping("order_no", "订单号", ["orders.total_amount"]),
                                mapping("paid_amount", "实付金额", ["orders.payable_amount", "orders.refund_amount"], "实付减退款"),
                                mapping("item_count", "商品件数", ["order_item.quantity"], "明细求和")])
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("order_no", out)
        self.assertIn("orders.total_amount", out)
        self.assertIn("orders.order_no", out)

    def test_a_target_that_is_not_an_output_is_reported(self):
        mappings = [mapping("nope", "不存在", ["orders.order_no"])]
        self.contract(mappings=mappings)
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("nope", out)

    def test_an_output_without_a_mapping_is_reported(self):
        self.contract(mappings=[mapping("order_no", "订单号", ["orders.order_no"])])
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("paid_amount", out)
        self.assertIn("item_count", out)

    def test_a_table_used_only_for_filtering_must_be_declared(self):
        self.write("sql/q.sql", QUERY.replace("o.is_deleted = 0", "EXISTS (SELECT 1 FROM blacklist b WHERE b.cid = o.customer_id) AND o.is_deleted = 0"))
        self.contract()
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("blacklist", out)
        self.contract(filters=FILTERS + [{"business": "排除黑名单客户", "sources": ["blacklist.cid", "orders.customer_id"]}])
        code, out, err = self.check()
        self.assertEqual(code, 0, out)

    def test_filter_declarations_are_checked_in_both_directions(self):
        self.contract(filters=[FILTERS[0], FILTERS[2]])
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("orders.status", out)
        self.contract(filters=[{"business": "时间范围", "sources": ["orders.created_at"]}, FILTERS[1], FILTERS[2]])
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("orders.created_at", out)

    def test_a_required_field_needs_a_mapping_or_a_known_gap(self):
        self.contract(gaps=[])
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("owner_name", out)
        self.contract(gaps=[dict(GAP, item="zzz")])
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("zzz", out)

    def test_gap_entries_must_be_complete(self):
        self.contract(gaps=[{key: value for key, value in GAP.items() if key != "owner"}])
        code, _, err = self.check()
        self.assertEqual(code, 2)
        self.assertIn("owner", err)

    def test_bare_columns_are_attributed_by_declaration_or_flagged(self):
        self.write("sql/q.sql", "SELECT o.order_no AS order_no, p.status AS status FROM orders o JOIN payment p ON p.order_id = id")
        mappings = [mapping("order_no", "订单号", ["orders.order_no"]), mapping("status", "支付状态", ["payment.status"], "原样输出")]
        self.contract(mappings=mappings, filters=[{"business": "按订单关联支付流水", "sources": ["payment.order_id", "orders.id"]}],
                      required=["order_no", "status"], gaps=[])
        code, out, err = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("按声明归属", out)

    def test_an_ambiguous_bare_column_needs_a_known_gap(self):
        self.write("sql/q.sql", "SELECT o.order_no AS order_no, o.status AS order_status, p.status AS pay_status FROM orders o "
                                "JOIN payment p ON p.order_id = o.id WHERE status = 'PAID' OR p.status = 'REFUND'")
        mappings = [mapping("order_no", "订单号", ["orders.order_no"]), mapping("order_status", "订单状态", ["orders.status"]),
                    mapping("pay_status", "支付状态", ["payment.status"])]
        joins = [{"business": "按订单关联支付流水", "sources": ["payment.order_id", "orders.id"]}]
        self.contract(mappings=mappings, filters=joins, required=["order_no", "order_status", "pay_status"], gaps=[])
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("UNQUALIFIED:status@filters", out)
        # the column is still ambiguous: the explicit p.status takes payment.status, the bare one is left for orders.status
        self.contract(mappings=mappings, filters=joins + [{"business": "只看已支付或已退款", "sources": ["payment.status", "orders.status"]}],
                      required=["order_no", "order_status", "pay_status"], gaps=[])
        code, out, err = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("按声明归属", out)
        self.write("sql/q.sql", "SELECT o.order_no AS order_no, o.status AS order_status, p.status AS pay_status FROM orders o "
                                "JOIN payment p ON p.order_id = o.id WHERE status IN ('PAID', 'REFUND')")
        self.contract(mappings=mappings, filters=joins, required=["order_no", "order_status", "pay_status"],
                      gaps=[dict(GAP, item="UNQUALIFIED:status@filters")])
        code, out, err = self.check()
        self.assertEqual(code, 0, out)

    def test_select_star_needs_a_known_gap(self):
        self.write("sql/q.sql", "SELECT o.*, c.name AS customer_name FROM orders o JOIN customer c ON c.id = o.customer_id")
        mappings = [mapping("customer_name", "客户名称", ["customer.name"])]
        filters = [{"business": "按客户关联", "sources": ["customer.id", "orders.customer_id"]}]
        self.contract(mappings=mappings, filters=filters, required=["customer_name"])
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("STAR:o", out)
        self.contract(mappings=mappings, filters=filters, required=["customer_name"], gaps=[dict(GAP, item="STAR:o")])
        code, out, err = self.check()
        self.assertEqual(code, 0, out)

    def test_business_rule_and_evidence_are_required(self):
        self.contract(mappings=[mapping("order_no", "", ["orders.order_no"])])
        code, _, err = self.check()
        self.assertEqual(code, 2)
        self.assertIn("business", err)
        self.contract(mappings=[{"target": "paid_amount", "business": "实付", "sources": ["orders.payable_amount", "orders.refund_amount"]}])
        code, _, err = self.check()
        self.assertEqual(code, 2)
        self.assertIn("rule", err)

    def test_a_slot_that_cannot_be_completed_is_a_known_gap(self):
        mappings = [mapping("order_no", "订单号", ["orders.order_no"]),
                    mapping("paid_amount", "实付金额", ["orders.payable_amount", "orders.refund_amount"], "实付减退款"),
                    {"target": "item_count", "business": "商品件数", "sources": ["order_item.quantity"], "rule": "明细求和", "evidence": "KNOWN_GAP"}]
        self.contract(mappings=mappings)
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("evidence:item_count", out)
        self.contract(mappings=mappings, gaps=[GAP, dict(GAP, item="evidence:item_count")])
        code, out, err = self.check()
        self.assertEqual(code, 0, out)


class ContractFileTests(ContractCase):
    def test_mapper_statements_are_addressed_by_id(self):
        self.write("mapper/M.xml", MAPPER)
        mappings = [mapping("id", "主键", ["orders.id"]), mapping("ok", "是否正数", ["orders.amount"])]
        filters = [{"business": "有效订单", "sources": ["orders.is_deleted", "orders.status"]}]
        self.contract(mappings=mappings, filters=filters, required=["id", "ok"], gaps=[],
                      statements=[{"file": "mapper/M.xml", "id": "pick"}])
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("UNRESOLVED_INCLUDE:shared.Common.scope", out)
        self.contract(mappings=mappings, filters=filters, required=["id", "ok"],
                      gaps=[dict(GAP, item="UNRESOLVED_INCLUDE:shared.Common.scope")],
                      statements=[{"file": "mapper/M.xml", "id": "pick"}])
        code, out, err = self.check()
        self.assertEqual(code, 0, out)

    def test_with_several_statements_every_entry_names_its_statement(self):
        self.write("sql/two.sql", "SELECT a.x AS n FROM a; SELECT b.y AS n FROM b;")
        statements = [{"file": "sql/two.sql", "index": 1, "key": "first"}, {"file": "sql/two.sql", "index": 2, "key": "second"}]
        mappings = [{"statement": "first", **mapping("n", "甲", ["a.x"])}, {"statement": "second", **mapping("n", "乙", ["b.y"])}]
        self.contract(mappings=mappings, filters=[], gaps=[], required=["n"], statements=statements)
        code, out, err = self.check()
        self.assertEqual(code, 0, out)
        self.contract(mappings=[mapping("n", "甲", ["a.x"]), mapping("n", "乙", ["b.y"])], filters=[], gaps=[], required=["n"], statements=statements)
        code, _, err = self.check()
        self.assertEqual(code, 2)
        self.assertIn("statement", err)

    def test_changed_sql_files_must_be_covered_by_the_contract(self):
        if not shutil.which("git"):
            self.skipTest("git not available")
        git = lambda *args: subprocess.run(["git", "-C", self.root, *args], check=True, capture_output=True)
        git("init", "-q")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "base")
        base = subprocess.run(["git", "-C", self.root, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.write("sql/other.sql", "SELECT id FROM audit_log;")
        self.contract(base_commit=base)
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("sql/other.sql", out)
        mappings = [{"statement": "export", **mapping("order_no", "订单号", ["orders.order_no"])},
                    {"statement": "export", **mapping("paid_amount", "实付金额", ["orders.payable_amount", "orders.refund_amount"], "实付减退款")},
                    {"statement": "export", **mapping("item_count", "商品件数", ["order_item.quantity"], "明细求和")},
                    {"statement": "audit", **mapping("id", "审计日志编号", ["audit_log.id"])}]
        filters = [{"statement": "export", **entry} for entry in FILTERS]
        statements = [{"file": "sql/q.sql", "index": 1, "key": "export"}, {"file": "sql/other.sql", "index": 1, "key": "audit"}]
        self.contract(mappings=mappings, filters=filters, statements=statements, base_commit=base)
        code, out, err = self.check()
        self.assertEqual(code, 0, out)

    def test_test_files_are_not_expected_in_the_contract(self):
        if not shutil.which("git"):
            self.skipTest("git not available")
        git = lambda *args: subprocess.run(["git", "-C", self.root, *args], check=True, capture_output=True)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "base")
        base = subprocess.run(["git", "-C", self.root, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.write("tests/test_seed.py", 'SEED = "INSERT INTO t (a) VALUES (1)"')
        self.contract(base_commit=base)
        code, out, err = self.check()
        self.assertEqual(code, 0, out)                    # seed SQL of a test is not the lineage of the change
        self.write("seeds/seed.py", 'SEED = "INSERT INTO t (a) VALUES (1)"')
        code, out, err = self.check()
        self.assertEqual(code, 1)                         # the same SQL outside the tests must be declared
        self.assertIn("seeds/seed.py", out)

    def test_contract_errors_exit_with_code_2(self):
        with open(os.path.join(self.task, "data-contract.json"), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        code, _, err = self.check()
        self.assertEqual((code, "JSON" in err), (2, True))
        self.contract(statements=[{"file": "sql/missing.sql", "index": 1}])
        code, _, _ = self.check()
        self.assertEqual(code, 1)
        self.contract(mappings=[{"target": "order_no", "sources": ["orders.order_no"]}])
        code, _, err = self.check()
        self.assertEqual(code, 2)
        self.assertIn("mappings[0].business", err)
        self.contract(statements=[{"file": "sql/q.sql", "index": 3}])
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("没有第 3 条", out)


class TemplateTests(ContractCase):
    def test_rendered_tables_match_the_development_log_template(self):
        """The three generated tables must drop straight into the template's section."""
        self.contract()
        rendered = lc.render_markdown(lc._evaluate(lc.load_contract(self.task), self.task)).splitlines()
        wanted = []
        for n, line in enumerate(rendered):
            if line.startswith(("| 目标字段 |", "| 业务含义 |", "| 缺口 |")):
                wanted += [line, rendered[n + 1]]
        self.assertEqual(len(wanted), 6)
        with open(os.path.join(HERE, os.pardir, "assets", "templates", "AI开发记录模板.md"), encoding="utf-8") as handle:
            template = handle.read().splitlines()
        for line in wanted:
            self.assertIn(line, template)


class CliTests(ContractCase):
    def test_render_prints_the_tables_for_the_development_log(self):
        self.contract()
        code, out, err = run("render", self.task)
        self.assertEqual(code, 0, err)
        self.assertIn("| 目标字段 | 业务口径 | 来源（表.列） | 转换/规则 | 核对 | 证据 |", out)
        self.assertIn("| order_no | 订单号 | orders.order_no | 原样输出 | 已核对 |", out)
        self.assertIn("orders.payable_amount、orders.refund_amount", out)
        self.assertIn("| owner_name | CRM 视图不在本仓库 | 导出缺少客户经理列 | 负责人 |", out)
        self.assertIn("KNOWN_GAP", out)

    def test_show_prints_what_the_parser_extracted(self):
        code, out, err = run("show", os.path.join(self.root, "sql", "q.sql"))
        self.assertEqual(code, 0, err)
        self.assertIn("orders(o)", out)
        self.assertIn("item_count", out)
        self.assertIn("order_item.quantity", out)

    def test_script_runs_as_a_program(self):
        proc = subprocess.run([sys.executable, os.path.join(HERE, "lineage_check.py"), "--help"],
                              capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("check", proc.stdout)


if __name__ == "__main__":
    unittest.main()
