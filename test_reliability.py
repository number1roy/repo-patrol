"""Offline consistency tests for the v2.2 decision and recovery rules."""

import base64
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import decision
import evidence
import health
import hourly as h
import patrol as v
import review_parser as parser
import retry_policy


class Reliability(unittest.TestCase):
    def setUp(self):
        self.p = {"head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}}
        self.f = {
            "filename": "x",
            "additions": 1,
            "deletions": 1,
            "patch": {"diff": "@@", "truncated": True},
        }
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        v.init(self.db)

    def test_gitcode_added(self):
        f = dict(filename="x", patch={"new_file": True}, additions=1, deletions=0)
        with patch.object(evidence, "content", return_value="new\n") as read:
            self.assertIn("+new", evidence.rebuild(f, self.p))
            read.assert_called_once_with("x", "a" * 40, None)

    def test_gitcode_deleted(self):
        f = dict(
            filename="x",
            patch={"deleted_file": True, "old_path": "old"},
            additions=0,
            deletions=1,
        )
        with patch.object(evidence, "content", return_value="old\n") as read:
            self.assertIn("-old", evidence.rebuild(f, self.p))
            read.assert_called_once_with("old", "b" * 40, None)

    def test_gitcode_rename(self):
        f = dict(
            filename="b",
            patch={"renamed_file": True, "old_path": "a", "new_path": "b"},
            additions=1,
            deletions=1,
        )
        with patch.object(evidence, "content", side_effect=["old\n", "new\n"]) as read:
            self.assertIn("-old", evidence.rebuild(f, self.p))
            self.assertEqual([call.args[0] for call in read.call_args_list], ["a", "b"])

    def test_no_incorrect_reconstruction(self):
        with (
            patch.object(evidence, "content", side_effect=["old\n", "new\nsecond\n"]),
            self.assertRaises(ValueError),
        ):
            evidence.rebuild(self.f, self.p)

    def test_api_counts_success_and_failure(self):
        with (
            patch.object(h, "API_METRICS", [0, 0]),
            patch.object(h, "_api", side_effect=[{}, RuntimeError("HTTP 503")]),
        ):
            h.api("user")
            with self.assertRaises(RuntimeError):
                h.api("user")
            self.assertEqual(h.API_METRICS, [1, 2])

    def test_rebuild_api(self):
        def get(path):
            if "files?" in path:
                return [self.f]
            data = b"before\n" if path.endswith("b" * 40) else b"after\n"
            return {"encoding": "base64", "content": base64.b64encode(data).decode()}

        with patch.object(h, "api", side_effect=get) as api:
            files, info = evidence.collect("1", self.p, v.budget, self.db, "sig")
            self.assertIn("+after", files["x"])
            self.assertEqual(info["restored"], ["x"])
            evidence.collect("1", self.p, v.budget, self.db, "sig")
            self.assertEqual(api.call_count, 4)

    def test_local_fallback(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(h, "api", side_effect=[[self.f], RuntimeError("HTTP 404")]),
            patch.object(evidence, "content", side_effect=["old\n", "new\n"]) as run,
        ):
            files, info = evidence.collect(
                "1", self.p, v.budget, self.db, "sig", Path(tmp)
            )
            self.assertIn("-old", files["x"])
            self.assertEqual(info["missing"], {})
            self.assertEqual(run.call_args_list[0].args[1], "b" * 40)
            self.assertEqual(run.call_args_list[1].args[1], "a" * 40)

    def test_missing_sha_no_unbound_reads(self):
        with patch.object(h, "api", return_value=[self.f]) as api:
            files, info = evidence.collect("1", {"head": self.p["head"]}, v.budget)
            self.assertEqual(files, {})
            self.assertIn("x", info["missing"])
            self.assertEqual(api.call_count, 1)

    def test_pagination_resume(self):
        page = [dict(filename=str(i), patch="+line", additions=1) for i in range(100)]
        with (
            patch.object(h, "api", side_effect=[page, v.ContinueNextHour()]),
            self.assertRaises(v.ContinueNextHour),
        ):
            evidence.collect("1", self.p, v.budget, self.db, "same")
        with patch.object(h, "api", return_value=[]) as api:
            files, info = evidence.collect("1", self.p, v.budget, self.db, "same")
            self.assertEqual(len(files), 100)
            self.assertEqual(info["pages"], 2)
            self.assertEqual(api.call_count, 1)
            self.assertTrue(api.call_args.args[0].endswith("page=2"))

    def test_different_signature_discards_pages(self):
        page = [dict(filename=str(i), patch="+line", additions=1) for i in range(100)]
        with (
            patch.object(h, "api", side_effect=[page, v.ContinueNextHour()]),
            self.assertRaises(v.ContinueNextHour),
        ):
            evidence.collect("1", self.p, v.budget, self.db, "a")
        with patch.object(h, "api", return_value=[page[1]]):
            files, _ = evidence.collect("1", self.p, v.budget, self.db, "b")
            self.assertEqual(list(files), ["1"])

    def test_large_budget(self):
        with (
            patch.object(v, "DEADLINE", 5000),
            patch.object(v, "LARGE_REMAINING", 300),
            patch.object(v.time, "monotonic", return_value=1000),
        ):
            with v.analysis_window(self.p, {"report": {"count": 1024}}):
                self.assertEqual(v.DEADLINE, 1300)
            self.assertEqual(v.DEADLINE, 5000)

    def test_large_budget_persists(self):
        with (
            patch.object(v, "DEADLINE", 5000),
            patch.object(v, "LARGE_REMAINING", 300),
            patch.object(v.time, "monotonic", side_effect=[1000, 1280, 1281, 1282]),
        ):
            for i in range(2):
                with v.analysis_window(
                    dict(self.p, changed_files=501), {"report": {"count": 0}}
                ):
                    if i:
                        self.assertEqual(v.DEADLINE, 1301)

    def test_unverified_cannot_pass(self):
        self.assertEqual(
            decision.resolve(
                {"quality": "通过", "complete": True}, False, v.MANUAL, v.FIX
            )[0],
            v.MANUAL,
        )

    def test_missing_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            now = h.START.replace(day=25, hour=18)
            self.assertEqual(set(health.flags([], [], now, out)), {"日报", "周报"})
            (out / "daily-2026-12-25.html").touch()
            (out / "weekly-2026-12-25.eml").touch()
            self.assertFalse(health.flags([], [], now, out))

    def test_stale_manual(self):
        rows = [dict(n="1", status=v.MANUAL, kind="PR", date=h.START)]
        self.assertIn("48", health.flags([], rows, h.START + 48 * 60 * v.MINUTE)["1"])
        rows[0]["progress"] = h.START + 47 * 60 * v.MINUTE
        self.assertFalse(health.flags([], rows, h.START + 48 * 60 * v.MINUTE))

    def test_technical_trend(self):
        samples = [{"分析": [0, 2], "扫描": [0, 1], "耗时": 2800}] * 3
        self.assertEqual(
            set(health.flags(samples, [], h.START)), {"扫描", "分析", "耗时"}
        )

    def test_wait_alert(self):
        rows = [
            dict(
                n="2",
                status=v.WAIT,
                kind="PR",
                date=h.START,
                overdue=True,
                info="已触发",
            )
        ]
        self.assertIn("机器人", health.flags([], rows, h.START + 121 * v.MINUTE)["2"])

    def test_idle_no_false_alarm(self):
        self.assertFalse(
            health.flags([{"分析": [0, 0], "复核": [0, 0]}] * 3, [], h.START)
        )

    def test_bad_output(self):
        self.assertEqual(
            retry_policy.classify(json.JSONDecodeError("bad", "", 0)), "分析格式错误"
        )

    def test_unavailable_fallback_transient(self):
        with (
            patch.object(h, "api", side_effect=[[self.f], RuntimeError("HTTP 503")]),
            self.assertRaisesRegex(RuntimeError, "503"),
        ):
            evidence.collect("1", self.p, v.budget, self.db, "sig")
        self.assertFalse(self.db.execute("select 1 from analysis_cache").fetchone())

    def test_count_mismatch(self):
        with (
            patch.object(h, "api", return_value=[dict(filename="a", patch="+a")]),
            self.assertRaisesRegex(ValueError, "文件数"),
        ):
            evidence.collect("1", dict(self.p, changed_files=3), v.budget)


def cases(name, items, fn):
    for i, case in enumerate(items):

        def check(self, case=case):
            self.assertEqual(fn(*case[:-1]), case[-1], case)

        setattr(Reliability, f"test_{name}_{i:02d}", check)


cases(
    "report",
    [
        ("综合\n建议合入", "approval", True),
        ("综合\n**建议合入**", "approval", True),
        ("需人工确认\n65/100", "score", "65/100"),
        ("综合\n暂不评分", "invalid", False),
        ("综合\nP1 · 仍存在", "risk", ["P1 · 仍存在"]),
        ("综合\n2 个文件未能读取", "count", 2),
        ("有 1024 个文件未能读取。", "missing", True),
        ("综合\n待核实", "invalid", False),
        ("检视失败", "invalid", True),
        ("仅受理", "invalid", True),
        ("综合\n建议合入\n待核实", "approval", False),
        ("综合\n建议合入\nP2 风险", "approval", False),
        ("综合\n不建议合入", "approval", False),
        ("综合\n建议合入\n文件未能读取", "approval", False),
        ("综合\n建议合入\n暂缓合入", "approval", False),
        ("综合\n缺少性能对照", "gaps", ["缺少性能对照"]),
        ("综合\n需人工确认", "approval", False),
        ("综合\n建议修改后复检", "risk", ["建议修改后复检"]),
        ("无", "invalid", True),
        ("综合\n建议合入\n<!-- P1 -->", "approval", True),
    ],
    lambda text, key: parser.parse(text)[key],
)
cases(
    "size",
    [
        (20, 0, "小型"),
        (21, 0, "中型"),
        (100, 0, "中型"),
        (101, 0, "大型"),
        (500, 0, "大型"),
        (501, 0, "超大型"),
        (5, 50001, "超大型"),
        (10, 10001, "大型"),
        (10, 2001, "中型"),
    ],
    parser.size,
)
cases(
    "exit",
    [
        ([], 0),
        (["PR 2"], 1),
        (["扫描"], 2),
        (["巡检中断 数据库异常"], 2),
        (["报告生成失败 ValueError"], 3),
        (["看板"], 3),
    ],
    v.exit_code,
)
cases(
    "path",
    [
        ("../x", False),
        ("/x", False),
        ("a/../b", False),
        ("a/b", True),
        ("x\0y", False),
        ("", False),
    ],
    evidence.valid_path,
)
cases(
    "discussion",
    [
        ("谢谢", False),
        ("thanks!", False),
        ("当前提交补充测试结果", True),
        ("不建议合入", True),
        ("P1", True),
        ("👍", False),
    ],
    lambda text: bool(parser.relevant([{"body": text}])),
)
cases(
    "failure",
    [
        (subprocess.CalledProcessError(1, "codex"), "分析程序异常"),
        (subprocess.TimeoutExpired("codex", 240), "分析超时"),
        (RuntimeError("HTTP 503"), "接口异常"),
        (ValueError("格式"), "分析格式错误"),
        (ValueError("文件数"), "差异核对失败"),
    ],
    retry_policy.classify,
)
