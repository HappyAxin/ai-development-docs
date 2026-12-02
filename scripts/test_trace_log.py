"""Tests for trace_log.py. Run from the skill root:  python -m unittest scripts.test_trace_log -v"""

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

import trace_log  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


@contextlib.contextmanager
def _swap_stdin(stream):
    original, sys.stdin = sys.stdin, stream
    try:
        yield
    finally:
        sys.stdin = original


def run(*argv, stdin=""):
    """Run the CLI in-process. Returns (exit_code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), _swap_stdin(io.StringIO(stdin)):
        code = trace_log.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class TraceTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = os.path.join(self._tmp.name, "REQ-001-demo")

    def events(self):
        return trace_log.read_events(self.dir)

    def path(self):
        return os.path.join(self.dir, trace_log.TRACE_FILE)

    def rewrite_trace(self, change):
        """Rewrite the trace file with ``change`` applied to its list of lines."""
        with open(self.path(), encoding="utf-8") as handle:
            lines = change(handle.read().splitlines())
        with open(self.path(), "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines) + "\n")

    def append(self, summary, *extra, **kwargs):
        argv = ["append", self.dir, "--type", "exec", "--span", "验证", "--summary", summary, "--outcome", "ok"]
        code, out, err = run(*argv, *extra, **kwargs)
        self.assertEqual(code, 0, err or out)
        return json.loads(out)


class AppendTests(TraceTestCase):
    def try_append(self, *flags, **kwargs):
        """Run `append` with the defaults every valid exec event needs. Returns (code, stdout, stderr)."""
        return run("append", self.dir, "--type", "exec", "--span", "验证", *flags, **kwargs)

    def test_first_append_starts_the_trace_automatically(self):
        self.append("python -m unittest")
        events = self.events()
        self.assertEqual([e["type"] for e in events], ["start", "exec"])
        self.assertEqual([e["seq"] for e in events], [0, 1])

    def test_each_event_links_to_the_hash_of_the_previous_one(self):
        first = self.append("python -m unittest")
        second = self.append("mvn package")
        self.assertEqual(second["prev"], first["hash"])
        self.assertEqual(second["seq"], 2)

    def test_outcome_is_required(self):
        code, _, err = self.try_append("--summary", "python -m unittest")
        self.assertEqual(code, 2)
        self.assertIn("--outcome", err)

    def test_span_is_required(self):
        code, _, err = run("append", self.dir, "--type", "exec", "--summary", "python", "--outcome", "ok")
        self.assertEqual(code, 2)
        self.assertIn("--span", err)

    def test_appending_to_a_broken_trace_is_refused(self):
        self.append("a")
        self.append("b")
        self.rewrite_trace(lambda lines: lines[:1] + lines[2:])  # drop the first event
        code, _, err = self.try_append("--summary", "c", "--outcome", "ok")
        self.assertEqual(code, 1)
        self.assertIn("line 2", err)
        self.assertEqual(len(self.events()), 2)

    def test_losing_the_tail_of_a_trace_is_invisible_to_the_chain(self):
        """A chain proves its lines belong together, not that they are all still there."""
        self.append("a")
        self.append("b")
        self.rewrite_trace(lambda lines: lines[:1])  # keep only the start event
        code, _, err = run("verify", self.dir)
        self.assertEqual(code, 0, err)

    def test_failed_event_must_carry_an_error(self):
        code, _, err = self.try_append("--summary", "npm test", "--outcome", "fail")
        self.assertEqual(code, 2)
        self.assertIn("--error", err)
        self.assertFalse(os.path.exists(os.path.join(self.dir, trace_log.TRACE_FILE)))

    def test_skipped_and_missing_events_must_carry_a_reason(self):
        for outcome in ("skipped", "missing"):
            code, _, err = self.try_append("--summary", "ExportIT", "--outcome", outcome)
            self.assertEqual(code, 2, outcome)
            self.assertIn("--reason", err)

    def test_unknown_type_is_rejected_and_lists_the_valid_ones(self):
        code, _, err = run(
            "append", self.dir, "--span", "验证", "--type", "explore", "--summary", "looked around", "--outcome", "ok"
        )
        self.assertEqual(code, 2)
        self.assertIn("human-override", err)

    def test_decision_must_name_what_it_rejected(self):
        argv = ["append", self.dir, "--span", "设计", "--type", "decision", "--summary", "流式写出 CSV"]
        code, _, err = run(*argv)
        self.assertEqual(code, 2)
        self.assertIn("rejected", err)

        code, _, err = run(
            *argv,
            "--data",
            json.dumps({"rejected": {"同步拼接": "10 万行超时"}, "confidence": "中"}, ensure_ascii=False),
        )
        self.assertEqual(code, 0, err)

    def test_human_override_defaults_to_a_human_actor(self):
        event = self.append("别引 Redis，用进程内计数", "--type", "human-override")
        self.assertEqual(event["actor"], "human")
        event = self.append("改用进程内计数", "--actor", "sub-agent")
        self.assertEqual(event["actor"], "sub-agent")

    def test_chinese_outcome_words_are_normalised(self):
        event = self.append("npm test", "--outcome", "失败", "--error", "3 failed")
        self.assertEqual(event["outcome"], "fail")

    def test_unknown_outcome_is_rejected(self):
        code, _, err = self.try_append("--summary", "npm test", "--outcome", "passed")
        self.assertEqual(code, 2)
        self.assertIn("partial", err)

    def test_overlong_summary_is_rejected(self):
        code, _, err = self.try_append("--summary", "x" * (trace_log.MAX_SUMMARY_CHARS + 1), "--outcome", "ok")
        self.assertEqual(code, 2)
        self.assertIn("evidence", err)

    def test_line_breaks_in_free_text_are_collapsed(self):
        event = self.append("first line\nsecond   line", "--error", "a\nb", "--outcome", "fail")
        self.assertEqual(event["summary"], "first line second line")
        self.assertEqual(event["error"], "a b")

    def test_full_event_can_arrive_as_json_on_stdin(self):
        payload = {
            "type": "sub-agent",
            "span": "评审",
            "summary": "独立评审 diff",
            "outcome": "partial",
            "reason": "一条意见未采纳",
            "data": {"adopted": ["补 status 前导列"]},
        }
        code, out, err = run("append", self.dir, "--stdin", stdin=json.dumps(payload, ensure_ascii=False))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["data"], payload["data"])

    def test_flags_override_the_stdin_json(self):
        stdin = json.dumps({"type": "exec", "span": "验证", "summary": "npm test", "outcome": "ok"})
        code, out, err = run("append", self.dir, "--stdin", "--outcome", "fail", "--error", "3 failed", stdin=stdin)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["outcome"], "fail")

    def test_optional_reference_fields_are_kept(self):
        event = self.append(
            "mvn test", "--target", "pom.xml", "--evidence", "evidence/unit.log", "--ref", "#2"
        )
        self.assertEqual(
            (event["target"], event["evidence"], event["ref"]), ("pom.xml", "evidence/unit.log", "#2")
        )


class VerifyTests(TraceTestCase):
    def test_verify_passes_on_an_untouched_trace(self):
        self.append("a")
        self.append("b", "--outcome", "fail", "--error", "boom")
        code, out, _ = run("verify", self.dir)
        self.assertEqual(code, 0, out)

    def test_verify_reports_an_edited_event(self):
        self.append("a")
        self.append("b")

        def edit(lines):
            lines[2] = lines[2].replace('"summary":"b"', '"summary":"B"')
            self.assertIn('"summary":"B"', lines[2])  # the edit really landed
            return lines

        self.rewrite_trace(edit)
        code, _, err = run("verify", self.dir)
        self.assertEqual(code, 1)
        self.assertIn("line 3", err)

    def test_verify_reports_a_removed_event(self):
        for summary in "abc":
            self.append(summary)

        def drop(lines):
            self.assertEqual(len(lines), 4)  # start event plus three events
            return lines[:2] + lines[3:]

        self.rewrite_trace(drop)
        code, _, err = run("verify", self.dir)
        self.assertEqual(code, 1)

    def test_verify_without_a_trace_is_a_usage_error(self):
        code, _, err = run("verify", self.dir)
        self.assertEqual(code, 2)
        self.assertIn("append", err)


class RenderAndSummaryTests(TraceTestCase):
    def seed(self):
        self.append("unittest：4 个失败", "--outcome", "fail", "--error", "2.675 -> 2.67")
        self.append(
            "从十进制入参直接运算", "--type", "decision",
            "--data", json.dumps({"rejected": {"Decimal(float)": "保留二进制误差"}}, ensure_ascii=False),
        )
        self.append("unittest：全部通过", "--ref", "#2")
        self.append("ExportIT", "--outcome", "skipped", "--reason", "无预发库权限")

    def test_render_prints_the_trajectory_table_then_the_decision_table(self):
        self.seed()
        code, out, err = run("render", self.dir)
        self.assertEqual(code, 0, err)
        tables = out.split("\n\n")
        self.assertEqual(len(tables), 2)
        self.assertEqual(
            tables[0].splitlines(),
            [
                "| # | 阶段 | 类型 | 动作 | 结果 | 备注（错误、原因、证据、关联） |",
                "|---|---|---|---|---|---|",
                "| 1 | 验证 | exec | unittest：4 个失败 | 失败 | 2.675 -> 2.67 |",
                "| 2 | 验证 | decision | 从十进制入参直接运算 | — | 详见关键决策表 |",
                "| 3 | 验证 | exec | unittest：全部通过 | 成功 | → #2 |",
                "| 4 | 验证 | exec | ExportIT | 未执行 | 无预发库权限 |",
            ],
        )
        self.assertEqual(
            tables[1].splitlines(),
            [
                "| # | 决策 | 备选与否决原因 | 依据 | 置信度 | 决策人 | 重估条件 |",
                "|---|---|---|---|---|---|---|",
                "| 2 | 从十进制入参直接运算 | Decimal(float)：保留二进制误差 |  |  |  |  |",
            ],
        )

    def test_decision_table_fills_every_column_from_the_event_data(self):
        self.append(
            "进程内计数做防重", "--type", "decision",
            "--data",
            json.dumps(
                {
                    "rejected": {"Redis 分布式锁": "加依赖需评审一周", "不限流": "重复导出拖垮服务"},
                    "criteria": "单实例部署",
                    "confidence": "高",
                    "by": "人工（林舟）",
                    "revisit": "改为多实例部署",
                },
                ensure_ascii=False,
            ),
        )
        code, out, err = run("render", self.dir)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            out.splitlines()[-1],
            "| 1 | 进程内计数做防重 | Redis 分布式锁：加依赖需评审一周；不限流：重复导出拖垮服务 "
            "| 单实例部署 | 高 | 人工（林舟） | 改为多实例部署 |",
        )

    def test_rendered_tables_match_the_template_headers(self):
        """The L1 template and `render` must produce the same two tables, so L2 output drops straight in."""
        template = os.path.join(HERE, os.pardir, "assets", "templates", "AI开发记录模板.md")
        with open(template, encoding="utf-8") as handle:
            template_header = [line.rstrip("\n") for line in handle if line.startswith("| # |")]
        script_header = [trace_log.TRAJECTORY_HEADER[0], trace_log.DECISION_HEADER[0]]
        self.assertEqual(template_header, script_header)

    def test_render_skips_the_decision_table_when_there_is_no_decision(self):
        self.append("python -m unittest")
        code, out, err = run("render", self.dir)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(out.splitlines()), 3)
        self.assertNotIn("关键决策", out)

    def test_summary_leads_with_failures_and_stays_within_the_cap(self):
        self.seed()
        for i in range(40):
            self.append("routine step %d" % i)
        code, out, err = run("summary", self.dir, "--max-chars", "500")
        self.assertEqual(code, 0, err)
        self.assertLessEqual(len(out), 500)
        self.assertIn("unittest：4 个失败", out)
        self.assertIn("ExportIT", out)
        self.assertIn("routine step 39", out)
        self.assertNotIn("routine step 0", out)
        self.assertIn("已截断", out)

    def test_summary_of_a_short_trace_is_not_cut(self):
        self.seed()
        code, out, err = run("summary", self.dir)
        self.assertEqual(code, 0, err)
        # 需关注 lists the failed and the skipped event and 决策 the decision; an event
        # already shown is not repeated under 最近, so every event appears exactly once.
        self.assertEqual(out.count("\n- ["), 4)
        self.assertEqual(out.count("ExportIT"), 1)
        self.assertLess(out.index("## 需关注"), out.index("## 决策"))
        self.assertLess(out.index("## 决策"), out.index("## 最近"))
        # A decision is neither a success nor a failure: it is counted apart and carries no outcome.
        self.assertIn("共 4 条事件，其中决策 1 条；成功 1，失败 1，部分完成 0，未执行 1，未采集 0", out)
        self.assertIn("- [#2 验证 decision] 从十进制入参直接运算\n", out)
        self.assertNotIn("已截断", out)


class SealTests(TraceTestCase):
    def write_evidence(self, text="PASSED\n"):
        os.makedirs(self.dir, exist_ok=True)
        path = os.path.join(self.dir, "evidence")
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "unit.log"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)

    def manifest(self):
        with open(os.path.join(self.dir, trace_log.MANIFEST_FILE), encoding="utf-8") as fh:
            return json.load(fh)

    def test_seal_records_every_file_and_the_trace_head(self):
        self.append("python -m unittest")
        self.write_evidence()
        code, out, err = run("seal", self.dir)
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")  # outside a git repository there is nothing to warn about
        manifest = self.manifest()
        self.assertEqual(sorted(manifest["files"]), ["evidence/unit.log", trace_log.TRACE_FILE])
        self.assertEqual(manifest["trace_head"], self.events()[-1]["hash"])
        self.assertEqual(manifest["events"], 1)
        code, _, err = run("verify", self.dir)
        self.assertEqual(code, 0, err)

    def test_verify_detects_a_changed_evidence_file(self):
        self.append("python -m unittest")
        self.write_evidence()
        run("seal", self.dir)
        self.write_evidence("FAILED\n")
        code, _, err = run("verify", self.dir)
        self.assertEqual(code, 1)
        self.assertIn("evidence/unit.log", err)

    def test_verify_detects_a_file_added_after_sealing(self):
        self.append("python -m unittest")
        self.write_evidence()
        run("seal", self.dir)
        self.write_evidence()
        with open(os.path.join(self.dir, "evidence", "extra.log"), "w", encoding="utf-8") as fh:
            fh.write("late")
        code, _, err = run("verify", self.dir)
        self.assertEqual(code, 1)
        self.assertIn("extra.log", err)

    def test_seal_refuses_a_broken_chain_and_writes_nothing(self):
        self.append("a")
        self.append("b")
        self.rewrite_trace(lambda lines: [line.replace('"summary":"b"', '"summary":"B"') for line in lines])
        code, _, err = run("seal", self.dir)
        self.assertEqual(code, 1)
        self.assertIn("line 3", err)
        self.assertFalse(os.path.exists(os.path.join(self.dir, trace_log.MANIFEST_FILE)))

    def test_verify_after_sealing_reports_a_trace_that_kept_growing(self):
        self.append("a")
        run("seal", self.dir)
        self.append("b")
        code, _, err = run("verify", self.dir)
        self.assertEqual(code, 1)
        self.assertIn("after sealing", err)

    def test_resealing_needs_an_explicit_update(self):
        self.append("a")
        run("seal", self.dir)
        code, _, err = run("seal", self.dir)
        self.assertEqual(code, 2)
        self.assertIn("--update", err)
        self.append("b")
        code, _, err = run("seal", self.dir, "--update")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.manifest()["events"], 2)
        code, _, err = run("verify", self.dir)
        self.assertEqual(code, 0, err)


class GitLinkTests(TraceTestCase):
    def setUp(self):
        super().setUp()
        if not shutil.which("git"):
            self.skipTest("git not available")
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        subprocess.check_call(["git", "init", "-q", "-b", "main", self.dir], env=env)
        with open(os.path.join(self.dir, "README.md"), "w", encoding="utf-8") as fh:
            fh.write("demo\n")
        subprocess.check_call(["git", "-C", self.dir, "add", "-A"], env=env)
        subprocess.check_call(["git", "-C", self.dir, "commit", "-q", "-m", "init"], env=env)
        self.head = subprocess.check_output(["git", "-C", self.dir, "rev-parse", "HEAD"], env=env, text=True).strip()
        self.repo = self.dir
        self.dir = os.path.join(self.dir, "docs", "REQ-001-demo")

    def seal_output(self):
        self.append("python -m unittest")
        return run("seal", self.dir)

    def test_trace_remembers_the_commit_it_started_from(self):
        code, _, err = run("init", self.dir, "--title", "批量导出 CSV")
        self.assertEqual(code, 0, err)
        start = self.events()[0]
        self.assertEqual((start["type"], start["base_commit"], start["title"]), ("start", self.head, "批量导出 CSV"))

    def test_seal_warns_when_git_may_convert_line_endings(self):
        """Sealed hashes cover raw bytes, so a checkout that rewrites line endings would break them."""
        code, _, err = self.seal_output()
        self.assertEqual(code, 0, err)
        self.assertIn("line endings", err)
        self.assertIn("docs/REQ-001-demo/** -text", err)

    def test_seal_is_quiet_once_the_directory_is_exempt_from_conversion(self):
        with open(os.path.join(self.repo, ".gitattributes"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write("docs/** -text\n")
        code, _, err = self.seal_output()
        self.assertEqual(code, 0, err)
        self.assertNotIn("line endings", err)


class CliTests(unittest.TestCase):
    def test_script_runs_as_a_program(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(HERE, "trace_log.py"), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("append", proc.stdout)


if __name__ == "__main__":
    unittest.main()
